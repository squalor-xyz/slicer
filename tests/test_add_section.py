"""`add --section NAME` with one body source files the item with a slice (s476).

A follow-up filed from a finding needs somewhere to keep its evidence. Before this,
`add` filed a row with no slice and `edit` right after it failed with `no_slice`, so
keeping one paragraph took `add`, `promote` and `edit`. These tests pin the one-command
form, its usage refusals, and that a filing without the flag is unchanged.
"""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

import support

DEFAULT_HEADINGS = ["Why", "Files", "Failing tests", "Implement", "Check", "Git"]
EVIDENCE = "Seen in run X: `edit` failed with no_slice.\n\nSecond paragraph."


class AddSectionTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    return repo

  def show(self, repo: support.TempRepo, item_id: str) -> dict:
    code, out, err = repo.run("show", item_id, "--json")
    self.assertEqual(code, 0, err)
    return json.loads(out)

  def sections(self, repo: support.TempRepo, item_id: str) -> list[tuple[str, str]]:
    shown = self.show(repo, item_id)
    self.assertIsNotNone(shown.get("slice"), shown)
    return [(s["heading"], s["body"]) for s in shown["slice"]["sections"]]

  def assert_why_filled(self, repo: support.TempRepo, item_id: str, body: str) -> None:
    sections = self.sections(repo, item_id)
    self.assertEqual([h for h, _ in sections], DEFAULT_HEADINGS)
    self.assertEqual(dict(sections)["Why"], body)
    for heading, text in sections:
      if heading != "Why":
        self.assertEqual(text, "", heading)

  def list_json(self, repo: support.TempRepo) -> str:
    code, out, err = repo.run("list", "--json")
    self.assertEqual(code, 0, err)
    return out

  def assert_usage(self, result: tuple[int, str, str], message: str) -> None:
    # The message pins add's own check: argparse also says `usage` for a flag it does not know.
    code, out, err = result
    self.assertEqual(code, 2, (out, err))
    payload = json.loads(out)
    self.assertEqual(payload["error"]["code"], "usage", payload)
    self.assertIn(message, payload["error"]["message"])

  def test_Add_SectionWithText_CreatesSliceWithThatSectionFilled(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("add", "follow-up", "--section", "Why", "--text", EVIDENCE)
      self.assertEqual(code, 0, err)
      self.assertEqual(out.strip(), "added S01  follow-up (slice: Why)")
      self.assertTrue(self.show(repo, "S01")["has_slice"])
      self.assert_why_filled(repo, "S01", EVIDENCE)

  def test_Add_SectionWithFile_ReadsTheBodyFromTheFile(self) -> None:
    with self.repo() as repo:
      path = repo.write("evidence.md", EVIDENCE + "\n\n")
      code, _, err = repo.run("add", "follow-up", "--section", "Why", "--file", str(path))
      self.assertEqual(code, 0, err)
      self.assert_why_filled(repo, "S01", EVIDENCE)

  def test_Add_SectionWithStdin_ReadsTheBodyFromStdin(self) -> None:
    with self.repo() as repo:
      with patch("sys.stdin", io.StringIO(EVIDENCE + "\n")):
        code, _, err = repo.run("add", "follow-up", "--section", "Why", "--stdin")
      self.assertEqual(code, 0, err)
      self.assert_why_filled(repo, "S01", EVIDENCE)

  def test_Add_SectionThenEdit_EditSucceedsWithoutPromote(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "follow-up", "--section", "Why", "--text", EVIDENCE)
      self.assertEqual(code, 0, err)
      code, _, err = repo.run("edit", "S01", "--section", "Files", "--text", "x")
      self.assertEqual(code, 0, err)
      self.assertEqual(dict(self.sections(repo, "S01"))["Files"], "x")

  def test_Add_SectionNotConfigured_AppendsItAfterTheSeededSections(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "follow-up", "--section", "Evidence", "--text", EVIDENCE)
      self.assertEqual(code, 0, err)
      sections = self.sections(repo, "S01")
      self.assertEqual([h for h, _ in sections], DEFAULT_HEADINGS + ["Evidence"])
      self.assertEqual(sections[-1][1], EVIDENCE)
      self.assertEqual([b for _, b in sections[:-1]], [""] * len(DEFAULT_HEADINGS))

  def test_Add_BodyWithoutSection_IsUsageAndWritesNothing(self) -> None:
    with self.repo() as repo:
      path = repo.write("evidence.md", EVIDENCE)
      before = self.list_json(repo)
      for flags in (("--text", EVIDENCE), ("--file", str(path)), ("--stdin",)):
        with self.subTest(flags=flags), patch("sys.stdin", io.StringIO(EVIDENCE)):
          self.assert_usage(
            repo.run("add", "follow-up", *flags, "--json"), "--text, --file and --stdin need --section NAME",
          )
      self.assertEqual(self.list_json(repo), before)

  def test_Add_SectionWithoutBody_IsUsageAndWritesNothing(self) -> None:
    with self.repo() as repo:
      before = self.list_json(repo)
      with patch.dict("os.environ", {"EDITOR": "false"}):
        self.assert_usage(
          repo.run("add", "follow-up", "--section", "Why", "--json"),
          "--section needs --text, --file or --stdin; add does not open an editor",
        )
      self.assertEqual(self.list_json(repo), before)

  def test_Add_TwoBodySources_IsUsageAndWritesNothing(self) -> None:
    with self.repo() as repo:
      path = repo.write("evidence.md", EVIDENCE)
      before = self.list_json(repo)
      for flags in (
        ("--text", EVIDENCE, "--file", str(path)),
        ("--text", EVIDENCE, "--stdin"),
        ("--file", str(path), "--stdin"),
      ):
        with self.subTest(flags=flags), patch("sys.stdin", io.StringIO(EVIDENCE)):
          self.assert_usage(
            repo.run("add", "follow-up", "--section", "Why", *flags, "--json"),
            "choose only one of --text, --file, or --stdin",
          )
      self.assertEqual(self.list_json(repo), before)

  def test_Add_BadSectionName_IsUsageAndWritesNothing(self) -> None:
    with self.repo() as repo:
      before = self.list_json(repo)
      for name in ("", "  ", "Why\nFiles"):
        with self.subTest(name=name):
          self.assert_usage(
            repo.run("add", "follow-up", "--section", name, "--text", "x", "--json"),
            "--section needs a heading on one line",
          )
      self.assertEqual(self.list_json(repo), before)

  def test_Add_KeyRetryWithSection_ReturnsExistingUnchanged(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "follow-up", "--key", "k1")
      self.assertEqual(code, 0, err)
      code, out, err = repo.run(
        "add", "follow-up", "--key", "k1", "--section", "Why", "--text", EVIDENCE, "--json",
      )
      self.assertEqual(code, 0, err)
      payload = json.loads(out)
      self.assertEqual(payload["id"], "S01")
      self.assertTrue(payload["existing"])
      self.assertFalse(payload["has_slice"])
      shown = self.show(repo, "S01")
      self.assertFalse(shown["has_slice"])
      self.assertIsNone(shown.get("slice"))
      self.assertEqual(len(json.loads(self.list_json(repo))), 1)

  def test_Add_SectionJson_KeepsTheAddPayloadKeysWithHasSliceTrue(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("add", "plain", "--json")
      self.assertEqual(code, 0, err)
      plain = json.loads(out)
      code, out, err = repo.run("add", "follow-up", "--section", "Why", "--text", EVIDENCE, "--json")
      self.assertEqual(code, 0, err)
      sectioned = json.loads(out)
      self.assertEqual(list(sectioned), list(plain))
      self.assertFalse(plain["has_slice"])
      self.assertTrue(sectioned["has_slice"])
      self.assertFalse(sectioned["existing"])

  def test_Add_SectionDoneStatus_PutsTheSliceWherePromoteDoes(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "promoted", "--status", "done")
      self.assertEqual(code, 0, err)
      code, _, err = repo.run("promote", "S01")
      self.assertEqual(code, 0, err)
      code, _, err = repo.run("add", "sectioned", "--status", "done", "--section", "Why", "--text", "x")
      self.assertEqual(code, 0, err)
      state = repo.state()
      promoted, sectioned = state.find_slice_file("S01"), state.find_slice_file("S02")
      self.assertIsNotNone(sectioned)
      self.assertEqual(sectioned.parent, promoted.parent)
      self.assertNotEqual(sectioned.parent, state.slices_dir)

  def test_Add_SectionPrintId_PrintsOnlyTheId(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("add", "follow-up", "--section", "Why", "--text", EVIDENCE, "--print-id")
      self.assertEqual(code, 0, err)
      self.assertEqual(out, "S01\n")
      self.assert_why_filled(repo, "S01", EVIDENCE)

  def test_Add_Section_LogsAddPromoteAndEditInOrder(self) -> None:
    with self.repo() as repo:
      code, _, err = repo.run("add", "follow-up", "--section", "Why", "--text", EVIDENCE)
      self.assertEqual(code, 0, err)
      code, out, err = repo.run("log", "--item", "S01", "--json")
      self.assertEqual(code, 0, err)
      records = json.loads(out)
      # `log` lists newest first.
      self.assertEqual([r["action"] for r in reversed(records)], ["add", "promote", "edit"])
      self.assertEqual(records[0]["note"], "Why")

  def test_Add_NoSection_StillFilesARowWithNoSlice(self) -> None:
    with self.repo() as repo:
      code, out, err = repo.run("add", "plain")
      self.assertEqual(code, 0, err)
      self.assertEqual(out.strip(), "added S01  plain")
      shown = self.show(repo, "S01")
      self.assertFalse(shown["has_slice"])
      self.assertIsNone(shown.get("slice"))
      code, out, err = repo.run("edit", "S01", "--section", "Why", "--text", "x", "--json")
      self.assertEqual(code, 2, (out, err))
      self.assertEqual(json.loads(out or err)["error"]["code"], "no_slice")
      code, out, err = repo.run("log", "--item", "S01", "--json")
      self.assertEqual([r["action"] for r in json.loads(out)], ["add"])


if __name__ == "__main__":
  unittest.main()
