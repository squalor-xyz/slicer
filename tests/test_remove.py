"""Retiring an obsolete item, and purging one that should never have existed."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import support

from slicer import render

from slicer import ops, sync
from slicer.config import Config
from slicer.errors import ConfigError


class RetireTests(unittest.TestCase):
  def repo(self, git: bool = False) -> support.TempRepo:
    repo = support.TempRepo(git=git)
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Retire_OpenItem_SetsRetiredStatusAndMovesTheFile(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S02", "--reason", "superseded by S03")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S02").status, "retired")
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())

  def test_Retire_Item_StoresTheReasonAndLogsIt(self) -> None:
    with self.repo() as repo:
      repo.run("remove", "S02", "--reason", "superseded by S03")
      self.assertEqual(repo.state().index.require("S02").reason, "superseded by S03")
      entry = repo.state().history()[-1]
      self.assertEqual((entry.item, entry.action, entry.to), ("S02", "retire", "retired"))
      self.assertEqual(entry.note, "superseded by S03")

  def test_Retire_InAGitRepo_LeavesTheIndexUntouched(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      code, _, err = repo.run("remove", "S02", "--reason", "obsolete")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo._git("diff", "--cached").stdout, "")
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      status = repo._git("status", "--short").stdout
      self.assertIn(".slicer/slices/S02.json", status)
      self.assertIn(".slicer/slices/retired/", status)

  def test_Retire_InAGitRepo_StderrNamesTheMoveAndTheStagingCommand(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      code, _, err = repo.run("remove", "S02", "--reason", "obsolete")
      self.assertEqual(code, 0, err)
      lines = err.splitlines()
      self.assertEqual(len(lines), 1, err)
      self.assertIn(".slicer/slices/S02.json", lines[0])
      self.assertIn(".slicer/slices/retired/S02.json", lines[0])
      self.assertIn("git add -A .slicer/slices", lines[0])

  def test_Retire_RetiredItemFileInWrongFolder_MovesItAndNamesTheStagingCommand(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      self.assertEqual(repo.run("remove", "S02", "--reason", "obsolete")[0], 0)
      # The state a merge of an index-only commit leaves: retired, file still open.
      (repo.root / ".slicer/slices/retired/S02.json").replace(repo.root / ".slicer/slices/S02.json")
      repo.commit("retire S02, index only")
      self.assertEqual(repo.run("verify")[0], 1)
      code, _, err = repo.run("retire", "S02", "--reason", "again")
      self.assertEqual(code, 0, err)
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      self.assertIn("git add -A .slicer/slices", err)
      repo._git("add", "-A", ".slicer/slices")
      status = repo._git("status", "--short").stdout.splitlines()
      self.assertTrue(
        any(line.startswith("R") and "S02.json" in line for line in status), status
      )

  def test_Retire_OutsideGit_PrintsNoStagingHint(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S02", "--reason", "obsolete")
      self.assertEqual((code, err), (0, ""))
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())

  def test_Retire_CommittedWithItsMove_MergeLeavesTheFileInRetired(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      main = repo._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
      repo._git("branch", "feat")
      self.assertEqual(repo.run("remove", "S02", "--reason", "obsolete")[0], 0)
      repo.commit("retire S02")
      self.assertEqual(repo._git("checkout", "-q", "feat").returncode, 0)
      repo.write("notes.txt", "unrelated change on feat\n")
      repo.commit("feat work")
      merged = repo._git("merge", "-q", "--no-edit", main)
      self.assertEqual(merged.returncode, 0, merged.stderr)
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      code, out, _ = repo.run("verify")
      self.assertEqual(code, 0, out)

  def test_Retire_StrictRenderFails_PrintsNoStagingHint(self) -> None:
    with self.repo(git=True) as repo:
      repo.commit("import")
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run(
          "remove", "S02", "--reason", "superseded", "--render", "--strict", "--json",
        )
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertNotIn("git add", err)
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())

  def test_Retire_BlankReason_IsRefused(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S02", "--reason", "   ")
      self.assertEqual(code, 2)
      self.assertIn("needs a reason", err)
      self.assertEqual(repo.state().index.require("S02").status, "open")

  def test_Retire_RetiredItem_StillAppearsInTheRenderedRoadmapWithItsReason(self) -> None:
    with self.repo() as repo:
      repo.run("remove", "S02", "--reason", "superseded by S03")
      repo.run("render")
      roadmap = repo.read(".slicer/render/ROADMAP.md")
      row = next(l for l in roadmap.splitlines() if "| S02 |" in l or "[S02]" in l)
      self.assertIn("retired", row)
      self.assertIn("superseded by S03", row)

  def test_Retire_RetiredItem_IsNotNamedByNext(self) -> None:
    with self.repo() as repo:
      self.assertTrue(repo.run("next")[1].startswith("S02"))
      repo.run("remove", "S02", "--reason", "obsolete")
      code, out, _ = repo.run("next")
      self.assertEqual(code, 2)
      self.assertNotIn("S02", out)

  def test_Retire_RetiredItem_DropsOutOfTheLaterPointer(self) -> None:
    with self.repo() as repo:
      cfg = repo.state().config
      before = sync.later_pointer(repo.state().index, cfg)
      self.assertIn("S04", before)
      repo.run("remove", "S04", "--reason", "obsolete")
      self.assertNotIn("S04", sync.later_pointer(repo.state().index, cfg))

  def test_Retire_DoneItem_RefusesWithoutForce(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S01", "--reason", "obsolete")
      self.assertEqual(code, 2)
      self.assertIn("it is done", err)
      self.assertIn("--force", err)
      self.assertEqual(repo.state().index.require("S01").status, "done")

  def test_Retire_DoneItem_SucceedsWithForce(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S01", "--reason", "obsolete", "--force")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.require("S01").status, "retired")

  def test_Retire_ItemWithDependents_RefusesNamingThem(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S01", "--reason", "obsolete")
      self.assertIn("S02", err)


class PurgeTests(unittest.TestCase):
  def repo(self, git: bool = False) -> support.TempRepo:
    repo = support.TempRepo(git=git)
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Purge_LastAllocatedId_RemovesTheItemAndFreesTheId(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a typo")
      self.assertEqual(repo.state().index.next_id, 6)
      code, out, err = repo.run("remove", "S05", "--purge")
      self.assertEqual(code, 0, err)
      self.assertIsNone(repo.state().index.get("S05"))
      self.assertEqual(repo.state().index.next_id, 5)
      self.assertIn("freed", out)

  def test_Purge_FreedId_IsHandedOutAgainByTheNextAdd(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a typo")
      repo.run("remove", "S05", "--purge")
      repo.run("add", "the real one")
      self.assertEqual(repo.state().index.require("S05").title, "the real one")

  def test_Purge_EarlierId_RemovesTheItemButKeepsTheIdBurned(self) -> None:
    with self.repo() as repo:
      before = repo.state().index.next_id
      code, out, err = repo.run("remove", "S02", "--purge")
      self.assertEqual(code, 0, err)
      self.assertIsNone(repo.state().index.get("S02"))
      self.assertEqual(repo.state().index.next_id, before)
      self.assertIn("not the most recent", out)

  def test_Purge_IdNamedInACommitSubject_KeepsTheIdBurned(self) -> None:
    with self.repo(git=True) as repo:
      repo.run("add", "a published idea")
      repo.commit("land S05 the published idea")
      code, out, err = repo.run("remove", "S05", "--purge")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.state().index.next_id, 6)
      self.assertIn("commit subject", out)

  def test_Purge_OutsideAGitRepo_SkipsTheHistoryCheckAndFreesTheId(self) -> None:
    with self.repo(git=False) as repo, support.isolated_discovery(repo.root):
      repo.run("add", "a typo")
      repo.run("remove", "S05", "--purge")
      self.assertEqual(repo.state().index.next_id, 5)

  def test_Purge_Item_DeletesItsSliceFile(self) -> None:
    with self.repo() as repo:
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())
      repo.run("remove", "S02", "--purge")
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())

  def test_Purge_ItemWithDependents_RefusesNamingThem(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("remove", "S01", "--purge")
      self.assertEqual(code, 2)
      self.assertIn("S02", err)
      self.assertIn("--force", err)
      self.assertIsNotNone(repo.state().index.get("S01"))

  def test_Purge_WithForce_ThenCheck_ReportsTheDanglingDependency(self) -> None:
    with self.repo() as repo:
      self.assertEqual(repo.run("remove", "S01", "--purge", "--force")[0], 0)
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("S01", out)

  def test_Purge_UnknownId_ExitsTwo(self) -> None:
    with self.repo() as repo:
      self.assertEqual(repo.run("remove", "S99", "--purge")[0], 2)

  def test_Purge_Item_LogsWhatHappenedToTheId(self) -> None:
    with self.repo() as repo:
      repo.run("remove", "S02", "--purge")
      entry = repo.state().history()[-1]
      self.assertEqual((entry.item, entry.action), ("S02", "purge"))
      self.assertIn("most recent", entry.note)


class RemoveDryRunTests(unittest.TestCase):
  def repo(self, git: bool = False) -> support.TempRepo:
    repo = support.TempRepo(git=git)
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Purge_DryRun_WritesNothing(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a typo")  # S05
      before_next = repo.state().index.next_id
      before_log = len(repo.state().history())
      code, out, err = repo.run("remove", "S05", "--purge", "--dry-run")
      self.assertEqual(code, 0, err)
      self.assertIn("would be purged", out)
      state = repo.state()
      self.assertIsNotNone(state.index.get("S05"))
      self.assertEqual(state.index.next_id, before_next)
      self.assertEqual(len(state.history()), before_log)

  def test_Purge_DryRun_ReportsIdFreedOrBurned(self) -> None:
    with self.repo() as repo:
      repo.run("add", "most recent")  # S05, freeable
      freed = json.loads(repo.run("remove", "S05", "--purge", "--dry-run", "--json")[1])
      self.assertTrue(freed["id_freed"])
      burned = json.loads(repo.run("remove", "S02", "--purge", "--dry-run", "--json")[1])
      self.assertFalse(burned["id_freed"])
      self.assertIn("not the most recent", burned["reason"])

  def test_Purge_DryRun_NamesDependentsWithoutForce(self) -> None:
    with self.repo() as repo:  # S02 depends on S01 in the fixture
      code, out, _ = repo.run("remove", "S01", "--purge", "--dry-run", "--json")
      self.assertEqual(code, 0)
      payload = json.loads(out)
      self.assertTrue(any("S02" in b for b in payload["blockers"]))
      self.assertIsNotNone(repo.state().index.get("S01"))

  def test_Retire_DryRun_WritesNothing(self) -> None:
    with self.repo() as repo:
      code, out, _ = repo.run("remove", "S02", "--reason", "obsolete", "--dry-run")
      self.assertEqual(code, 0)
      self.assertIn("would be retired", out)
      self.assertEqual(repo.state().index.require("S02").status, "open")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())


class RemoveCliTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Remove_StrictRetire_RendersAndMovesTheFile(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run(
        "remove", "S02", "--reason", "superseded", "--render", "--strict",
      )
      self.assertEqual((code, err), (0, ""))
      self.assertIn("rendered", out)
      self.assertIn("retired", out)
      self.assertEqual(repo.state().index.require("S02").status, "retired")
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      self.assertEqual(repo.run("check")[0], 0)

  def test_Remove_StrictRetireRenderFails_LeavesStatusAndFile(self) -> None:
    with self.repo() as repo:
      before = repo.read(".slicer/index.json")
      blob = (repo.root / ".slicer/slices/S02.json").read_bytes()
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run(
          "remove", "S02", "--reason", "superseded", "--render", "--strict", "--json",
        )
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual((repo.root / ".slicer/slices/S02.json").read_bytes(), blob)
      self.assertFalse((repo.root / ".slicer/slices/retired/S02.json").exists())

  def test_Remove_StrictPurge_DeletesTheFile(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("remove", "S02", "--purge", "--render", "--strict")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("rendered", out)
      self.assertIsNone(repo.state().index.get("S02"))
      self.assertFalse((repo.root / ".slicer/slices/S02.json").exists())
      self.assertEqual(repo.run("check")[0], 0)

  def test_Remove_StrictPurgeRenderFails_LeavesIndexAndFile(self) -> None:
    with self.repo() as repo:
      before = repo.read(".slicer/index.json")
      blob = (repo.root / ".slicer/slices/S02.json").read_bytes()
      with patch.object(render, "write", side_effect=render.RenderError("boom")):
        code, out, err = repo.run(
          "remove", "S02", "--purge", "--render", "--strict", "--json",
        )
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "render")
      self.assertEqual(repo.read(".slicer/index.json"), before)
      self.assertEqual((repo.root / ".slicer/slices/S02.json").read_bytes(), blob)

  def test_Remove_StrictWithoutRender_IsUsageError(self) -> None:
    with self.repo() as repo:
      before = repo.read(".slicer/index.json")
      for argv in (
        ["remove", "S02", "--reason", "superseded", "--strict", "--json"],
        ["remove", "S02", "--reason", "superseded", "--dry-run", "--strict", "--json"],
        ["remove", "S02", "--purge", "--dry-run", "--strict", "--json"],
      ):
        code, out, err = repo.run(*argv)
        self.assertEqual(code, 2, err)
        self.assertEqual(json.loads(out)["error"]["code"], "usage")
      self.assertEqual(repo.read(".slicer/index.json"), before)

  def test_Remove_WithNeitherReasonNorPurge_ExitsTwo(self) -> None:
    with self.repo() as repo:
      code, _, _ = repo.run("remove", "S02")
      self.assertEqual(code, 2)

  def test_Remove_WithBothReasonAndPurge_ExitsTwo(self) -> None:
    with self.repo() as repo:
      code, _, _ = repo.run("remove", "S02", "--purge", "--reason", "x")
      self.assertEqual(code, 2)

  def test_Remove_PurgeJson_ReportsWhetherTheIdWasFreed(self) -> None:
    with self.repo() as repo:
      repo.run("add", "a typo")
      _, out, _ = repo.run("remove", "S05", "--purge", "--json")
      payload = json.loads(out)
      self.assertEqual(payload["mode"], "purge")
      self.assertTrue(payload["id_freed"])
      self.assertTrue(payload["file_removed"] is False)

  def test_Remove_RetireJson_CarriesTheReasonAndStatus(self) -> None:
    with self.repo() as repo:
      _, out, _ = repo.run("remove", "S02", "--reason", "obsolete", "--json")
      payload = json.loads(out)
      self.assertEqual(payload["mode"], "retire")
      self.assertEqual(payload["status"], "retired")
      self.assertEqual(payload["fields"]["reason"], "obsolete")


def _history_without_time(repo: support.TempRepo) -> list[dict[str, object]]:
  """The log with its timestamps taken out, so two fixtures made at different seconds compare."""
  return [{k: v for k, v in entry.to_dict().items() if k != "when"} for entry in repo.state().history()]


class RetireCommandTests(unittest.TestCase):
  """`retire ID --reason TEXT` is `remove --reason` under the name the docs and render use."""

  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    support.make_mini(repo)
    repo.run("init")
    repo.run("migrate", "--from", "docs/slices")
    return repo

  def test_Retire_Reason_SameStateAsRemoveReason(self) -> None:
    with self.repo() as retired, self.repo() as removed:
      code, out_retire, err = retired.run("retire", "S02", "--reason", "superseded by S03", "--json")
      self.assertEqual((code, err), (0, ""))
      code, out_remove, err = removed.run("remove", "S02", "--reason", "superseded by S03", "--json")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(json.loads(out_retire), json.loads(out_remove))
      self.assertEqual(retired.read(".slicer/index.json"), removed.read(".slicer/index.json"))
      self.assertEqual(_history_without_time(retired), _history_without_time(removed))
      self.assertIn(("S02", "retire", "retired"),
                    [(e.item, e.action, e.to) for e in retired.state().history()])

  def test_Retire_NoReason_Usage(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("retire", "S02")
      self.assertEqual(code, 2)
      self.assertIn("required: --reason", err)
      self.assertEqual(repo.state().index.require("S02").status, "open")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())

  def test_Retire_Purge_NotAccepted(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("retire", "S02", "--reason", "obsolete", "--purge")
      self.assertEqual(code, 2)
      self.assertIn("unrecognized arguments: --purge", err)
      self.assertEqual(repo.state().index.require("S02").status, "open")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())

  def test_Retire_DryRun_PreviewsAndWritesNothing(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("retire", "S02", "--reason", "obsolete", "--dry-run")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("would be retired", out)
      self.assertEqual(repo.state().index.require("S02").status, "open")
      self.assertTrue((repo.root / ".slicer/slices/S02.json").is_file())

  def test_Retire_DoneItem_NeedsForce(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("retire", "S01", "--reason", "obsolete")
      self.assertEqual(code, 2)
      self.assertIn("--force", err)
      self.assertEqual(repo.state().index.require("S01").status, "done")
      self.assertEqual(repo.run("retire", "S01", "--reason", "obsolete", "--force")[0], 0)
      self.assertEqual(repo.state().index.require("S01").status, "retired")

  def test_Retire_StrictRender_RendersAndMovesTheFile(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("retire", "S02", "--reason", "superseded", "--render", "--strict")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("rendered", out)
      self.assertEqual(repo.state().index.require("S02").status, "retired")
      self.assertTrue((repo.root / ".slicer/slices/retired/S02.json").is_file())
      self.assertEqual(repo.run("check")[0], 0)

  def test_Retire_UnknownItemJson_ErrorNamesRetire(self) -> None:
    with self.repo() as repo:
      code, out, _ = repo.run("retire", "S99", "--reason", "obsolete", "--json")
      self.assertEqual(code, 2)
      error = json.loads(out)["error"]
      self.assertEqual((error["code"], error["command"]), ("no_such_item", "retire"))


class RetiredStatusConfigTests(unittest.TestCase):
  BASE = {
    "version": 1,
    "id": {"prefix": "S", "width": 2},
    "open_status": "open",
    "done_status": "done",
    "sections": ["Why"],
    "required_sections": [],
    "done_dir": "done",
  }

  def test_Config_WithoutARetiredStatus_GainsOnlyThatOneKey(self) -> None:
    cfg = Config.from_dict(
      self.BASE | {"statuses": {"open": "—", "done": "done", "parked": "parked"}}
    )
    # `started`, `review` and `reviewing` are back-filled by the same rule as `retired`.
    self.assertEqual(
      sorted(cfg.statuses), ["done", "open", "parked", "retired", "review", "reviewing", "started"]
    )
    self.assertNotIn("later", cfg.statuses)
    self.assertEqual(cfg.retired_status, "retired")

  def test_Config_WithACustomRetiredStatusName_UsesIt(self) -> None:
    cfg = Config.from_dict(
      self.BASE
      | {
        "statuses": {"open": "—", "done": "done", "dropped": "dropped"},
        "retired_status": "dropped",
      }
    )
    self.assertEqual(cfg.retired_status, "dropped")
    self.assertEqual(
      sorted(cfg.statuses), ["done", "dropped", "open", "review", "reviewing", "started"]
    )

  def test_Config_RetiredDirEqualToDoneDir_IsRejected(self) -> None:
    with self.assertRaises(ConfigError):
      Config.from_dict(self.BASE | {"statuses": dict(Config().statuses), "retired_dir": "done"})

  def test_Config_ExistingProjectConfig_LoadsWithoutBeingEdited(self) -> None:
    """A tracking directory written before `remove` existed must still load."""
    with support.TempRepo() as repo:
      support.make_mini(repo)
      repo.run("init")
      path = repo.root / ".slicer/config.json"
      stored = json.loads(path.read_text())
      stored["statuses"].pop("retired", None)
      stored.pop("retired_status", None)
      stored.pop("retired_dir", None)
      path.write_text(json.dumps(stored, ensure_ascii=False, indent=2) + "\n")
      code, _, err = repo.run("migrate", "--from", "docs/slices")
      self.assertEqual(code, 0, err)
      self.assertEqual(repo.run("render")[0], 0)
      self.assertEqual(repo.run("check")[0], 0)
      # and the newly available status works without the config being edited
      self.assertEqual(repo.run("remove", "S02", "--reason", "obsolete")[0], 0)
      self.assertEqual(repo.state().index.require("S02").status, "retired")


if __name__ == "__main__":
  unittest.main()
