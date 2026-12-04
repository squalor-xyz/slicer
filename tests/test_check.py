"""`check` says when the only stale render is the roadmap a merge leaves behind.

A landing merges the index and leaves the roadmap render on the current branch's
bytes (the `slicer-generated` driver keeps one side), so the roadmap alone goes stale
until `render` runs. Only that exact shape gets the merge line and `roadmap_only`.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support

from slicer import check, queries, refs, render, sync, verify

MERGE_HINT = (
  "only the roadmap render is stale, as a merge leaves it; "
  "any slicer write regenerates it, or run slicer render"
)


class CheckTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "a thing")
    repo.run("promote", "S01")
    repo.run("render")
    return repo

  def _tamper(self, repo: support.TempRepo, *rels: str) -> None:
    for rel in rels:
      path = repo.root / ".slicer/render" / rel
      text = path.read_text(encoding="utf-8")
      path.write_text(text + "tampered\n", encoding="utf-8", newline="\n")

  def _age_format(self, repo: support.TempRepo, *rels: str) -> None:
    old = f"Render format: {render.RENDER_FORMAT}."
    for rel in rels:
      path = repo.root / ".slicer/render" / rel
      text = path.read_text(encoding="utf-8")
      self.assertIn(old, text.split("\n", 1)[0])
      path.write_text(text.replace(old, "Render format: 0.", 1), encoding="utf-8", newline="\n")

  def _json(self, repo: support.TempRepo) -> tuple[int, dict]:
    code, out, _ = repo.run("check", "--json")
    return code, json.loads(out)

  def test_Check_OnlyRoadmapStale_SaysMergeLeftIt(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: ROADMAP.md", out)
      self.assertIn("stale render: ROADMAP.html", out)
      self.assertEqual(out.count(MERGE_HINT), 1, out)

  def test_Check_SliceRenderAlsoStale_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "slices/S01.md")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: slices/S01.md", out)
      self.assertNotIn("only the roadmap render is stale", out)
      _, report = self._json(repo)
      self.assertEqual(report["stale_render_kind"], "mixed")

  def test_CheckJson_OnlyRoadmapStale_KindRoadmapOnly(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      code, report = self._json(repo)
      self.assertEqual(code, 1)
      self.assertFalse(report["ok"])
      self.assertEqual(report["stale_render"], ["ROADMAP.html", "ROADMAP.md"])
      self.assertEqual(report["stale_render_kind"], "roadmap_only")

  def test_Check_RenderedAgain_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      self.assertIn(MERGE_HINT, repo.run("check")[1])
      self.assertEqual(repo.run("render")[0], 0)
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertNotIn("only the roadmap render is stale", out)

  def test_CheckJson_RenderedAgain_NoStaleRenderKind(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      self.assertEqual(self._json(repo)[1]["stale_render_kind"], "roadmap_only")
      self.assertEqual(repo.run("render")[0], 0)
      code, report = self._json(repo)
      self.assertEqual(code, 0)
      self.assertNotIn("stale_render_kind", report)

  def test_Check_RoadmapStaleWithOrphan_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      repo.write(".slicer/render/slices/S99.md", render.banner("x") + "\n\nstale\n")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("orphan render: slices/S99.md", out)
      self.assertNotIn("only the roadmap render is stale", out)
      self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RoadmapStaleWithProblem_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      forced = verify.VerifyReport(findings=[verify.Finding("error", "S01", "forced problem")])
      with patch("slicer.verify.offline", return_value=forced):
        code, out, _ = repo.run("check")
        self.assertEqual(code, 1)
        self.assertIn("problem: S01: forced problem", out)
        self.assertNotIn("only the roadmap render is stale", out)
        self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RoadmapStaleWithStaleSync_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "ROADMAP.html")
      drift = [sync.SyncFinding("docs", "README.md", True, "line is stale")]
      with patch("slicer.sync.apply", return_value=drift):
        code, out, _ = repo.run("check")
        self.assertEqual(code, 1)
        self.assertIn("stale sync: README.md: line is stale", out)
        self.assertNotIn("only the roadmap render is stale", out)
        self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RelayRolesOnlyStale_NoMergeHint(self) -> None:
    with self.repo() as repo:
      repo.run("relay-roles", "init")
      self.assertEqual(repo.run("render")[0], 0)
      self._tamper(repo, "RELAY-ROLES.md")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: RELAY-ROLES.md", out)
      self.assertNotIn("only the roadmap render is stale", out)
      self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RoadmapMissing_NoMergeHint(self) -> None:
    with self.repo() as repo:
      (repo.root / ".slicer/render/ROADMAP.md").unlink()
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: ROADMAP.md: file is missing", out)
      self.assertNotIn("only the roadmap render is stale", out)
      self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RoadmapRendererFormat_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._age_format(repo, "ROADMAP.md", "ROADMAP.html")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: ROADMAP.md: rendered with render format 0", out)
      self.assertNotIn("only the roadmap render is stale", out)
      _, report = self._json(repo)
      self.assertEqual(report["stale_render"], ["ROADMAP.html", "ROADMAP.md"])
      self.assertEqual(report["stale_render_kind"], "mixed")

  def test_Check_RoadmapUnstamped_NoMergeHint(self) -> None:
    with self.repo() as repo:
      path = repo.root / ".slicer/render/ROADMAP.md"
      stamp = f" Render format: {render.RENDER_FORMAT}."
      text = path.read_text(encoding="utf-8")
      self.assertIn(stamp, text.split("\n", 1)[0])
      path.write_text(text.replace(stamp, "", 1), encoding="utf-8", newline="\n")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: ROADMAP.md: the header records no readable render format", out)
      self.assertNotIn("only the roadmap render is stale", out)
      self.assertEqual(self._json(repo)[1]["stale_render_kind"], "mixed")

  def test_Check_RoadmapMixedCauses_NoMergeHint(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md")
      (repo.root / ".slicer/render/ROADMAP.html").unlink()
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("stale render: ROADMAP.html: file is missing", out)
      self.assertIn("stale render: ROADMAP.md: content differs", out)
      self.assertNotIn("only the roadmap render is stale", out)
      _, report = self._json(repo)
      self.assertEqual(report["stale_render"], ["ROADMAP.html", "ROADMAP.md"])
      self.assertEqual(report["stale_render_kind"], "mixed")


  def test_CheckJson_OnlyOrphan_NoStaleRenderKind(self) -> None:
    with self.repo() as repo:
      repo.write(".slicer/render/slices/S99.md", render.banner("x") + "\n\nstale\n")
      code, out, _ = repo.run("check", "--json")
      report = json.loads(out)
      self.assertEqual(code, 1)
      self.assertEqual(report["stale_render"], [])
      self.assertEqual(report["orphan_render"], ["slices/S99.md"])
      self.assertNotIn("stale_render_kind", report)
      code, out, _ = repo.run("check")
      self.assertEqual(code, 1)
      self.assertIn("orphan render: slices/S99.md", out)
      self.assertNotIn("only the roadmap render is stale", out)

  def _last_line(self, repo: support.TempRepo) -> str:
    code, out, _ = repo.run("check")
    self.assertEqual(code, 1, out)
    return out.rstrip("\n").split("\n")[-1]

  def test_Check_OnlySliceRenderStale_LastLineNamesItAndOnlyRender(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "slices/S01.md")
      self.assertEqual(
        self._last_line(repo),
        "check failed: 1 stale render; run `slicer render`, then re-run",
      )

  def test_Check_TwoStaleRendersAndAnOrphan_LastLineCountsEach(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "ROADMAP.md", "slices/S01.md")
      repo.write(".slicer/render/slices/S99.md", render.banner("x") + "\n\nstale\n")
      self.assertEqual(
        self._last_line(repo),
        "check failed: 2 stale renders, 1 orphan render; run `slicer render`, then re-run",
      )

  def test_Check_StaleSyncOnly_LastLineNamesSync(self) -> None:
    with self.repo() as repo:
      drift = [sync.SyncFinding("docs", "README.md", True, "line is stale")]
      with patch("slicer.sync.apply", return_value=drift):
        self.assertEqual(
          self._last_line(repo),
          "check failed: 1 stale sync; run `slicer sync`, then re-run",
        )

  def test_Check_StaleRenderAndProblem_LastLineSaysFixTheProblems(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "slices/S01.md")
      forced = verify.VerifyReport(findings=[verify.Finding("error", "S01", "forced problem")])
      with patch("slicer.verify.offline", return_value=forced):
        self.assertEqual(
          self._last_line(repo),
          "check failed: 1 stale render, 1 problem; run `slicer render`, "
          "fix each problem line above, then re-run",
        )

  def test_Check_OnlyOrphan_ClosingLineRunsRender(self) -> None:
    with self.repo() as repo:
      repo.write(".slicer/render/slices/S99.md", render.banner("x") + "\n\nstale\n")
      self.assertEqual(
        self._last_line(repo),
        "check failed: 1 orphan render; run `slicer render`, then re-run",
      )

  def test_Check_StaleRenderAndTwoStaleSyncs_ClosingLineRunsBoth(self) -> None:
    with self.repo() as repo:
      self._tamper(repo, "slices/S01.md")
      drift = [
        sync.SyncFinding("docs", "README.md", True, "line is stale"),
        sync.SyncFinding("docs", "CHANGES.md", True, "line is stale"),
      ]
      with patch("slicer.sync.apply", return_value=drift):
        self.assertEqual(
          self._last_line(repo),
          "check failed: 1 stale render, 2 stale syncs; "
          "run `slicer render` and `slicer sync`, then re-run",
        )

  def test_CheckJson_StaleSliceRender_PayloadUnchanged(self) -> None:
    # Passes on the base by design: s496 changes only the text closing line.
    with self.repo() as repo:
      self._tamper(repo, "slices/S01.md")
      code, report = self._json(repo)
      self.assertEqual(code, 1)
      detail = "content differs from state at the same render format; run `slicer render`"
      self.assertEqual(list(report), [
        "ok", "stale_render", "stale_render_details", "stale_render_kind",
        "orphan_render", "stale_sync", "problems", "warnings",
      ])
      self.assertEqual({k: v for k, v in report.items() if k != "warnings"}, {
        "ok": False,
        "stale_render": ["slices/S01.md"],
        "stale_render_details": [{"file": "slices/S01.md", "cause": "content", "detail": detail}],
        "stale_render_kind": "mixed",
        "orphan_render": [],
        "stale_sync": [],
        "problems": [],
      })
      self.assertNotIn("check failed", json.dumps(report))


class VagueAcceptanceTests(unittest.TestCase):
  """A Check with no command or `[HUMAN CHECK]`, or Failing tests with no backticked test, warns."""

  CHECK_LINE = (
    "S02 / Check: no command or [HUMAN CHECK] line; say how to tell the slice is done"
  )
  TESTS_LINE = "S02 / Failing tests: no backticked test name"

  def _fresh(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "a thing")
    repo.run("add", "another thing")
    return repo

  def _promote(self, repo: support.TempRepo, item_id: str, **sections: str) -> None:
    # Fill the required sections a case leaves out, so only the vague line under test warns.
    sections.setdefault("Implement", "Do the thing.")
    sections.setdefault("Check", "- `true` exits 0.")
    body = "".join(f"### {name.replace('_', ' ')}\n{text}\n\n" for name, text in sections.items())
    repo.write("draft.md", f"## a thing\n\n{body}")
    code, _, err = repo.run("promote", item_id, "--file", str(repo.root / "draft.md"), "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_check_warns_on_a_check_section_with_no_command_or_human_check(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S02", Check="- Tests pass.")
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertIn(f"warn: {self.CHECK_LINE}", out)
      self.assertEqual(self._warnings(repo), [self.CHECK_LINE])

  def test_check_accepts_a_backticked_command_or_a_human_check(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Check="- Tests pass: `python3 -m unittest discover -s tests -t tests` exits 0.",
      )
      self._promote(repo, "S02", Check="- [HUMAN CHECK] Open the page and see the table.")
      self.assertEqual(self._warnings(repo), [])

  def test_check_warns_on_failing_tests_with_no_backticked_test(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S02", Failing_tests="- add tests for the new flag")
      self.assertEqual(self._warnings(repo), [self.TESTS_LINE])
      self._promote_again(repo, "S02", "- `test_new_flag`: fails first, no flag.")
      self.assertEqual(self._warnings(repo), [])

  def _promote_again(self, repo: support.TempRepo, item_id: str, text: str) -> None:
    repo.write("note.md", text)
    code, _, err = repo.run(
      "edit", item_id, "--section", "Failing tests", "--file", str(repo.root / "note.md"),
      "--render",
    )
    self.assertEqual(code, 0, err)

  def test_check_accepts_a_check_that_is_a_fenced_command_block(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S02",
        Check="```sh\npython3 -m unittest discover -s tests -t tests\n```",
      )
      self.assertEqual(self._warnings(repo), [])

  def test_check_warns_on_prose_plus_an_empty_fence(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S02", Check="- Tests pass.\n\n```sh\n```")
      self.assertEqual(self._warnings(repo), [self.CHECK_LINE])

  def test_check_skips_done_retired_and_slices_without_the_section(self) -> None:
    with self._fresh() as repo:
      repo.run("add", "third thing")
      repo.run("add", "fourth thing")
      self._promote(repo, "S01", Check="- Works.", Failing_tests="- prose only")
      self._promote(repo, "S02", Check="- Works.", Failing_tests="- prose only")
      self._promote(repo, "S03", Why="Because.")
      for item_id, status in (("S01", "done"), ("S02", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [])
      # A slice whose sections lack the headings altogether: promote always writes every
      # configured section, so drop them in memory.
      self._promote(repo, "S04", Check="- Works.", Failing_tests="- prose only")
      state = repo.state()
      self.assertEqual(len(check.vague_acceptance(state, "S04")), 2)
      sl = state.slices["S04"]
      sl.sections = [s for s in sl.sections if s.heading not in ("Check", "Failing tests")]
      self.assertEqual(check.vague_acceptance(state, "S04"), [])

  def test_Queries_PlaceholderSections_AgreesWithVagueAcceptance(self) -> None:
    bodies = {
      "backticked": ("- `test_new_flag`: fails first.", False),
      "prose only": ("Written after Q1 and Q2.", True),
      "fenced only": ("```\ntest_new_flag\n```", True),
      "empty": ("  \n", False),
    }
    with self._fresh() as repo:
      self._promote(repo, "S01", Check="- Works.")
      state = repo.state()
      sl = state.slices["S01"]
      section = sl.section("Failing tests")
      for name, (body, expected) in bodies.items():
        with self.subTest(body=name):
          section.body = body
          flagged = "S01 / Failing tests: no backticked test name" in check.vague_acceptance(state, "S01")
          self.assertEqual("Failing tests" in queries.placeholder_sections(sl), expected)
          self.assertEqual(flagged, expected)
      sl.sections = [s for s in sl.sections if s.heading != "Failing tests"]
      self.assertEqual(queries.placeholder_sections(sl), [])


class CheckLineTargetsTests(unittest.TestCase):
  """A live slice's Check line naming a missing path, or a test no file holds, warns (s479)."""

  # Every no-warning case also carries this line, so a test that sees no warning at all
  # (the check not running) fails rather than passes.
  CONTROL = "- `cat ./nowhere/x.txt` exits 0."

  @staticmethod
  def path_line(item_id: str, word: str, command: str, files: str = "Files") -> str:
    tail = f", or name it in {files} if the slice creates it" if files else ""
    return (
      f"{item_id} / Check: {word} does not exist in the tree (in `{command}`); "
      f"fix the path{tail}"
    )

  @staticmethod
  def name_line(item_id: str, piece: str, flag: str, command: str) -> str:
    return (
      f"{item_id} / Check: no file in the tree holds {piece} for {flag} (in `{command}`); "
      "a runner that matches no test exits 0, so fix the name or name the test in Failing tests"
    )

  def control(self, item_id: str = "S01") -> str:
    return self.path_line(item_id, "./nowhere/x.txt", "cat ./nowhere/x.txt")

  def _fresh(self, count: int = 1) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("config", "files_section", "Files")
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
    repo.write("internal/engine/x.go", "package engine\n")
    repo.write("internal/cli/x_test.go", "package cli\n\nfunc TestOther(t *testing.T) {}\n")
    return repo

  def _draft(self, repo: support.TempRepo, check: str, **sections: str) -> str:
    sections.setdefault("Implement", "Do the thing.")
    sections["Check"] = check
    body = "".join(f"### {name.replace('_', ' ')}\n{text}\n\n" for name, text in sections.items())
    # Outside the walk: the draft holds the Check text, which the tree must not.
    return str(repo.write(".drafts/draft.md", f"## a thing\n\n{body}"))

  def _promote(self, repo: support.TempRepo, item_id: str, check: str, **sections: str) -> None:
    draft = self._draft(repo, check, **sections)
    code, _, err = repo.run("promote", item_id, "--file", draft, "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_CheckLineTargets_MissingDotSlashPath_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "- `gofmt -l ./engine` prints nothing.")
      line = self.path_line("S01", "./engine", "gofmt -l ./engine")
      self.assertEqual(self._warnings(repo), [line])
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertIn(f"warn: {line}\n", out)

  def test_CheckLineTargets_ExistingPathAndRecursivePattern_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- `gofmt -l ./internal/engine` prints nothing.",
        "- `go test ./internal/engine/...` passes.",
        "- `go test ./...` passes.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_PathNamedInFilesSection_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- `go run ./cmd/newtool/main.go` prints the help.",
        "- `go vet ./cmd/newtool` prints nothing.",
        "- `cat ./pkg/new/a.txt` prints the fixture.",
        self.CONTROL,
      ]), Files="- `cmd/newtool/main.go`: the new tool.\n- `pkg/new/`: its fixtures.")
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_FlagsUrlsGlobsRedirectsAbsolutePaths_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- `curl -s https://example.com/a/b.json` answers.",
        "- `ls '*.md'` lists them.",
        "- `tool --out=build/x.json` writes it.",
        "- `tool -obuild/x.json` writes it.",
        "- `tool > build/out.txt` writes it.",
        "- `cat /abs/x.py` prints it.",
        "- `cat ../sibling/x.py` prints it.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_FencedCommandLine_Checked(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "Run:\n\n```sh\n  gofmt -l ./engine\n```")
      self.assertEqual(
        self._warnings(repo), [self.path_line("S01", "./engine", "gofmt -l ./engine")],
      )

  def test_CheckLineTargets_AfterLandLine_NotChecked(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- [AFTER LAND] `gofmt -l ./engine` prints nothing on main.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_RunNameNoFileHolds_Warns(self) -> None:
    with self._fresh() as repo:
      command = "go test -run TestMissing ./internal/cli"
      self._promote(repo, "S01", f"- `{command}` passes.")
      self.assertEqual(
        self._warnings(repo), [self.name_line("S01", "TestMissing", "-run", command)],
      )

  def test_CheckLineTargets_TestNameInTreeOrFailingTests_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- `go test -run '^TestOther$' ./internal/cli` passes.",
        "- `go test -run=TestOther ./internal/cli` passes.",
        "- `python3 -m unittest -k '*TestOther*'` passes.",
        "- `go test -run TestNew ./internal/cli` passes.",
        self.CONTROL,
      ]), Failing_tests="- `TestNew`: fails first.")
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_RegexOrSpacedPattern_NotJudged(self) -> None:
    with self._fresh() as repo:
      repo.write("file.txt", "b 2\na 1\n")
      self._promote(repo, "S01", "\n".join([
        "- `go test -run 'Test(A|B)' ./internal/cli` passes.",
        "- `pytest -k 'a and not b'` passes.",
        "- `sort -k 2 file.txt` sorts it.",
        "- `go test -run __ ./internal/cli` passes.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_AlternativesAndSubtests_EachNameJudged(self) -> None:
    with self._fresh() as repo:
      command = "go test -run 'TestOther|TestGone/case' ./internal/cli"
      self._promote(repo, "S01", f"- `{command}` passes.")
      self.assertEqual(
        self._warnings(repo), [self.name_line("S01", "TestGone", "-run", command)],
      )

  def test_CheckLineTargets_FilterForms_EachJudged(self) -> None:
    commands = [
      "go test -run=TestGone ./internal/cli",
      "go test -run '^TestFour$' ./internal/cli",
      "python3 -m unittest -k '*GoneThree*'",
      "pytest -k=gone_too",
    ]
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join(f"- `{command}` passes." for command in commands))
      self.assertEqual(self._warnings(repo), [
        self.name_line("S01", "TestGone", "-run", commands[0]),
        self.name_line("S01", "TestFour", "-run", commands[1]),
        self.name_line("S01", "GoneThree", "-k", commands[2]),
        self.name_line("S01", "gone_too", "-k", commands[3]),
      ])

  def test_CheckLineTargets_PathResolvingOutsideRoot_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "- `ls internal/../../` lists the parent.")
      self.assertEqual(
        self._warnings(repo), [self.path_line("S01", "internal/../../", "ls internal/../../")],
      )

  def test_CheckLineTargets_DoneAndRetired_Skipped(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._promote(repo, item_id, "- `gofmt -l ./engine` prints nothing.")
      for item_id, status in (("S01", "done"), ("S02", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(
        self._warnings(repo), [self.path_line("S03", "./engine", "gofmt -l ./engine")],
      )

  def test_CheckLineTargets_NoFilesSectionConfigured_EndsAtFixThePath(self) -> None:
    with self._fresh() as repo:
      repo.run("config", "files_section", "")
      self._promote(repo, "S01", "- `gofmt -l ./engine` prints nothing.")
      self.assertEqual(
        self._warnings(repo), [self.path_line("S01", "./engine", "gofmt -l ./engine", files="")],
      )

  def test_CheckLineTargets_ItemsInIndexOrder_WordsInOrderOncePerItem(self) -> None:
    with self._fresh(2) as repo:
      self._promote(repo, "S02", "- `cat ./b/x.txt` prints it.")
      self._promote(repo, "S01", "\n".join([
        "- `go test -run TestGone ./gone/a` passes.",
        "- `ls ./gone/a && go test -run TestGone ./gone/b` passes.",
      ]))
      first = "go test -run TestGone ./gone/a"
      second = "ls ./gone/a && go test -run TestGone ./gone/b"
      self.assertEqual(self._warnings(repo), [
        self.name_line("S01", "TestGone", "-run", first),
        self.path_line("S01", "./gone/a", first),
        self.path_line("S01", "./gone/b", second),
        self.path_line("S02", "./b/x.txt", "cat ./b/x.txt"),
      ])

  def test_CheckLineTargets_UnbalancedQuotes_Skipped(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join(["- `cat ./engine 'oops` prints it.", self.CONTROL]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineTargets_TreeWalk_OncePerCallAndOnlyWhenNeeded(self) -> None:
    with self._fresh(2) as repo:
      self._promote(repo, "S01", "- `go test -run TestNew ./internal/cli` passes.",
                    Failing_tests="- `TestNew`: fails first.")
      self._promote(repo, "S02", "- `go test -run TestNew ./internal/cli` passes.",
                    Failing_tests="- `TestNew`: fails first.")
      state = repo.state()
      ids = [item.id for item in state.index.items]
      with patch("slicer.refs.walk_files", wraps=refs.walk_files) as walk:
        self.assertEqual(check.check_line_targets(state, ids), [])
        self.assertEqual(walk.call_count, 0)
        for item_id in ids:
          state.slices[item_id].section("Failing tests").body = "- prose"
        self.assertEqual(check.check_line_targets(state, ids), [
          self.name_line(item_id, "TestNew", "-run", "go test -run TestNew ./internal/cli")
          for item_id in ids
        ])
        self.assertEqual(walk.call_count, 1)

  def test_Promote_MissingCheckPath_PrintsWarningJsonUnchanged(self) -> None:
    with self._fresh(2) as repo:
      line = self.path_line("S01", "./engine", "gofmt -l ./engine")
      draft = self._draft(repo, "- `gofmt -l ./engine` prints nothing.")
      code, out, err = repo.run("promote", "S01", "--file", draft)
      self.assertEqual(code, 0, err)
      self.assertEqual(out.rstrip("\n").split("\n")[-1], f"warn: {line}")
      code, out, err = repo.run("promote", "S02", "--file", draft, "--json")
      self.assertEqual(code, 0, err)
      self.assertNotIn("warn:", out)
      payload = json.loads(out)
      self.assertEqual(payload, repo.state().slices["S02"].to_dict())

  def _assert_render_warn_order(self, *flags: str) -> None:
    with self._fresh() as repo:
      line = self.path_line("S01", "./engine", "gofmt -l ./engine")
      draft = self._draft(repo, "- `gofmt -l ./engine` prints nothing.")
      code, out, err = repo.run("promote", "S01", "--file", draft, *flags)
      self.assertEqual(code, 0, err)
      lines = out.rstrip("\n").split("\n")
      self.assertEqual(len(lines), 3, out)
      self.assertTrue(lines[0].startswith("promoted S01 -> "), out)
      self.assertRegex(lines[1], r"^rendered \d+ file\(s\)$")
      self.assertEqual(lines[2], f"warn: {line}")

  def test_Promote_RenderWithWarnings_WarnLinesEndTheOutput(self) -> None:
    self._assert_render_warn_order("--render")

  def test_Promote_RenderStrictWithWarnings_WarnLinesEndTheOutput(self) -> None:
    self._assert_render_warn_order("--render", "--strict")

  def test_Promote_RenderFailsAfterSave_StillPrintsWarnLines(self) -> None:
    from slicer.errors import StateError

    with self._fresh() as repo:
      line = self.path_line("S01", "./engine", "gofmt -l ./engine")
      draft = self._draft(repo, "- `gofmt -l ./engine` prints nothing.")
      with patch("slicer.cli_common._render_after_mutation", side_effect=StateError("boom")):
        code, out, err = repo.run("promote", "S01", "--file", draft, "--render")
      self.assertEqual(code, 1, err)
      self.assertIn("saved, but render failed", err)
      self.assertEqual(out.rstrip("\n").split("\n")[-1], f"warn: {line}")

  def _wrapped_held_output(self, code: int, no_change: bool) -> str:
    import argparse
    import io
    from contextlib import redirect_stdout

    from slicer import cli_common

    def handler(args: argparse.Namespace) -> int:
      print("refused")
      cli_common._write_last(args, "warn: held")
      args._no_change = no_change
      return code

    args = argparse.Namespace(command="promote", render=True, strict=False, check=False,
                              dry_run=False, json=False)
    out = io.StringIO()
    with redirect_stdout(out):
      self.assertEqual(cli_common._mutating(handler)(args), code)
    return out.getvalue()

  def test_RenderWrapper_HandlerReturnsNonOk_PrintsHeldLines(self) -> None:
    self.assertEqual(self._wrapped_held_output(2, False), "refused\nwarn: held\n")

  def test_RenderWrapper_HandlerSetsNoChange_PrintsHeldLines(self) -> None:
    self.assertEqual(self._wrapped_held_output(0, True), "refused\nwarn: held\n")


class CheckLineCommandsTests(unittest.TestCase):
  """A live slice's Check span or code line starting with a key, flag or file name warns (s528).

  Every test runs with PATH set to an empty temporary bin directory, so no command on
  the host decides the result.
  """

  # Every no-warning case also carries this line, so a test that sees no warning at all
  # (the check not running) fails rather than passes.
  CONTROL = "- `--control` is accepted."

  @staticmethod
  def line(item_id: str, word: str, command: str) -> str:
    return (
      f"{item_id} / Check: {word} is not a command (in `{command}`); each backticked span "
      "and code line in Check is run as a command, so write keys, flags and file names in "
      "plain words"
    )

  def control(self, item_id: str = "S01") -> str:
    return self.line(item_id, "--control", "--control")

  def setUp(self) -> None:
    self.bin = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.enterContext(patch.dict(os.environ, {"PATH": str(self.bin)}))

  @staticmethod
  def _executable(directory: Path, name: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)

  def _fresh(self, count: int = 1) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
    return repo

  def _draft(self, repo: support.TempRepo, check: str) -> str:
    body = f"### Implement\nDo the thing.\n\n### Check\n{check}\n\n"
    return str(repo.write(".drafts/draft.md", f"## a thing\n\n{body}"))

  def _promote(self, repo: support.TempRepo, item_id: str, check: str) -> None:
    code, _, err = repo.run("promote", item_id, "--file", self._draft(repo, check), "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_CheckLineCommands_KeyFlagFileAndPlaceholderSpans_Warn(self) -> None:
    with self._fresh() as repo:
      repo.write("README.md", "# readme\n")
      self._promote(repo, "S01", "\n".join([
        "- `ready_reason` is set.",
        "- Pass `--json`.",
        "- `README.md` names it.",
        "- `TMPDIR` holds it.",
        '- `"ready_reason": "x"` is printed.',
        "- `...` follows.",
      ]))
      expected = [
        self.line("S01", "ready_reason", "ready_reason"),
        self.line("S01", "--json", "--json"),
        self.line("S01", "README.md", "README.md"),
        self.line("S01", "TMPDIR", "TMPDIR"),
        self.line("S01", "ready_reason:", '"ready_reason": "x"'),
        self.line("S01", "...", "..."),
      ]
      self.assertEqual(self._warnings(repo), expected)
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertIn(f"warn: {expected[0]}\n", out)

  def test_CheckLineCommands_RealCommandLines_NoWarning(self) -> None:
    with self._fresh() as repo:
      repo.write("run.sh", "#!/bin/sh\n")
      repo.write("x", "")
      repo.write("sub/Makefile", "all:\n")
      repo.write("x.c", "int main(void) { return 0; }\n")
      self._promote(repo, "S01", "\n".join([
        "- `g++ -o x x.c` builds it.",
        "- `clang-format --dry-run x.c` prints nothing.",
        "- `git diff --check` prints nothing.",
        "- `PYTHONPATH=src python3 -m slicer check` exits 0.",
        "- `python3.12 -m unittest` passes.",
        "- `./run.sh` exits 0.",
        "- `slicer show S01 --json | jq .fields` prints them.",
        "- `[ -f x ]` exits 0.",
        "- `cd sub && make` builds it.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineCommands_EachChainedCommandJudged(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "- `git status && --json` prints it.\n- `--json` again.")
      self.assertEqual(
        self._warnings(repo), [self.line("S01", "--json", "git status && --json")],
      )

  def test_CheckLineCommands_ShapeFlaggedWordOnPath_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._executable(self.bin, "pg_dump")
      self._executable(self.bin, "--version")
      self._promote(repo, "S01", "- `pg_dump -l` lists it.\n- `--version` prints it.")
      dash = self.line("S01", "--version", "--version")
      self.assertEqual(self._warnings(repo), [dash])
      empty = self.enterContext(tempfile.TemporaryDirectory())
      with patch.dict(os.environ, {"PATH": empty}):
        self.assertEqual(
          self._warnings(repo), [self.line("S01", "pg_dump", "pg_dump -l"), dash],
        )

  def test_CheckLineCommands_HumanCheckAndAfterLandLines_Checked(self) -> None:
    with self._fresh(2) as repo:
      self._promote(repo, "S01", "- [HUMAN CHECK] Run `--version` and read it.")
      self._promote(repo, "S02", "- [AFTER LAND] `--version` prints the new number.")
      self.assertEqual(self._warnings(repo), [
        self.line("S01", "--version", "--version"),
        self.line("S02", "--version", "--version"),
      ])

  def test_CheckLineCommands_FencedLines_CheckedCommentsSkipped(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "Run:\n\n```sh\n  ready_reason\n  # ready_reason: a note\n\n```")
      self.assertEqual(self._warnings(repo), [self.line("S01", "ready_reason", "ready_reason")])

  def test_CheckLineCommands_OnlyAssignmentsOrUnbalancedQuotes_NotJudged(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        "- `FOO=1` is set.",
        "- `cat 'oops` prints it.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineCommands_DoneAndRetired_Skipped(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._promote(repo, item_id, "- `--json` is set.")
      for item_id, status in (("S01", "done"), ("S02", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [self.line("S03", "--json", "--json")])

  def test_Promote_NonCommandSpan_PrintsWarningJsonUnchanged(self) -> None:
    with self._fresh(2) as repo:
      draft = self._draft(repo, "- `--json` is set.")
      code, out, err = repo.run("promote", "S01", "--file", draft)
      self.assertEqual(code, 0, err)
      self.assertEqual(
        out.rstrip("\n").split("\n")[-1], f"warn: {self.line('S01', '--json', '--json')}",
      )
      code, out, err = repo.run("promote", "S02", "--file", draft, "--json")
      self.assertEqual(code, 0, err)
      self.assertNotIn("warn:", out)
      self.assertEqual(json.loads(out), repo.state().slices["S02"].to_dict())


class CheckLineCountsTests(unittest.TestCase):
  """A live slice's Check line stating how many tests a unittest `-k` runs is counted (s524)."""

  SUITE = "python3 -m unittest discover -s tests -t tests"
  # Every no-warning case also carries this line, so a test that sees no warning at all
  # (the check not running) fails rather than passes.
  CONTROL_COMMAND = f"{SUITE} -k '*LastLine*'"
  CONTROL = f"- `{CONTROL_COMMAND}` exits 0 and runs 2 tests."

  @staticmethod
  def line(item_id: str, patterns: str, n: int, e: int, f: int, c: int, command: str) -> str:
    return (
      f"{item_id} / Check: -k {patterns} selects {n} tests ({e} in the tree, {f} more named "
      f"in Failing tests), not the {c} this line states (in `{command}`); fix the count or "
      "the pattern"
    )

  def control(self, item_id: str = "S01") -> str:
    return self.line(item_id, "*LastLine*", 3, 3, 0, 2, self.CONTROL_COMMAND)

  def _fresh(self, count: int = 1) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
    case = "import unittest\n\n\nclass {0}(unittest.TestCase):\n{1}"
    method = "  def {0}(self):\n    pass\n\n"
    repo.write("tests/test_one.py", case.format("OneTests", "".join(
      method.format(name) for name in ("test_LastLine_a", "test_LastLine_b", "test_other")
    )))
    repo.write("tests/test_two.py", case.format("TwoTests", "".join(
      method.format(name) for name in ("test_LastLine_c", "test_Fresh_old")
    )))
    return repo

  def _draft(self, repo: support.TempRepo, check: str, failing: str = "") -> str:
    failing = failing or "- `test_unrelated_new`: fails first."
    body = f"### Implement\nDo the thing.\n\n### Failing tests\n{failing}\n\n### Check\n{check}\n\n"
    return str(repo.write(".drafts/draft.md", f"## a thing\n\n{body}"))

  def _promote(self, repo: support.TempRepo, item_id: str, check: str, failing: str = "") -> None:
    code, _, err = repo.run("promote", item_id, "--file", self._draft(repo, check, failing), "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_CheckLineCounts_StatedCountBelowMatches_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", self.CONTROL)
      self.assertEqual(self._warnings(repo), [self.control()])
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertIn(f"warn: {self.control()}\n", out)

  def test_CheckLineCounts_StatedCountAboveMatches_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", f"- `{self.CONTROL_COMMAND}` runs 5 tests.")
      self.assertEqual(
        self._warnings(repo), [self.line("S01", "*LastLine*", 3, 3, 0, 5, self.CONTROL_COMMAND)],
      )

  def test_CheckLineCounts_CountEqualsMatches_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        f"- `{self.CONTROL_COMMAND}` runs 3 tests.",
        f"- `{self.CONTROL_COMMAND}` ran 3 tests in all.",
        f"- `{self.SUITE} -k LastLine_c` passes and Runs 1 test.",
        self.CONTROL,
      ]))
      self.assertEqual(self._warnings(repo), [self.control()])

  def test_CheckLineCounts_FailingTestsNamesAdd_NoWarning(self) -> None:
    command = f"{self.SUITE} -k '*Fresh*'"
    failing = "\n".join([
      "- `test_Fresh_new`: fails first.",
      "- `NewTests.test_Fresh_other`: fails first.",
      "- `test_unrelated_new`: matches nothing.",
      "- `test_Fresh_old`: already in the tree.",
    ])
    with self._fresh() as repo:
      self._promote(repo, "S01", "\n".join([
        f"- `{command}` runs 3 tests.",
        f"- `{command}` runs 1 test.",
      ]), failing)
      self.assertEqual(self._warnings(repo), [self.line("S01", "*Fresh*", 3, 1, 2, 1, command)])

  def test_CheckLineCounts_SeveralKPatterns_Union(self) -> None:
    command = f"{self.SUITE} -k '*LastLine*' -k '*_b'"
    with self._fresh() as repo:
      self._promote(repo, "S01", f"- `{command}` runs 3 tests.\n- `{command}` runs 4 tests.")
      self.assertEqual(
        self._warnings(repo), [self.line("S01", "*LastLine* -k *_b", 3, 3, 0, 4, command)],
      )

  def test_CheckLineCounts_StartTopAndPatternOptions_Honoured(self) -> None:
    with self._fresh() as repo:
      repo.write("tests/unit/__init__.py", "")
      repo.write("tests/unit/test_u.py", (
        "import unittest\n\n\nclass UTests(unittest.TestCase):\n"
        "  def test_Opt_u(self):\n    pass\n"
      ))
      repo.write("tests/check_p.py", (
        "import unittest\n\n\nclass PTests(unittest.TestCase):\n"
        "  def test_Opt_p(self):\n    pass\n"
      ))
      wrong = "python3 -m unittest discover -s tests/unit -t tests -k 'test_u.*'"
      self._promote(repo, "S01", "\n".join([
        f"- `{self.SUITE} -k '*Opt*'` runs 1 test.",
        "- `python3 -m unittest discover -s tests/unit -t tests -k 'unit.test_u.*'` runs 1 test.",
        "- `python3 -m unittest discover -s tests/unit -k 'test_u.*'` runs 1 test.",
        f"- `{self.SUITE} -p 'check_*.py' -k '*Opt*'` runs 1 test.",
        f"- `{self.SUITE} --pattern 'check_*.py' -v -k '*.PTests.*'` runs 1 test.",
        f"- `{wrong}` runs 1 test.",
      ]))
      self.assertEqual(self._warnings(repo), [self.line("S01", "test_u.*", 0, 0, 0, 1, wrong)])

  def test_CheckLineCounts_UnjudgedLines_NoWarning(self) -> None:
    pattern = "-k '*LastLine*'"
    with self._fresh() as repo:
      repo.write("suite/test_l.py", (
        "import unittest\n\n\ndef load_tests(loader, tests, pattern):\n  return tests\n\n\n"
        "class LTests(unittest.TestCase):\n  def test_LastLine_l(self):\n    pass\n"
      ))
      self._promote(repo, "S01", "\n".join([
        "- `pytest -k LastLine` runs 2 tests.",
        "- `go test -run LastLine ./tests` runs 2 tests.",
        f"- `python3 -m unittest test_one {pattern}` runs 2 tests.",
        f"- `python3 -m unittest -s tests {pattern}` runs 2 tests.",
        f"- `python3 -m unittest discover -s=tests {pattern}` runs 2 tests.",
        f"- `python3 -m unittest discover -s tests -x {pattern}` runs 2 tests.",
        f"- `python3 -m unittest discover tests {pattern}` runs 2 tests.",
        "- `python3 -m unittest discover -s tests` runs 2 tests.",
        f"- `{self.SUITE} {pattern}` and `git diff --check` run 2 tests.",
        f"- `{self.SUITE} {pattern}` runs 2 tests, then runs 4 tests.",
        f"- [AFTER LAND] `{self.SUITE} {pattern}` runs 2 tests.",
        f"- `{self.SUITE} {pattern}` passes.",
        f"- `python3 -m unittest discover -s suite {pattern}` runs 2 tests.",
        f"- `python3 -m unittest discover -s ../x {pattern}` runs 2 tests.",
        "",
        "```sh",
        f"- `{self.SUITE} {pattern}` runs 2 tests.",
        "```",
        "",
        self.CONTROL,
      ]))
      warnings = [warning for warning in self._warnings(repo) if " selects " in warning]
      self.assertEqual(warnings, [self.control()])

  def test_CheckLineCounts_DoneAndRetired_Skipped(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._promote(repo, item_id, self.CONTROL)
      for item_id, status in (("S01", "done"), ("S02", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [self.control("S03")])

  def test_CheckLineCounts_ScanOncePerCall(self) -> None:
    from slicer import unittest_scan

    with self._fresh(3) as repo:
      self._promote(repo, "S01", self.CONTROL)
      self._promote(repo, "S02", "- `python3 -m unittest discover -s tests -k '*LastLine*'` runs 2 tests.")
      self._promote(repo, "S03", f"- `{self.CONTROL_COMMAND}` passes.")
      state = repo.state()
      with patch("slicer.unittest_scan.test_ids", wraps=unittest_scan.test_ids) as scan:
        self.assertEqual(check.check_line_counts(state, ["S03"]), [])
        self.assertEqual(scan.call_count, 0)
        self.assertEqual(check.check_line_counts(state, ["S01", "S02"]), [
          self.control("S01"),
          self.line("S02", "*LastLine*", 3, 3, 0, 2,
                    "python3 -m unittest discover -s tests -k '*LastLine*'"),
        ])
        self.assertEqual(scan.call_count, 1)

  def test_Promote_TestCountMismatch_PrintsWarningJsonUnchanged(self) -> None:
    with self._fresh(2) as repo:
      draft = self._draft(repo, self.CONTROL)
      code, out, err = repo.run("promote", "S01", "--file", draft)
      self.assertEqual(code, 0, err)
      self.assertEqual(out.rstrip("\n").split("\n")[-1], f"warn: {self.control()}")
      code, out, err = repo.run("promote", "S02", "--file", draft, "--json")
      self.assertEqual(code, 0, err)
      self.assertNotIn("warn:", out)
      self.assertEqual(json.loads(out), repo.state().slices["S02"].to_dict())


class ChangelogSpecWarningTests(unittest.TestCase):
  """A live spec that sends the implementer to the changelog file the wrong way warns (s514)."""

  @staticmethod
  def lead_line(item_id: str, heading: str, path: str = "CHANGELOG.md",
                entries: str = "landed-changed") -> str:
    return (
      f"{item_id} / {heading}: a line starts with {path} as a file to edit; this project "
      f"writes changelog entries one file per slice, so name {entries}/{item_id}.md "
      f"(written by slicer changelog add {item_id}) instead"
    )

  @staticmethod
  def dir_line(item_id: str, path: str, entries: str = "landed-changed") -> str:
    return (
      f"{item_id} / Files: {path} is not the changelog entries directory; entries live in "
      f"{entries}/, so name {entries}/{item_id}.md"
    )

  @staticmethod
  def double_line(item_id: str, heading: str) -> str:
    return (
      f"{item_id} / {heading}: the slicer changelog add {item_id} text is double-quoted, "
      "which the shell expands; single-quote it with no apostrophe inside"
    )

  @staticmethod
  def apostrophe_line(item_id: str, heading: str) -> str:
    return (
      f"{item_id} / {heading}: the slicer changelog add {item_id} text holds an apostrophe, "
      "which ends the single-quoted string early; reword it without one"
    )

  @staticmethod
  def every_shape(item_id: str) -> dict[str, str]:
    """Each kind once, written out of kind order inside a section."""
    return {
      "Why": f"Run slicer changelog add {item_id} --text 'it's here' after.",
      "Files": f"- `changelog/{item_id}.md`: the entry.\n- `CHANGELOG.md`: one bullet.",
      "Implement": "\n".join([
        f"1. `slicer changelog add {item_id} --text 'show's it'`",
        f"2. `slicer changelog add {item_id} --text \"it works\"`",
        "3. CHANGELOG.md: one bullet under Unreleased.",
      ]),
    }

  def every_line(self, item_id: str) -> list[str]:
    return [
      self.apostrophe_line(item_id, "Why"),
      self.lead_line(item_id, "Files"),
      self.dir_line(item_id, f"changelog/{item_id}.md"),
      self.lead_line(item_id, "Implement"),
      self.double_line(item_id, "Implement"),
      self.apostrophe_line(item_id, "Implement"),
    ]

  def _fresh(self, count: int = 1, changelog: str = "CHANGELOG.md") -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("config", "files_section", "Files")
    repo.write(changelog, "# Changelog\n\n## [Unreleased]\n")
    code, _, err = repo.run("config", "changelog_path", changelog)
    self.assertEqual(code, 0, err)
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
    return repo

  def _draft(self, repo: support.TempRepo, **sections: str) -> str:
    sections.setdefault("Implement", "Do the thing.")
    sections["Check"] = "- `true` passes."
    body = "".join(f"### {name.replace('_', ' ')}\n{text}\n\n" for name, text in sections.items())
    return str(repo.write(".drafts/draft.md", f"## a thing\n\n{body}"))

  def _promote(self, repo: support.TempRepo, item_id: str, **sections: str) -> None:
    draft = self._draft(repo, **sections)
    code, _, err = repo.run("promote", item_id, "--file", draft, "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_ChangelogSpec_FilesLeadsWithChangelogPath_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", Files="- `src/x.py`: the code.\n- `CHANGELOG.md`: one bullet.")
      line = self.lead_line("S01", "Files")
      self.assertEqual(self._warnings(repo), [line])
      code, out, _ = repo.run("check")
      self.assertEqual(code, 0, out)
      self.assertIn(f"warn: {line}\n", out)

  def test_ChangelogSpec_ImplementStepLeadsWithChangelogPath_Warns(self) -> None:
    with self._fresh(3) as repo:
      self._promote(repo, "S01", Implement="1. Write the code.\n2. CHANGELOG.md: one bullet.")
      self._promote(repo, "S02", Implement="3) **CHANGELOG.md**: one bullet under Unreleased.")
      self._promote(repo, "S03", Implement="* **`./CHANGELOG.md`** — one bullet.")
      self.assertEqual(self._warnings(repo), [
        self.lead_line(item_id, "Implement") for item_id in ("S01", "S02", "S03")
      ])

  def test_ChangelogSpec_ChangelogPathMidLine_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Why="\n".join([
          'The spec said "CHANGELOG.md: one bullet" where an entry file belongs.',
          "```text",
          "CHANGELOG.md: a fenced quote of it",
          "```",
        ]),
        Files="\n".join([
          "- `landed-changed/S01.md` — the entry; `CHANGELOG.md` itself is not edited.",
          "- `CHANGELOG.md.orig`: a backup, another file.",
          "- CHANGELOG.mdx: another file.",
        ]),
        Implement="1. CHANGELOG.md: one bullet.",
      )
      self.assertEqual(self._warnings(repo), [self.lead_line("S01", "Implement")])

  def test_ChangelogSpec_ConfiguredPath_FollowsConfig(self) -> None:
    with self._fresh(2, changelog="docs/HISTORY.md") as repo:
      self._promote(repo, "S01", Files="- `docs/HISTORY.md`: one bullet.")
      self._promote(repo, "S02", Files="- `CHANGELOG.md`: one bullet.")
      line = self.lead_line("S01", "Files", path="docs/HISTORY.md")
      self.assertEqual(self._warnings(repo), [line])
      code, _, err = repo.run("config", "changelog_path", "docs\\HISTORY.md")
      self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [line])

  def test_ChangelogSpec_FilesNamesOtherChangelogDir_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", Files="\n".join([
        "- `changelog/`: the entries folder.",
        "- `docs/Changelog/S01.md`: the entry.",
        "- `changelog/`: named twice.",
        "- `docs/changelog.md`: a file, not a directory.",
      ]))
      self.assertEqual(self._warnings(repo), [
        self.dir_line("S01", "changelog/"),
        self.dir_line("S01", "docs/Changelog/S01.md"),
      ])

  def test_ChangelogSpec_FilesUnderEntriesDir_NoWarning(self) -> None:
    entries = "notes/changelog-entries"
    with self._fresh() as repo:
      code, _, err = repo.run("config", "changelog_entries_dir", f"{entries}/")
      self.assertEqual(code, 0, err)
      self._promote(repo, "S01", Files="\n".join([
        f"- `{entries}/S01.md`: the entry.",
        f"- `{entries}/`: the folder.",
        f"- `{entries}-old/S01.md`: not the folder.",
      ]))
      self.assertEqual(self._warnings(repo), [
        self.dir_line("S01", f"{entries}-old/S01.md", entries=entries),
      ])

  def test_ChangelogSpec_ExistingChangelogDir_NoWarning(self) -> None:
    with self._fresh() as repo:
      repo.write("docs/changelog/README.md", "kept by hand\n")
      self._promote(repo, "S01", Files="\n".join([
        "- `docs/changelog/README.md`: the notes.",
        "- `docs/changelog/`: the folder.",
        "- `changelog/S01.md`: the entry.",
      ]))
      self.assertEqual(self._warnings(repo), [self.dir_line("S01", "changelog/S01.md")])

  def test_ChangelogSpec_DoubleQuotedText_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Why='Run slicer changelog add s01 --text="it works" on its own.',
        Implement='7. `slicer changelog add S01 --category Added --text "it works"`',
      )
      self.assertEqual(self._warnings(repo), [
        self.double_line("S01", "Why"), self.double_line("S01", "Implement"),
      ])

  def test_ChangelogSpec_ApostropheInSingleQuotes_Warns(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Why="Run:\n\n```sh\nslicer changelog add S01 --text 'it's done'\n```",
        Implement="1. `slicer changelog add S01 --text 'check show's the count'`",
      )
      self.assertEqual(self._warnings(repo), [
        self.apostrophe_line("S01", "Why"), self.apostrophe_line("S01", "Implement"),
      ])

  def test_ChangelogSpec_SingleQuotedPlainText_NoWarning(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Why='Control: slicer changelog add S01 --text "x".',
        Implement="\n".join([
          "1. Run `slicer changelog add S01 --text 'plain words'` once.",
          "2. Or slicer changelog add S01 --text 'plain words'.",
          "3. Or (slicer changelog add S01 --text 'plain words'), then commit.",
          "4. Or slicer changelog add S01 --text 'plain words'",
          "5. Or slicer changelog add S01 --stdin",
          "6. Or slicer changelog add S01 --text plain",
        ]),
      )
      self.assertEqual(self._warnings(repo), [self.double_line("S01", "Why")])

  def test_ChangelogSpec_OtherItemId_NotJudged(self) -> None:
    with self._fresh() as repo:
      self._promote(
        repo, "S01",
        Failing_tests="\n".join([
          '- `test_Add_Text_Writes` runs changelog add s02 --text "a b" and reads it back.',
          '- `test_Add_Prefix` runs changelog add S011 --text "a b".',
        ]),
        Implement='1. `slicer changelog add S01 --text "it works"`',
      )
      self.assertEqual(self._warnings(repo), [self.double_line("S01", "Implement")])

  def test_ChangelogSpec_ChangelogOff_NoWarnings(self) -> None:
    with self._fresh() as repo:
      self._promote(repo, "S01", **self.every_shape("S01"))
      self.assertEqual(self._warnings(repo), self.every_line("S01"))
      code, _, err = repo.run("config", "changelog_path", "")
      self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [])

  def test_ChangelogSpec_DoneOrRetired_NoWarnings(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._promote(repo, item_id, **self.every_shape(item_id))
      for item_id, status in (("S01", "done"), ("S02", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), self.every_line("S03"))

  def test_Promote_ChangelogPathInFiles_PrintsWarningJsonUnchanged(self) -> None:
    with self._fresh(2) as repo:
      draft = self._draft(repo, Files="- `CHANGELOG.md`: one bullet.")
      code, out, err = repo.run("promote", "S01", "--file", draft)
      self.assertEqual(code, 0, err)
      self.assertEqual(
        out.rstrip("\n").split("\n")[-1], f"warn: {self.lead_line('S01', 'Files')}",
      )
      code, out, err = repo.run("promote", "S02", "--file", draft, "--json")
      self.assertEqual(code, 0, err)
      self.assertNotIn("warn:", out)
      self.assertEqual(json.loads(out), repo.state().slices["S02"].to_dict())


class UnspecifiedWarningTests(unittest.TestCase):
  """An open or started slice with an empty required section gets one `check` warning (s473)."""

  @staticmethod
  def line(item_id: str, headings: str) -> str:
    return (
      f"{item_id} / {headings}: empty; next skips it as unspecified until filled with "
      f"slicer edit {item_id} --section NAME"
    )

  def _fresh(self, count: int) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
    return repo

  def _stub(self, repo: support.TempRepo, item_id: str) -> None:
    code, _, err = repo.run("promote", item_id, "--render")
    self.assertEqual(code, 0, err)

  def _fill(self, repo: support.TempRepo, item_id: str, heading: str, text: str) -> None:
    code, _, err = repo.run("edit", item_id, "--section", heading, "--text", text, "--render")
    self.assertEqual(code, 0, err)

  def _warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)["warnings"]

  def test_Check_EmptyRequiredSections_WarnsOncePerItemInIndexOrder(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._stub(repo, item_id)
      self._fill(repo, "S03", "Implement", "Do the thing.")
      self._fill(repo, "S02", "Implement", "Do the thing.")
      self._fill(repo, "S02", "Check", "- `true` exits 0.")
      self.assertEqual(self._warnings(repo), [
        self.line("S01", "Implement, Check"),
        self.line("S03", "Check"),
      ])

  def test_Check_StartedStub_Warns(self) -> None:
    with self._fresh(1) as repo:
      self._stub(repo, "S01")
      code, _, err = repo.run("set", "S01", "--status", "started", "--render")
      self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [self.line("S01", "Implement, Check")])

  def test_Check_SpecifiedSlice_HasNoUnspecifiedWarning(self) -> None:
    with self._fresh(1) as repo:
      self._stub(repo, "S01")
      self._fill(repo, "S01", "Implement", "Do the thing.")
      self.assertEqual(self._warnings(repo), [self.line("S01", "Check")])
      self._fill(repo, "S01", "Check", "- `true` exits 0.")
      self.assertEqual(self._warnings(repo), [])

  def test_Check_DoneParkedOrRetiredStub_DoesNotWarn(self) -> None:
    with self._fresh(4) as repo:
      for item_id in ("S01", "S02", "S03", "S04"):
        self._stub(repo, item_id)
      for item_id, status in (("S01", "done"), ("S02", "parked"), ("S03", "retired")):
        code, _, err = repo.run("set", item_id, "--status", status, "--render")
        self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [self.line("S04", "Implement, Check")])

  def test_Check_PlaceholderFailingTestsOnly_WarnsOnlyTheVagueLine(self) -> None:
    with self._fresh(1) as repo:
      self._stub(repo, "S01")
      self._fill(repo, "S01", "Failing tests", "- add tests for the new flag")
      self.assertEqual(self._warnings(repo), [
        "S01 / Failing tests: no backticked test name",
        self.line("S01", "Implement, Check"),
      ])
      self._fill(repo, "S01", "Implement", "Do the thing.")
      self._fill(repo, "S01", "Check", "- `true` exits 0.")
      self.assertEqual(self._warnings(repo), ["S01 / Failing tests: no backticked test name"])

  def test_Check_EmptyRequiredSectionsConfig_DoesNotWarn(self) -> None:
    with self._fresh(1) as repo:
      self._stub(repo, "S01")
      self.assertEqual(self._warnings(repo), [self.line("S01", "Implement, Check")])
      code, _, err = repo.run("config", "required_sections", "[]")
      self.assertEqual(code, 0, err)
      self.assertEqual(self._warnings(repo), [])

  def test_Check_UnspecifiedStub_StaysOkAndExitsZero(self) -> None:
    with self._fresh(1) as repo:
      self._stub(repo, "S01")
      code, out, err = repo.run("check")
      self.assertEqual(code, 0, out + err)
      self.assertIn(f"warn: {self.line('S01', 'Implement, Check')}", out)
      code, out, err = repo.run("check", "--json")
      self.assertEqual(code, 0, out + err)
      report = json.loads(out)
      self.assertIs(report["ok"], True)
      self.assertIn(self.line("S01", "Implement, Check"), report["warnings"])

  def test_Check_RowWithoutSlice_DoesNotWarn(self) -> None:
    with self._fresh(2) as repo:
      self._stub(repo, "S02")
      self.assertEqual(self._warnings(repo), [self.line("S02", "Implement, Check")])


class FilesAnchorWarningTests(unittest.TestCase):
  """A live slice's Files span with an anchor that is not :N or :N-M gets a `check` warning (s469)."""

  @staticmethod
  def line(item_id: str, span: str, path: str) -> str:
    return (
      f"{item_id} / Files: {span} has an anchor that is not :N or :N-M, so {path} is not in "
      f"the item's paths; cite one range per span, such as {path}:N-M"
    )

  def _fresh(self, count: int) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    code, _, err = repo.run("config", "files_section", "Files")
    self.assertEqual(code, 0, err)
    for n in range(1, count + 1):
      repo.run("add", f"thing {n}")
      item_id = f"S{n:02d}"
      code, _, err = repo.run("promote", item_id, "--render")
      self.assertEqual(code, 0, err)
    return repo

  def _files(self, repo: support.TempRepo, item_id: str, text: str) -> None:
    code, _, err = repo.run("edit", item_id, "--section", "Files", "--text", text, "--render")
    self.assertEqual(code, 0, err)

  def _anchor_warnings(self, repo: support.TempRepo) -> list[str]:
    code, out, err = repo.run("check", "--json")
    self.assertEqual(code, 0, out + err)
    report = json.loads(out)
    self.assertIs(report["ok"], True)
    return [line for line in report["warnings"] if "has an anchor" in line]

  def test_Check_FilesCommaListAnchor_WarnsOnceAndExitsZero(self) -> None:
    with self._fresh(2) as repo:
      self._files(repo, "S02", "- `src/b.py:1:2` once")
      self._files(
        repo, "S01",
        "- `docs/design.md:890-896,2925-2929` the design\n"
        "- `src/a.py:12` and `docs/design.md:890-896,2925-2929` again\n",
      )
      self.assertEqual(self._anchor_warnings(repo), [
        self.line("S01", "docs/design.md:890-896,2925-2929", "docs/design.md"),
        self.line("S02", "src/b.py:1:2", "src/b.py"),
      ])

  def test_Check_FilesGoodAnchors_NoAnchorWarning(self) -> None:
    with self._fresh(1) as repo:
      self._files(
        repo, "S01",
        "- `src/a.py` `src/a.py:12` `src/a.py:12-20` `src/a.py:~60` `src/a.py:~60-75`\n"
        "- `https://example.com/x.py` and `a:b`\n",
      )
      self.assertEqual(self._anchor_warnings(repo), [])

  def test_Check_DoneOrRetiredSlice_NoAnchorWarning(self) -> None:
    with self._fresh(3) as repo:
      for item_id in ("S01", "S02", "S03"):
        self._files(repo, item_id, "- `src/a.py:12:30`")
      for args in (("done", "S01"),("remove", "S02", "--reason", "not needed")):
        code, out, err = repo.run(*args, "--render")
        self.assertEqual(code, 0, out + err)
      self.assertEqual(repo.state().index.get("S01").status, "done")
      self.assertEqual(repo.state().index.get("S02").status, "retired")
      self.assertEqual(self._anchor_warnings(repo), [self.line("S03", "src/a.py:12:30", "src/a.py")])

  def test_Check_NoFilesSectionConfigured_NoAnchorWarning(self) -> None:
    with self._fresh(1) as repo:
      self._files(repo, "S01", "- `src/a.py:12:30`")
      self.assertEqual(self._anchor_warnings(repo), [self.line("S01", "src/a.py:12:30", "src/a.py")])
      code, _, err = repo.run("config", "files_section", "")
      self.assertEqual(code, 0, err)
      self.assertEqual(self._anchor_warnings(repo), [])


if __name__ == "__main__":
  unittest.main()
