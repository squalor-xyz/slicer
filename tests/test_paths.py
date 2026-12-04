"""Backticked repo paths in a section body: what counts, and what is dropped."""

from __future__ import annotations

import unittest

import support  # noqa: F401 -- puts src/ on sys.path
from slicer import paths


class PathsTests(unittest.TestCase):
  def test_Paths_ExtractsBacktickedRepoPaths_DropsLineSuffix(self) -> None:
    body = (
      "- `src/slicer/config.py`: the keys, and `src/slicer/ops.py:1848` too\n"
      "- `tests/test_next.py:10-20` and `./docs/agents.md`\n"
      "- `CHANGELOG.md`, `Makefile/` and `src/slicer/config.py` again\n"
      "- not paths: `next --batch`, `files_section`, `[\"CHANGELOG.md\"]`, `0.5`, "
      "plain src/unticked.py\n"
      "- slashes only: `/`, `//`, `./`\n"
    )
    self.assertEqual(paths.extract(body, top_level={"CHANGELOG.md"}), [
      "src/slicer/config.py",
      "src/slicer/ops.py",
      "tests/test_next.py",
      "docs/agents.md",
      "CHANGELOG.md",
      "Makefile/",
    ])

  def test_Extract_IdentifierTokens_NotPaths(self) -> None:
    for token in ("os.path", "os.fsync", "Config.load", "and/or"):
      with self.subTest(token=token):
        self.assertEqual(paths.extract(f"`{token}`"), [])

  def test_Extract_RepoPaths_Preserved(self) -> None:
    for token, expected in (
      ("src/slicer/paths.py", "src/slicer/paths.py"),
      ("docs/configuration.md", "docs/configuration.md"),
      ("CHANGELOG.md", "CHANGELOG.md"),
      ("tests/fixtures/legacy/", "tests/fixtures/legacy/"),
      ("src/slicer/paths.py:12", "src/slicer/paths.py"),
    ):
      with self.subTest(token=token):
        self.assertEqual(paths.extract(f"`{token}`", top_level={"CHANGELOG.md"}), [expected])

  def test_Extract_KnownTopLevel_ExtensionlessPaths(self) -> None:
    self.assertEqual(paths.extract("`assets/template`", top_level={"assets"}), ["assets/template"])

  def test_Extract_KnownTopLevel_BareNamesNeedExtension(self) -> None:
    top_level = {"tests", "src", "LICENSE", "CHANGELOG.md"}
    for token, expected in (
      ("tests", []),
      ("src", []),
      ("LICENSE", []),
      ("CHANGELOG.md", ["CHANGELOG.md"]),
      ("tests/", ["tests/"]),
    ):
      with self.subTest(token=token):
        self.assertEqual(paths.extract(f"`{token}`", top_level=top_level), expected)

  def test_Extract_DotSlashRootName_IsAPathWithoutARootMatch(self) -> None:
    self.assertEqual(
      paths.extract("`./NEWS.md` `./Makefile` `NEWS.md`", top_level=set()),
      ["NEWS.md", "Makefile"],
    )
    # The dedup above would hide a bare name being admitted, so check it alone.
    self.assertEqual(paths.extract("`NEWS.md` `Makefile`", top_level=set()), [])

  def test_Extract_SurroundingSpaces_AreTrimmed(self) -> None:
    self.assertEqual(paths.extract("` src/a.py `"), ["src/a.py"])
    self.assertEqual(paths.extract("`src/a b.py`"), [])

  def test_PathToken_SingleWord_AgreesWithExtract(self) -> None:
    top_level = {"CHANGELOG.md", "assets"}
    words = (
      "src/slicer/config.py", "src/slicer/ops.py:1848", "tests/test_next.py:10-20",
      "./docs/agents.md", "./engine", "./NEWS.md", "NEWS.md", "CHANGELOG.md", "Makefile/",
      "assets/template", "next", "files_section", "0.5", "/", "//", "./", "os.path",
      "and/or", "*.md", "https://example.com/a.json", " src/a.py ",
    )
    for word in words:
      with self.subTest(word=word):
        found = paths.extract(f"`{word}`", top_level=top_level)
        self.assertLessEqual(len(found), 1)
        self.assertEqual(
          paths.path_token(word, top_level=top_level), found[0] if found else None,
        )

  def test_Extract_TildeLineAnchor_KeepsThePath(self) -> None:
    self.assertEqual(paths.extract("`src/a.py:~60`"), ["src/a.py"])
    self.assertEqual(paths.extract("`src/b.py:~60-75`"), ["src/b.py"])
    self.assertEqual(paths.path_token("src/a.py:~60"), "src/a.py")

  def test_BadAnchors_CommaListAnchor_NamesSpanAndPath(self) -> None:
    body = "- `docs/design.md:890-896,2925-2929` — the design, and `src/a.py:12`\n"
    self.assertEqual(
      paths.bad_anchors(body), [("docs/design.md:890-896,2925-2929", "docs/design.md")],
    )

  def test_BadAnchors_ColumnLetterAndDoubleColonAnchors_AreReported(self) -> None:
    body = "`src/a.py:12:30` `src/a.py:L12` `src/a.py::Cls` `src/a.py:L12` ` CHANGELOG.md:x `"
    self.assertEqual(paths.bad_anchors(body, top_level={"CHANGELOG.md"}), [
      ("src/a.py:12:30", "src/a.py"),
      ("src/a.py:L12", "src/a.py"),
      ("src/a.py::Cls", "src/a.py"),
      ("CHANGELOG.md:x", "CHANGELOG.md"),
    ])

  def test_BadAnchors_GoodAnchorsBarePathsAndNonPaths_AreNotReported(self) -> None:
    body = (
      "`src/a.py` `src/a.py:12` `src/a.py:12-20` `src/a.py:~60` "
      "`https://example.com/x.py` `files_section` `a:b` `NEWS.md:12:30`"
    )
    self.assertEqual(paths.bad_anchors(body), [])

  def test_Paths_NoBackticks_ReturnsEmpty(self) -> None:
    self.assertEqual(paths.extract(""), [])
    self.assertEqual(paths.extract("only prose, src/a.py"), [])


if __name__ == "__main__":
  unittest.main()
