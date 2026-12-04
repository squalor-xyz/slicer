"""The local feedback log, `.slicer/feedback.md`.

A use-log an agent appends to while working in slicer: a friction, a bug, a
feature idea that is not a roadmap item yet. It is gitignored, never parsed back
into roadmap state, and never rendered. Callers hold the project lock.

`feedback-report` files entries as GitHub issues and remembers which ones in a
gitignored sidecar, `.slicer/feedback-reported.json`, so the log bytes are never
rewritten. An entry is known by the sha256 of its header and body.

Each entry also has the key of the tool feedback entry that ork, slicer and adj share
(`ork ai feedback`), so slicer and ork give one entry the same key and an append the
log already holds is not written twice. An entry written with the shared fields
stores them in its header; an older entry's key is computed from its kind and first
line, the way ork reads this log.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

from slicer import jsonio, store, vcs
from slicer.errors import StateError, reject_future_schema

LOG_NAME = "feedback.md"
KINDS = ("friction", "bug", "feature", "deterministic-check")
# The kinds of the shared entry. `bug` is slicer's older name for `friction`.
ENTRY_KINDS = ("friction", "feature", "deterministic-check")
DEFAULT_TOOL = "slicer"
GITIGNORE_NAME = ".gitignore"
SIDECAR_NAME = "feedback-reported.json"
SIDECAR_VERSION = 1
TITLE_LIMIT = 120
_HEADER = re.compile(
  r"^<!-- slicer-feedback at=(\S+) kind=(\S+?)"
  r"(?: key=(\S+) tool=(\S*) by=(\S*) project=(\S*)(?: run=(\S*))?)?"
  r"(?: item=(.*))? -->$"
)
_SLUG_OTHER = re.compile(r"[^a-z0-9-]")


def tool_slug(tool: str) -> str:
  """The tool's name in a key: lowercased, other characters as `-`, ends trimmed; `tool` if empty."""
  return _SLUG_OTHER.sub("-", tool.lower()).strip("-") or "tool"


def entry_key(tool: str, kind: str, proposal: str) -> str:
  """`tool-feedback-SLUG-HASH`, as ork's `ToolFeedbackKey` computes it."""
  slug = tool_slug(tool)
  kind = "friction" if kind == "bug" else kind
  norm = " ".join(proposal.split()).lower()
  digest = hashlib.sha256(f"{slug}\0{kind}\0{norm}".encode("utf-8")).hexdigest()[:8]
  return f"tool-feedback-{slug}-{digest}"


def _first_line(text: str) -> str:
  """The first non-empty line, stripped: what ork reads as an older entry's proposal."""
  return next((line.strip() for line in text.splitlines() if line.strip()), "")


def require_kind(kind: str) -> None:
  if kind not in KINDS:
    raise StateError(f"unknown feedback kind {kind!r}; choose one of {', '.join(KINDS)}", code="usage")


def _now() -> str:
  return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_path(root: Path) -> Path:
  return root / store.DIR_NAME / LOG_NAME


def sidecar_path(root: Path) -> Path:
  return root / store.DIR_NAME / SIDECAR_NAME


def _read_text(path: Path) -> str:
  return path.read_text(encoding="utf-8") if path.is_file() else ""


def _add_lines(path: Path, lines: list[str]) -> list[str]:
  """Append each of `lines` that `path` does not hold, in one write; return those added."""
  existing = _read_text(path)
  have = existing.splitlines()
  added = [line for line in lines if line not in have]
  if added:
    if existing and not existing.endswith("\n"):
      existing += "\n"
    jsonio.write_text(path, existing + "".join(f"{line}\n" for line in added))
  return added


def gitignore_path(root: Path) -> Path:
  return root / store.DIR_NAME / GITIGNORE_NAME


def missing_gitignore_lines(root: Path, names: tuple[str, ...]) -> list[str]:
  """The `names` that `.slicer/.gitignore` does not list, in the order given."""
  have = _read_text(gitignore_path(root)).splitlines()
  return [name for name in names if name not in have]


def add_gitignore_lines(root: Path, names: tuple[str, ...]) -> list[str]:
  """Add each missing `name` to the tracked `.slicer/.gitignore` and return those added.

  `init` and `setup-git --attributes` call it on purpose, so it never looks at linked
  worktrees the way `ensure_gitignore` does.
  """
  return _add_lines(gitignore_path(root), list(names))


def ensure_gitignore(root: Path, name: str = LOG_NAME) -> None:
  """Make git ignore `.slicer/<name>`. Plain file IO: no git writes, no staging.

  Normally that is a line in `.slicer/.gitignore`. In a linked worktree that file is
  tracked and shared with the branch, so a write there would put an unrelated change
  on the slice's commit; the line goes into the repo's `info/exclude` instead. The
  common write path takes the first branch without asking git anything.
  """
  if not missing_gitignore_lines(root, (name,)):
    return
  common = vcs.linked_worktree_common_dir(root)
  if common is None:
    _add_lines(gitignore_path(root), [name])
  else:
    # The exclude file is outside the worktree, where a sandbox may refuse writes; the
    # line is advisory there, so it never blocks the write it guards.
    try:
      _add_lines(common / "info" / "exclude", [f"**/{store.DIR_NAME}/{name}"])
    except (OSError, UnicodeDecodeError):
      pass


def _quoted(value: str) -> str:
  return quote(value, safe="")


def append(
  root: Path, kind: str, text: str | None, item: str | None, *, proposal: str | None = None,
  evidence: str | None = None, tool: str = DEFAULT_TOOL, by: str = "", project: str = "",
  run: str | None = None,
) -> tuple[dict[str, str], bool]:
  """Append one entry, or return the one the log already holds under its key.

  With `proposal` the entry is a shared one: the body is the proposal, a blank line and
  `evidence`, and the header carries the shared fields. Without it `text` is the body.
  The second value says whether the entry was already there; then nothing is written.
  """
  require_kind(kind)
  at = _now()
  if proposal is None:
    text = (text or "").rstrip("\n")
    if not text.strip():
      raise StateError("feedback text is empty", code="usage")
    key = entry_key(DEFAULT_TOOL, kind, _first_line(text))
    entry = {"at": at, "kind": kind, "key": key, "text": text}
    header = f"<!-- slicer-feedback at={at} kind={kind}"
  else:
    proposal = proposal.strip()
    evidence = (evidence or "").strip("\n")
    if not proposal or not evidence.strip():
      raise StateError("a shared feedback entry needs a proposal and evidence", code="usage")
    key = entry_key(tool, kind, proposal)
    text = f"{proposal}\n\n{evidence}"
    entry = {
      "at": at, "kind": kind, "key": key, "text": text, "tool": tool, "proposal": proposal,
      "evidence": evidence, "by": by, "project": project,
    }
    header = (
      f"<!-- slicer-feedback at={at} kind={kind} key={key} tool={_quoted(tool)} by={_quoted(by)} "
      f"project={_quoted(project)}"
    )
    if run:
      header += f" run={_quoted(run)}"
  for held in read(root):
    if held["key"] == key:
      return held, True
  ensure_gitignore(root)
  if item:
    entry["item"] = item
    header += f" item={item}"
  if proposal is not None and run:
    entry["run"] = run
  path = log_path(root)
  before = path.read_bytes().decode("utf-8") if path.is_file() else ""
  if before:
    # Keep earlier bytes as they are; only separate the new entry from them.
    before += ("" if before.endswith("\n") else "\n") + "\n"
  jsonio.write_text(path, f"{before}{header} -->\n{text}\n")
  return entry, False


def _entry(match: re.Match[str], text: str) -> dict[str, str]:
  """One parsed entry with its keys in the fixed order the JSON output uses."""
  at, kind, key, tool, by, project, run, item = match.groups()
  if key is None:
    entry = {"at": at, "kind": kind, "key": entry_key(DEFAULT_TOOL, kind, _first_line(text)), "text": text}
  else:
    proposal, _, evidence = text.partition("\n")
    entry = {
      "at": at, "kind": kind, "key": unquote(key), "text": text, "tool": unquote(tool),
      "proposal": proposal, "evidence": evidence.lstrip("\n"), "by": unquote(by),
      "project": unquote(project),
    }
  if item:
    entry["item"] = item
  if run is not None:
    entry["run"] = unquote(run)
  return entry


def _parse(root: Path) -> list[tuple[str, dict[str, str]]]:
  """Each entry with the header line it was read from."""
  path = log_path(root)
  if not path.is_file():
    return []
  heads: list[tuple[str, re.Match[str], list[str]]] = []
  for line in path.read_bytes().decode("utf-8").splitlines():
    match = _HEADER.match(line)
    if match:
      heads.append((line, match, []))
    elif heads:
      heads[-1][2].append(line)
  return [(line, _entry(match, "\n".join(body).strip("\n"))) for line, match, body in heads]


def read(root: Path) -> list[dict[str, str]]:
  return [entry for _, entry in _parse(root)]


def hashed(root: Path) -> list[tuple[str, dict[str, str]]]:
  """Each entry with the sha256 of its header line and body, the key a report is stored under."""
  return [
    (hashlib.sha256(f"{header}\n{entry['text']}".encode("utf-8")).hexdigest(), entry)
    for header, entry in _parse(root)
  ]


def issue_title(entry: dict[str, str]) -> str:
  """`[kind] first line`, cut so the whole title is at most TITLE_LIMIT characters."""
  lines = entry["text"].strip().splitlines()
  title = f"[{entry['kind']}] {lines[0].strip() if lines else ''}".rstrip()
  if len(title) > TITLE_LIMIT:
    title = title[:TITLE_LIMIT - 1].rstrip() + "\u2026"
  return title


def issue_body(entry: dict[str, str]) -> str:
  head = [f"Kind: {entry['kind']}", f"At: {entry['at']}"]
  if "item" in entry:
    head.append(f"Item: {entry['item']}")
  return (
    "\n".join(head) + "\n\n" + entry["text"] + "\n\n"
    + "Filed by `slicer feedback-report` from a local `slicer feedback` entry.\n"
  )


def reported(root: Path) -> list[dict[str, object]]:
  """The sidecar's records in append order; empty when nothing was filed."""
  path = sidecar_path(root)
  if not path.is_file():
    return []
  data = jsonio.read(path)
  if not isinstance(data, dict) or not isinstance(data.get("reported"), list):
    raise StateError(f"{path}: expected {{version, reported: [...]}}", code="corrupt")
  if isinstance(data.get("version"), int):
    reject_future_schema(str(path), data["version"], SIDECAR_VERSION)
  return list(data["reported"])


def reported_hashes(root: Path, repo: str) -> set[str]:
  """Entries already filed to `repo`. GitHub names are case-insensitive, so this is too."""
  return {
    str(record.get("entry")) for record in reported(root)
    if isinstance(record, dict) and str(record.get("repo", "")).casefold() == repo.casefold()
  }


def record(root: Path, entry_hash: str, repo: str, issue: int, url: str) -> None:
  """Append one filed issue to the sidecar, gitignoring it first. Callers hold the lock."""
  ensure_gitignore(root, SIDECAR_NAME)
  records = reported(root) + [{"entry": entry_hash, "repo": repo, "issue": issue, "url": url}]
  jsonio.write(sidecar_path(root), {"version": SIDECAR_VERSION, "reported": records})


def export(root: Path, dest: Path, *, force: bool) -> None:
  """Copy the log's exact bytes to `dest`, which may be anywhere."""
  source = log_path(root)
  if not source.is_file():
    raise StateError(f"no feedback log at {source}; nothing to write", code="usage")
  data = source.read_bytes()
  if dest.resolve() == source.resolve():
    raise StateError("--out cannot be the feedback log itself", code="state")
  if dest.exists() and not force:
    if dest.is_dir() or dest.read_bytes() != data:
      raise StateError(f"{dest} already exists with different content; pass --force to replace it",
        code="state")
  jsonio.write_bytes(dest, data)
