"""The command surface: exit codes, JSON output, verify, stats, log, TUI rows."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import support

from slicer import __url__, __version__, cli, render, tui
from slicer.store import State


class CliTests(unittest.TestCase):
  def repo(self, git: bool = False) -> support.TempRepo:
    repo = support.TempRepo(git=git)
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Init_ExistingDirectory_RefusesWithoutForce(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("init")
      self.assertEqual(code, 2)
      self.assertIn("--force", err)

  def test_Init_StartingId_FirstAddsContinueFromIt(self) -> None:
    with support.TempRepo() as repo:
      code, out, err = repo.run("init", "--id", "S21")
      self.assertEqual(code, 0, err)
      self.assertIn("next id S21", out)
      repo.run("add", "x")
      repo.run("add", "y")
      self.assertEqual([i.id for i in repo.state().index.items], ["S21", "S22"])

  def test_Init_CustomScheme_AllocatesAndPassesCheck(self) -> None:
    for flags, prefix, width, first in (
      ((), "S", 2, "S01"),
      (("--id-prefix", "sp-"), "sp-", 2, "sp-01"),
      (("--id-prefix", "TASK-", "--id-width", "3", "--id", "TASK-021"), "TASK-", 3, "TASK-021"),
      (("--id-width", "3"), "S", 3, "S001"),
    ):
      with self.subTest(flags=flags), support.TempRepo() as repo:
        code, out, err = repo.run("init", *flags, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(set(json.loads(out)), {"root", "dir"})
        stored = json.loads(repo.read(".slicer/index.json"))
        self.assertEqual((stored["id_prefix"], stored["id_width"]), (prefix, width))
        self.assertEqual(json.loads(repo.run("config", "id", "--json")[1])["value"],
                         {"prefix": prefix, "width": width})
        self.assertEqual(repo.run("next-id")[1].strip(), first)
        self.assertEqual(repo.run("render")[0], 0)
        code, out, err = repo.run("check", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(repo.run("add", "x")[0], 0)
        self.assertEqual(repo.run("add", "y")[0], 0)
        self.assertEqual(repo.state().index.items[0].id, first)
        self.assertEqual(repo.state().index.items[1].id,
                         f"{prefix}{int(first[len(prefix):]) + 1:0{width}d}")
        self.assertEqual(repo.state().index.next_id,
                         int(first[len(prefix):]) + 2)
        self.assertEqual(repo.run("render")[0], 0)
        code, out, err = repo.run("check", "--json")
        self.assertEqual(code, 0, out + err)

  def test_Init_InvalidSchemeOrStartingId_WritesNothing(self) -> None:
    for flags in (
      ("--id-prefix", ""), ("--id-prefix", "../sp-"),
      ("--id-width", "0"), ("--id-width", "-1"), ("--id-width", "abc"),
      ("--id-prefix", "sp-", "--id", "S21"),
      ("--id-prefix", "sp-", "--id-width", "3", "--id", "sp-21"),
    ):
      with self.subTest(flags=flags), support.TempRepo() as repo:
        code, out, _ = repo.run("init", *flags, "--json")
        self.assertEqual(code, 2)
        self.assertIn(json.loads(out)["error"]["code"], ("usage", "bad_id"))
        self.assertFalse((repo.root / ".slicer").exists())

  def test_Init_ForceEmptyQueue_ChangesSchemeAndPreservesCounter(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init", "--id", "S21")
      code, _, err = repo.run("init", "--force", "--id-prefix", "sp-")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.run("next-id")[1].strip(), "sp-21")
      code, _, err = repo.run("init", "--force", "--id-width", "3")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.run("next-id")[1].strip(), "sp-021")
      code, _, err = repo.run("init", "--force", "--id", "sp-030")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.run("next-id")[1].strip(), "sp-030")

  def test_Init_ForceCustomQueue_OmittedFlagsPreserveScheme(self) -> None:
    for populated in (False, True):
      with self.subTest(populated=populated), support.TempRepo() as repo:
        repo.run("init", "--id-prefix", "sp-", "--id-width", "3")
        if populated:
          repo.run("add", "x")
        before = repo.read(".slicer/index.json")
        code, _, err = repo.run("init", "--force")
        self.assertEqual(code, 0, err)
        self.assertEqual(repo.read(".slicer/index.json"), before)
        self.assertEqual(json.loads(repo.run("config", "id", "--json")[1])["value"],
                         {"prefix": "sp-", "width": 3})

  def test_Init_ForceRejectedChanges_LeaveAllFilesUntouched(self) -> None:
    for flags, expected in (
      (("--id-prefix", "sp-"), "state"),
      (("--id-prefix", "s"), "state"),
      (("--id-width", "3"), "state"),
      (("--id", "S21"), "state"),
      (("--id", "S2"), "bad_id"),
      (("--id-prefix", "../x"), "usage"),
      (("--id-width", "0"), "usage"),
    ):
      with self.subTest(flags=flags), support.TempRepo() as repo:
        repo.run("init")
        repo.run("add", "x")
        repo.write(".slicer/templates/row.md", "custom template\n")
        def snapshot() -> dict[str, bytes]:
          return {str(p.relative_to(repo.root)): p.read_bytes()
                  for p in repo.root.rglob("*") if p.is_file()}
        before = snapshot()
        code, out, _ = repo.run("init", "--force", *flags, "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["code"], expected)
        self.assertEqual(snapshot(), before)

  def test_Init_ForcePopulatedQueue_MatchingSchemeIsAllowed(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init", "--id-prefix", "sp-")
      repo.run("add", "x")
      before = repo.read(".slicer/index.json")
      code, _, err = repo.run("init", "--force", "--id-prefix", "sp-", "--id-width", "2")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Init_BadStartingId_ExitsBadIdAndWritesNothing(self) -> None:
    for bad in ("TASK-021", "S2", "../S21"):
      with self.subTest(bad=bad), support.TempRepo() as repo:
        code, out, _ = repo.run("init", "--id", bad, "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["code"], "bad_id")
        self.assertFalse((repo.root / ".slicer").exists())

  def test_Init_StartingIdOnItems_RefusesAndLeavesTheIndex(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "x")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("init", "--force", "--id", "S21", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")
      self.assertIn("add --id", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Init_StartingIdOnEmptyIndex_SetsTheCounter(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      code, _, err = repo.run("init", "--force", "--id", "S21")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.next_id, 21)
      self.assertEqual(repo.state().index.items, [])
      repo.run("add", "x")
      self.assertEqual(repo.state().index.items[0].id, "S21")

  def test_Init_RelayRolesFlag_WritesExampleMatrixAndRender(self) -> None:
    # The matrix is byte for byte what `relay-roles init` writes, and the render is current.
    with support.TempRepo() as repo, support.TempRepo() as fresh:
      code, _, err = repo.run("init", "--relay-roles")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(fresh.run("init")[0], 0)
      self.assertEqual(fresh.run("relay-roles", "init")[0], 0)
      self.assertEqual(
        repo.read(".slicer/relay-roles.json"), fresh.read(".slicer/relay-roles.json"),
      )
      self.assertEqual(repo.run("relay-roles", "show")[0], 0)
      self.assertEqual(repo.run("check")[0], 0)

  def test_Init_NoRelayRolesFlag_PrintsHintAndWritesNoMatrix(self) -> None:
    with support.TempRepo() as repo:
      code, out, err = repo.run("init")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("slicer relay-roles init", out)
      self.assertFalse((repo.root / ".slicer" / "relay-roles.json").exists())

  def test_Init_Json_PayloadUnchangedWithoutFlag(self) -> None:
    with support.TempRepo() as plain, support.TempRepo() as flagged:
      code, out, err = plain.run("init", "--json")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(
        json.loads(out), {"root": str(plain.root), "dir": str(plain.root / ".slicer")},
      )
      code, out, err = flagged.run("init", "--relay-roles", "--json")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(json.loads(out), {
        "root": str(flagged.root),
        "dir": str(flagged.root / ".slicer"),
        "relay_roles": str(flagged.root / ".slicer" / "relay-roles.json"),
      })

  def test_Init_ForceRelayRolesExistingMatrix_KeepsIt(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      self.assertEqual(repo.run("relay-roles", "init")[0], 0)
      self.assertEqual(repo.run("relay-roles", "add", "--role", "gate")[0], 0)
      before = repo.read(".slicer/relay-roles.json")
      code, out, err = repo.run("init", "--force", "--relay-roles")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(repo.read(".slicer/relay-roles.json"), before)
      self.assertIn("kept", out)

  def test_Init_RelayRolesFlag_NoHintLine(self) -> None:
    with support.TempRepo() as repo:
      code, out, err = repo.run("init", "--relay-roles")
      self.assertEqual((code, err), (0, ""))
      self.assertNotIn("slicer relay-roles init", out)

  def test_Init_ForceWithoutFlagExistingMatrix_NoHint(self) -> None:
    # The hint names `relay-roles init`, which refuses once a matrix exists.
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init", "--relay-roles")[0], 0)
      code, out, err = repo.run("init", "--force")
      self.assertEqual((code, err), (0, ""))
      self.assertNotIn("slicer relay-roles init", out)

  def test_Init_RelayRolesFlag_MatrixPathIsDirectory_ExitsIo(self) -> None:
    # A directory is not a kept matrix: it falls through to the write, which refuses it as
    # `io` the way `relay-roles init` does, and nothing else changes.
    with support.TempRepo() as repo:
      (repo.root / ".slicer" / "relay-roles.json").mkdir(parents=True)
      code, out, _ = repo.run("init", "--relay-roles", "--json")
      self.assertEqual(code, 3)
      self.assertEqual(json.loads(out)["error"]["code"], "io")
      self.assertTrue((repo.root / ".slicer" / "relay-roles.json").is_dir())

  def test_AnyCommand_OutsideATrackedProject_ExitsTwoWithAnInitHint(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, _, err = repo.run("next")
      self.assertEqual(code, 2)
      self.assertIn("slicer init", err)

  def test_List_JsonFlag_EmitsParsableJson(self) -> None:
    with self.repo() as repo:
      code, out, _ = repo.run("list", "--json")
      self.assertEqual(code, 0)
      # S01 is done, so the default list leaves it out. S02 is the only
      # startable row, so it leads; later follows, and parked is last.
      self.assertEqual([i["id"] for i in json.loads(out)], ["S02", "S04", "S03"])
      code, out, _ = repo.run("list", "--all", "--json")
      self.assertEqual(code, 0)
      self.assertEqual([i["id"] for i in json.loads(out)], ["S02", "S01", "S04", "S03"])

  def test_List_StatusFilter_NarrowsToThatStatus(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("list", "--status", "parked", "--json")
      self.assertEqual([i["id"] for i in json.loads(out)], ["S03"])

  def test_Next_JsonFlag_IncludesTheSlicePath(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("next", "--json")
      payload = json.loads(out)
      self.assertEqual(payload["id"], "S02")
      self.assertTrue(payload["path"].endswith("S02.json"))

  def test_Show_UnknownId_ExitsTwo(self) -> None:
    with self.repo() as repo:
      self.assertEqual(repo.run("show", "S99")[0], 2)

  def test_Show_RendersTheSliceWithItsSections(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("show", "S02")
      self.assertIn("## Why", out)
      self.assertIn("Not in this slice", out)

  def test_Stats_JsonFlag_CountsByStatusSizeAndTree(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("stats", "--json")
      payload = json.loads(out)
      self.assertEqual(payload["total"], 4)
      self.assertEqual(payload["by_status"]["done"], 1)
      self.assertEqual(payload["by_tree"]["alpha"], 2)

  def test_Stats_ReportsCompletionAndPerTreeProgress(self) -> None:
    with self.repo() as repo:
      code, text, _ = repo.run("stats")
      self.assertEqual(code, 0)
      payload = json.loads(repo.run("stats", "--json")[1])
      self.assertEqual(payload["completion"], {"done": 1, "total": 4, "percent": 25})
      # per-tree status split; each tree's split sums to its flat count
      self.assertIn("alpha", payload["by_tree_status"])
      self.assertEqual(sum(payload["by_tree_status"]["alpha"].values()), payload["by_tree"]["alpha"])
      self.assertIn("done", payload["by_tree_status"]["alpha"])
      # existing flat buckets unchanged
      self.assertEqual(payload["by_status"]["done"], 1)
      # text surfaces both
      self.assertIn("1 done (25%)", text)
      self.assertIn("progress by tree", text)

  def test_CrossCounts_ListRowsCountUnderEachAndSkipEmpty(self) -> None:
    from slicer import model
    items = [
      model.Item("S01", "a", "done", trees=["x", "y"]),
      model.Item("S02", "b", "open", trees=["x"]),
      model.Item("S03", "c", "open", trees=[]),
    ]
    tab = model.cross_counts(items, "trees", "status")
    self.assertEqual(tab, {"x": {"done": 1, "open": 1}, "y": {"done": 1}})

  def test_Log_AfterTransitions_ListsThemNewestFirst(self) -> None:
    with self.repo() as repo:
      repo.run("done", "S02")
      repo.run("park", "S04")
      _, out, _ = repo.run("log", "--json")
      entries = json.loads(out)
      self.assertEqual(entries[0]["item"], "S04")
      self.assertEqual(entries[1]["item"], "S02")

  def test_Log_ItemFilter_ScopesToThatItem(self) -> None:
    with self.repo() as repo:
      repo.run("done", "S02")
      repo.run("park", "S04")
      entries = json.loads(repo.run("log", "--item", "S02", "--json")[1])
      self.assertTrue(entries)
      self.assertEqual({e["item"] for e in entries}, {"S02"})

  def test_Log_ItemFilter_Repeated_IncludesEach(self) -> None:
    with self.repo() as repo:
      repo.run("done", "S02")
      repo.run("park", "S04")
      entries = json.loads(repo.run("log", "--item", "S02", "--item", "S04", "--json")[1])
      self.assertEqual({e["item"] for e in entries}, {"S02", "S04"})

  def test_Log_ItemFilter_ComposesWithLimit(self) -> None:
    with self.repo() as repo:
      repo.run("start", "S02")
      repo.run("start", "S03")  # unrelated, newer — must not fill S02's limit
      repo.run("done", "S02")
      entries = json.loads(repo.run("log", "--item", "S02", "--limit", "1", "--json")[1])
      self.assertEqual(len(entries), 1)
      self.assertEqual((entries[0]["item"], entries[0]["to"]), ("S02", "done"))

  def test_Log_ItemFilter_NoHistory_ExitsZeroAndSaysSo(self) -> None:
    with self.repo() as repo:
      code, out, _ = repo.run("log", "--item", "S99")
      self.assertEqual(code, 0)
      self.assertIn("no history for S99", out)
      self.assertEqual(json.loads(repo.run("log", "--item", "S99", "--json")[1]), [])

  def test_Log_SetRecordsOldToNewValues(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--importance", "3", "--urgency", "3")
      repo.run("set", "S02", "--tree", "core", "--size", "M")
      entries = json.loads(repo.run("log", "--item", "S02", "--action", "set", "--json")[1])
      notes = " | ".join(e["note"] for e in entries)
      self.assertIn("importance 2→3", notes)
      self.assertIn("urgency 2→3", notes)
      self.assertIn("size", notes)
      self.assertIn("→core", notes)  # list field rendered

  def test_Log_ActionFilter_ScopesAndComposesWithItem(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--importance", "3")
      repo.run("done", "S02")
      set_only = json.loads(repo.run("log", "--action", "set", "--json")[1])
      self.assertTrue(set_only)
      self.assertEqual({e["action"] for e in set_only}, {"set"})
      both = json.loads(repo.run("log", "--item", "S02", "--action", "set", "--json")[1])
      self.assertEqual({(e["item"], e["action"]) for e in both}, {("S02", "set")})

  def test_Log_ActionFilter_Repeated_IncludesEach(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--importance", "3")
      repo.run("done", "S02")
      actions = {e["action"] for e in
                 json.loads(repo.run("log", "--action", "set", "--action", "status", "--json")[1])}
      self.assertEqual(actions, {"set", "status"})

  def test_Verify_CleanTree_ReportsNoProblems(self) -> None:
    with self.repo() as repo:
      code, _, _ = repo.run("verify")
      self.assertEqual(code, 0)

  def test_Verify_SliceFileInTheWrongFolder_IsAnError(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      state.index.require("S02").status = "done"
      state.save_index()
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("wrong folder", out)

  def test_Verify_SliceFileInTheWrongFolder_NamesTheGitMove(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      state.index.require("S02").status = "done"
      state.save_index()
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("wrong folder", out)
      self.assertIn("git mv .slicer/slices/S02.json .slicer/slices/done/S02.json", out)

  def test_Verify_WrongFolderFixedWithTheNamedGitMove_Passes(self) -> None:
    with self.repo(git=True) as repo:
      state = repo.state()
      state.index.require("S02").status = "done"
      state.save_index()
      repo.commit("S02 done, file left open")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      line = next((l for l in out.splitlines() if "wrong folder" in l), "")
      self.assertIn("git mv ", line)
      command = shlex.split(line.split("git mv ", 1)[1].split(" (", 1)[0])
      self.assertEqual(len(command), 2, line)
      moved = repo._git("mv", *command)
      self.assertEqual(moved.returncode, 0, moved.stderr)
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0, out)
      status = repo._git("status", "--short").stdout.splitlines()
      self.assertTrue(
        any(l.startswith("R") and "S02.json" in l for l in status), status
      )

  def test_Verify_DoneItemAbsentFromHistory_IsWarnedNotFailed(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("initial import, mentioning nothing")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0)
      self.assertIn("no commit subject mentions it", out)

  def test_Verify_OpenItemNamedInHistory_IsNotFlagged(self) -> None:
    # A commit that merely references an open item (a slice-named or roadmap
    # commit) no longer reads as "secretly finished" -- that was noise.
    with self.repo(git=True) as repo:
      repo.commit("land S02 second thing")
      _, out, _ = repo.run("verify")
      self.assertNotIn("recorded open, but", out)

  def test_Verify_GitCheckDisabled_EmitsNoCrossCheckWarnings(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("initial import, mentioning nothing")
      path = repo.root / ".slicer/config.json"
      cfg = json.loads(path.read_text())
      cfg["git_check"] = False
      path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
      _, out, _ = repo.run("verify")
      self.assertNotIn("no commit subject mentions it", out)

  def test_Verify_NotAGitRepository_SaysSoAndStillPasses(self) -> None:
    with self.repo(git=False) as repo, support.isolated_discovery(repo.root):
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0)
      self.assertIn("not a git repository", out)


class TuiTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Rows_MixedStatuses_ProduceOneRowPerItemInQueueOrder(self) -> None:
    with self.repo() as repo:
      rows = [r for r in tui.rows(repo.state()) if r.kind == tui.ITEM]
      self.assertEqual([r.target for r in rows], ["S02", "S01", "S04", "S03"])
      self.assertTrue(any("done" in r.text for r in rows))

  def test_Rows_AfterTheItems_ListTheProseBlocksBehindASeparator(self) -> None:
    with self.repo() as repo:
      rows = tui.rows(repo.state())
      kinds = [r.kind for r in rows]
      self.assertEqual(kinds.count(tui.SEPARATOR), 1)
      self.assertLess(kinds.index(tui.SEPARATOR), kinds.index(tui.PROSE))
      self.assertIn("preamble", [r.target for r in rows if r.kind == tui.PROSE])

  def test_Rows_Separator_IsNotSelectable(self) -> None:
    with self.repo() as repo:
      sep = next(r for r in tui.rows(repo.state()) if r.kind == tui.SEPARATOR)
      self.assertFalse(sep.selectable)

  def test_Rows_BlockedOpenItem_IsMarked(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--depends-on", "S03")
      rows = {r.target: r for r in tui.rows(repo.state()) if r.kind == tui.ITEM}
      self.assertTrue(rows["S02"].blocked)
      self.assertIn("!", rows["S02"].text)

  def test_Panel_Item_ListsEverySectionTaggedWithItsEntry(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      lines = tui.panel(state, "S02")
      tagged = sorted({l.entry for l in lines if l.entry is not None})
      fields = len(tui.FIELD_SPEC)
      # fields, lead, boundary, each section, then the trailing "add a note" entry
      self.assertEqual(tagged, list(range(fields + 2 + len(state.slices["S02"].sections) + 1)))
      self.assertTrue(any(l.text == "## Why" for l in lines))
      self.assertTrue(any(l.text == "+ add a note" for l in lines))

  def test_Panel_ProseBlock_ShowsItsTextAsOneEntry(self) -> None:
    with self.repo() as repo:
      lines = tui.panel(repo.state(), "preamble")
      self.assertEqual({l.entry for l in lines if l.entry is not None}, {0})
      self.assertTrue(any("Mini index preamble." in l.text for l in lines))

  def test_Panel_UnpromotedItem_SaysHowToPromoteIt(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea")
      text = "\n".join(l.text for l in tui.panel(repo.state(), "S05"))
      self.assertIn("no slice yet", text)

  def test_Entries_Item_AreItsSectionsInOrder(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      entries = tui.entries(state, "S02")
      fields = len(tui.FIELD_SPEC)
      self.assertEqual([e.name for e in entries[:fields]], list(tui.FIELD_SPEC))
      self.assertEqual(
        [e.name for e in entries[fields:]],
        ["lead", "boundary"] + [s.heading for s in state.slices["S02"].sections] + ["add a note"],
      )

  def test_Act_DoneKey_MarksTheItemDoneThroughTheSameOpsPath(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      self.assertEqual(tui.act(state, "d", "S02").message, "S02 done")
      self.assertEqual(repo.state().index.require("S02").status, "done")

  def test_Act_ReorderKey_MovesTheItemUp(self) -> None:
    with self.repo() as repo:
      tui.act(repo.state(), "K", "S02")
      self.assertEqual([i.id for i in repo.state().index.items], ["S02", "S01", "S03", "S04"])

  def test_Act_ReorderKeyAtTheTop_ReportsInsteadOfMoving(self) -> None:
    with self.repo() as repo:
      self.assertEqual(tui.act(repo.state(), "K", "S01").message, "already first")

  def test_Act_UnknownKey_IsIgnored(self) -> None:
    with self.repo() as repo:
      result = tui.act(repo.state(), "z", "S02")
      self.assertEqual(result.message, "")
      self.assertIsNone(result.edit)

  def test_Act_StatusKeyOnAProseRow_IsRefusedWithAnExplanation(self) -> None:
    with self.repo() as repo:
      result = tui.act(repo.state(), "d", "preamble")
      self.assertIn("not to a prose block", result.message)

  def test_Act_EditOnAProseRow_ReturnsAnEditRequestForThatBlock(self) -> None:
    with self.repo() as repo:
      result = tui.act(repo.state(), "e", "preamble")
      self.assertIsNotNone(result.edit)
      self.assertEqual(result.edit.kind, tui.PROSE)
      self.assertEqual(result.edit.target, "preamble")
      self.assertIn("Mini index preamble.", result.edit.body)

  def test_Act_EditWithTheRightPaneFocused_ReturnsThatSection(self) -> None:
    with self.repo() as repo:
      # Sections come after fields, the lead and the independent boundary.
      first_section = len(tui.FIELD_SPEC) + 2
      result = tui.act(repo.state(), "e", "S02", entry=first_section + 1, focus="right")
      self.assertIsNotNone(result.edit)
      self.assertEqual(result.edit.kind, "section")
      self.assertEqual(result.edit.name, "Files")

  def test_Act_EditOnAnItemRowFromTheLeftPane_AsksForASection(self) -> None:
    with self.repo() as repo:
      result = tui.act(repo.state(), "e", "S02", focus="left")
      self.assertIsNone(result.edit)
      self.assertIn("tab", result.message)

  def test_Act_EditFieldOnAnUnpromotedItem_ReturnsAFieldEdit(self) -> None:
    # Fields live on the item, so they are editable before promotion.
    with self.repo() as repo:
      repo.run("add", "an idea")
      size = list(tui.FIELD_SPEC).index("size")
      result = tui.act(repo.state(), "e", "S05", focus="right", entry=size)
      self.assertIsNotNone(result.edit)
      self.assertEqual(result.edit.kind, "field")
      self.assertEqual(result.edit.name, "size")

  def test_ApplyEdit_Section_WritesThroughOpsAndAsksForARender(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      request = tui.act(state, "e", "S02", entry=len(tui.FIELD_SPEC) + 2, focus="right").edit
      message = tui.apply_edit(state, request, "a brand new why")
      self.assertIn("press r to render", message)
      first = state.slices["S02"].sections[0].heading
      self.assertEqual(repo.state().slices["S02"].section(first).body, "a brand new why")

  def test_ApplyEdit_ProseBlock_WritesThroughOps(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      request = tui.act(state, "e", "preamble").edit
      tui.apply_edit(state, request, "replaced")
      self.assertEqual(repo.state().index.preamble, "replaced")

  def test_ApplyEdit_UnchangedBody_WritesNothing(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      request = tui.act(state, "e", "preamble").edit
      self.assertIn("unchanged", tui.apply_edit(state, request, request.body))
      self.assertEqual(repo.state().history(), [])


class ListDoneDefaultTests(unittest.TestCase):
  """The default queue is the work still ahead. Done stays reachable on purpose."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("prose", "add-pass", "now")
    repo.run("prose", "add-pass", "next")
    repo.run("add", "open item", "--tree", "alpha", "--release-target", "now", "--importance", "1", "--urgency", "1")
    repo.run("add", "done item", "--tree", "alpha", "--release-target", "now", "--importance", "3", "--urgency", "3")
    repo.run("add", "parked item", "--tree", "beta", "--release-target", "now")
    repo.run("add", "later item", "--tree", "alpha", "--release-target", "next")
    repo.run("add", "started item", "--tree", "beta", "--release-target", "next")
    repo.run("add", "retired item", "--tree", "alpha", "--release-target", "now")
    repo.run("done", "S02")
    repo.run("park", "S03")
    repo.run("set", "S04", "--status", "later")
    repo.run("start", "S05")
    repo.run("remove", "S06", "--reason", "obsolete")
    return repo

  def ids(self, repo: support.TempRepo, *argv: str) -> list[str]:
    code, out, err = repo.run("list", *argv, "--json")
    self.assertEqual((code, err), (0, ""), out)
    return [item["id"] for item in json.loads(out)]

  def test_List_Default_OmitsDoneAndRetired(self) -> None:
    with self.repo() as repo:
      code, text, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      self.assertNotIn("S02", text)
      self.assertNotIn("S06", text)
      for item_id in ("S01", "S03", "S04", "S05"):
        self.assertIn(item_id, text)
      # Started S05 leads, then unblocked open S01, then later, and parked last.
      self.assertEqual(self.ids(repo), ["S05", "S01", "S04", "S03"])
      self.assertEqual(self.ids(repo, "--status", "retired"), ["S06"])

  def test_List_Text_LabelsColumnsAndCountsHiddenRows(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--no-effort")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      lines = out.splitlines()
      self.assertEqual(lines[0].split(), ["#", "ID", "STATUS", "CLAIM", "TARGET", "SIZE", "EFFORT", "SCORE", "QUADRANT", "TITLE"])
      self.assertTrue(any(line[lines[0].index("EFFORT")] == "-" for line in lines[1:-1]))
      self.assertEqual(lines[-1], "2 items hidden (done or retired); use --all to show them")
      self.assertEqual([item["id"] for item in json.loads(repo.run("list", "--json")[1])],
                       ["S05", "S01", "S04", "S03"])

  def test_List_Text_OnlyCountsHiddenRowsMatchingOtherFilters(self) -> None:
    with self.repo() as repo:
      out = repo.run("list", "--tree", "beta")[1]
      self.assertNotIn("items hidden", out)
      out = repo.run("list", "--release-target", "now")[1]
      self.assertIn("2 items hidden", out)

  def test_List_Text_ExplicitStatusAndAllDoNotReportHiddenRows(self) -> None:
    with self.repo() as repo:
      for args in (("--all",), ("--status", "done"), ("--status", "open")):
        out = repo.run("list", *args)[1]
        self.assertNotIn("hidden", out)

  def test_List_All_IncludesDone_AndOtherFiltersStillApply(self) -> None:
    with self.repo() as repo:
      self.assertEqual(self.ids(repo, "--all"), ["S05", "S01", "S02", "S06", "S04", "S03"])
      self.assertEqual(self.ids(repo, "--all", "--tree", "alpha"), ["S01", "S02", "S06", "S04"])
      self.assertEqual(self.ids(repo, "--tree", "alpha"), ["S01", "S04"])
      self.assertEqual(self.ids(repo, "--all", "--release-target", "now"), ["S01", "S02", "S06", "S03"])
      self.assertEqual(self.ids(repo, "--release-target", "now"), ["S01", "S03"])
      self.assertEqual(self.ids(repo, "--all", "--sort", "score")[0], "S02")
      scored = self.ids(repo, "--sort", "score")
      self.assertNotIn("S02", scored)
      self.assertNotIn("S06", scored)
      self.assertEqual(scored[0], "S03")

  def test_List_Status_IsAnAllowListThatIncludesDone(self) -> None:
    with self.repo() as repo:
      self.assertEqual(self.ids(repo, "--status", "done"), ["S02"])
      self.assertEqual(self.ids(repo, "--status", "open"), ["S01"])
      self.assertEqual(self.ids(repo, "--status", "done", "--status", "open"), ["S01", "S02"])

  def test_List_AllWithStatus_IsAUsageError(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("list", "--all", "--status", "done", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")
      self.assertNotIn("Traceback", err)
      self.assertNotIn("S02", self.ids(repo))

  def test_List_Flag_MatchesAnyNamedFlag_AndAndsWithOtherFilters(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "security", "--flag", "v1")
      repo.run("set", "S02", "--flag", "security")
      repo.run("set", "S03", "--flag", "perf")
      # S01 open/alpha, S02 done/alpha, S03 parked/beta, S04 later/alpha, S05 started/beta.
      self.assertEqual(self.ids(repo, "--flag", "security"), ["S01"])
      self.assertEqual(self.ids(repo, "--all", "--flag", "security"), ["S01", "S02"])
      self.assertEqual(
        self.ids(repo, "--all", "--flag", "security", "--flag", "perf"),
        ["S01", "S02", "S03"],
      )
      self.assertEqual(self.ids(repo, "--all", "--flag", "security", "--tree", "alpha"), ["S01", "S02"])
      self.assertEqual(self.ids(repo, "--flag", "missing"), [])
      path = repo.root / ".slicer/config.json"
      cfg = json.loads(path.read_text())
      cfg["exclude_flags"] = ["security"]
      path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
      self.assertEqual(self.ids(repo, "--all", "--flag", "security"), ["S01", "S02"])

  def test_List_OnlyDoneItems_PrintsNoMatchAndExitsZero(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "finished")
      repo.run("done", "S01")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("no matching items", out)
      self.assertIn("1 item hidden (done or retired); use --all to show them", out)
      code, out, err = repo.run("list", "--json")
      self.assertEqual((code, err, json.loads(out)), (0, "", []))

  def test_List_EmptyProject_DoesNotReportHiddenRows(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      self.assertEqual(repo.run("list")[1].strip(), "no matching items")


class ListQueueTests(unittest.TestCase):
  """`--in-work` and `--review` name roles, not status labels."""

  def ids(self, repo: support.TempRepo, *argv: str) -> list[str]:
    code, out, err = repo.run("list", *argv, "--json")
    self.assertEqual(code, 0, err)
    return [item["id"] for item in json.loads(out)]

  def test_List_InWork_KeepsStartedAndReviewing_IncludingAnUnclaimedRow(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "open item")
      repo.run("add", "started item")
      repo.run("add", "review item")
      repo.run("add", "parked item")
      repo.run("add", "done item")
      repo.run("start", "S02")
      repo.run("release", "S02")
      repo.run("set", "S03", "--status", "review")
      repo.run("park", "S04")
      repo.run("done", "S05")
      repo.run("add", "reviewing item")
      repo.run("set", "S06", "--status", "review")
      repo.run("start", "S06")
      self.assertEqual(self.ids(repo, "--in-work"), ["S02", "S06"])
      row = next(line for line in repo.run("list", "--in-work")[1].splitlines() if "S02" in line.split())
      self.assertIn("*", row.split())
      self.assertNotIn("hidden", repo.run("list", "--in-work")[1])
      payload = json.loads(repo.run("list", "--in-work", "--json")[1])
      self.assertIn("claim", payload[0])
      self.assertEqual(payload[0]["claim"], None)

  def test_List_Review_KeepsOnlyTheReviewStatus_ByKeyNotLabel(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "review item")
      repo.run("add", "started item")
      repo.run("set", "S01", "--status", "review")
      repo.run("start", "S02")
      path = repo.root / ".slicer/config.json"
      cfg = json.loads(path.read_text())
      cfg["statuses"]["review"] = "ready"
      path.write_text(json.dumps(cfg) + "\n")
      self.assertEqual(self.ids(repo, "--review"), ["S01"])
      text = repo.run("list", "--review")[1]
      self.assertIn("ready", text)
      self.assertNotIn("S02", text)

  def test_List_QueueFlags_RejectCombinationsAndAnEmptyRole(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "one")
      for argv in (
        ("--in-work", "--review"),
        ("--in-work", "--status", "open"),
        ("--in-work", "--all"),
        ("--review", "--status", "review"),
        ("--review", "--all"),
      ):
        code, out, err = repo.run("list", *argv, "--json")
        self.assertEqual(code, 2, argv)
        self.assertEqual(json.loads(out)["error"]["code"], "usage")
        self.assertNotIn("Traceback", err)
      path = repo.root / ".slicer/config.json"
      cfg = json.loads(path.read_text())
      cfg["review_status"] = ""
      path.write_text(json.dumps(cfg) + "\n")
      code, out, _ = repo.run("list", "--review", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")
      cfg["started_status"] = ""
      cfg["reviewing_status"] = ""
      path.write_text(json.dumps(cfg) + "\n")
      code, out, _ = repo.run("list", "--in-work", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")

  def test_List_QueueFlag_WithNoRows_ExitsZeroWithoutTheHiddenLine(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "open item")
      code, out, err = repo.run("list", "--review")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(out.strip(), "no matching items")
      self.assertNotIn("hidden", out)
      self.assertEqual(json.loads(repo.run("list", "--review", "--json")[1]), [])

  def test_List_QueueFlag_StillHonorsTreePassFlagAndSort(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "light", "--tree", "beta", "--importance", "1", "--urgency", "1")
      repo.run("add", "heavy", "--tree", "alpha", "--importance", "3", "--urgency", "3")
      repo.run("start", "S01")
      repo.run("start", "S02")
      repo.run("set", "S01", "--flag", "security")
      repo.run("prose", "add-pass", "now")
      repo.run("set", "S02", "--release-target", "now")
      self.assertEqual(self.ids(repo, "--in-work", "--tree", "beta"), ["S01"])
      self.assertEqual(self.ids(repo, "--in-work", "--flag", "security"), ["S01"])
      self.assertEqual(self.ids(repo, "--in-work", "--release-target", "now"), ["S02"])
      self.assertEqual(self.ids(repo, "--in-work", "--sort", "score")[0], "S02")


class PassColumnTests(unittest.TestCase):
  """The text rows show pass membership only when the roadmap uses passes (S134)."""

  LONG = "release-candidate"

  def repo(self, *, passes: bool) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    if passes:
      repo.run("prose", "add-pass", self.LONG)
    repo.run("add", "first", *(("--release-target", self.LONG) if passes else ()))
    repo.run("add", "second")
    if passes:
      repo.run("set", "S02", "--release-target", "")  # add inherits the previous pass
    return repo

  def test_List_WithPasses_ShowsKeyOrDashAligned(self) -> None:
    with self.repo(passes=True) as repo:
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      header, first, second = out.splitlines()
      self.assertEqual(header.split()[:6], ["#", "ID", "STATUS", "CLAIM", "TARGET", "SIZE"])
      col = header.index("TARGET")
      self.assertEqual(first[col:].split()[0], self.LONG)
      self.assertEqual(second[col:].split()[0], "-")
      # The widest key sets the column, so later columns line up with the header.
      title = header.index("TITLE")
      self.assertEqual((first[title:], second[title:]), ("first", "second"))

  def test_List_WithoutPasses_KeepsTheTableUnchanged(self) -> None:
    with self.repo(passes=False) as repo:
      header = repo.run("list")[1].splitlines()[0]
      self.assertEqual(header.split(), ["#", "ID", "STATUS", "CLAIM", "SIZE", "EFFORT", "SCORE", "QUADRANT", "TITLE"])

  def test_FindAndDeps_FollowTheSameRule(self) -> None:
    for passes in (True, False):
      with self.subTest(passes=passes), self.repo(passes=passes) as repo:
        for argv in (("find", "first"), ("deps",)):
          out = repo.run(*argv)[1]
          self.assertEqual(self.LONG in out, passes, argv)
          self.assertEqual(len(out.splitlines()[-1 if argv[0] == "deps" else 0].split()),
                           8 + passes, argv)

  def test_List_Json_Unchanged(self) -> None:
    with self.repo(passes=True) as repo:
      items = json.loads(repo.run("list", "--json")[1])
      self.assertEqual([i["fields"]["pass"] for i in items], [self.LONG, ""])
      self.assertNotIn("TARGET", repo.run("list", "--json")[1])


if __name__ == "__main__":
  unittest.main()


class ListNextOrderTests(unittest.TestCase):
  """Without declared passes, list keeps readiness groups and effective scores."""

  def ids(self, repo: support.TempRepo, *argv: str) -> list[str]:
    code, out, err = repo.run("list", *argv, "--json")
    self.assertEqual((code, err), (0, ""))
    return [item["id"] for item in json.loads(out)]

  def test_List_Default_PutsStartedAheadOfAHigherOpenScore(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "open high", "--importance", "3", "--urgency", "3")
      repo.run("add", "started low", "--importance", "1", "--urgency", "1")
      repo.run("start", "S02")
      self.assertEqual(self.ids(repo), ["S02", "S01"])
      self.assertEqual(json.loads(repo.run("next", "--json")[1])["id"], "S02")

  def test_List_Default_PutsABlockedItemAfterStartableOnes(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "startable", "--importance", "1", "--urgency", "1")
      repo.run("add", "blocked high", "--importance", "3", "--urgency", "3")
      repo.run("add", "parked blocker", "--importance", "1", "--urgency", "1")
      repo.run("park", "S03")
      repo.run("set", "S02", "--depends-on", "S03")
      self.assertEqual(self.ids(repo), ["S01", "S02", "S03"])
      self.assertEqual(json.loads(repo.run("next", "--json")[1])["id"], "S01")
      # Flat score keeps the blocked item first. Its parked dependency inherits 33.
      self.assertEqual(self.ids(repo, "--sort", "score"), ["S02", "S03", "S01"])


class ListBlockedMarkerTests(unittest.TestCase):
  """A text row whose item waits on an unfinished dependency carries `!` after its
  number, as the TUI queue does (s286). The JSON rows gain no field for it."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "waiting")
    repo.run("add", "blocker")
    repo.run("set", "S01", "--depends-on", "S02")
    return repo

  def row(self, out: str, item_id: str) -> str:
    return next(line for line in out.splitlines() if line.split()[1:2] == [item_id])

  def test_List_Text_BlockedRow_MarkedWithBang(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      # S02 has no open dependency, so it ranks first and its marker column is blank.
      self.assertEqual(self.row(out, "S02")[:9], "  1  S02 ")
      # S01 waits on S02, so it ranks second. The `!` takes one of the two spaces.
      self.assertEqual(self.row(out, "S01")[:9], "  2! S01 ")
      # The marker keeps the ID column where the header puts it.
      self.assertEqual(self.row(out, "S01").index("S01"), out.splitlines()[0].index("ID"))

  def test_List_Text_DependencyDone_NoBang(self) -> None:
    with self.repo() as repo:
      # The marker is there while the dependency is open, so the later absence means something.
      self.assertEqual(self.row(repo.run("list")[1], "S01")[:9], "  2! S01 ")
      repo.run("done", "S02", "--render")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(self.row(out, "S01")[:9], "  1  S01 ")

  def test_Find_Text_BlockedRow_MarkedWithBang(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("find", "waiting")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(out.splitlines()[0][:9], "  1! S01 ")
      self.assertEqual(repo.run("find", "blocker")[1].splitlines()[0][:9], "  1  S02 ")

  def test_List_Json_Unchanged_ByBlockedMarker(self) -> None:
    keys = ["id", "title", "short_title", "status", "has_slice", "depends_on", "notes",
            "note_records", "claim", "fields", "ready", "ready_reason", "in_work_elsewhere"]
    with self.repo() as repo:
      rows = json.loads(repo.run("list", "--json")[1])
      # Blocked and unblocked rows alike carry these keys, in this order.
      self.assertEqual([list(row) for row in rows], [keys, keys])
      self.assertNotIn("waits on a dependency", repo.run("list", "--json")[1])

  def test_Find_Json_BlockedRow_CarriesNoLegend(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("find", "waiting", "--json")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual([row["id"] for row in json.loads(out)], ["S01"])
      self.assertNotIn("waits on a dependency", out)

  LEGEND_START = "! waits on a dependency not yet met: "

  def test_List_Text_BlockedRow_EndsWithLegend(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      lines = out.splitlines()
      legend = "! waits on a dependency not yet met: S01 (S02)"
      self.assertEqual(lines.count(legend), 1)
      # The legend follows the last row.
      self.assertEqual(lines[-1], legend)
      self.assertEqual(lines[-2].split()[1], "S01")

  def test_List_Text_NoBlockedRow_NoLegend(self) -> None:
    with self.repo() as repo:
      repo.run("done", "S02", "--render")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual([line for line in out.splitlines() if line.startswith("! ")], [])

  def test_List_Text_Legend_BeforeHiddenCount(self) -> None:
    with self.repo() as repo:
      repo.run("add", "finished")
      repo.run("done", "S03", "--render")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      lines = out.splitlines()
      self.assertEqual(lines[-2], "! waits on a dependency not yet met: S01 (S02)")
      self.assertTrue(lines[-1].startswith("1 item hidden"), lines[-1])

  def test_List_Text_Legend_SeveralBlocked_InRowOrder(self) -> None:
    with self.repo() as repo:
      repo.run("add", "second waiting")
      repo.run("add", "second blocker")
      repo.run("set", "S01", "--depends-on", "S02", "--depends-on", "S04")
      repo.run("set", "S03", "--depends-on", "S02")
      code, out, err = repo.run("list")
      self.assertEqual((code, err), (0, ""))
      marked = [line.split()[1] for line in out.splitlines()[1:] if line[3:4] == "!"]
      self.assertEqual(sorted(marked), ["S01", "S03"])
      deps = {"S01": "S02, S04", "S03": "S02"}
      expected = self.LEGEND_START + ", ".join(f"{i} ({deps[i]})" for i in marked)
      self.assertEqual(out.splitlines()[-1], expected)
      self.assertEqual(expected.count("S02"), 2)
      self.assertIn("S01 (S02, S04)", expected)

  def test_Find_Text_BlockedRow_EndsWithLegend(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("find", "waiting")
      self.assertEqual((code, err), (0, ""))
      lines = out.splitlines()
      self.assertTrue(lines[-2].lstrip().startswith("matched in "), lines[-2])
      self.assertEqual(lines[-1], "! waits on a dependency not yet met: S01 (S02)")
      self.assertEqual(out.count("waits on a dependency"), 1)
      # A search that returns only the unblocked row prints no legend.
      self.assertNotIn("waits on a dependency", repo.run("find", "blocker")[1])


class TuiHelpTests(unittest.TestCase):
  """Help and dispatch share bindings rather than drifting independently."""

  def test_Help_EveryKeyItNames_IsHandled(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      state = repo.state()
      extra = tui.Binding(("!",), "!", "help", "Temporary help alias")
      from unittest.mock import patch
      with patch.object(tui, "BINDINGS", (*tui.BINDINGS, extra)):
        self.assertIn("Temporary help alias", "\n".join(tui.help_lines()))
        view = tui.View.initial(state)
        view.handle(state, "!")
        self.assertEqual(view.mode, "help")

  def test_Help_DoesNotClaimTheTuiCanCreateAnItem(self) -> None:
    from slicer import tui

    self.assertNotIn("new", tui.HELP)
    self.assertIn("n promote", tui.HELP)


class VerifyCompletenessTests(unittest.TestCase):
  """verify must catch the inconsistent states it used to pass on (S30)."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    return repo

  def test_Verify_DependsOnRetiredItem_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      # `set` refuses a new edge onto a retired item, so retire it after the edge exists.
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("retired", out)
      self.assertIn("S01", out)

  def test_Verify_SliceFilenameDisagreesWithId_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a thing")
      repo.run("promote", "S01")
      # Rewrite the file's contained id so name (S01) and id (S99) disagree.
      path = repo.root / ".slicer/slices/S01.json"
      data = json.loads(path.read_text())
      data["id"] = "S99"
      path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("S01.json", out)
      self.assertIn("disagree", out)

  def test_Verify_HasSliceFalseButFilePresent_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a thing")
      repo.run("promote", "S01")
      # Flip has_slice off in the index while the file stays on disk.
      path = repo.root / ".slicer/index.json"
      data = json.loads(path.read_text())
      data["items"][0]["has_slice"] = False
      path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("not marked as having a slice", out)

  def test_Verify_CleanTreeWithARetiredItem_StillPasses(self) -> None:
    # A retired item nobody depends on is fine.
    with self.repo() as repo:
      repo.run("add", "a thing")
      repo.run("remove", "S01", "--reason", "obsolete")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0, out)

  def test_Check_DependsOnRetired_Fails(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      # `set` refuses a new edge onto a retired item, so retire it after the edge exists.
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      repo.run("render")
      self.assertNotEqual(repo.run("check")[0], 0)

  def test_Verify_RetiredDependsOnRetired_IsClean(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      repo.run("remove", "S02", "--reason", "obsolete", "--force")
      repo.run("render")
      code, out, err = repo.run("verify")
      self.assertEqual(code, 0, out + err)
      code, out, err = repo.run("check")
      self.assertEqual(code, 0, out + err)

  def test_Verify_DoneDependsOnRetired_IsClean(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("done", "S02", "--note", "landed")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      repo.run("render")
      code, out, err = repo.run("verify")
      self.assertEqual(code, 0, out + err)
      code, out, err = repo.run("check")
      self.assertEqual(code, 0, out + err)

  def test_Verify_StartedDependsOnRetired_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("start", "S02")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("S02", out)
      self.assertIn("retired", out)

  def test_Verify_ParkedDependsOnRetired_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("park", "S02")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 1)
      self.assertIn("S02", out)
      self.assertIn("retired", out)

  def test_Check_RetiringDependentOfRetired_IsClean(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      repo.run("remove", "S02", "--reason", "also obsolete", "--force")
      repo.run("render")
      code, out, err = repo.run("check")
      self.assertEqual(code, 0, out + err)

  def test_Check_UnretireWhileDependingOnRetired_IsReported(self) -> None:
    with self.repo() as repo:
      repo.run("add", "base")
      repo.run("add", "dependent")
      repo.run("set", "S02", "--depends-on", "S01")
      repo.run("remove", "S01", "--reason", "obsolete", "--force")
      repo.run("remove", "S02", "--reason", "also obsolete", "--force")
      code, _, err = repo.run("set", "S02", "--status", "open")
      self.assertEqual(code, 0, err)
      repo.run("render")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("S02", out)
      self.assertIn("retired", out)


class TuiCreateAndFieldTests(unittest.TestCase):
  """The TUI can create an item and set fields, through the same ops (S40)."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "a thing")
    return repo

  def test_Act_AddKey_ReturnsANewItemEditRequest(self) -> None:
    with self.repo() as repo:
      result = tui.act(repo.state(), "a", "S01")
      self.assertIsNotNone(result.edit)
      self.assertEqual(result.edit.kind, "new")

  def test_ApplyEdit_New_CreatesTheItemThroughOps(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      request = tui.act(state, "a", "S01").edit
      message = tui.apply_edit(state, request, "a fresh item")
      self.assertIn("added", message)
      titles = [i.title for i in repo.state().index.items]
      self.assertIn("a fresh item", titles)

  def test_ApplyEdit_New_EmptyTitleCancels(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      request = tui.act(state, "a", "S01").edit
      # a whitespace-only title is not created (ops.add would reject a blank one)
      self.assertEqual(tui.apply_edit(state, request, "   "), "cancelled")
      self.assertEqual(len(repo.state().index.items), 1)

  def test_ApplyEdit_Field_SetsSizeThroughOps(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      size = list(tui.FIELD_SPEC).index("size")
      request = tui.act(state, "e", "S01", entry=size, focus="right").edit
      self.assertEqual(request.kind, "field")
      tui.apply_edit(state, request, "L")
      self.assertEqual(repo.state().index.require("S01").size, "L")

  def test_ApplyEdit_Field_SetsTreesAsAList(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      trees_entry = list(tui.FIELD_SPEC).index("trees")
      request = tui.act(state, "e", "S01", entry=trees_entry, focus="right").edit
      tui.apply_edit(state, request, "core, cli")
      self.assertEqual(repo.state().index.require("S01").trees, ["core", "cli"])

  def test_ApplyEdit_Field_SetsImportanceThroughOps(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      imp = list(tui.FIELD_SPEC).index("importance")
      request = tui.act(state, "e", "S01", entry=imp, focus="right").edit
      tui.apply_edit(state, request, "3")
      self.assertEqual(repo.state().index.require("S01").importance, 3)

  def test_ApplyEdit_Field_BadValueReportsInsteadOfCrashing(self) -> None:
    with self.repo() as repo:
      state = repo.state()
      imp = list(tui.FIELD_SPEC).index("importance")
      request = tui.act(state, "e", "S01", entry=imp, focus="right").edit
      message = tui.apply_edit(state, request, "9")
      self.assertIn("1, 2 or 3", message)


class RenderFlagTests(unittest.TestCase):
  """A mutating command with --render leaves the render current (S45)."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "a thing")
    repo.run("render")
    return repo

  def test_Done_Render_LeavesCheckClean(self) -> None:
    with self.repo() as repo:
      repo.run("promote", "S01")
      repo.run("render")
      code, out, _ = repo.run("done", "S01", "--render")
      self.assertEqual(code, 0, out)
      self.assertIn("rendered", out)
      self.assertEqual(repo.run("check")[0], 0)  # no separate render needed

  def test_Add_Render_LeavesCheckClean(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another", "--render")
      self.assertEqual(repo.run("check")[0], 0)

  def test_Set_Render_LeavesCheckClean(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--findings", "G9", "--render")
      self.assertEqual(repo.run("check")[0], 0)

  def test_Mutation_WithoutRender_LeavesTheRenderStale(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another")  # no --render
      self.assertEqual(repo.run("check")[0], 1)  # stale, as before

  def test_Render_Json_DoesNotEmitTheExtraLine(self) -> None:
    # The payload stays the command's own; render is a side effect.
    with self.repo() as repo:
      _, out, _ = repo.run("add", "another", "--render", "--json")
      json.loads(out)  # single valid document, not two
      self.assertNotIn("rendered", out)

  def test_Render_ReportsFileCount(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("add", "another", "--render")
      self.assertRegex(out, r"rendered \d+ file")


class TuiAliasTests(unittest.TestCase):
  """`ui` is a true alias of `tui`: same dispatch, project, errors, exit code."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    return repo

  def test_UiAndTui_BothDispatchToTheRunnerForTheSameProject(self) -> None:
    with self.repo() as repo:
      for name in ("tui", "ui"):
        with self.subTest(name=name):
          with patch.object(tui, "run", return_value=7) as run:
            code, _, err = repo.run(name)
          self.assertEqual((code, err), (7, ""))
          self.assertEqual(run.call_count, 1)
          state = run.call_args.args[0]
          self.assertIsInstance(state, State)
          self.assertEqual(state.root, repo.root)

  def test_UiAndTui_ExplicitRootAfterTheName_SelectsThatProject(self) -> None:
    with self.repo() as repo:
      for name in ("tui", "ui"):
        with self.subTest(name=name):
          with patch.object(tui, "run", return_value=0) as run:
            code = cli.main([name, "--root", str(repo.root)])
          self.assertEqual(code, 0)
          self.assertEqual(run.call_args.args[0].root, repo.root)

  def test_UiAndTui_Help_ExitsWithoutOpeningTheRunner(self) -> None:
    for name in ("tui", "ui"):
      with self.subTest(name=name):
        out = io.StringIO()
        with patch.object(tui, "run", side_effect=AssertionError("runner opened")) as run:
          with self.assertRaises(SystemExit) as caught, redirect_stdout(out):
            cli.main([name, "--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(out.getvalue().startswith("usage: slicer"))
        self.assertIn("--root", out.getvalue())
        run.assert_not_called()

  def test_UiAndTui_Json_RejectedIdentically(self) -> None:
    with self.repo() as repo:
      codes = {}
      for name in ("tui", "ui"):
        with self.subTest(name=name):
          with patch.object(tui, "run") as run:
            code, out, _ = repo.run(name, "--json")
          run.assert_not_called()
          payload = json.loads(out)
          self.assertEqual(payload["error"]["code"], "usage")
          self.assertIn("--json", payload["error"]["message"])
          self.assertEqual(code, 2)
          codes[name] = code
      self.assertEqual(codes["tui"], codes["ui"])


class RenderHintTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_ProseEdit_RenderSuppressesTheHint(self) -> None:
    with self.repo() as repo:
      with_flag = repo.run("prose", "edit", "preamble", "--text", "x", "--render")[1]
      self.assertNotIn("run `slicer render`", with_flag)
      without = repo.run("prose", "edit", "preamble", "--text", "y")[1]
      self.assertIn("run `slicer render`", without)

  def test_Note_RenderSuppressesTheHint(self) -> None:
    with self.repo() as repo:
      with_flag = repo.run("note", "S02", "--text", "a", "--render")[1]
      self.assertNotIn("run `slicer render`", with_flag)
      without = repo.run("note", "S02", "--text", "b")[1]
      self.assertIn("run `slicer render`", without)

  def test_Import_RenderSuppressesTheHint(self) -> None:
    with self.repo() as repo:
      repo.write("r1.md", "## First new item\nsize: S\n")
      with_flag = repo.run("import", str(repo.root / "r1.md"), "--render")[1]
      self.assertNotIn("run `slicer render`", with_flag)
      repo.write("r2.md", "## Second new item\nsize: S\n")
      without = repo.run("import", str(repo.root / "r2.md"))[1]
      self.assertIn("now run `slicer render`", without)

  def test_RenderFlag_LeavesJsonEnvelopeUnchanged(self) -> None:
    with self.repo() as repo:
      a = json.loads(repo.run("prose", "edit", "preamble", "--text", "x", "--json")[1])
      b = json.loads(repo.run("prose", "edit", "preamble", "--text", "y", "--render", "--json")[1])
      self.assertEqual(set(a), set(b))  # same keys; hint was never in the envelope


class NoteHelpTests(unittest.TestCase):
  def test_StatusNote_HelpDistinguishesFromSlicerNote(self) -> None:
    import io
    from contextlib import redirect_stdout
    out = io.StringIO()
    with self.assertRaises(SystemExit), redirect_stdout(out):
      cli.main(["done", "--help"])
    text = out.getvalue()
    self.assertIn("history", text)
    self.assertIn("slicer note", text)


class VersionFlagTests(unittest.TestCase):
  def test_Version_Flag_PrintsPackageVersionAndExitsZero(self) -> None:
    out = io.StringIO()
    with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
      cli.build_parser().parse_args(["--version"])
    self.assertEqual(cm.exception.code, 0)
    self.assertEqual(out.getvalue(), f"slicer {__version__}\n")


class AboutFlagTests(unittest.TestCase):
  def test_Help_DescriptionAndEpilog_NameTheProject(self) -> None:
    out = io.StringIO()
    with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
      cli.main(["-h"])
    self.assertEqual(cm.exception.code, 0)
    text = out.getvalue()
    self.assertIn("roadmap and slice manager", text)
    self.assertNotIn("Command line entry point.", text)
    self.assertTrue(text.rstrip().endswith(f"Source: {__url__}\nIssues: {__url__}/issues"))

  def test_About_NoProject_PrintsTextWithoutDiscovery(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root), patch(
      "slicer.store.discover", side_effect=AssertionError("about must not discover a project")
    ):
      # Discovery is mocked here; bypass only the test harness's guard.
      code, out, err = repo.run("--about", allow_parent_project=True)
    self.assertEqual(code, 0)
    self.assertEqual(err, "")
    self.assertEqual(out, f"slicer {__version__}\nroadmap and slice manager\n"
                         f"Source: {__url__}\nIssues: {__url__}/issues\n")

  def test_About_JsonInEitherOrder_ReturnsTheContract(self) -> None:
    for flags in (("--about", "--json"), ("--json", "--about")):
      with self.subTest(flags=flags), support.TempRepo() as repo, support.isolated_discovery(repo.root):
        code, out, err = repo.run(*flags)
      self.assertEqual(code, 0)
      self.assertEqual(err, "")
      self.assertEqual(json.loads(out), {
        "name": "slicer", "version": __version__, "description": "roadmap and slice manager",
        "url": __url__, "issues": __url__ + "/issues",
      })

  def test_About_UnexpectedArgument_ReturnsUsageError(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("--about", "--unknown", "--json")
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["code"], "usage")
    self.assertIn("--unknown", err)

  def test_Main_MissingSubcommand_StillRequiresOne(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("--json")
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["code"], "usage")
    self.assertIn("command", err)


class RenderAfterMutationTests(unittest.TestCase):
  """Render errors preserve the relevant command's save and output contract."""

  def _fresh(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    return repo

  def test_JsonMode_RenderFails_StdoutIsTheOneSuccessDocument(self) -> None:
    with self._fresh() as repo:
      with patch.object(render, "write", side_effect=render.RenderError("bad placeholder")):
        code, out, err = repo.run("add", "Thing", "--render", "--json")
      self.assertEqual(code, 1)  # DRIFT — saved, but render/ is stale
      doc = json.loads(out)  # exactly one JSON document (json.loads rejects a second)
      self.assertIn("id", doc)  # the handler's own success payload, unchanged
      self.assertIn("render failed", err)
      self.assertEqual(len(repo.state().index.items), 1)  # the mutation persisted

  def test_Done_RenderWriteFails_BatchStaysUndone(self) -> None:
    with self._fresh() as repo:
      repo.run("add", "One")
      repo.run("add", "Two")
      before = repo.read(".slicer/index.json")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run("done", "S01", "S02", "--render", "--json")
      self.assertEqual(code, 2)
      doc = json.loads(out)
      self.assertEqual(doc["error"]["code"], "render")
      self.assertIn("boom", err)
      done = {i.id for i in repo.state().index.items if i.status == "done"}
      self.assertEqual(done, set())
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Done_BrokenRowTemplate_LeavesStartedStatusAndIndexUntouched(self) -> None:
    with self._fresh() as repo:
      repo.run("add", "One")
      repo.run("promote", "S01")
      repo.run("start", "S01")
      repo.run("render")
      before = repo.read(".slicer/index.json")
      history = repo.read(".slicer/log.jsonl")
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      repo.write(".slicer/templates/row.md", "| {{position}} | {{title}} |\n")
      code, out, err = repo.run("done", "S01", "--render", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertIn("cells", err)
      self.assertEqual(repo.state().index.require("S01").status, "started")
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.read(".slicer/log.jsonl"), history)
      self.assertEqual(repo.read(".slicer/render/ROADMAP.md"), roadmap)
      self.assertTrue((repo.root / ".slicer/slices/S01.json").exists())

  def _started_slice(self) -> support.TempRepo:
    repo = self._fresh()
    repo.run("add", "One")
    repo.run("promote", "S01")
    repo.run("start", "S01")
    return repo

  def test_Done_CheckFlag_CleanProject_ExitsZeroAndPrintsOnlyTheItem(self) -> None:
    def payload(*extra: str):
      with self._started_slice() as repo:
        code, out, err = repo.run("done", "S01", "--render", *extra, "--json")
        return code, json.loads(out), err

    plain = payload()
    checked = payload("--check")
    self.assertEqual(checked[0], 0)
    self.assertEqual(checked[2], "")
    self.assertEqual(checked[1], plain[1])

  def test_Done_CheckFlag_StaleSync_ExitsOneWithFindingsOnStderr(self) -> None:
    with self._started_slice() as repo:
      (repo.root / "docs").mkdir()
      (repo.root / "docs" / "plan.md").write_text("Status: STALE\n", encoding="utf-8")
      path = repo.root / ".slicer" / "config.json"
      cfg = json.loads(path.read_text(encoding="utf-8"))
      cfg["sync"] = {"targets": [{
        "name": "plan",
        "path": "docs/plan.md",
        "match": "^Status:.*$",
        "template": "Status: {{next}}",
      }]}
      path.write_text(json.dumps(cfg) + "\n", encoding="utf-8")
      code, out, err = repo.run("done", "S01", "--render", "--check", "--json")
      self.assertEqual(code, 1)
      self.assertIn("id", json.loads(out))
      self.assertEqual(repo.state().index.require("S01").status, "done")
      self.assertIn("stale sync:", err)
      self.assertEqual(
        err.splitlines()[-1],
        "slicer: done landed, but check failed; run `slicer check` for the report",
      )

  def test_Done_CheckWithoutRender_IsUsage(self) -> None:
    with self._started_slice() as repo:
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("done", "S01", "--check", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.state().index.require("S01").status, "started")
      self.assertIn("--check", err)

  def test_Done_CheckFlag_TextMode_PrintsRenderedLineThenNothingElse(self) -> None:
    with self._started_slice() as repo:
      code, out, err = repo.run("done", "S01", "--render", "--check")
      self.assertEqual((code, err), (0, ""))
      lines = out.splitlines()
      self.assertEqual(lines[0], "S01 -> done")
      self.assertRegex(lines[1], r"^rendered \d+ file\(s\)$")
      self.assertEqual(len(lines), 2)

  def test_Done_WorkingRowTemplate_MarksDoneAndRenders(self) -> None:
    with self._fresh() as repo:
      repo.run("add", "One")
      repo.run("promote", "S01")
      repo.run("start", "S01")
      code, _, err = repo.run("done", "S01", "--render")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(repo.state().index.require("S01").status, "done")
      self.assertTrue((repo.root / ".slicer/slices/done/S01.json").exists())
      self.assertEqual(repo.run("check")[0], 0)

  def test_PlainMode_RenderFails_StderrAndDriftExit(self) -> None:
    with self._fresh() as repo:
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run("add", "Thing", "--render")
      self.assertEqual(code, 1)
      self.assertIn("render failed", err)
      self.assertNotIn('"error"', out)  # no error envelope on stdout
      self.assertEqual(len(repo.state().index.items), 1)

  def test_JsonMode_RenderSucceeds_OneCleanDocumentAndExitZero(self) -> None:
    with self._fresh() as repo:
      code, out, err = repo.run("add", "Thing", "--render", "--json")
      self.assertEqual(code, 0)
      json.loads(out)  # one parseable document
      self.assertEqual(len(repo.state().index.items), 1)


class StrictRenderTests(unittest.TestCase):
  """`--strict` makes any everyday mutation render-first: the change lands only
  if the render of the proposed state succeeds, and nothing is printed if it
  fails (S105). This generalises the policy `done --render` already follows."""

  def _ready(self) -> support.TempRepo:
    """A project with one item and a current render, so a strict mutation on it
    has an existing rendered state to be compared against."""
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "One")
    repo.run("render")
    return repo

  def test_Set_StrictRenderFails_NothingLands(self) -> None:
    with self._ready() as repo:
      before = repo.read(".slicer/index.json")
      history = repo.read(".slicer/log.jsonl")
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run("set", "S01", "--findings", "NEW", "--render", "--strict", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")  # only the error doc
      self.assertIn("boom", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.read(".slicer/log.jsonl"), history)
      self.assertEqual(repo.read(".slicer/render/ROADMAP.md"), roadmap)
      self.assertEqual(repo.state().index.require("S01").findings, "")

  def test_Set_StrictRenderSucceeds_LandsAndRenders(self) -> None:
    with self._ready() as repo:
      code, out, err = repo.run("set", "S01", "--findings", "NEW", "--render", "--strict")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("rendered", out)
      self.assertEqual(repo.state().index.require("S01").findings, "NEW")
      self.assertEqual(repo.run("check")[0], 0)  # state and render/ in lockstep

  def test_Set_StrictJson_OneCleanDocumentNoRenderedLine(self) -> None:
    with self._ready() as repo:
      code, out, err = repo.run("set", "S01", "--findings", "X", "--render", "--strict", "--json")
      self.assertEqual(code, 0)
      doc = json.loads(out)  # a single document, no trailing "rendered" line to break it
      self.assertEqual(doc["id"], "S01")
      self.assertNotIn("rendered", out)
      self.assertEqual(repo.state().index.require("S01").findings, "X")

  def test_Set_StrictRenderFails_PlainModePrintsNothingToStdout(self) -> None:
    with self._ready() as repo:
      before = repo.read(".slicer/index.json")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run("set", "S01", "--findings", "X", "--render", "--strict")
      self.assertEqual(code, 2)
      self.assertEqual(out, "")  # no success output and no "rendered" line
      self.assertIn("boom", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Move_StrictBrokenTemplate_QueueUnchanged(self) -> None:
    with self._ready() as repo:
      repo.run("add", "Two")
      repo.run("render")
      before = repo.read(".slicer/index.json")
      repo.write(".slicer/templates/row.md", "| {{position}} | {{title}} |\n")
      code, out, err = repo.run("move", "S02", "--to", "1", "--render", "--strict", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertIn("cells", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)  # order preserved

  def test_Edit_StrictRenderFails_SliceUnchanged(self) -> None:
    with self._ready() as repo:
      repo.run("promote", "S01")
      repo.run("render")
      slice_before = repo.read(".slicer/slices/S01.json")
      index_before = repo.read(".slicer/index.json")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run(
          "edit", "S01", "--section", "Implement", "--text", "body", "--render", "--strict", "--json"
        )
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertEqual(repo.read(".slicer/slices/S01.json"), slice_before)
      self.assertEqual(repo.read(".slicer/index.json"), index_before)

  def test_ProseAddPass_StrictRenderFails_PassNotAdded(self) -> None:
    with self._ready() as repo:
      before = repo.read(".slicer/index.json")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run("prose", "add-pass", "P1", "--render", "--strict", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Strict_WithoutRender_IsUsageErrorAndDoesNotMutate(self) -> None:
    with self._ready() as repo:
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("set", "S01", "--findings", "X", "--strict", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Done_DoesNotOfferStrict_ArgparseRejectsIt(self) -> None:
    # done --render is already render-first, so --strict is not offered there.
    with self._ready() as repo:
      code, out, err = repo.run("done", "S01", "--render", "--strict")
      self.assertEqual(code, 2)
      self.assertIn("strict", err)

  def test_ImportAndRemove_StrictWithoutRender_IsUsageError(self) -> None:
    with self._ready() as repo:
      before = repo.read(".slicer/index.json")
      repo.write("r.md", "## Another\n")
      for argv in (
        ["import", "r.md", "--strict", "--json"],
        ["import", "r.md", "--dry-run", "--strict", "--json"],
        ["remove", "S01", "--reason", "nope", "--strict", "--json"],
        ["remove", "S01", "--purge", "--dry-run", "--strict", "--json"],
      ):
        code, out, err = repo.run(*argv)
        self.assertEqual(code, 2, err)
        self.assertEqual(json.loads(out)["error"]["code"], "usage")
        self.assertIn("strict", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)


class RenderWriteRollbackTests(unittest.TestCase):
  """A render write that fails partway leaves render/ byte-for-byte unchanged and
  the render-first mutation undone -- render and state roll back together (S110)."""

  RENDER_FILES = ("ROADMAP.md", "ROADMAP.html", "slices/S01.md")

  def _rendered(self) -> support.TempRepo:
    """A project with a promoted, started, rendered slice, so `done --render`
    rewrites more than one render file and can fail between them."""
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "One")
    repo.run("promote", "S01")
    repo.run("start", "S01")
    repo.run("render")
    return repo

  @staticmethod
  def _fail_on_second_write():
    """Patch Path.write_bytes to raise OSError on its second call, so one render
    file is replaced before the failure -- the real partial-write case."""
    real = Path.write_bytes
    state = {"n": 0}

    def flaky(self: Path, data: bytes) -> int:
      state["n"] += 1
      if state["n"] == 2:
        raise OSError("disk full")
      return real(self, data)

    return patch.object(Path, "write_bytes", flaky), state

  def test_Done_RenderWriteFailsMidLoop_RestoresRenderAndStaysUndone(self) -> None:
    with self._rendered() as repo:
      before = {rel: repo.read(f".slicer/render/{rel}") for rel in self.RENDER_FILES}
      index_before = repo.read(".slicer/index.json")
      log_before = repo.read(".slicer/log.jsonl")
      patcher, calls = self._fail_on_second_write()
      with patcher:
        code, out, err = repo.run("done", "S01", "--render", "--json")
      # OSError mid-write surfaces as render (exit 2), not io (exit 3).
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertGreaterEqual(calls["n"], 2)  # a file really was replaced first
      for rel, data in before.items():
        self.assertEqual(repo.read(f".slicer/render/{rel}"), data, rel)
      self.assertEqual(repo.state().index.require("S01").status, "started")
      self.assertEqual(repo.read(".slicer/index.json"), index_before)
      self.assertEqual(repo.read(".slicer/log.jsonl"), log_before)

  def test_Done_RenderSucceeds_StillMarksDoneAndRenders(self) -> None:
    with self._rendered() as repo:
      code, _, err = repo.run("done", "S01", "--render")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(repo.state().index.require("S01").status, "done")
      self.assertEqual(repo.run("check")[0], 0)

  def test_StrictSet_RenderWriteFailsMidLoop_RestoresRenderTree(self) -> None:
    # The shared render-first path restores render for --strict too, not just done.
    with self._rendered() as repo:
      before = {rel: repo.read(f".slicer/render/{rel}") for rel in self.RENDER_FILES}
      patcher, _ = self._fail_on_second_write()
      with patcher:
        code, out, err = repo.run("set", "S01", "--findings", "X", "--render", "--strict", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      for rel, data in before.items():
        self.assertEqual(repo.read(f".slicer/render/{rel}"), data, rel)
      self.assertEqual(repo.state().index.require("S01").findings, "")


class SliceCommandFlagCheckTests(unittest.TestCase):
  """`slicer check` rejects a removed/renamed flag written in a live slice's own
  `slicer ...` examples, before an agent copies it into a real command (S116)."""

  def _promoted(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "One")
    repo.run("promote", "S01")
    return repo

  def test_Check_OpenSliceBacktickRemovedFlag_FailsNamingIdSectionAndFlag(self) -> None:
    with self._promoted() as repo:
      repo.run("edit", "S01", "--section", "Failing tests",
               "--text", "Run `slicer next --require-render` first.", "--render")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 1)  # DRIFT: a problem was found
      problems = json.loads(out)["problems"]
      self.assertTrue(
        any("S01" in p and "Failing tests" in p and "--require-render" in p for p in problems),
        problems,
      )

  def test_Check_OpenSliceAcceptedFlags_NotAProblem(self) -> None:
    with self._promoted() as repo:
      repo.run("edit", "S01", "--section", "Implement",
               "--text", "Then `slicer set S01 --render --strict`.", "--render")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_FlagMentionedInProseNotACommand_NotAProblem(self) -> None:
    with self._promoted() as repo:
      # A flag named in prose, or in backticks but not as a `slicer ...` command,
      # is left alone -- only backtick commands are parsed.
      repo.run("edit", "S01", "--section", "Why",
               "--text", "The old --require-render flag became `--strict`.", "--render")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_DoneSliceRemovedFlag_NotScanned(self) -> None:
    with self._promoted() as repo:
      repo.run("edit", "S01", "--section", "Failing tests",
               "--text", "old `slicer next --require-render`", "--render")
      repo.run("done", "S01", "--render")  # archived: history keeps the old name
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def _implement(self, repo: support.TempRepo, body: str) -> None:
    repo.run("edit", "S01", "--section", "Implement", "--text", body, "--render")

  def test_Check_FencedBlockUnknownFlag_NotAProblem(self) -> None:
    fence = "`" * 3
    with self._promoted() as repo:
      self._implement(repo, "\n".join([fence, "`slicer next --not-yet`", fence]))
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_InlineUnknownFlagOutsideFence_StillFails(self) -> None:
    fence = "`" * 3
    with self._promoted() as repo:
      self._implement(repo, "\n".join([
        fence, "`slicer next --not-yet`", fence, "Run `slicer next --require-render`."]))
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 1)
      problems = json.loads(out)["problems"]
      self.assertTrue(any("--require-render" in p for p in problems), problems)
      self.assertFalse(any("--not-yet" in p for p in problems), problems)

  def test_Check_UnclosedFence_ScansToEndAsFenced(self) -> None:
    fence = "`" * 3
    with self._promoted() as repo:
      self._implement(repo, "\n".join([fence, "`slicer next --not-yet`"]))
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_TildeFencedBlockUnknownFlag_NotAProblem(self) -> None:
    fence = "~" * 3
    with self._promoted() as repo:
      self._implement(repo, "\n".join([fence, "`slicer next --not-yet`", fence]))
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_ShorterFenceInsideLongerFence_DoesNotClose(self) -> None:
    long_fence, short_fence = "`" * 4, "`" * 3
    with self._promoted() as repo:
      self._implement(repo, "\n".join([
        long_fence, short_fence, "`slicer next --not-yet`", long_fence]))
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_ChainedCommandAfterAndAnd_NotAProblem(self) -> None:
    with self._promoted() as repo:
      repo.run("edit", "S01", "--section", "Why",
               "--text", "Ran `slicer goals --json --lean && echo '---LIST---'`.", "--render")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_UnknownFlagBeforeOperator_StillFails(self) -> None:
    with self._promoted() as repo:
      self._implement(repo, "Run `slicer goals --bogus && echo x`.")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 1)
      problems = json.loads(out)["problems"]
      self.assertTrue(any("unknown flag --bogus" in p for p in problems), problems)
      self.assertFalse(any("unknown flag x" in p for p in problems), problems)

  def test_Check_SecondSlicerCommandAfterOperator_IsCheckedOnItsOwn(self) -> None:
    with self._promoted() as repo:
      self._implement(repo, "Run `slicer goals --json; slicer next --require-render`.")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 1)
      problems = json.loads(out)["problems"]
      self.assertEqual(len(problems), 1, problems)
      self.assertIn("unknown flag --require-render", problems[0])

  def test_Check_OperatorGluedToAWord_IsStillACut(self) -> None:
    with self._promoted() as repo:
      self._implement(repo, "Run `slicer goals --lean&&echo ---x`.")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 0, out)
      self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_EachOperator_CutsTheCommand(self) -> None:
    for operator in ("||", ";", "|"):
      with self.subTest(operator=operator):
        with self._promoted() as repo:
          self._implement(repo, f"Run `slicer goals --lean {operator} echo ---y`.")
          code, out, _ = repo.run("check", "--json")
          self.assertEqual(code, 0, out)
          self.assertEqual(json.loads(out)["problems"], [])

  def test_Check_HashInsideAWord_StillChecked(self) -> None:
    # shlex.split has no comment character; the operator-aware lexer must not add one.
    for span in ("slicer goals a#b --bogus", "slicer goals # --bogus"):
      with self.subTest(span=span):
        with self._promoted() as repo:
          self._implement(repo, f"Run `{span}`.")
          code, out, _ = repo.run("check", "--json")
          self.assertEqual(code, 1, out)
          problems = json.loads(out)["problems"]
          self.assertTrue(any("unknown flag --bogus" in p for p in problems), problems)


class ColorRobustnessTests(unittest.TestCase):
  """slicer's usage/help/errors stay plain even when the environment forces color,
  so the diagnostics are deterministic and free of ANSI an agent would parse (S117).
  Trivially true before Python 3.14, which is where argparse learned to colorize."""

  ESC = "\x1b"

  def test_ParserError_WithForceColor_UsageIsPlain(self) -> None:
    with patch.dict(os.environ, {"FORCE_COLOR": "3"}):
      with support.TempRepo() as repo, support.isolated_discovery(repo.root):
        code, out, err = repo.run("show")  # missing required id -> usage error
    self.assertEqual(code, 2)
    self.assertNotIn(self.ESC, err)
    self.assertNotIn(self.ESC, out)
    self.assertIn("usage: slicer", err)

  def test_Help_WithForceColor_IsPlain(self) -> None:
    buf = io.StringIO()
    with patch.dict(os.environ, {"FORCE_COLOR": "3"}):
      with redirect_stdout(buf), self.assertRaises(SystemExit) as caught:
        cli.main(["--help"])
    self.assertEqual(caught.exception.code, 0)
    self.assertNotIn(self.ESC, buf.getvalue())
    self.assertTrue(buf.getvalue().startswith("usage: slicer"))


class GitignoreLinesTests(unittest.TestCase):
  """`check` warns when `.slicer/.gitignore` lacks a line `init` writes, and
  `setup-git --attributes` adds them (s300)."""

  OLD = "feedback.md\n"
  FULL = ["feedback.md", "feedback-reported.json", "relay-runs.jsonl", "lock"]

  def _old_project(self) -> support.TempRepo:
    repo = support.TempRepo()
    self.addCleanup(repo.close)
    self.assertEqual(repo.run("init")[0], 0)
    self.assertEqual(repo.run("render")[0], 0)  # `check` fails on a render that was never made
    repo.write(".slicer/.gitignore", self.OLD)
    return repo

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, err)  # a warning never fails the gate
    return json.loads(out)["warnings"]

  def test_Check_WarnsOnMissingGitignoreLine(self) -> None:
    repo = self._old_project()
    warnings = [w for w in self._warnings(repo) if ".gitignore" in w]
    self.assertEqual(len(warnings), 1, warnings)
    for missing in ("feedback-reported.json", "relay-runs.jsonl", "lock"):
      self.assertIn(missing, warnings[0])
    self.assertNotIn("feedback.md", warnings[0].replace("feedback-reported.json", ""))
    self.assertIn("slicer setup-git --attributes", warnings[0])

  def test_Check_FreshProject_NoGitignoreWarning(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      self.assertEqual(repo.run("render")[0], 0)
      self.assertEqual([w for w in self._warnings(repo) if ".gitignore" in w], [])

  def test_Check_GitignoreAbsent_WarnsForEveryLine(self) -> None:
    repo = self._old_project()
    (repo.root / ".slicer" / ".gitignore").unlink()
    warnings = [w for w in self._warnings(repo) if ".gitignore" in w]
    self.assertEqual(len(warnings), 1, warnings)
    for name in self.FULL:
      self.assertIn(name, warnings[0])

  def test_SetupGitAttributes_AddsMissingGitignoreLines(self) -> None:
    repo = self._old_project()
    code, out, err = repo.run("setup-git", "--attributes")
    self.assertEqual(code, 0, err)
    # The project lock lists itself first, as on any write, then the rest in `init` order.
    self.assertEqual(
      repo.read(".slicer/.gitignore").splitlines(),
      ["feedback.md", "lock", "feedback-reported.json", "relay-runs.jsonl"],
    )
    self.assertIn("feedback-reported.json", err)
    self.assertEqual(out, repo.run("setup-git")[1])  # stdout stays the git config lines
    self.assertEqual([w for w in self._warnings(repo) if ".gitignore" in w], [])

  def test_SetupGitAttributes_GitignoreComplete_LeavesItAlone(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      path = repo.root / ".slicer" / ".gitignore"
      os.utime(path, ns=(10**18, 10**18))
      before = path.read_bytes()
      code, _, err = repo.run("setup-git", "--attributes")
      self.assertEqual(code, 0, err)
      self.assertEqual(path.read_bytes(), before)
      self.assertEqual(path.stat().st_mtime_ns, 10**18)

  def test_SetupGitAttributes_KeepsOtherGitignoreLinesAndOrder(self) -> None:
    repo = self._old_project()
    repo.write(".slicer/.gitignore", "scratch\nlock")  # no final newline
    self.assertEqual(repo.run("setup-git", "--attributes")[0], 0)
    self.assertEqual(
      repo.read(".slicer/.gitignore").splitlines(),
      ["scratch", "lock", "feedback.md", "feedback-reported.json", "relay-runs.jsonl"],
    )


class PostMergeHookTests(unittest.TestCase):
  """Printed hooks repair only the safe merge leftover, without staging files."""

  def _hook(self, repo: support.TempRepo) -> str:
    with support.isolated_discovery(repo.root):
      code, out, err = repo.run("setup-git", "--hook")
    self.assertEqual(code, 0, err)
    return out

  def _shim(self, repo: support.TempRepo) -> dict[str, str]:
    shim = repo.write("bin/slicer", "#!/bin/sh\n"
      'printf "%s\\n" "$*" >> "$SLICER_TEST_CALLS"\n'
      f"PYTHONPATH={shlex.quote(str(support.SRC))} exec {shlex.quote(sys.executable)} -m slicer \"$@\"\n")
    shim.chmod(0o755)
    return dict(os.environ, PATH=str(shim.parent) + os.pathsep + os.environ["PATH"],
                SLICER_TEST_CALLS=str(repo.root / "calls"), SLICER_NO_CODE_WARNING="1")

  def _shell(self, repo: support.TempRepo, script: str, env: dict[str, str]):
    return subprocess.run(["sh"], input=script, cwd=repo.root, env=env,
                          capture_output=True, text=True)

  def _merge_fixture(self, repo: support.TempRepo, hook: str, env: dict[str, str],
                     rendered: bool = True) -> subprocess.CompletedProcess[str]:
    repo.run("init")
    self.assertEqual(repo.run("render")[0], 0)
    proc = self._shell(repo, repo.run("setup-git")[1], env)
    self.assertEqual(proc.returncode, 0, proc.stderr)
    # Exercise core.hooksPath as well as the default-independent install command.
    self.assertEqual(repo._git("config", "core.hooksPath", "hooks").returncode, 0)
    path = repo.write("hooks/post-merge", hook)
    path.chmod(0o755)
    repo.commit("base")
    self.assertEqual(repo._git("checkout", "-b", "other").returncode, 0)
    if rendered:
      self.assertEqual(repo.run("add", "Other", "--id", "S02", "--render")[0], 0)
    else:
      repo.write("other.txt", "other\n")
    repo.commit("other")
    self.assertEqual(repo._git("checkout", "-b", "ours", "HEAD~1").returncode, 0)
    if rendered:
      self.assertEqual(repo.run("add", "Ours", "--render")[0], 0)
    else:
      repo.write("ours.txt", "ours\n")
    repo.commit("ours")
    (repo.root / "calls").unlink(missing_ok=True)
    return subprocess.run(["git", "merge", "--no-ff", "other", "-m", "merge"],
                          cwd=repo.root, env=env, capture_output=True, text=True)

  def test_SetupGit_Hook_PrintsPostMergeScript(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      hook = self._hook(repo)
      self.assertTrue(hook.startswith("#!/bin/sh\n"))
      self.assertTrue(any(line.startswith("#") and
        "git rev-parse --git-path hooks/post-merge" in line for line in hook.splitlines()))
      self.assertIn("roadmap_only", hook)
      self.assertIn("slicer render", hook)
      self.assertIn("commit", hook)

  def test_SetupGit_HookJson_ReturnsScriptAndInstallCommand(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("setup-git", "--hook", "--json")
      self.assertEqual(code, 0, err)
      payload = json.loads(out)
      self.assertEqual(set(payload), {"hook", "install"})
      self.assertEqual(payload["hook"], self._hook(repo))
      self.assertIn('"$(git rev-parse --git-path hooks/post-merge)"', payload["install"])
      self.assertIn("slicer setup-git --hook", payload["install"])
      self.assertIn("chmod +x", payload["install"])

  def test_SetupGit_HookInstall_CommandInstallsExecutableHook(self) -> None:
    # Run the printed command itself, so a quoting slip in it fails here.
    for hooks_path in (None, "customhooks"):
      with self.subTest(hooks_path=hooks_path), support.TempRepo(git=True) as repo:
        env = self._shim(repo)
        with support.isolated_discovery(repo.root):
          code, out, err = repo.run("setup-git", "--hook", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        hooks = repo.root / (hooks_path or ".git/hooks")
        hooks.mkdir(exist_ok=True)  # the docs say the hooks directory must exist
        if hooks_path:
          self.assertEqual(repo._git("config", "core.hooksPath", hooks_path).returncode, 0)
        proc = self._shell(repo, payload["install"], env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        named = repo._git("rev-parse", "--git-path", "hooks/post-merge").stdout.strip()
        installed = repo.root / named
        self.assertEqual(installed, hooks / "post-merge")
        self.assertTrue(installed.is_file())
        self.assertTrue(os.access(installed, os.X_OK))
        self.assertEqual(installed.read_text(encoding="utf-8"), payload["hook"])
        if hooks_path:
          self.assertFalse((repo.root / ".git/hooks/post-merge").exists())

  def test_PostMergeHook_SlicerNotOnPath_NamesTheMissingCommand(self) -> None:
    with support.TempRepo(git=True) as repo:
      hook = self._hook(repo)
      repo.run("init")
      repo.run("render")
      roadmap = repo.root / ".slicer/render/ROADMAP.md"
      roadmap.write_bytes(roadmap.read_bytes() + b"stale\n")  # a render slicer would repair
      empty = repo.root / "empty-bin"
      empty.mkdir()
      env = dict(os.environ, PATH=str(empty), SLICER_NO_CODE_WARNING="1")
      before = {p: p.read_bytes() for p in repo.root.rglob("*")
                if p.is_file() and ".git" not in p.relative_to(repo.root).parts}
      proc = subprocess.run([shutil.which("sh") or "/bin/sh"], input=hook, cwd=repo.root,
                            env=env, capture_output=True, text=True)
      self.assertEqual(proc.returncode, 0, proc.stderr)
      # The shell's own "slicer: not found" line must not be what satisfies this.
      self.assertTrue(any(line.startswith("slicer: ") and "slicer was not found on PATH" in line
                          for line in proc.stderr.splitlines()), proc.stderr)
      self.assertNotIn("merge check needs attention", proc.stderr)
      self.assertEqual(proc.stdout, "")
      after = {p: p.read_bytes() for p in repo.root.rglob("*")
               if p.is_file() and ".git" not in p.relative_to(repo.root).parts}
      self.assertEqual(before, after)

  def test_SetupGit_Hook_NeedsNoProjectAndWritesNothing(self) -> None:
    with support.TempRepo(git=True) as repo, support.isolated_discovery(repo.root):
      before = {p: p.read_bytes() for p in repo.root.rglob("*") if p.is_file()}
      with patch("slicer.store.load", side_effect=AssertionError("loads state")), \
           patch("slicer.store.project_lock", side_effect=AssertionError("locks state")):
        self._hook(repo)
      self.assertEqual(before, {p: p.read_bytes() for p in repo.root.rglob("*") if p.is_file()})
      code, out, _ = repo.run("setup-git", "--hook", "--attributes", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")

  def test_PostMergeHook_AfterPlainMerge_LeavesCheckPassing(self) -> None:
    with support.TempRepo(git=True) as repo:
      env = self._shim(repo)
      result = self._merge_fixture(repo, self._hook(repo), env)
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      code, out, err = repo.run("check")
      self.assertEqual(code, 0, out + err)
      self.assertIn("render", repo.read("calls").splitlines())
      self.assertIn("commit", result.stdout + result.stderr)
      status = repo._git("status", "--porcelain").stdout
      self.assertIn(" M .slicer/render/ROADMAP.md", status)
      self.assertIn(" M .slicer/render/ROADMAP.html", status)

  def test_PostMergeHook_RenderCurrent_ChangesNothing(self) -> None:
    with support.TempRepo(git=True) as repo:
      env = self._shim(repo)
      # Keep the call log ignored, so the clean-tree assertion covers the hook.
      repo.write(".gitignore", "calls\n")
      result = self._merge_fixture(repo, self._hook(repo), env, rendered=False)
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      self.assertEqual(repo.read("calls").splitlines(), ["check --json"])
      self.assertEqual(repo._git("status", "--porcelain").stdout, "")

  def test_PostMergeHook_OtherStaleness_DoesNotRender(self) -> None:
    with support.TempRepo(git=True) as repo:
      env = self._shim(repo)
      hook = self._hook(repo)
      repo.run("init")
      repo.run("render")
      for kind in ("missing", "orphan", "corrupt"):
        with self.subTest(kind=kind):
          roadmap = repo.root / ".slicer/render/ROADMAP.md"
          original = roadmap.read_bytes()
          orphan = repo.root / ".slicer/render/orphan.md"
          index = repo.root / ".slicer/index.json"
          index_bytes = index.read_bytes()
          if kind == "missing":
            roadmap.unlink()
          elif kind == "orphan":
            orphan.write_bytes(original)
          elif kind == "corrupt":
            index.write_text("broken")
          before = {p: p.read_bytes() for p in (repo.root / ".slicer/render").rglob("*") if p.is_file()}
          (repo.root / "calls").unlink(missing_ok=True)
          result = self._shell(repo, hook, env)
          self.assertEqual(result.returncode, 0, result.stderr)
          self.assertIn("slicer check", result.stdout + result.stderr)
          self.assertEqual(repo.read("calls").splitlines(), ["check --json"])
          self.assertEqual(before, {p: p.read_bytes() for p in (repo.root / ".slicer/render").rglob("*") if p.is_file()})
          roadmap.write_bytes(original)
          orphan.unlink(missing_ok=True)
          index.write_bytes(index_bytes)
