"""The single gate a project's CI can call: `slicer check`.

Composes render staleness, the derived-pointer check and the offline
integrity checks, so a build script has one command to run and one exit
code to read.
"""

from __future__ import annotations

import re
import shlex
import shutil
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from slicer import (
  ai, feedback, jsonio, ops, paths, queries, refs, render, store, sync, unittest_scan, vcs, verify,
)
from slicer.store import State

_HUMAN_CHECK = "[HUMAN CHECK]"
_AFTER_LAND = "[AFTER LAND]"
_FENCE_OPEN = re.compile(r"(`{3,}|~{3,})")
_SHELL_OPERATOR_CHARS = frozenset("&|;")
_REDIRECT_CHARS = frozenset("<>")
# The test-name filters of runners (`go test -run`, `unittest -k`, `pytest -k`), not of
# one project: a filter that matches no test makes the runner exit 0 with nothing run.
_TEST_NAME_FLAGS = ("-run", "-k")
_TEST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Shell builtins and keywords that run but are not on PATH, so they are never judged.
_SHELL_WORDS = frozenset({
  "!", ".", ":", "[", "[[", "{", "(", "cd", "echo", "printf", "test", "true", "false",
  "export", "set", "unset", "source", "eval", "exec", "command", "env", "time", "if",
  "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_COMMAND_CHARS = re.compile(r"[A-Za-z0-9._+-]+")
# A test count a Check line states, such as "runs 4 tests" or "ran 1 test".
_COUNT_CLAIM = re.compile(r"\b(?:runs?|ran)\s+(\d+)\s+tests?\b", re.IGNORECASE)
# The options of `python -m unittest [discover]` a count is judged under: each option that
# takes a value maps to what it sets, each flag changes nothing that is selected.
_UNITTEST_VALUES = {
  "-k": "k", "-s": "s", "--start-directory": "s", "-t": "t", "--top-level-directory": "t",
  "-p": "p", "--pattern": "p", "--durations": "",
}
_UNITTEST_FLAGS = frozenset({
  "-v", "-q", "-f", "-c", "-b", "--verbose", "--quiet", "--failfast", "--catch", "--buffer",
  "--locals",
})
# What may come before a changelog path that leads a spec line: a list marker, a bold, a
# backtick and a `./`, each optional, in that order.
_LEAD_PREFIX = r"(?:(?:[-*+]|\d+[.)])\s*)?(?:\*\*)?`?(?:\./)?"
_LEAD_SUFFIX = r"(?![\w/.-])"
# `changelog add ID`, then the text flag of that command and where its value starts.
_CHANGELOG_ADD = re.compile(r"\bchangelog\s+add\s+([A-Za-z0-9][A-Za-z0-9._-]*)")
_TEXT_FLAG = re.compile(r"--text(?:=|\s+)")
# One single-quoted string with no apostrophe inside, closing where a value ends.
_SINGLE_QUOTED = re.compile(r"'[^']*'(?=[\s`.,;:)]|$)")


def fence_lines(body: str) -> list[tuple[str, str]]:
  """Each line of `body` with its kind: `text`, `fence` (an opening or closing line) or `code`.

  A fence closes on a later line of at least as many of the same character and nothing
  else; an unclosed fence runs to the end, as CommonMark renders it. `check` and
  `cli_common._outside_fences` share this one parser.
  """
  out: list[tuple[str, str]] = []
  fence = ""
  for line in body.split("\n"):
    text = line.strip()
    if not fence:
      opened = _FENCE_OPEN.match(text)
      if opened:
        fence = opened.group(1)
        out.append((line, "fence"))
      else:
        out.append((line, "text"))
    elif text.startswith(fence) and not text.strip(fence[0]):
      fence = ""
      out.append((line, "fence"))
    else:
      out.append((line, "code"))
  return out


def shell_commands(command: str) -> list[list[str]]:
  """The words of each command in `command`, cut at shell control operators.

  `punctuation_chars` makes shlex split `&&`, `||`, `;` and `|` out as their own
  tokens even when glued to a word (`--lean&&echo`); a token made only of those
  characters (so `;;` and `|&` too) ends the command. Redirections (`>`, `<`) come
  out as their own words too but do not cut it. Raises ValueError on unbalanced
  quotes, as `shlex.split` does.
  """
  lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
  lexer.whitespace_split = True
  lexer.commenters = ""  # like shlex.split: `#` is an ordinary character
  commands: list[list[str]] = [[]]
  for token in lexer:
    if token and set(token) <= _SHELL_OPERATOR_CHARS:
      commands.append([])
    else:
      commands[-1].append(token)
  return [words for words in commands if words]


@dataclass
class CheckReport:
  stale_render: list[str] = field(default_factory=list)
  stale_render_details: list[dict[str, object]] = field(default_factory=list)
  orphan_render: list[str] = field(default_factory=list)
  stale_sync: list[str] = field(default_factory=list)
  problems: list[str] = field(default_factory=list)
  warnings: list[str] = field(default_factory=list)

  @property
  def ok(self) -> bool:
    return not (self.stale_render or self.orphan_render or self.stale_sync or self.problems)

  @property
  def stale_render_kind(self) -> str | None:
    """`roadmap_only` for the merge's leftover, `mixed` for other stale renders, else None.

    `roadmap_only` needs every stale path to be a whole-roadmap render, every stale cause
    to be `content` or `conflict_markers` (a missing file, an older render format or an
    unstamped header is not a merge), and no orphan, stale sync or problem. Any other stale
    render, including a roadmap render beside one of those, is `mixed`, so the merge line does
    not claim the case.
    """
    if not self.stale_render:
      return None
    merge_shape = (
      set(self.stale_render) <= set(render.ROADMAP_RENDER_NAMES)
      and all(
        detail["cause"] in ("content", "conflict_markers")
        for detail in self.stale_render_details
      )
      and not (self.orphan_render or self.stale_sync or self.problems)
    )
    return "roadmap_only" if merge_shape else "mixed"

  def to_dict(self) -> dict[str, object]:
    out: dict[str, object] = {
      "ok": self.ok,
      "stale_render": self.stale_render,
      "stale_render_details": self.stale_render_details,
    }
    kind = self.stale_render_kind
    if kind is not None:
      out["stale_render_kind"] = kind
    out["orphan_render"] = self.orphan_render
    out["stale_sync"] = self.stale_sync
    out["problems"] = self.problems
    out["warnings"] = self.warnings
    return out


def run(state: State) -> tuple[CheckReport, dict[str, bytes], render.RenderDiff]:
  expected = render.plan(state)
  diff = render.compare(expected, state.render_dir)
  report = CheckReport()
  report.stale_render = sorted(diff.missing + diff.differing)
  by_file = {d.file: d for d in diff.details}
  report.stale_render_details = [by_file[rel].to_dict() for rel in report.stale_render]
  report.orphan_render = list(diff.orphans)

  for finding in sync.apply(state.root, state.index, state.config, check_only=True):
    if finding.stale:
      report.stale_sync.append(f"{finding.path}: {finding.detail}")

  offline = verify.offline(state)
  report.problems = [f"{f.item}: {f.message}" if f.item else f.message for f in offline.problems]
  report.problems.extend(ops.changelog_problems(state))
  report.warnings = [
    f"{f.item}: {f.message}" if f.item else f.message
    for f in offline.findings
    if f.level == "warn"
  ]
  report.warnings.extend(_sibling_collisions(state))
  legacy = store.legacy_roles_advice(state.root)
  if legacy is not None:
    report.warnings.append(legacy)
  report.warnings.extend(_gitignore_lines(state))
  report.warnings.extend(_prompt_warnings(state))
  report.warnings.extend(_vague_acceptance_warnings(state))
  report.warnings.extend(check_line_targets(state, [item.id for item in state.index.items]))
  report.warnings.extend(changelog_spec_warnings(state, [item.id for item in state.index.items]))
  report.warnings.extend(check_line_commands(state, [item.id for item in state.index.items]))
  report.warnings.extend(check_line_counts(state, [item.id for item in state.index.items]))
  report.warnings.extend(unspecified_warnings(state))
  report.warnings.extend(files_anchor_warnings(state))
  pin = ai.pin_mismatch(state.config.relay_contract)
  if pin is not None:
    report.warnings.append(pin)
  return report, expected, diff


def vague_acceptance(state: State, item_id: str) -> list[str]:
  """Advisory lines for one live slice whose Check or Failing tests give nothing to run.

  Text only: a Check needs a line holding a backticked command or `[HUMAN CHECK]`, or a
  non-blank line inside a fenced code block, and Failing tests needs a backticked name. Whether a command states its expected result is
  not judged. A missing or empty section is the empty-section rule's business, not this
  one's, and done and retired slices keep their history as written.
  """
  cfg = state.config
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  item = state.index.get(item_id)
  sl = state.slices.get(item_id)
  if item is None or sl is None or item.status in skip:
    return []
  lines: list[str] = []
  check = sl.section("Check")
  if check is not None and check.body.strip() and not any(
    (kind == "code" and line.strip())
    or queries.BACKTICK_SPAN.search(line)
    or _HUMAN_CHECK in line
    for line, kind in fence_lines(check.body)
  ):
    lines.append(
      f"{item_id} / Check: no command or {_HUMAN_CHECK} line; say how to tell the slice is done"
    )
  if "Failing tests" in queries.placeholder_sections(sl):
    lines.append(f"{item_id} / Failing tests: no backticked test name")
  return lines


def _vague_acceptance_warnings(state: State) -> list[str]:
  return [line for item in state.index.items for line in vague_acceptance(state, item.id)]


def check_line_targets(state: State, item_ids: list[str]) -> list[str]:
  """Advisory lines for live slices whose Check commands name what the tree does not hold.

  Two kinds, both of which exit 0 or fail for the wrong reason before round 1: a
  project path argument that does not exist under `state.root`, and a literal `-run`
  or `-k` test name that no file in the tree holds. A path the slice's
  `files_section` names (or a directory above or below one it names) and a name its
  Failing tests section holds are what the slice will create, so they are exempt.
  Commands are parsed, never run; a line marked `[AFTER LAND]` is skipped, and a
  regex or spaced test pattern is not judged. Lines come in item order, then word
  order, once per item and word or test name. The tree is walked at most once.
  """
  cfg = state.config
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  root = state.root.resolve()
  top_level: set[str] | None = None
  # (item id, kind, word or test name, path or flag, command), in output order.
  found: list[tuple[str, str, str, str, str]] = []
  unresolved: set[str] = set()
  for item_id in item_ids:
    item = state.index.get(item_id)
    sl = state.slices.get(item_id)
    check = sl.section("Check") if sl is not None else None
    if item is None or item.status in skip or check is None:
      continue
    if top_level is None:
      top_level = {entry.name for entry in state.root.iterdir()}
    named = queries.item_paths(state, item_id, top_level=top_level) if cfg.files_section else []
    failing = sl.section("Failing tests")
    failing_body = failing.body if failing is not None else ""
    seen: set[tuple[str, str]] = set()
    for command in _check_commands(check.body):
      try:
        commands = shell_commands(command)
      except ValueError:
        continue  # unbalanced quotes: not a command to read
      for words in commands:
        for kind, word, detail in _targets(words, top_level):
          if (kind, word) in seen:
            continue
          seen.add((kind, word))
          if kind == "path":
            if _exists(root, detail) or _named_by(detail, named):
              continue
          elif word in failing_body:
            continue
          else:
            unresolved.add(word)
          found.append((item_id, kind, word, detail, command))
  held = _held_in_tree(state.root, unresolved) if unresolved else set()
  lines: list[str] = []
  for item_id, kind, word, detail, command in found:
    if kind == "path":
      tail = f", or name it in {cfg.files_section} if the slice creates it" if cfg.files_section else ""
      lines.append(
        f"{item_id} / Check: {word} does not exist in the tree (in `{command}`); fix the path{tail}"
      )
    elif word not in held:
      lines.append(
        f"{item_id} / Check: no file in the tree holds {word} for {detail} (in `{command}`); "
        "a runner that matches no test exits 0, so fix the name or name the test in Failing tests"
      )
  return lines


def changelog_spec_warnings(state: State, item_ids: list[str]) -> list[str]:
  """Advisory lines for live slices whose spec sends the changelog entry the wrong way.

  Only while `changelog_path` is set, since then a slice writes its entry with
  `slicer changelog add` instead of editing that file. Three kinds: a text line that
  leads with `changelog_path` (a list marker, bold, backtick and `./` may come first);
  a `files_section` path in a missing directory named for a changelog that is not
  `changelog_entries_dir`; and a `changelog add` line for the slice's own id whose
  `--text` value is double-quoted, or single-quoted with an apostrophe inside. A path
  mid-line, another item's id and done or retired slices are not judged. Lines come
  in item order, then section order, then kind order, once per item, section and kind
  (the directory kind once per path). The project root is listed at most once.
  """
  cfg = state.config
  if not cfg.changelog_path:
    return []
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  changelog = cfg.changelog_path.replace("\\", "/")
  lead = re.compile(_LEAD_PREFIX + re.escape(changelog) + _LEAD_SUFFIX)
  entries_dir = cfg.changelog_entries_dir.replace("\\", "/").strip("/")
  root = state.root.resolve()
  top_level: set[str] | None = None
  lines: list[str] = []
  for item_id in item_ids:
    item = state.index.get(item_id)
    sl = state.slices.get(item_id)
    if item is None or sl is None or item.status in skip:
      continue
    entry = ops._entry_rel(cfg, item_id)
    files = sl.section(cfg.files_section) if cfg.files_section else None
    for section in sl.sections:
      where = f"{item_id} / {section.heading}"
      read = fence_lines(section.body)
      if any(kind == "text" and lead.match(line) for line, kind in read):
        lines.append(
          f"{where}: a line starts with {changelog} as a file to edit; this project writes "
          f"changelog entries one file per slice, so name {entry} (written by slicer "
          f"changelog add {item_id}) instead"
        )
      if section is files:
        if top_level is None:
          top_level = {child.name for child in state.root.iterdir()}
        for path in queries.item_paths(state, item_id, top_level=top_level):
          if _other_changelog_dir(path, entries_dir) and not _exists(root, path):
            lines.append(
              f"{where}: {path} is not the changelog entries directory; entries live in "
              f"{entries_dir}/, so name {entry}"
            )
      double, apostrophe = _changelog_add_quoting(
        item_id, [line for line, kind in read if kind != "fence"],
      )
      if double:
        lines.append(
          f"{where}: the slicer changelog add {item_id} text is double-quoted, which the "
          "shell expands; single-quote it with no apostrophe inside"
        )
      if apostrophe:
        lines.append(
          f"{where}: the slicer changelog add {item_id} text holds an apostrophe, which "
          "ends the single-quoted string early; reword it without one"
        )
  return lines


def _other_changelog_dir(path: str, entries_dir: str) -> bool:
  """Whether a directory of `path` is named for a changelog and `path` is outside `entries_dir`.

  The directories are every part of a path ending in a slash, else every part but the
  last; the name matches case-insensitively.
  """
  bare = path.rstrip("/")
  folders = bare.split("/") if path.endswith("/") else bare.split("/")[:-1]
  if not any("changelog" in folder.casefold() for folder in folders):
    return False
  return bare != entries_dir and not bare.startswith(f"{entries_dir}/")


def _changelog_add_quoting(item_id: str, lines: list[str]) -> tuple[bool, bool]:
  """`(double-quoted, apostrophe)`: how the lines quote `changelog add ITEM_ID --text`.

  The id must be the whole word after `changelog add`, in any case. Then the first
  `--text` after it, with `=` or whitespace, is read: a double quote is the first kind;
  a single quote not starting one apostrophe-free string that closes before whitespace,
  a backtick, light punctuation or the line end is the second. Any other value is not
  judged.
  """
  double = apostrophe = False
  want = item_id.casefold()
  for line in lines:
    for add in _CHANGELOG_ADD.finditer(line):
      if add.group(1).casefold() != want:
        continue
      flag = _TEXT_FLAG.search(line, add.end())
      if flag is None:
        continue
      at = flag.end()
      if line.startswith('"', at):
        double = True
      elif line.startswith("'", at) and not _SINGLE_QUOTED.match(line, at):
        apostrophe = True
  return double, apostrophe


def _check_commands(body: str, *, after_land: bool = False) -> list[str]:
  """Command texts in a Check body: each backticked span on a text line, each code line.

  A line marked `[AFTER LAND]` is left out unless `after_land` is true.
  """
  out: list[str] = []
  for line, kind in fence_lines(body):
    if not after_land and _AFTER_LAND in line:
      continue  # needs what main does not have yet
    if kind == "code" and line.strip():
      out.append(line.strip())
    elif kind == "text":
      out.extend(span.group(0)[1:-1] for span in queries.BACKTICK_SPAN.finditer(line))
  return out


def _targets(words: list[str], top_level: set[str]) -> list[tuple[str, str, str]]:
  """`(kind, word, detail)` for each path argument and literal test name, in word order.

  A `path` has the word as written and, as detail, the path `paths.path_token` reads
  from it; a `test` has one piece of a filter's value and, as detail, the flag.
  """
  out: list[tuple[str, str, str]] = []
  at = 0
  while at < len(words):
    word = words[at]
    at += 1
    if word and set(word) <= _REDIRECT_CHARS:
      at += 1  # the target may be an output file the command writes
      continue
    flag, eq, value = word.partition("=")
    if not eq and word in _TEST_NAME_FLAGS and at < len(words):
      flag, value = word, words[at]
      at += 1
    elif not (eq and flag in _TEST_NAME_FLAGS):
      flag = ""
    if flag:
      out.extend(("test", piece, flag) for piece in _test_name_pieces(value))
      continue
    # `paths.path_token` refuses `~`, `:`, `$` and `=` already; the rule says so outright.
    if word.startswith(("-", "/", "~", "..")) or any(mark in word for mark in ("://", "$", "=")):
      continue
    bare = word.removesuffix("/...")  # a recursive package pattern
    if bare in (".", "./", "..."):
      continue  # the root (`path_token` refuses these too)
    path = paths.path_token(bare, top_level=top_level)
    if path is not None:
      out.append(("path", word, path))
  return out


def _test_name_pieces(value: str) -> list[str]:
  """The literal test names in a filter value, or none when any piece is a pattern.

  A leading `^`, a trailing `$` and every `*` are dropped; `|` separates names and a
  `/` starts a Go subtest. A piece that is not a plain identifier holding a letter
  means the value is a regex or spaced pattern, which is not judged.
  """
  pieces: list[str] = []
  for part in value.removeprefix("^").removesuffix("$").replace("*", "").split("|"):
    piece = part.split("/", 1)[0]
    if not _TEST_NAME.fullmatch(piece) or not any(char.isalpha() for char in piece):
      return []
    pieces.append(piece)
  return pieces


def _exists(root: Path, path: str) -> bool:
  full = (root / path).resolve()
  if not full.is_relative_to(root):
    return False
  return full.exists()


def _named_by(path: str, named: list[str]) -> bool:
  """Whether a Files path is `path`, sits below it, or is a directory `path` sits under."""
  path = path.rstrip("/")
  for name in named:
    name = name.rstrip("/")
    if path == name or name.startswith(f"{path}/") or path.startswith(f"{name}/"):
      return True
  return False


def _held_in_tree(root: Path, names: set[str]) -> set[str]:
  """The names some file under `root` holds, in one walk that stops when all are found."""
  missing = {name: name.encode("utf-8") for name in names}
  held: set[str] = set()
  for rel in refs.walk_files(root):
    if not missing:
      break
    try:
      data = (root / rel).read_bytes()
    except OSError:
      continue
    for name, needle in list(missing.items()):
      if needle in data:
        held.add(name)
        del missing[name]
  return held


def check_line_counts(state: State, item_ids: list[str]) -> list[str]:
  """Advisory lines for live slices whose Check line states a unittest `-k` test count
  that the tree and the Failing tests section do not give.

  A text line is judged when it holds one backticked span, one count such as "runs 4
  tests" outside it, and the span is one `python -m unittest` command `_unittest_selection`
  reads. The count expected is the existing tests `-k` selects, read by
  `unittest_scan.test_ids` without importing, plus the Failing tests names `-k` matches
  that are not among them. A scan with anything uncertain, `[AFTER LAND]` lines and fenced
  lines are not judged. Lines come in item order, then Check line order, once per item and
  line; each start, top and pattern is scanned at most once per call.
  """
  cfg = state.config
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  root = state.root.resolve()
  scans: dict[tuple[Path, Path, str], unittest_scan.TestScan | None] = {}
  lines: list[str] = []
  for item_id in item_ids:
    item = state.index.get(item_id)
    sl = state.slices.get(item_id)
    check = sl.section("Check") if sl is not None else None
    if item is None or item.status in skip or check is None:
      continue
    failing = sl.section("Failing tests")
    names = _failing_test_names(failing.body) if failing is not None else []
    seen: set[str] = set()
    for line, kind in fence_lines(check.body):
      if kind != "text" or _AFTER_LAND in line or line in seen:
        continue
      spans = queries.BACKTICK_SPAN.findall(line)
      claims = _COUNT_CLAIM.findall(queries.BACKTICK_SPAN.sub(" ", line))
      if len(spans) != 1 or len(claims) != 1:
        continue
      command = spans[0][1:-1]
      try:
        commands = shell_commands(command)
      except ValueError:
        continue  # unbalanced quotes: not a command to read
      selection = _unittest_selection(commands[0]) if len(commands) == 1 else None
      if selection is None:
        continue
      start, top, pattern, values = selection
      start_dir = (root / start).resolve()
      top_dir = (root / top).resolve()
      if not (
        top_dir.is_relative_to(root) and start_dir.is_relative_to(top_dir)
        and top_dir.is_dir() and start_dir.is_dir()
      ):
        continue  # a missing path is `check_line_targets`' warning
      key = (start_dir, top_dir, pattern)
      if key not in scans:
        scans[key] = unittest_scan.test_ids(
          root, start_dir.relative_to(root).as_posix(), top_dir.relative_to(root).as_posix(), pattern,
        )
      scan = scans[key]
      if scan is None or scan.uncertain:
        continue
      patterns = [unittest_scan.select_pattern(value) for value in values]
      existing = [full for full in scan.ids if any(fnmatchcase(full, p) for p in patterns)]
      held = {full.rsplit(".", 1)[-1] for full in existing}
      new = [
        name for name in names
        if name not in held and any(fnmatchcase(name, p) for p in patterns)
      ]
      stated = int(claims[0])
      expected = len(existing) + len(new)
      if stated == expected:
        continue
      seen.add(line)
      lines.append(
        f"{item_id} / Check: -k {' -k '.join(values)} selects {expected} tests "
        f"({len(existing)} in the tree, {len(new)} more named in Failing tests), not the "
        f"{stated} this line states (in `{command}`); fix the count or the pattern"
      )
  return lines


def _failing_test_names(body: str) -> list[str]:
  """Method names the backticked spans of a Failing tests body give, each once.

  A span counts when its last dotted component is an identifier starting with `test`,
  so `Class.test_name` gives `test_name`.
  """
  names: list[str] = []
  for span in queries.BACKTICK_SPAN.findall(body):
    name = span[1:-1].strip().rsplit(".", 1)[-1]
    if name.startswith("test") and name.isidentifier() and name not in names:
      names.append(name)
  return names


def _unittest_selection(words: list[str]) -> tuple[str, str, str, list[str]] | None:
  """`(start, top, pattern, -k values)` of one `python -m unittest` command, or None.

  Anything before `-m unittest` (an interpreter, assignments) is passed over; then an
  optional `discover`, then only the options in `_UNITTEST_VALUES` and `_UNITTEST_FLAGS`,
  each value in its own word. `-s`, `-t` and `-p` need `discover`, as unittest's main
  parser does not take them. A positional argument, any other option, an equals-sign
  form or no `-k` gives None. The defaults are unittest's.
  """
  at = next(
    (n + 2 for n in range(len(words) - 1) if words[n] == "-m" and words[n + 1] == "unittest"),
    None,
  )
  if at is None:
    return None
  discover = at < len(words) and words[at] == "discover"
  if discover:
    at += 1
  start, top, pattern = ".", "", "test*.py"
  values: list[str] = []
  while at < len(words):
    word = words[at]
    at += 1
    if word in _UNITTEST_FLAGS:
      continue
    dest = _UNITTEST_VALUES.get(word)
    if dest is None or at == len(words) or (dest in ("s", "t", "p") and not discover):
      return None
    value = words[at]
    at += 1
    if dest == "k":
      values.append(value)
    elif dest == "s":
      start = value
    elif dest == "t":
      top = value
    elif dest == "p":
      pattern = value
  if not values:
    return None
  return start, top or start, pattern, values


def check_line_commands(state: State, item_ids: list[str]) -> list[str]:
  """Advisory lines for live slices whose Check commands start with something no shell runs.

  A relay runs each backticked span and each code line of Check as a command, so a span
  that quotes a key, flag, file name or placeholder holds or fails the run. Every line is
  read, `[HUMAN CHECK]` and `[AFTER LAND]` included; a code line starting with `#` is a
  shell comment and is skipped, and a text with unbalanced quotes is not judged. Leading
  NAME=value words are skipped; the next word is judged by `_not_a_command`. Lines come
  in item order, then command and word order, once per item and word.
  """
  cfg = state.config
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  lines: list[str] = []
  for item_id in item_ids:
    item = state.index.get(item_id)
    sl = state.slices.get(item_id)
    check = sl.section("Check") if sl is not None else None
    if item is None or item.status in skip or check is None:
      continue
    comments = {
      line.strip() for line, kind in fence_lines(check.body)
      if kind == "code" and line.strip().startswith("#")
    }
    seen: set[str] = set()
    for command in _check_commands(check.body, after_land=True):
      if command in comments:
        continue
      try:
        commands = shell_commands(command)
      except ValueError:
        continue  # unbalanced quotes: not a command to read
      for words in commands:
        at = 0
        while at < len(words) and _ASSIGNMENT.match(words[at]):
          at += 1
        if at == len(words):
          continue  # only assignments
        word = words[at]
        if word in seen or not _not_a_command(word):
          continue
        seen.add(word)
        lines.append(
          f"{item_id} / Check: {word} is not a command (in `{command}`); each backticked "
          "span and code line in Check is run as a command, so write keys, flags and file "
          "names in plain words"
        )
  return lines


def _not_a_command(word: str) -> bool:
  """Whether `word`, the first word of a command, is shaped like a key, flag or file name.

  A shell builtin or keyword and a word holding a slash are not judged; a word starting
  with a dash always is. Any other word is flagged only when it has a non-command shape
  (a character outside letters, digits and `._+-`, an underscore, a dot before a
  non-numeric suffix, or letters with no lowercase one) and is not on PATH, so PATH can
  only withhold the warning, never cause it.
  """
  if word in _SHELL_WORDS or "/" in word:
    return False
  if word.startswith("-"):
    return True
  shaped = (
    not _COMMAND_CHARS.fullmatch(word)
    or "_" in word
    or ("." in word and not word.rsplit(".", 1)[1].isdigit())
    or (any(char.isalpha() for char in word) and not any(char.islower() for char in word))
  )
  return shaped and shutil.which(word) is None


def unspecified_warnings(state: State) -> list[str]:
  """One advisory line per open or started slice with an empty required section.

  The test is `queries.live_spec_gaps`, the one `next` skips on. A placeholder Failing
  tests section is left to `vague_acceptance`, so one gap never gets two lines.
  """
  lines: list[str] = []
  for item in state.index.items:
    empty, _ = queries.live_spec_gaps(state, item)
    if empty:
      lines.append(
        f"{item.id} / {', '.join(empty)}: empty; next skips it as unspecified until filled "
        f"with slicer edit {item.id} --section NAME"
      )
  return lines


def files_anchor_warnings(state: State) -> list[str]:
  """One advisory line per live slice's `files_section` span whose anchor drops its path.

  `paths.bad_anchors` decides which spans: a comma list of ranges or `:LINE:COL` names
  no path, so that path is missing from the item's paths without a word. Done and
  retired slices keep their history as written. The project root is listed at most
  once, and only when some section has text to read. Lines come in item order, then
  span order.
  """
  cfg = state.config
  if not cfg.files_section:
    return []
  skip = {cfg.done_status}
  if cfg.retired_status:
    skip.add(cfg.retired_status)
  top_level: set[str] | None = None
  lines: list[str] = []
  for item in state.index.items:
    sl = state.slices.get(item.id)
    section = sl.section(cfg.files_section) if sl is not None else None
    if item.status in skip or section is None or not section.body.strip():
      continue
    if top_level is None:
      top_level = {entry.name for entry in state.root.iterdir()}
    for span, path in paths.bad_anchors(section.body, top_level=top_level):
      lines.append(
        f"{item.id} / {cfg.files_section}: {span} has an anchor that is not :N or :N-M, "
        f"so {path} is not in the item's paths; cite one range per span, such as {path}:N-M"
      )
  return lines


def _prompt_warnings(state: State) -> list[str]:
  """Prompt files merge as plain text; warn about typos and unresolved conflicts.

  Dotfiles (Finder's `.DS_Store`, editor swap files, `jsonio`'s temporary files) are
  never prompts and are skipped.
  """
  warnings = []
  known = {f"{name}.md": name for name in ai.PROMPT_NAMES}
  for path in sorted(state.prompts_dir.glob("*")):
    if path.name.startswith(".") or not path.is_file():
      continue
    name = known.get(path.name)
    if name is None:
      warnings.append(
        f"{path}: unknown prompt file; choose {', '.join(ai.PROMPT_NAMES)}; "
        "use `slicer ai show NAME` and `slicer ai set NAME --file FILE`"
      )
    elif jsonio.has_conflict_markers(path):
      warnings.append(
        f"{path}: prompt holds Git conflict markers; inspect with `slicer ai show {name}` "
        f"and replace with `slicer ai set {name} --file FILE`"
      )
  return warnings


def _gitignore_lines(state: State) -> list[str]:
  """Lines `init` writes that `.slicer/.gitignore` lacks, as one warning.

  A write in a linked worktree puts a missing line in the repo's `info/exclude` instead
  (the file is tracked), so only main can fix the file everyone shares.
  """
  try:
    missing = feedback.missing_gitignore_lines(state.root, ops.GITIGNORE_LINES)
  except (OSError, UnicodeDecodeError):
    return []  # advisory, like the lines themselves
  if not missing:
    return []
  return [
    f"{store.DIR_NAME}/{feedback.GITIGNORE_NAME} lacks {', '.join(missing)}; "
    "run `slicer setup-git --attributes` on main to add them"
  ]


def _sibling_collisions(state: State) -> list[str]:
  """New sibling ids that collide by case or have different titles here.

  An id both checkouts inherited from their merge base is one item that one side
  retitled, which merges cleanly, so only an id new on both sides can collide.
  """
  if not vcs.is_repo(state.root):
    return []
  warnings: list[str] = []
  ours_by_id = {item.id.casefold(): item for item in state.index.items}
  ours_head = vcs.resolve(state.root, "HEAD")
  for path, sibling in store.sibling_checkouts(state.root):
    inherited: set[str] | None = None  # read once per sibling, only for a possible clash
    for theirs in sibling.items:
      ours = ours_by_id.get(theirs.id.casefold())
      if ours is None or (ours.id == theirs.id and ours.title == theirs.title):
        continue
      if inherited is None:
        inherited = {value.casefold() for value in verify.inherited_ids(state, ours_head, path)}
      if theirs.id.casefold() in inherited:
        continue
      if ours.id != theirs.id:
        warnings.append(
          f"{ours.id} here and {theirs.id} in worktree {path.name} differ only in case; "
          "the slice files will collide on merge as one file on a case-insensitive filesystem. "
          "File this checkout's item under a new id before merging."
        )
      else:
        warnings.append(
          f"{theirs.id} is {ours.title!r} here but {theirs.title!r} in worktree "
          f"{path.name}; the two will collide on merge. File this checkout's item "
          f"under a new id before merging."
        )
  return warnings
