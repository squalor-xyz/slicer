"""The machine-readable failure envelope, for agents driving slicer."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import support


class ErrorEnvelopeTests(unittest.TestCase):
  def repo(self) -> support.TempRepo:
    repo = support.TempRepo()
    repo.run("init")
    repo.run("add", "A thing")
    return repo

  def envelope(self, repo: support.TempRepo, *argv: str, exit_code: int = 2) -> dict:
    code, out, err = repo.run(*argv, "--json")
    self.assertEqual(code, exit_code, f"expected exit {exit_code}; stderr was {err!r}")
    return json.loads(out)["error"]

  def test_Failure_JsonFlag_PutsAnEnvelopeOnStdout(self) -> None:
    with self.repo() as repo:
      error = self.envelope(repo, "show", "S99")
      self.assertEqual(error["code"], "no_such_item")
      self.assertIn("S99", error["message"])
      self.assertEqual(error["command"], "show")

  def test_Failure_JsonFlag_StillWritesTheHumanLineToStderr(self) -> None:
    with self.repo() as repo:
      _, _, err = repo.run("show", "S99", "--json")
      self.assertIn("slicer: no such item: S99", err)

  def test_Failure_WithoutJson_WritesNothingToStdout(self) -> None:
    with self.repo() as repo:
      _, out, err = repo.run("show", "S99")
      self.assertEqual(out, "")
      self.assertIn("no such item", err)

  def test_Show_CatalogRecordId_NamesCatalogShow(self) -> None:
    # `show` reads roadmap items only. A catalog id that copied out of `catalog
    # list` gets the next step, under the same `no_such_item` code.
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("show", "C01", "--json")
      self.assertEqual(code, 2)
      error = json.loads(out)["error"]
      self.assertEqual(error["code"], "no_such_item")
      self.assertIn("slicer catalog show C01", error["message"])
      self.assertIn("constraint", error["message"])
      self.assertIn("slicer catalog show C01", err)

  def test_Show_UnknownId_KeepsPlainMessage(self) -> None:
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("show", "S99")
      self.assertEqual(code, 2)
      self.assertEqual(err, "slicer: no such item: S99\n")
      self.assertNotIn("catalog", err)

  def assert_names_catalog_show(self, code: int, out: str, err: str) -> None:
    self.assertEqual(code, 2)
    error = json.loads(out)["error"]
    self.assertEqual(error["code"], "no_such_item")
    self.assertIn("slicer catalog show C01", error["message"])
    self.assertIn("constraint", error["message"])
    self.assertIn("slicer catalog show C01", err)

  def test_Edit_CatalogRecordId_NamesCatalogShow(self) -> None:
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("edit", "C01", "--section", "Why", "--text", "x", "--json")
      self.assert_names_catalog_show(code, out, err)

  def test_Set_CatalogRecordId_NamesCatalogShow(self) -> None:
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("set", "C01", "--size", "M", "--json")
      self.assert_names_catalog_show(code, out, err)

  def test_Start_CatalogRecordId_NamesCatalogShow(self) -> None:
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("start", "C01", "--json")
      self.assert_names_catalog_show(code, out, err)

  def test_Note_CatalogRecordId_NamesCatalogShow(self) -> None:
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("note", "C01", "--text", "x", "--json")
      self.assert_names_catalog_show(code, out, err)

  def test_Start_BatchWithCatalogRecordId_NamesTheMissingId(self) -> None:
    # S01 is a roadmap item, so the hint names the id that is not one.
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, err = repo.run("start", "S01", "C01", "--json")
      self.assert_names_catalog_show(code, out, err)

  def test_Set_CatalogRecordIdWithNewlineFlag_KeepsItsCode(self) -> None:
    # A validation error raised before the lookup keeps its own code, not no_such_item.
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      code, out, _ = repo.run("set", "C01", "--add-flag", "a\nb", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "newline_in_field")

  def test_ItemCommands_UnknownId_KeepsPlainMessage(self) -> None:
    # Only a catalog record id gets the hint; an id that is neither keeps the plain line.
    with self.repo() as repo:
      repo.run("catalog", "add", "--kind", "constraint", "Use git")
      for argv in (("edit", "S99", "--section", "Why", "--text", "x"), ("set", "S99", "--size", "M"),
                   ("start", "S99"), ("note", "S99", "--text", "x")):
        with self.subTest(argv[0]):
          code, _, err = repo.run(*argv)
          self.assertEqual(code, 2)
          self.assertEqual(err, "slicer: no such item: S99\n")

  def test_UnknownItem_EveryPath_ReportsTheSameCode(self) -> None:
    # `Index.require` and the `ops.*` guards used to raise different
    # exceptions with different wording for the identical condition.
    with self.repo() as repo:
      for argv in (("show", "S99"), ("promote", "S99"), ("done", "S99"),
                   ("start", "S99"),
                   ("set", "S99", "--size", "M"), ("edit", "S99", "--section", "Why", "--stdin")):
        with self.subTest(argv[0]):
          self.assertEqual(self.envelope(repo, *argv)["code"], "no_such_item")

  def test_UnknownStatus_CarriesTheStateCode(self) -> None:
    with self.repo() as repo:
      error = self.envelope(repo, "set", "S01", "--status", "nonsense")
      self.assertEqual(error["code"], "state")
      self.assertIn("nonsense", error["message"])

  def test_OutsideAProject_CarriesTheStateCode(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, _ = repo.run("list", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")

  def test_MissingEditFile_IsAnEnvelopeNotATraceback(self) -> None:
    with self.repo() as repo:
      repo.run("promote", "S01")
      error = self.envelope(
        repo, "edit", "S01", "--section", "Why", "--file", "/nope/missing.md", exit_code=3,
      )
      self.assertEqual(error["code"], "io")

  def test_MalformedOutline_CarriesTheOutlineCode(self) -> None:
    with self.repo() as repo:
      repo.write("r.md", "## A thing\nnonsense: x\n")
      self.assertEqual(self.envelope(repo, "import", "r.md")["code"], "outline")

  def test_AlreadyPromoted_CarriesTheStateCode(self) -> None:
    with self.repo() as repo:
      repo.run("promote", "S01")
      self.assertEqual(self.envelope(repo, "promote", "S01")["code"], "state")

  def test_Handoff_MissingRequiredNoteKind_SuggestsRender(self) -> None:
    # The filing command in the refusal renders, as the relay text and `ai` do.
    with self.repo() as repo:
      repo.run("config", "handoff_requires_note_kind", "report")
      repo.run("promote", "S01")
      repo.run("start", "S01")
      error = self.envelope(repo, "handoff", "S01")
      self.assertEqual(error["code"], "state")
      self.assertIn(
        'slicer note S01 --kind report --text "Describe the verified outcome" --render',
        error["message"],
      )

  def test_EveryEnvelope_HasTheSameKeys(self) -> None:
    with self.repo() as repo:
      for argv in (("show", "S99"), ("set", "S01", "--status", "no"), ("promote", "S99")):
        with self.subTest(argv[0]):
          self.assertEqual(sorted(self.envelope(repo, *argv)), ["code", "command", "message"])


class ParserErrorTests(unittest.TestCase):
  cases = (
    (("edit", "--json"), "edit"),
    (("list", "--unknown", "--json"), "list"),
    (("list", "--sort", "invalid", "--json"), "list"),
    (("log", "--limit", "invalid", "--json"), "log"),
    (("show", "S01", "--root", "--json"), "show"),
    (("remove", "S01", "--purge", "--reason", "x", "--json"), "remove"),
    (("remove", "S01", "--json"), "remove"),
    (("prose", "edit", "--json"), "prose"),
    (("prose", "show", "preamble", "--unknown", "--json"), "prose"),
    (("prose", "unknown", "--json"), "prose"),
    (("unknown", "--json"), None),
    (("--json",), None),
    (("--root", "--json"), None),
    (("--json", "list"), "list"),
    (("tui", "--json"), "tui"),
  )

  def run_main(self, argv: tuple[str, ...]) -> tuple[int, str, str]:
    from slicer.cli import main
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
      code = main(list(argv))
    return code, out.getvalue(), err.getvalue()

  def test_ParserFailure_Json_EnvelopeAndDiagnosticsWithoutStateAccess(self) -> None:
    for argv, command in self.cases:
      with self.subTest(argv=argv), patch("slicer.store.load") as load, \
           patch("slicer.store.project_lock") as lock:
        code, out, err = self.run_main(argv)
        self.assertEqual(code, 2)
        error = json.loads(out)["error"]
        self.assertEqual(set(error), {"code", "message", "command"})
        self.assertEqual(error["code"], "usage")
        self.assertEqual(error["command"], command)
        self.assertTrue(error["message"])
        self.assertIn("usage: slicer", err)
        self.assertIn(error["message"], err)
        self.assertEqual(err.count(": error:"), 1)
        load.assert_not_called()
        lock.assert_not_called()

  def test_ParserFailure_ModuleInvocation_MatchesMain(self) -> None:
    env = dict(os.environ, PYTHONPATH=str(support.SRC))
    for argv, _ in self.cases:
      with self.subTest(argv=argv):
        expected = self.run_main(argv)
        result = subprocess.run(
          [sys.executable, "-m", "slicer", *argv], env=env,
          capture_output=True, text=True, check=False,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), expected)

  def test_ParserFailure_NoJsonOrLiteralJson_LeavesStdoutEmpty(self) -> None:
    for argv in (("edit",), ("unknown",), ("list", "--", "--json"),
                 ("list", "--unknown=--json")):
      with self.subTest(argv=argv):
        code, out, err = self.run_main(argv)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("usage: slicer", err)
        self.assertIn(": error:", err)

  def test_Parser_HelpWithOrWithoutJson_RemainsSuccessfulHumanHelp(self) -> None:
    for argv in (("--help",), ("--json", "--help"), ("edit", "--help"),
                 ("edit", "--json", "--help"), ("prose", "edit", "--json", "--help")):
      with self.subTest(argv=argv):
        result = subprocess.run(
          [sys.executable, "-m", "slicer", *argv],
          env=dict(os.environ, PYTHONPATH=str(support.SRC)),
          capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith("usage: slicer"))
        self.assertEqual(result.stderr, "")

  def test_ParserFailure_ShowRenderStrict_NamesStartAndEdit(self) -> None:
    for argv in (("show", "S01", "--render", "--strict", "--json"),
                 ("show", "S01", "--render", "--strict")):
      with self.subTest(argv=argv), patch("slicer.store.load") as load, \
           patch("slicer.store.project_lock") as lock:
        code, out, err = self.run_main(argv)
        self.assertEqual(code, 2)
        if "--json" in argv:
          error = json.loads(out)["error"]
          self.assertEqual(error["code"], "usage")
          self.assertEqual(error["command"], "show")
          message = error["message"]
        else:
          self.assertEqual(out, "")
          message = err.split(": error: ", 1)[1].rstrip("\n")
        self.assertTrue(message.startswith("unrecognized arguments: --render --strict"), message)
        self.assertIn("only reads", message)
        self.assertIn("slicer start", message)
        self.assertIn("slicer edit", message)
        self.assertEqual(err.count(f": error: {message}\n"), 1)
        load.assert_not_called()
        lock.assert_not_called()

  def test_ParserFailure_ReadOnlyCommandRenderOrStrictAlone_NamesStartAndEdit(self) -> None:
    for argv in (("show", "S01", "--strict"), ("show", "S01", "--render"), ("list", "--render")):
      with self.subTest(argv=argv):
        code, out, _ = self.run_main((*argv, "--json"))
        self.assertEqual(code, 2)
        message = json.loads(out)["error"]["message"]
        self.assertIn("slicer start", message)
        self.assertIn("slicer edit", message)

  def test_ParserFailure_OtherReadOnlyCommandsRender_NamesStartAndEdit(self) -> None:
    for argv in (("find", "x"), ("deps",), ("status",), ("plan-parallel",), ("stats",),
                 ("log",), ("sections",)):
      with self.subTest(argv=argv):
        code, out, _ = self.run_main((*argv, "--render", "--json"))
        self.assertEqual(code, 2)
        message = json.loads(out)["error"]["message"]
        self.assertTrue(message.startswith("unrecognized arguments: --render; "), message)
        self.assertIn("slicer start", message)

  def test_ParserFailure_ReadOnlyCommandRenderWithValue_NamesStartAndEdit(self) -> None:
    for flag in ("--render=yes", "--strict=1"):
      with self.subTest(flag=flag):
        code, out, _ = self.run_main(("show", "S01", flag, "--json"))
        self.assertEqual(code, 2)
        message = json.loads(out)["error"]["message"]
        self.assertTrue(message.startswith(f"unrecognized arguments: {flag}; "), message)
        self.assertIn("slicer start", message)

  def test_ParserFailure_ReadOnlyCommandFlagPrefixOnly_KeepsPlainMessage(self) -> None:
    code, out, _ = self.run_main(("show", "S01", "--renders", "--json"))
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["message"], "unrecognized arguments: --renders")

  def test_ParserFailure_MutatingCommandUnknownStrict_KeepsPlainMessage(self) -> None:
    # `changelog add` writes state but takes no --strict; the hint is for read-only commands.
    code, out, _ = self.run_main(("changelog", "add", "S01", "--text", "x", "--strict", "--json"))
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["message"], "unrecognized arguments: --strict")

  def test_ParserFailure_RenderStrict_KeepsPlainMessage(self) -> None:
    # These write but carry no `mutates` marker and take no --render/--strict; the hint
    # would wrongly call them read-only (decision cli.read-only-flag-hint, option 3).
    for argv, flag in ((("render", "--strict"), "--strict"), (("sync", "--render"), "--render"),
                       (("feedback", "--render"), "--render"), (("init", "--strict"), "--strict"),
                       (("setup-git", "--render"), "--render"),
                       (("relay-run", "end", "R1", "--outcome", "pass", "--strict"), "--strict")):
      with self.subTest(argv=argv):
        code, out, _ = self.run_main((*argv, "--json"))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["message"], f"unrecognized arguments: {flag}")

  def test_ParserFailure_NoCommandRender_KeepsPlainMessage(self) -> None:
    # `--about` parses without a command, so there is no handler to call read-only.
    code, out, _ = self.run_main(("--about", "--render", "--json"))
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["message"], "unrecognized arguments: --render")

  def test_ParserFailure_OtherMessageNamingRender_KeepsPlainMessage(self) -> None:
    # Only argparse's unrecognized-arguments failure gets the hint, not every message
    # that happens to hold a `--render` token.
    import argparse

    from slicer.cli import _read_only_flag_hint
    from slicer.cli_parser import cmd_show
    self.assertTrue(cmd_show.reads_only)
    message = "argument --sort: invalid choice: --render"
    self.assertEqual(_read_only_flag_hint(argparse.Namespace(func=cmd_show), message), message)

  def test_ParserFailure_ReadOnlyCommandOtherUnknownFlag_KeepsPlainMessage(self) -> None:
    code, out, _ = self.run_main(("show", "S01", "--purge", "--json"))
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["message"], "unrecognized arguments: --purge")

  def test_ParserFailure_MutatingCommandUnknownFlag_KeepsPlainMessage(self) -> None:
    code, out, _ = self.run_main(("retire", "S01", "--reason", "x", "--purge", "--json"))
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["message"], "unrecognized arguments: --purge")

  def test_ParserFailure_MutatingCommand_LeavesTrackingUnchanged(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "Example")
      before = {str(p): p.read_bytes() for p in (repo.root / ".slicer").rglob("*") if p.is_file()}
      code, _, _ = repo.run("remove", "S01", "--purge", "--reason", "x", "--json")
      self.assertEqual(code, 2)
      after = {str(p): p.read_bytes() for p in (repo.root / ".slicer").rglob("*") if p.is_file()}
      self.assertEqual(after, before)

  def test_Parser_ValidJsonAndLiteralArgument_PreserveSuccess(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      code, out, err = repo.run("add", "--json", "--", "--json")
      self.assertEqual(code, 0, err)
      self.assertEqual(json.loads(out)["title"], "--json")


class DriftIsNotAnErrorTests(unittest.TestCase):
  """Exit 1 means drift, and keeps its own report rather than an envelope."""

  def test_Check_StaleRender_ReportsTheCheckPayloadNotAnEnvelope(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "A thing")
      code, out, _ = repo.run("check", "--json")
      self.assertEqual(code, 1)
      payload = json.loads(out)
      self.assertNotIn("error", payload)
      self.assertFalse(payload["ok"])

  def test_Next_NothingToDo_ReportsAnEmptyResultNotAnEnvelope(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      code, out, _ = repo.run("next", "--json")
      self.assertEqual(code, 2)
      payload = json.loads(out)
      self.assertNotIn("error", payload)
      self.assertIsNone(payload["item"])


class ExitStatusTests(unittest.TestCase):
  """Exit 3 is internal/state. Exit 2 stays usage, validation, and an empty queue."""

  def test_InternalCodes_ExitThreeFromFail(self) -> None:
    import argparse

    from slicer.cli import INTERNAL, USAGE, _fail
    from slicer.errors import INTERNAL_CODES, SlicerError

    self.assertEqual(
      INTERNAL_CODES, frozenset({"corrupt", "locked", "io", "config", "schema_too_new"}),
    )
    args = argparse.Namespace(json=True, command="list")
    for code_name in ("corrupt", "locked", "io", "config", "schema_too_new"):
      with self.subTest(code=code_name), redirect_stdout(io.StringIO()) as out, \
           redirect_stderr(io.StringIO()) as err:
        code = _fail(args, SlicerError("cannot continue", code=code_name))
        self.assertEqual(code, INTERNAL)
        error = json.loads(out.getvalue())["error"]
        self.assertEqual(error["code"], code_name)
        self.assertEqual(error["message"], "cannot continue")
        self.assertIn("slicer: cannot continue", err.getvalue())
    args.json = False
    for code_name in ("usage", "state"):
      with self.subTest(code=code_name), redirect_stdout(io.StringIO()) as out, \
           redirect_stderr(io.StringIO()):
        self.assertEqual(_fail(args, SlicerError("nope", code=code_name)), USAGE)
        self.assertEqual(out.getvalue(), "")

  def test_CorruptIoAndConfig_ExitThree(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "A thing")
      repo.run("promote", "S01")
      (repo.root / ".slicer" / "index.json").write_text("garbage{", encoding="utf-8")
      code, out, err = repo.run("list", "--json")
      self.assertEqual(code, 3)
      self.assertEqual(json.loads(out)["error"]["code"], "corrupt")
      self.assertIn("slicer:", err)
      self.assertIn("index.json", err)

    with support.TempRepo() as repo:
      repo.run("init")
      (repo.root / ".slicer" / "config.json").write_text("garbage{", encoding="utf-8")
      code, out, err = repo.run("list", "--json")
      self.assertEqual(code, 3)
      self.assertEqual(json.loads(out)["error"]["code"], "config")
      self.assertIn("slicer:", err)

    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "A thing")
      repo.run("promote", "S01")
      code, out, err = repo.run(
        "edit", "S01", "--section", "Why", "--file", "/nope/missing.md", "--json",
      )
      self.assertEqual(code, 3)
      self.assertEqual(json.loads(out)["error"]["code"], "io")
      self.assertIn("slicer:", err)

  def test_LockTimeout_ExitsThree(self) -> None:
    import os

    from slicer import store

    if store.fcntl is None:  # pragma: no cover - POSIX only
      self.skipTest("no flock on this platform")
    with support.TempRepo() as repo:
      repo.run("init")
      lock_path = repo.root / ".slicer" / store.LOCK_NAME
      fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
      store.fcntl.flock(fd, store.fcntl.LOCK_EX)
      os.environ[store.LOCK_TIMEOUT_ENV] = "0.2"
      try:
        code, out, err = repo.run("add", "held", "--json")
      finally:
        store.fcntl.flock(fd, store.fcntl.LOCK_UN)
        os.close(fd)
        os.environ.pop(store.LOCK_TIMEOUT_ENV, None)
      self.assertEqual(code, 3)
      self.assertEqual(json.loads(out)["error"]["code"], "locked")
      self.assertIn("slicer:", err)

  def test_UsageValidationAndEmptyNext_ExitTwo(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      code, out, _ = repo.run("list", "--nope", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "usage")

      repo.run("add", "A thing")
      code, out, _ = repo.run("set", "S01", "--status", "nonsense", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")

    with support.TempRepo() as repo:
      repo.run("init")
      code, out, _ = repo.run("next", "--json")
      self.assertEqual(code, 2)
      payload = json.loads(out)
      self.assertNotIn("error", payload)
      self.assertIsNone(payload["item"])

  def test_Success_ExitsZero(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      repo.run("add", "A thing")
      code, out, err = repo.run("list", "--json")
      self.assertEqual(code, 0, err)
      self.assertEqual(json.loads(out)[0]["id"], "S01")


if __name__ == "__main__":
  unittest.main()
