"""Mutations: adding, promoting, reordering, and crossing the done boundary."""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import support

from slicer import graph, ops, vcs
from slicer.errors import RenderError, StateError


class OpsTests(unittest.TestCase):
  def repo(self, git: bool = False) -> support.TempRepo:
    repo = support.TempRepo(git=git)
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Add_NewItem_StartsWithZeroAttempts(self) -> None:
    with self.repo() as repo:
      repo.run("add", "fresh")
      item = repo.state().index.require("S05")
      self.assertEqual(item.attempts, 0)
      self.assertEqual(item.to_dict()["fields"]["attempts"], 0)

  def _fresh(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "Work")
    repo.run("promote", "S01")
    return repo

  def test_Start_FromOpen_CountsOnceAndARepeatDoesNot(self) -> None:
    with self._fresh() as repo:
      self.assertEqual(repo.run("start", "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 1)
      self.assertEqual(repo.run("start", "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 1)

  def test_Reject_ThenStart_RecordsTwoImplementationAttempts(self) -> None:
    with self._fresh() as repo:
      repo.run("start", "S01")
      repo.run("handoff", "S01")
      code, _, err = repo.run("reject", "S01", "--note", "try again")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").attempts, 1)
      self.assertEqual(repo.run("start", "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 2)

  def test_Start_AfterRelease_ResumesWithoutCounting(self) -> None:
    with self._fresh() as repo:
      for command in ("start", "release", "start"):
        self.assertEqual(repo.run(command, "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 1)

  def test_Reject_WithoutImplementationStart_DoesNotCount(self) -> None:
    with self._fresh() as repo:
      self.assertEqual(repo.run("set", "S01", "--status", "review")[0], 0)
      self.assertEqual(repo.run("reject", "S01", "--note", "try again")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 0)

  def test_Start_ReviewWithoutReviewingRole_DoesNotCount(self) -> None:
    with self._fresh() as repo:
      state = repo.state()
      state.config.reviewing_status = ""
      ops.set_status(state, "S01", state.config.review_status)
      ops.start(state, "S01")
      self.assertEqual(state.index.require("S01").attempts, 0)

  def test_Start_CustomQueue_CountsTransitionOnce(self) -> None:
    with self._fresh() as repo:
      state = repo.state()
      state.config.statuses["repair"] = "repair"
      ops.set_status(state, "S01", "repair")
      self.assertEqual(state.index.require("S01").attempts, 0)
      ops.start(state, "S01")
      ops.release(state, "S01")
      ops.start(state, "S01")
      self.assertEqual(state.index.require("S01").attempts, 1)

  def test_Set_StatusAndUnrelatedSave_PreserveHistoricalAttempts(self) -> None:
    with self._fresh() as repo:
      self.assertEqual(repo.run("set", "S01", "--attempts", "7")[0], 0)
      self.assertEqual(repo.run("show", "S01", "--json")[0], 0)
      self.assertEqual(repo.run("set", "S01", "--status", "started")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 7)
      self.assertEqual(repo.run("start", "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 7)

  def test_Start_FromReview_DoesNotCount(self) -> None:
    with self._fresh() as repo:
      repo.run("start", "S01")
      repo.run("handoff", "S01")
      self.assertEqual(repo.state().index.require("S01").attempts, 1)
      code, _, err = repo.run("start", "S01")
      self.assertEqual(code, 0, err)
      item = repo.state().index.require("S01")
      self.assertEqual(item.status, "reviewing")
      self.assertEqual(item.attempts, 1)
      self.assertEqual(repo.run("release", "S01")[0], 0)
      self.assertEqual(repo.run("start", "S01")[0], 0)
      self.assertEqual(repo.state().index.require("S01").attempts, 1)

  def test_Set_Attempts_ResetsAndLogs(self) -> None:
    with self._fresh() as repo:
      repo.run("start", "S01")
      before = (repo.root / ".slicer/index.json").read_bytes()
      code, out, _ = repo.run("set", "S01", "--attempts", "-1", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")
      self.assertEqual((repo.root / ".slicer/index.json").read_bytes(), before)
      code, _, err = repo.run("set", "S01", "--attempts", "0")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").attempts, 0)
      entry = repo.state().history()[-1]
      self.assertEqual(entry.action, "set")
      self.assertIn("attempts", entry.note)

  def test_ShowListAndReady_CarryAttempts_AndRenderIgnoresThem(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "Work")
      repo.run("promote", "S01")
      repo.run("edit", "S01", "--section", "Implement", "--text", "Do the thing.")
      repo.run("edit", "S01", "--section", "Check", "--text", "The thing works.")
      repo.run("render")
      listed = repo.run("list")[1]
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      rendered = repo.read(".slicer/render/slices/S01.md")
      code, _, err = repo.run("set", "S01", "--attempts", "4", "--render")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.run("list")[1], listed)
      self.assertEqual(repo.read(".slicer/render/ROADMAP.md"), roadmap)
      self.assertEqual(repo.read(".slicer/render/slices/S01.md"), rendered)
      self.assertEqual(json.loads(repo.run("show", "S01", "--json")[1])["fields"]["attempts"], 4)
      rows = json.loads(repo.run("list", "--json")[1])
      self.assertEqual(rows[0]["fields"]["attempts"], 4)
      ready = json.loads(repo.run("next", "--ready", "--json")[1])
      self.assertEqual(ready["item"]["attempts"], 4)

  def test_Add_NoSliceFile_AppendsAnIdeaAndBumpsNextId(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("add", "a new idea", "--size", "M", "--tree", "alpha")
      self.assertEqual(code, 0, err)
      state = repo.state()
      item = state.index.require("S05")
      self.assertFalse(item.has_slice)
      self.assertEqual(state.index.next_id, 6)
      self.assertIsNone(state.find_slice_file("S05"))

  def test_Add_AfterDeletingHistory_StillNeverReusesAnId(self) -> None:
    with self.repo() as repo:
      repo.run("add", "one")
      state = repo.state()
      state.index.items = [i for i in state.index.items if i.id != "S05"]
      state.save_index()
      code, _, _ = repo.run("add", "two")
      self.assertEqual(code, 0)
      self.assertIsNotNone(repo.state().index.get("S06"))

  def test_Promote_IdeaItem_CreatesASliceWithTheConfiguredSections(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      code, _, err = repo.run("promote", "S05")
      self.assertEqual(code, 0, err)
      sl = repo.state().slices["S05"]
      self.assertEqual([s.heading for s in sl.sections], repo.state().config.sections)
      self.assertEqual(sl.boundary, repo.state().config.boundary)

  def test_Promote_AlreadyPromoted_RefusesWithoutForce(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("promote", "S02")
      self.assertEqual(code, 2)
      self.assertIn("--force", err)

  def _delete_slice_file(self, repo: support.TempRepo, item_id: str) -> None:
    path = repo.state().find_slice_file(item_id)
    self.assertIsNotNone(path)
    path.unlink()
    state = repo.state()
    self.assertTrue(state.index.require(item_id).has_slice)
    self.assertIsNone(state.find_slice_file(item_id))

  def _check_problems_naming(self, repo: support.TempRepo, item_id: str) -> list[str]:
    _, out, _ = repo.run("check", "--json")
    return [p for p in json.loads(out)["problems"] if item_id in p]

  def test_Promote_MarkedButFileMissing_WritesTheFileWithoutForce(self) -> None:
    with self._fresh() as repo:
      self._delete_slice_file(repo, "S01")
      code, _, err = repo.run("promote", "S01")
      self.assertEqual(code, 0, err)
      state = repo.state()
      self.assertIsNotNone(state.find_slice_file("S01"))
      self.assertEqual([s.heading for s in state.slices["S01"].sections], state.config.sections)
      self.assertEqual(self._check_problems_naming(repo, "S01"), [])

  def test_Promote_FromSourceMarkedButFileMissing_WritesTheFileWithoutForce(self) -> None:
    with self._fresh() as repo:
      self._delete_slice_file(repo, "S01")
      repo.write("draft.md", "## Work\n\n### Why\nBecause it matters.\n")
      code, _, err = repo.run("promote", "S01", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 0, err)
      state = repo.state()
      self.assertIsNotNone(state.find_slice_file("S01"))
      self.assertEqual(state.slices["S01"].section("Why").body, "Because it matters.")
      self.assertEqual(self._check_problems_naming(repo, "S01"), [])

  def test_Promote_FromASourceFile_PopulatesTheSections(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write(
        "draft.md",
        "## a new idea\n\n### Why\nBecause it matters.\n\n### Implement\nDo the thing.\n",
      )
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 0, err)
      sl = repo.state().slices["S05"]
      # Configured order is kept; the source only fills the two it named.
      self.assertEqual([s.heading for s in sl.sections], repo.state().config.sections)
      self.assertEqual(sl.section("Why").body, "Because it matters.")
      self.assertEqual(sl.section("Implement").body, "Do the thing.")
      self.assertEqual(sl.section("Files").body, "")

  def test_promote_prints_the_vague_check_warning(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.run("add", "another idea")
      draft = "## a new idea\n\n### Check\n- Works.\n"
      repo.write("draft.md", draft)
      code, out, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 0, err)
      lines = out.splitlines()
      self.assertTrue(lines[0].startswith("promoted S05 -> "), out)
      self.assertEqual(
        lines[1:],
        ["warn: S05 / Check: no command or [HUMAN CHECK] line; say how to tell the slice is done"],
      )
      repo.write("draft.md", draft.replace("a new idea", "another idea"))
      code, out, err = repo.run("promote", "S06", "--file", str(repo.root / "draft.md"), "--json")
      self.assertEqual(code, 0, err)
      self.assertEqual(json.loads(out), repo.state().slices["S06"].to_dict())
      self.assertNotIn("warn", out)

  def test_Promote_SourceWithLeadingProse_RefusesAndLeavesThePreamble(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      before = repo.read(".slicer/index.json")
      stored = repo.state().index.preamble
      self.assertTrue(stored)
      repo.write(
        "draft.md",
        "# Roadmap\n\nOther context.\n\n## a new idea\n\n### Why\nBecause.\n",
      )
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2)
      self.assertIn("slicer prose edit preamble", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.state().index.preamble, stored)
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceLeadParagraph_LandsOnTheSlice(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\n\nA framing sentence.\n\n### Why\nBecause.\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().slices["S05"].lead, ["A framing sentence."])

  def test_Promote_SourceWithItemKeys_RefusesAndPointsToSet(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\nsize: M\n\n### Why\nBecause.\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2)
      self.assertIn("size", err)
      self.assertIn("set", err)
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithShortTitle_Refuses(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea", "--short-title", "Idea")
      repo.write("draft.md", "## a new idea\nshort_title: Other\n\n### Why\nBecause.\n")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"), "--json")
      self.assertEqual(code, 2, err)
      self.assertIn("field_in_promote_source", out + err)
      self.assertIn("cannot set 'short_title'", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.state().index.require("S05").short_title, "Idea")
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithParent_Refuses(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\nparent: S01\n\n### Why\nBecause.\n")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"), "--json")
      self.assertEqual(code, 2, err)
      self.assertIn("field_in_promote_source", out + err)
      self.assertIn("cannot set 'parent'", err)
      self.assertIn("set --parent", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.state().index.require("S05").parent, "")
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithDiscoveredFrom_Refuses(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\ndiscovered_from: S01\n\n### Why\nBecause.\n")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"), "--json")
      self.assertEqual(code, 2, err)
      self.assertIn("field_in_promote_source", out + err)
      self.assertIn("cannot set 'discovered_from'", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual(repo.state().index.require("S05").discovered_from, "")
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithDiscoveredFrom_MessageNamesSet(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\ndiscovered_from: S01\n\n### Why\nBecause.\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2, err)
      self.assertIn("set it with `set --discovered-from`", err)
      self.assertNotIn("`add`", err)

  def test_Promote_SourceWithKey_MessageSaysKeyIsFixedOnceFiled(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\nkey: idea-one\n\n### Why\nBecause.\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2, err)
      self.assertIn("its key is fixed once filed", err)
      self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithDepends_RefusesAndWritesNothing(self) -> None:
    for line in ("depends: S01", "depends: Some, comma title", "depends: A\ndepends: B"):
      with self.subTest(line=line), self.repo() as repo:
        repo.run("add", "a new idea")
        repo.write("draft.md", f"## a new idea\n{line}\n\n### Why\nBecause.\n")
        before = repo.read(".slicer/index.json")
        code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
        self.assertEqual(code, 2)
        self.assertIn("cannot set 'depends'", err)
        self.assertEqual(repo.read(".slicer/index.json"), before)
        self.assertEqual(repo.state().index.require("S05").depends_on, [])
        self.assertFalse(repo.state().index.require("S05").has_slice)

  def test_Promote_SourceWithTwoItems_Refuses(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      # A writer who used '##' for sections gets two items, not one; say so.
      repo.write("draft.md", "## Why\nBecause.\n\n## Implement\nDo it.\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2)
      self.assertIn("one item", err)

  def test_Promote_SourceWithNoSections_Refuses(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a new idea")
      repo.write("draft.md", "## a new idea\n")
      code, _, err = repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2)
      self.assertIn("no sections", err)

  def test_Promote_FromSourceAlreadyPromoted_RefusesWithoutForce(self) -> None:
    with self.repo() as repo:
      repo.write("draft.md", "## S02\n\n### Why\nBecause.\n")
      code, _, err = repo.run("promote", "S02", "--file", str(repo.root / "draft.md"))
      self.assertEqual(code, 2)
      self.assertIn("--force", err)

  def test_Move_ItemBeforeAnother_ReordersTheQueueOnly(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("move", "S04", "--before", "S01")
      self.assertEqual(code, 0, err)
      self.assertEqual([i.id for i in repo.state().index.items], ["S04", "S01", "S02", "S03"])

  def test_Move_BeforeItself_IsANoOpAndKeepsTheItem(self) -> None:
    with self.repo() as repo:
      before = [i.id for i in repo.state().index.items]
      code, _, err = repo.run("move", "S02", "--before", "S02")
      self.assertEqual(code, 0, err)
      self.assertEqual([i.id for i in repo.state().index.items], before)

  def test_Move_AfterItself_IsANoOp(self) -> None:
    with self.repo() as repo:
      before = [i.id for i in repo.state().index.items]
      code, _, err = repo.run("move", "S02", "--after", "S02")
      self.assertEqual(code, 0, err)
      self.assertEqual([i.id for i in repo.state().index.items], before)

  def test_Move_WithoutATarget_Refuses(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("move", "S04")
      self.assertEqual(code, 2)
      self.assertIn("--before", err)

  def test_Move_ToZero_IsRefused(self) -> None:
    with self.repo() as repo:
      before = [i.id for i in repo.state().index.items]
      code, _, err = repo.run("move", "S01", "--to", "0")
      self.assertEqual(code, 2)
      self.assertIn("1..4", err)
      self.assertEqual([i.id for i in repo.state().index.items], before)

  def test_Move_ToNegative_IsRefused(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("move", "S01", "--to", "-5")
      self.assertEqual(code, 2)
      self.assertIn("1..4", err)

  def test_Move_BeyondTheEnd_IsRefused(self) -> None:
    with self.repo() as repo:
      before = [i.id for i in repo.state().index.items]
      code, _, err = repo.run("move", "S01", "--to", "5")
      self.assertEqual(code, 2)
      self.assertIn("1..4", err)
      self.assertEqual([i.id for i in repo.state().index.items], before)

  def test_Move_ToTheLastPosition_IsStillAllowed(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("move", "S01", "--to", "4")
      self.assertEqual(code, 0, err)
      self.assertEqual([i.id for i in repo.state().index.items], ["S02", "S03", "S04", "S01"])

  def test_Done_OpenItem_MovesTheSliceFileIntoDone(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("done", "S02")
      self.assertEqual(code, 0, err)
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      self.assertEqual(repo.state().index.require("S02").status, "done")

  def test_Done_InAGitRepo_LeavesTheIndexUntouched(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      before = (repo.root / ".slicer/slices/S02.json").read_bytes()
      code, _, err = repo.run("done", "S02")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo._git("diff", "--cached").stdout, "")
      moved = repo.root / ".slicer/slices/done/S02.json"
      self.assertEqual(moved.read_bytes(), before)
      status = repo._git("status", "--short").stdout
      self.assertIn(".slicer/index.json", status)
      self.assertIn(".slicer/log.jsonl", status)
      self.assertIn(".slicer/slices/S02.json", status)
      self.assertIn(".slicer/slices/done/S02.json", status)
      added = repo._git(
        "add", "--", ".slicer/slices/S02.json", ".slicer/slices/done/S02.json"
      )
      self.assertEqual(added.returncode, 0, added.stderr)
      staged = repo._git("diff", "--cached", "--name-status", "-M")
      self.assertTrue(staged.stdout.lstrip().startswith("R"), staged.stdout)
      self.assertIn("S02.json", staged.stdout)

  def test_DoneRender_InAGitRepo_LeavesTheIndexUntouched(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      code, _, err = repo.run("done", "S02", "--render")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo._git("diff", "--cached").stdout, "")
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())
      self.assertIn(".slicer/index.json", repo._git("status", "--short").stdout)

  def test_SetStatus_AcrossFolders_LeavesTheIndexUntouched(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      code, _, err = repo.run("set", "S02", "--status", "done")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo._git("diff", "--cached").stdout, "")
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())
      repo.commit("marked done")
      code, _, err = repo.run("set", "S02", "--status", "open")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo._git("diff", "--cached").stdout, "")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/done/S02.json").exists())

  def test_Allowlist_RejectsCommitResetAndAdd(self) -> None:
    with self.repo(git=True) as repo:
      for command in ("commit", "reset", "add", "mv"):
        with self.subTest(command=command):
          with self.assertRaises(StateError) as caught:
            vcs._run(repo.root, command)
          self.assertIn("not permitted", str(caught.exception))

  def test_Done_OutsideAGitRepo_StillMovesTheFile(self) -> None:
    with self.repo(git=False) as repo, support.isolated_discovery(repo.root):
      repo.run("done", "S02")
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())

  def test_Done_Item_AppendsALogEntryRecordingTheTransition(self) -> None:
    with self.repo() as repo:
      repo.run("done", "S02", "--note", "landed clean")
      entry = repo.state().history()[-1]
      self.assertEqual((entry.item, entry.frm, entry.to), ("S02", "open", "done"))
      self.assertEqual(entry.note, "landed clean")

  def test_Unpark_ParkedItem_ReturnsItToTheQueue(self) -> None:
    with self.repo() as repo:
      repo.run("unpark", "S03")
      self.assertEqual(repo.state().index.require("S03").status, "open")

  def test_Set_StatusCrossingTheDoneBoundary_MovesTheSliceFile(self) -> None:
    # The bug this replaces: `set --status done` changed the field and left
    # the file in the open folder, which `verify` then reported as an error.
    with self.repo() as repo:
      repo.run("set", "S02", "--status", "done")
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())

  def test_Set_StatusCrossingTheDoneBoundary_LeavesVerifyClean(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--status", "done")
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0, out)
      self.assertNotIn("wrong folder", out)

  def test_Set_StatusBackToOpen_MovesTheFileBack(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--status", "done")
      repo.run("set", "S02", "--status", "open")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())
      self.assertEqual(repo.run("verify")[0], 0)

  def test_Set_StatusUnchanged_LeavesTheFileWhereItIs(self) -> None:
    with self.repo() as repo:
      before = repo.state().find_slice_file("S02")
      repo.run("set", "S02", "--status", "open")
      self.assertEqual(repo.state().find_slice_file("S02"), before)

  def test_Set_FieldWithNoStatusChange_MovesNothing(self) -> None:
    with self.repo() as repo:
      before = repo.state().find_slice_file("S02")
      repo.run("set", "S02", "--size", "L")
      self.assertEqual(repo.state().find_slice_file("S02"), before)

  def test_Set_StatusAndAField_WriteOneLogEntryCarryingTheTransition(self) -> None:
    with self.repo() as repo:
      before = len(repo.state().history())
      repo.run("set", "S02", "--status", "done", "--size", "L")
      history = repo.state().history()
      self.assertEqual(len(history) - before, 1)
      entry = history[-1]
      self.assertEqual((entry.action, entry.frm, entry.to), ("set", "open", "done"))
      self.assertIn("status open→done", entry.note)
      self.assertIn("size S→L", entry.note)

  def test_Set_WithoutAStatusChange_LeavesTheTransitionBlank(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--size", "L")
      entry = repo.state().history()[-1]
      self.assertEqual((entry.action, entry.frm, entry.to), ("set", "", ""))

  def test_Done_StillWritesAStatusEntry(self) -> None:
    # `done`, `park` and `unpark` keep their own shape; only `set` changed.
    with self.repo() as repo:
      repo.run("done", "S02")
      self.assertEqual(repo.state().history()[-1].action, "status")

  def test_Retire_MovesTheFileThroughTheSameOnePath(self) -> None:
    with self.repo() as repo:
      repo.run("remove", "S02", "--reason", "superseded")
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertEqual(repo.run("verify")[0], 0)

  def test_Set_Findings_UpdatesTheSliceHeaderToo(self) -> None:
    # The bug this replaces: the roadmap row changed and the slice kept the
    # old text, because nothing kept the two copies in step after `promote`.
    with self.repo() as repo:
      repo.run("set", "S02", "--findings", "G9")
      self.assertEqual(repo.state().slices["S02"].findings_note, "G9")
      _, out, _ = repo.run("show", "S02")
      self.assertIn("G9", out)

  def test_Set_Size_UpdatesTheSlice(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--size", "L")
      self.assertEqual(repo.state().slices["S02"].size, "L")

  def test_Set_EmptyDependsOn_ClearsInsteadOfStoringAPhantom(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--depends-on", "S01")
      self.assertEqual(repo.state().index.require("S02").depends_on, ["S01"])
      repo.run("set", "S02", "--depends-on", "")
      self.assertEqual(repo.state().index.require("S02").depends_on, [])
      # a mix keeps the real ids and drops the empty entry
      repo.run("set", "S02", "--depends-on", "S01", "--depends-on", "")
      self.assertEqual(repo.state().index.require("S02").depends_on, ["S01"])
      # after clearing, no phantom "depends on unknown id ''" trips integrity
      repo.run("set", "S02", "--depends-on", "")
      self.assertEqual(repo.run("verify")[0], 0)

  def test_Add_EmptyDependsOn_StoresNoDependency(self) -> None:
    with self.repo() as repo:
      repo.run("add", "fresh", "--depends-on", "")
      new = repo.state().index.items[-1]
      self.assertEqual(new.depends_on, [])

  def test_Set_Trees_UpdateTheSliceNoteAndPlural(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--tree", "alpha", "--tree", "beta")
      sl = repo.state().slices["S02"]
      self.assertEqual(sl.trees_note, "alpha, beta")
      self.assertTrue(sl.trees_plural)

  def test_Set_OneTree_MakesTheSliceSingular(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--tree", "alpha")
      sl = repo.state().slices["S02"]
      self.assertEqual(sl.trees_note, "alpha")
      self.assertFalse(sl.trees_plural)

  def test_Set_Title_UpdatesTheSlice(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--title", "A clearer title")
      self.assertEqual(repo.state().slices["S02"].title, "A clearer title")

  def test_Set_Title_MovesAnUnchosenShortTitle(self) -> None:
    with self.repo() as repo:
      repo.run("add", "Old title")
      code, _, err = repo.run("set", "S05", "--title", "New title", "--render")
      self.assertEqual(code, 0, err)
      item = repo.state().index.require("S05")
      self.assertEqual((item.title, item.short_title), ("New title", "New title"))
      _, listed, _ = repo.run("list")
      self.assertIn("New title", listed)
      self.assertNotIn("Old title", listed)
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      self.assertIn("New title", roadmap)
      self.assertNotIn("Old title", roadmap)
      note = repo.state().history()[-1].note
      self.assertIn("title Old title→New title", note)
      self.assertIn("short_title Old title→New title", note)

  def test_Set_Title_LeavesADistinctShortTitle(self) -> None:
    with self.repo() as repo:
      repo.run("add", "Full title", "--short-title", "Brief")
      code, _, err = repo.run("set", "S05", "--title", "New title")
      self.assertEqual(code, 0, err)
      item = repo.state().index.require("S05")
      self.assertEqual((item.title, item.short_title), ("New title", "Brief"))

  def test_Set_TitleAndShortTitle_StoresBoth(self) -> None:
    with self.repo() as repo:
      repo.run("add", "Full title")
      code, _, err = repo.run("set", "S05", "--title", "New title", "--short-title", "Short")
      self.assertEqual(code, 0, err)
      item = repo.state().index.require("S05")
      self.assertEqual((item.title, item.short_title), ("New title", "Short"))

  def test_Set_Title_FollowsShortTitlePerItem(self) -> None:
    with self.repo() as repo:
      repo.run("add", "Same")
      repo.run("add", "Full", "--short-title", "Brief")
      code, _, err = repo.run("set", "S05", "S06", "--title", "New")
      self.assertEqual(code, 0, err)
      same = repo.state().index.require("S05")
      distinct = repo.state().index.require("S06")
      self.assertEqual((same.title, same.short_title), ("New", "New"))
      self.assertEqual((distinct.title, distinct.short_title), ("New", "Brief"))

  def test_Set_ShortTitle_LeavesTheSliceTitleAlone(self) -> None:
    # The index cell and the slice H1 differ on purpose.
    with self.repo() as repo:
      before = repo.state().slices["S02"].title
      repo.run("set", "S02", "--short-title", "Short")
      self.assertEqual(repo.state().slices["S02"].title, before)
      self.assertEqual(repo.state().index.require("S02").short_title, "Short")

  def test_Set_IndexOnlyField_DoesNotRewriteTheSliceFile(self) -> None:
    with self.repo() as repo:
      path = repo.state().find_slice_file("S02")
      before = path.read_bytes()
      repo.run("set", "S02", "--release-target", "9")
      self.assertEqual(path.read_bytes(), before)

  def test_Set_OnAnUnpromotedItem_ChangesTheRowAndNothingElse(self) -> None:
    with self.repo() as repo:
      repo.run("add", "No slice here")
      code, _, err = repo.run("set", "S05", "--findings", "G9")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S05").findings, "G9")
      self.assertIsNone(repo.state().find_slice_file("S05"))

  def test_Set_StatusAndFindings_SyncsIntoTheMovedFile(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--status", "done", "--findings", "G9")
      self.assertTrue((repo.root / ".slicer/slices/done/S02.json").is_file())
      self.assertEqual(repo.state().slices["S02"].findings_note, "G9")

  def test_Add_BlankTitle_IsRefusedWithoutWriting(self) -> None:
    with self.repo() as repo:
      before = repo.read(".slicer/index.json")
      code, _, err = repo.run("add", "")
      self.assertEqual(code, 2)
      self.assertIn("cannot be blank", err)
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Add_WhitespaceTitle_IsRefused(self) -> None:
    with self.repo() as repo:
      self.assertEqual(repo.run("add", "   ")[0], 2)

  def test_Add_BlankTitle_DoesNotConsumeAnId(self) -> None:
    # The id is allocated before the item is built, so a late refusal would
    # burn one.
    with self.repo() as repo:
      before = repo.state().index.next_id
      repo.run("add", "")
      self.assertEqual(repo.state().index.next_id, before)

  def test_Add_TitleWithANewline_IsRefused(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "one\ntwo")
      self.assertEqual(code, 2)
      self.assertIn("newline", err)

  def test_Add_NewlineInAnyOneLineField_IsRefused(self) -> None:
    with self.repo() as repo:
      for flag in ("--size", "--findings", "--release-target"):
        with self.subTest(flag):
          self.assertEqual(repo.run("add", "ok", flag, "a\nb")[0], 2)

  def test_Add_NewlineInATree_IsRefused(self) -> None:
    with self.repo() as repo:
      self.assertEqual(repo.run("add", "ok", "--tree", "a\nb")[0], 2)

  def test_Set_BlankTitle_IsRefused(self) -> None:
    # `--title ""` arrives as "" rather than None, so it reaches the field.
    with self.repo() as repo:
      code, _, err = repo.run("set", "S02", "--title", "")
      self.assertEqual(code, 2)
      self.assertIn("cannot be blank", err)
      self.assertTrue(repo.state().index.require("S02").title)

  def test_Set_BlankFindings_IsStillAllowed(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("set", "S02", "--findings", "")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S02").findings, "")

  def test_Set_NewlineInAField_IsRefusedBeforeAnythingIsApplied(self) -> None:
    with self.repo() as repo:
      before = repo.state().index.require("S02").size
      code, _, err = repo.run("set", "S02", "--size", "XL", "--findings", "a\nb")
      self.assertEqual(code, 2)
      self.assertIn("newline", err)
      self.assertEqual(repo.state().index.require("S02").size, before)

  def test_Set_UnknownStatus_RefusesAndListsTheKnownOnes(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("set", "S02", "--status", "nonsense")
      self.assertEqual(code, 2)
      self.assertIn("parked", err)

  def test_Next_BlockedFirstItem_SkipsToTheNextEligibleOne(self) -> None:
    with self.repo() as repo:
      repo.run("unpark", "S03")
      repo.run("edit", "S03", "--section", "Implement", "--text", "Do that.")
      repo.run("set", "S02", "--depends-on", "S03")
      code, out, _ = repo.run("next")
      self.assertEqual(code, 0)
      self.assertTrue(out.startswith("S03"), out)

  def test_Next_EveryOpenItemBlocked_ExitsTwoAndNamesTheBlockers(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S02", "--depends-on", "S03")
      code, out, _ = repo.run("next")
      self.assertEqual(code, 2)
      self.assertIn("S03", out)

  def test_Edit_UnpromotedItem_RefusesAndSaysWhatToDo(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea")
      code, _, err = repo.run("edit", "S05", "--section", "Why", "--stdin")
      self.assertEqual(code, 2)
      self.assertIn("promote", err)

  def test_Show_Section_ReturnsOneSectionBody(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea")
      repo.write("draft.md", "## an idea\n\n### Why\nThe reason.\n\n### Implement\nThe plan.\n")
      repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      code, out, err = repo.run("show", "S05", "--section", "Why")
      self.assertEqual(code, 0, err)
      self.assertEqual(out.strip(), "The reason.")
      self.assertNotIn("The plan.", out)

  def test_Show_MultipleSections_ReturnsOnlyRequestedSectionsInSliceOrder(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea")
      repo.write(
        "draft.md",
        "## an idea\n\n### Why\nThe reason.\n\n### Implement\nThe plan.\n\n### Check\nThe test.\n",
      )
      repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      code, out, err = repo.run("show", "S05", "--section", "Check",
                                "--section", "Why", "--json")
      self.assertEqual(code, 0, err)
      payload = json.loads(out)
      self.assertEqual(payload["id"], "S05")
      self.assertEqual(payload["sections"], [
        {"heading": "Why", "body": "The reason."},
        {"heading": "Check", "body": "The test."},
      ])

  def test_Show_SelectedSectionsWithContext_IncludesBoundaryAndDependencies(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea", "--depends-on", "S02")
      repo.write(
        "draft.md", "## an idea\n\n### Implement\nThe plan.\n\n### Check\nThe test.\n"
      )
      repo.run("promote", "S05", "--file", str(repo.root / "draft.md"))
      code, out, err = repo.run("show", "S05", "--section", "Implement",
                                "--section", "Check", "--context", "--json")
      self.assertEqual(code, 0, err)
      payload = json.loads(out)
      self.assertEqual(payload["title"], "an idea")
      self.assertEqual(payload["depends_on"], ["S02"])
      self.assertEqual(payload["boundary"], repo.state().slices["S05"].boundary)
      self.assertEqual([s["heading"] for s in payload["sections"]], ["Implement", "Check"])

  def test_Show_Context_RequiresASection(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("show", "S02", "--context")
      self.assertEqual(code, 2)
      self.assertIn("requires at least one --section", err)

  def test_Show_ContextWithoutSection_NamesTheFix(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("show", "S02", "--context", "--json")
      self.assertEqual(code, 2)
      error = json.loads(out)["error"]
      self.assertEqual(error["code"], "usage")
      self.assertIn("requires at least one --section", error["message"])
      self.assertIn("--section Implement", error["message"])
      self.assertIn("`slicer sections`", error["message"])

  def test_Show_MissingSection_ErrorsClearly(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("show", "S02", "--section", "Nonexistent")
      self.assertEqual(code, 2)
      self.assertIn("Nonexistent", err)

  def test_Show_SectionOnUnpromotedItem_RefusesLikeEdit(self) -> None:
    with self.repo() as repo:
      repo.run("add", "an idea")
      code, _, err = repo.run("show", "S05", "--section", "Why")
      self.assertEqual(code, 2)
      self.assertIn("promote", err)

  def test_Git_WritingSubcommand_IsRefusedByTheAllowlist(self) -> None:
    with self.repo(git=True) as repo:
      for forbidden in ("commit", "push", "tag"):
        with self.subTest(forbidden):
          with self.assertRaises(StateError):
            vcs._run(repo.root, forbidden, "--any")

  def test_Git_ReadOnlyBranchAndWorktreeQueries_StayOnTheAllowlist(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      listed = vcs._run(repo.root, "worktree", "list", "--porcelain")
      self.assertEqual(listed.returncode, 0, listed.stderr)
      self.assertIn("worktree ", listed.stdout)
      branches = vcs._run(repo.root, "branch", "--all", "--format=%(refname)")
      self.assertEqual(branches.returncode, 0, branches.stderr)
      self.assertIn("refs/heads/", branches.stdout)
      for forbidden in (
        ("worktree", "add", "elsewhere"),
        ("branch", "-D", "elsewhere"),
        ("commit", "--any"),
      ):
        with self.subTest(forbidden):
          with self.assertRaises(StateError):
            vcs._run(repo.root, *forbidden)

  def test_Start_SiblingBranch_WarnsWithoutChangingExit(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      made = repo._git("branch", "feature/S02")
      self.assertEqual(made.returncode, 0, made.stderr)
      code, out, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertIn("S02 ->", out)
      self.assertIn("slicer: S02 is also named by branch feature/S02", err)
      code, out, err = repo.run("start", "S02", "--json")
      self.assertEqual(code, 0, err)
      self.assertEqual(json.loads(out)["status"], "started")
      self.assertIn("branch feature/S02", err)

  def test_Start_SiblingWorktree_WarnsWithoutChangingExit(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      sibling = repo.root / "other" / "S02"
      sibling.parent.mkdir()
      added = repo._git("worktree", "add", "-q", "-b", "side", str(sibling), "HEAD")
      self.assertEqual(added.returncode, 0, added.stderr)
      code, out, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertIn("S02 ->", out)
      self.assertIn(f"worktree {sibling}", err)
      self.assertNotIn("branch side", err)

  def test_Start_NoSiblingName_IsSilent(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      code, out, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertIn("S02 ->", out)
      self.assertEqual(err, "")

  def test_Start_CurrentBranchAndItsRemote_AreNotElsewhere(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      checked = repo._git("checkout", "-q", "-b", "feature/S02")
      self.assertEqual(checked.returncode, 0, checked.stderr)
      remote = repo._git("update-ref", "refs/remotes/origin/feature/S02", "HEAD")
      self.assertEqual(remote.returncode, 0, remote.stderr)
      code, _, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertEqual(err, "")
      other = repo._git("branch", "nested/feature/S02")
      self.assertEqual(other.returncode, 0, other.stderr)
      code, _, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertIn("branch nested/feature/S02", err)
      self.assertNotIn("origin/feature/S02", err)

  def test_Start_LongerId_DoesNotMatchAShorterOne(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      made = repo._git("branch", "feature/S020")
      self.assertEqual(made.returncode, 0, made.stderr)
      code, _, err = repo.run("start", "S02")
      self.assertEqual(code, 0, err)
      self.assertEqual(err, "")

  def test_Elsewhere_NestedProject_SkipsItsOwnWorktree(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      outer = repo.root / "S02"
      added = repo._git("worktree", "add", "-q", "-b", "feature/S02", str(outer), "HEAD")
      self.assertEqual(added.returncode, 0, added.stderr)
      nested = outer / "pkg"
      nested.mkdir()
      self.assertEqual(vcs.elsewhere(nested, "S02"), [])
      other = repo._git("branch", "also-S02")
      self.assertEqual(other.returncode, 0, other.stderr)
      self.assertEqual(vcs.elsewhere(nested, "S02"), ["branch also-S02"])

  def test_Start_StrictRenderFailure_DoesNotWarn(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      made = repo._git("branch", "feature/S02")
      self.assertEqual(made.returncode, 0, made.stderr)
      before = repo.state().index.require("S02").status
      with patch("slicer.render.plan", side_effect=RenderError("boom")):
        code, out, err = repo.run("start", "S02", "--render", "--strict")
      self.assertEqual(code, 2, err)
      self.assertEqual(out, "")
      self.assertNotIn("also named", err)
      self.assertEqual(repo.state().index.require("S02").status, before)

  def test_Next_SiblingBranch_StaysSilent(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("base")
      made = repo._git("branch", "feature/S02")
      self.assertEqual(made.returncode, 0, made.stderr)
      code, _, err = repo.run("next")
      self.assertEqual(code, 0, err)
      self.assertNotIn("also named", err)
      code, _, err = repo.run("next", "--start")
      self.assertEqual(code, 0, err)
      self.assertNotIn("also named", err)


class DependencyTests(unittest.TestCase):
  def index(self):
    with support.TempRepo() as repo:
      support.make_mini(repo)
      repo.run("init")
      repo.run("migrate", "--from", "docs/slices")
      return repo.state().index

  def test_Cycle_SelfDependency_IsDetected(self) -> None:
    index = self.index()
    index.require("S02").depends_on = ["S02"]
    self.assertEqual(graph.cycles(index), [["S02", "S02"]])

  def test_Cycle_TwoNodeCycle_IsDetectedAndPathReported(self) -> None:
    index = self.index()
    index.require("S02").depends_on = ["S03"]
    index.require("S03").depends_on = ["S02"]
    self.assertTrue(any(set(c) == {"S02", "S03"} for c in graph.cycles(index)))

  def test_Cycle_DiamondWithoutACycle_IsNotReported(self) -> None:
    index = self.index()
    index.require("S02").depends_on = ["S01"]
    index.require("S03").depends_on = ["S01"]
    index.require("S04").depends_on = ["S02", "S03"]
    self.assertEqual(graph.cycles(index), [])

  def test_Depends_UnknownId_IsReportedAsDangling(self) -> None:
    index = self.index()
    index.require("S02").depends_on = ["S99"]
    self.assertIn(("S02", "S99"), graph.dangling(index))

  def test_Blocked_DependencyAlreadyDone_IsNotBlocking(self) -> None:
    index = self.index()
    index.require("S02").depends_on = ["S01"]
    self.assertEqual(graph.blocked_by(index, index.require("S02"), "done"), [])


if __name__ == "__main__":
  unittest.main()


class SetFlagGroupTests(unittest.TestCase):
  """flags and group are settable from the CLI, not only via import (S12)."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "a thing")
    return repo

  def test_Set_DiscoveredFrom_SetsAndClears(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another")
      code, _, err = repo.run("set", "S02", "--discovered-from", "S01", "--render")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S02").discovered_from, "S01")
      self.assertIn("discovered from S01", repo.read(".slicer/render/ROADMAP.md"))
      code, _, err = repo.run("set", "S02", "--discovered-from", "", "--render")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S02").discovered_from, "")
      self.assertNotIn("discovered from", repo.read(".slicer/render/ROADMAP.md"))
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("set", "S02", "--discovered-from", "S99", "--json")
      self.assertEqual(code, 2, err)
      self.assertEqual(json.loads(out)["error"]["code"], "no_such_item")
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Set_DiscoveredFromSelf_RefusesAndWritesNothing(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("set", "S01", "--discovered-from", "S01", "--json")
      self.assertEqual(code, 2, err)
      error = json.loads(out)["error"]
      self.assertEqual(error["code"], "discovered_from_self")
      self.assertIn("set S01 --discovered-from ''", error["message"])
      self.assertEqual(repo.read(".slicer/index.json"), before)
      # One id in the batch naming itself refuses the whole batch.
      for ids in (("S01", "S02"), ("S02", "S01")):
        code, out, err = repo.run("set", *ids, "--discovered-from", "S01", "--json")
        self.assertEqual(code, 2, err)
        self.assertEqual(json.loads(out)["error"]["code"], "discovered_from_self")
        self.assertEqual(repo.read(".slicer/index.json"), before)
        self.assertEqual(repo.state().index.require("S02").discovered_from, "")

  def test_Set_DiscoveredFromSeveralIds_SetsEach(self) -> None:
    with self.repo() as repo:
      repo.run("add", "second")
      repo.run("add", "third")
      code, _, err = repo.run("set", "S02", "S03", "--discovered-from", "S01")
      self.assertEqual(code, 0, err)
      index = repo.state().index
      self.assertEqual(index.require("S02").discovered_from, "S01")
      self.assertEqual(index.require("S03").discovered_from, "S01")

  def test_Set_DiscoveredFromUnknownInBatch_WritesNothing(self) -> None:
    with self.repo() as repo:
      repo.run("add", "second")
      repo.run("add", "third")
      before = repo.read(".slicer/index.json")
      code, out, err = repo.run("set", "S02", "S03", "--discovered-from", "S99", "--json")
      self.assertEqual(code, 2, err)
      self.assertEqual(json.loads(out)["error"]["code"], "no_such_item")
      self.assertEqual(repo.read(".slicer/index.json"), before)
      index = repo.state().index
      self.assertEqual(index.require("S02").discovered_from, "")
      self.assertEqual(index.require("S03").discovered_from, "")

  def test_Set_Flag_IsStored(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "OWNER")
      self.assertEqual(repo.state().index.require("S01").flags, ["OWNER"])

  def test_Set_Flag_ExcludesFromTheSyncPointer(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another")
      # exclude OWNER-flagged items from the derived next pointer
      path = repo.root / ".slicer/config.json"
      import json as _json
      cfg = _json.loads(path.read_text())
      cfg["exclude_flags"] = ["OWNER"]
      path.write_text(_json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
      repo.run("set", "S01", "--flag", "OWNER")
      from slicer import sync
      st = repo.state()
      self.assertEqual(sync.next_item(st.index, st.config).id, "S02")

  def test_Set_AddAndRemoveFlag_EditsTheListInPlace(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "tier-small", "--flag", "risk-security")
      code, _, err = repo.run(
        "set", "S01", "--remove-flag", "tier-small", "--add-flag", "tier-mid",
      )
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").flags, ["risk-security", "tier-mid"])
      self.assertIn("flags", repo.state().history()[-1].note)

  def test_Set_AddOrRemoveFlag_NoOp_LeavesTheLogAlone(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "tier-small", "--flag", "risk-security")
      before_index = (repo.root / ".slicer/index.json").read_bytes()
      before_log = (repo.root / ".slicer/log.jsonl").read_bytes()
      code, _, err = repo.run("set", "S01", "--add-flag", "tier-small")
      self.assertEqual(code, 0, err)
      code, _, err = repo.run("set", "S01", "--remove-flag", "missing")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").flags, ["tier-small", "risk-security"])
      self.assertEqual((repo.root / ".slicer/index.json").read_bytes(), before_index)
      self.assertEqual((repo.root / ".slicer/log.jsonl").read_bytes(), before_log)

  def test_Set_AddFlag_KeepsEachItemsOwnFlags(self) -> None:
    with self.repo() as repo:
      repo.run("add", "another")
      repo.run("set", "S01", "--flag", "tier-small")
      repo.run("set", "S02", "--flag", "risk-security")
      code, _, err = repo.run("set", "S01", "S02", "--add-flag", "shared")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").flags, ["tier-small", "shared"])
      self.assertEqual(repo.state().index.require("S02").flags, ["risk-security", "shared"])

  def test_Set_AddFlag_WithReplaceFlags_IsUsage(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "kept")
      before = (repo.root / ".slicer/index.json").read_bytes()
      for args in (
        ("--add-flag", "extra", "--flag", "other"),
        ("--remove-flag", "kept", "--flag", "other"),
        ("--add-flag", "extra", "--no-flags"),
        ("--remove-flag", "kept", "--no-flags"),
      ):
        code, out, _ = repo.run("set", "S01", *args, "--json")
        self.assertEqual(code, 2, args)
        self.assertEqual(json.loads(out)["error"]["code"], "usage")
        self.assertEqual((repo.root / ".slicer/index.json").read_bytes(), before)

  def test_Set_AddFlagWithNewline_IsRefused(self) -> None:
    with self.repo() as repo:
      before = (repo.root / ".slicer/index.json").read_bytes()
      code, _, err = repo.run("set", "S01", "--add-flag", "a\nb")
      self.assertEqual(code, 2)
      self.assertIn("newline", err)
      self.assertEqual((repo.root / ".slicer/index.json").read_bytes(), before)

  def test_Set_Flag_ReplacesTheList(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "A", "--flag", "B")
      self.assertEqual(repo.state().index.require("S01").flags, ["A", "B"])
      repo.run("set", "S01", "--flag", "C")
      self.assertEqual(repo.state().index.require("S01").flags, ["C"])

  def test_Set_NoFlags_ClearsThem(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--flag", "OWNER")
      repo.run("set", "S01", "--no-flags")
      self.assertEqual(repo.state().index.require("S01").flags, [])

  def test_Set_Group_IsStoredAndRendersALabelRow(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--group", "Phase 0 — groundwork")
      self.assertEqual(repo.state().index.require("S01").group, "Phase 0 — groundwork")
      repo.run("render")
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      self.assertIn("| Phase 0 — groundwork |", roadmap)

  def test_Set_Group_EmptyClearsIt(self) -> None:
    with self.repo() as repo:
      repo.run("set", "S01", "--group", "Phase 0")
      repo.run("set", "S01", "--group", "")
      self.assertEqual(repo.state().index.require("S01").group, "")

  def test_Set_FlagWithNewline_IsRefused(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("set", "S01", "--flag", "a\nb")
      self.assertEqual(code, 2)
      self.assertIn("newline", err)


class QueryModuleTests(unittest.TestCase):
  """`queries.py` holds the read-only half of what used to live in `ops.py`."""

  # Modules that write, render or reach a front end. `cli*` is checked by prefix.
  FORBIDDEN_IMPORTS = {
    "ops", "render", "jsonio", "sync", "migrator", "relayrun", "feedback", "templates", "land", "tui",
  }
  STATE_WRITERS = {
    "save_index", "save_slice", "save_roles", "save_template", "save_prompt", "save_config_raw",
    "save_config_prefix", "delete_file", "delete_slice", "delete_prompt", "move_slice", "log",
    "begin_stage", "commit_stage", "discard_stage", "staged",
  }
  FILE_WRITERS = {"open", "write_text", "write_bytes", "unlink", "replace", "rename"}

  def test_Ops_QueryModule_WritesNothing(self) -> None:
    source = (Path(support.__file__).resolve().parents[1] / "src" / "slicer" / "queries.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
      if isinstance(node, ast.ImportFrom) and node.module == "slicer":
        imported.update(alias.name for alias in node.names)
      elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("slicer."):
        imported.add(node.module.split(".")[1])
      elif isinstance(node, ast.Import):
        imported.update(alias.name.split(".")[1] for alias in node.names if alias.name.startswith("slicer."))
    self.assertFalse(imported & self.FORBIDDEN_IMPORTS, sorted(imported))
    self.assertFalse([name for name in imported if name.startswith("cli")], sorted(imported))
    called = set()
    for node in ast.walk(tree):
      if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
          called.add(func.attr)
        elif isinstance(func, ast.Name):
          called.add(func.id)
    self.assertEqual(called & (self.STATE_WRITERS | self.FILE_WRITERS), set())
