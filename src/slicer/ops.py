"""Command semantics, shared by the CLI and the TUI.

Every mutation goes through here so the two front ends cannot drift apart,
and so each one records the same log entry.
"""

from __future__ import annotations

import errno
import json
import re
import shlex
from contextlib import ExitStack, contextmanager
from uuid import uuid4
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Mapping, Sequence

from slicer import (
  ai, changelog, feedback, graph, ids, jsonio, outline, prose, refs, relayrun, render, roles,
  store, templates, vcs, verify,
)
from slicer.config import CONFIG_NAME, Config
from slicer.errors import ChangelogError, ConfigError, RenderError, StateError
from slicer.model import (
  CATALOG_ACTIVE, CATALOG_RETIRED, CatalogRecord, Index, Item, LogEntry, NoteRecord,
  PassInfo, Readiness, Section, Slice, canonical_kind, effort_rank, extract_boundary,
  is_unscored, spec_digest, successor_would_cycle,
)
from slicer.queries import (
  _blockers, _missing_spec, _reclaim_check, actor, check_start_to, custom_queue, held_flags,
  slivers_of,
)
from slicer.roles import RoleMatrix, RoleRow, RoleRule, RoleWhen
from slicer.store import LazySlices, SliceFiles, State


GITATTRIBUTES = """\
# slicer manages this file. History is append-only, so union-merge combines the
# lines both sides added instead of conflicting when branches land in parallel.
log.jsonl merge=union

# render/ is a generated projection of index.json, never merged by hand. The
# slicer-generated driver is optional: without it a merge may leave conflict markers
# or one side's rows in render/, and the next slicer write regenerates the stale
# files from index.json. With it the merge keeps the current branch's copy instead of
# writing markers. The name resolves only once a clone defines the driver
# (one-time, per clone -- slicer's git allowlist cannot run `git config` for you):
#   git config merge.slicer-generated.name "keep the current branch's generated files"
#   git config merge.slicer-generated.driver true
render/ROADMAP.md merge=slicer-generated
render/ROADMAP.html merge=slicer-generated
render/slices/*.md merge=slicer-generated
render/RELAY-ROLES.md merge=slicer-generated

# index.json is merged by the slicer-index driver, which matches items by id and
# fields by name: independent edits merge, next_id takes the larger value so ids are
# never reused, and only a true disagreement stays a conflict. Also defined once per clone:
#   git config merge.slicer-index.name "keep the larger next_id when merging the index"
#   git config merge.slicer-index.driver "slicer merge-index %O %A %B"
index.json merge=slicer-index

# relay-roles.json is merged by the slicer-relay-roles driver, which matches rows and
# rules by id: independent edits merge, a row or rule both sides added under one id
# keeps both with a fresh id for the side merged in, the id counters move past every id
# issued, and a same-field disagreement is refused with the file left as it was. Also
# defined once per clone:
#   git config merge.slicer-relay-roles.name "keep both sides' relay roles rows and rules with fresh ids"
#   git config merge.slicer-relay-roles.driver "slicer merge-relay-roles %O %A %B"
relay-roles.json merge=slicer-relay-roles

# A slice's JSON is merged by the slicer-slice driver, which matches sections by heading
# and occurrence and object fields by name, and keeps the union of both sides' notes:
# edits to different sections merge, and only a value both sides changed differently is
# refused, with the file left as it was. Open slices sit in slices/, finished and retired
# ones one folder down. Also defined once per clone:
#   git config merge.slicer-slice.name "merge slice sections by heading and notes by text"
#   git config merge.slicer-slice.driver "slicer merge-slice %O %A %B"
slices/*.json merge=slicer-slice
slices/*/*.json merge=slicer-slice
"""


# The lines `init` writes to `.slicer/.gitignore`: files slicer makes that git must not track.
GITIGNORE_LINES = (
  feedback.LOG_NAME, feedback.SIDECAR_NAME, relayrun.LEDGER_NAME, store.LOCK_NAME,
)


def write_gitattributes(root: Path) -> tuple[Path, bool]:
  """Write `.slicer/.gitattributes` from the template, and only when its bytes differ.

  `init` and `setup-git --attributes` share it, so a project that predates a template
  line can take it without `init --force`, which also rewrites config and templates.
  Returns the path and whether this call changed it. The caller holds the project lock.
  """
  path = root / store.DIR_NAME / store.GITATTRIBUTES_NAME
  data = GITATTRIBUTES.encode("utf-8")
  try:
    current: bytes | None = path.read_bytes()
  except FileNotFoundError:
    current = None
  if current == data:
    return path, False
  jsonio.write_bytes(path, data)
  return path, True


def init_project(
  root: Path, *, force: bool = False, id_prefix: str | None = None,
  id_width: int | None = None, starting_id: str | None = None,
) -> Path:
  """Create tracking files only after the proposed id scheme is validated.

  Forced initialization resets config and templates, but retains an existing
  index's scheme and counter unless explicitly changed on an empty queue.
  """
  base = root / store.DIR_NAME
  if (base / CONFIG_NAME).exists() and not force:
    raise StateError(
      f"{base} already exists; pass --force to overwrite its config and templates",
      code="already_exists",
    )
  index_path = base / store.INDEX_NAME
  existing = Index.from_dict(jsonio.read(index_path)) if index_path.is_file() else None
  cfg = Config()
  if existing is not None:
    cfg.id_prefix, cfg.id_width = existing.id_prefix, existing.id_width
  if id_prefix is not None:
    cfg.id_prefix = id_prefix
  if id_width is not None:
    cfg.id_width = id_width
  try:
    # Loading supplies compatibility defaults for the bootstrap config's
    # status vocabulary; validate the same representation readers will see.
    Config.from_dict(cfg.to_dict())
  except ConfigError as exc:
    # Invalid CLI choices are usage errors, not an unreadable stored config.
    if id_prefix is not None or id_width is not None:
      raise StateError(str(exc), code="usage") from exc
    raise
  scheme_changed = existing is not None and (
    cfg.id_prefix, cfg.id_width
  ) != (existing.id_prefix, existing.id_width)
  if scheme_changed and existing.items:
    raise StateError(
      f"{base} already has items; its id prefix and width cannot change. "
      "Use `id-prefix` for a case-only change, or initialize a new queue",
      code="state",
    )
  next_id = None
  if starting_id is not None:
    next_id = ids.starting_number(starting_id, cfg.id_prefix, cfg.id_width)
    if existing is not None and existing.items:
      raise StateError(
        f"{base} already has items; a starting id would move the counter over live ids. "
        "Use `add --id` instead",
        code="state",
      )
  index = existing if existing is not None else Index()
  index.id_prefix, index.id_width = cfg.id_prefix, cfg.id_width
  if next_id is not None:
    index.next_id = next_id
  jsonio.write(base / CONFIG_NAME, cfg.to_dict())
  if existing is None or scheme_changed or next_id is not None:
    jsonio.write(index_path, index.to_dict())
  for name, content in templates.defaults().items():
    jsonio.write_text(base / store.TEMPLATES_DIR / name, content)
  write_gitattributes(root)
  feedback.add_gitignore_lines(root, GITIGNORE_LINES)
  (base / store.SLICES_DIR / cfg.done_dir).mkdir(parents=True, exist_ok=True)
  return base


def _now() -> str:
  return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(
  state: State, item: str, action: str, frm: str = "", to: str = "", note: str = "", by: str = ""
) -> None:
  state.log(LogEntry(when=_now(), item=item, action=action, frm=frm, to=to, note=note, by=by))


def _fmt(value: object) -> str:
  """Render a field value compactly for a one-line history note."""
  if isinstance(value, list):
    return ",".join(value) or "-"
  return str(value) if value not in (None, "") else "-"


# Fields that land on one line of a roadmap table cell. A newline in any of
# them ends the table early, so they are refused on the way in rather than
# mangled on the way out.
ONE_LINE_FIELDS = (
  "title",
  "short_title",
  "size",
  "findings",
  "pass_key",
  "group",
)


def _clean(value: object) -> object:
  """Drop empty/whitespace entries from a list field, so `--depends-on ""`
  (and the like) clears to `[]` rather than storing a phantom `['']`."""
  if isinstance(value, list):
    return [v for v in value if str(v).strip()]
  return value


def valid_wave(value: object) -> int | None:
  """A wave as stored: an integer >= 1, or None for none.

  The CLI and the TUI hand over text, an outline hands over an integer. Empty
  text clears the wave, as `--effort` has `--no-effort`; anything else that is
  not a whole number >= 1 is a usage error, raised before any state changes.
  """
  if value is None:
    return None
  if isinstance(value, str):
    text = value.strip()
    if not text:
      return None
    if text.isascii() and text.isdigit():
      value = int(text)
  if isinstance(value, bool) or not isinstance(value, int) or value < 1:
    raise StateError(f"wave must be an integer >= 1, not {value!r}; '' clears it", code="usage")
  return value


def _reject_bad_text(**fields: object) -> None:
  """Refuse text that cannot survive a roadmap row. Call before mutating.

  `add` allocates an id before it builds the item, and `set_fields` mutates in
  place, so anything raised half way through leaves state inconsistent in
  memory. Everything is checked up front for that reason.
  """
  title = fields.get("title")
  if title is not None and not str(title).strip():
    raise StateError("a title cannot be blank", code="blank_title")
  for key in ONE_LINE_FIELDS:
    value = fields.get(key)
    if value is not None and "\n" in str(value):
      raise StateError(f"{key} cannot contain a newline", code="newline_in_field")
  for tree in fields.get("trees") or []:
    if "\n" in str(tree):
      raise StateError("a tree name cannot contain a newline", code="newline_in_field")
  for flag in fields.get("flags") or []:
    if "\n" in str(flag):
      raise StateError("a flag cannot contain a newline", code="newline_in_field")


def _valid_score(name: str, value: object) -> int:
  """An Eisenhower axis is an integer 1-3. Reject anything else, naming it."""
  try:
    n = int(value)  # type: ignore[arg-type]
  except (TypeError, ValueError):
    raise StateError(f"{name} must be a number 1-3, not {value!r}", code="state") from None
  if not 1 <= n <= 3:
    raise StateError(f"{name} must be 1, 2 or 3, not {n}", code="state")
  return n


def _check_depends(state: State, proposed: dict[str, list[str]], new: Item | None = None) -> None:
  """Refuse dependency lists that would leave state `check` rejects.

  `proposed` maps each item id being changed to its new `depends_on`; `new` is
  an item `add` has not appended yet. Every problem is collected before
  anything is written, the all-or-nothing rule import already follows. Edges
  the change does not touch are left alone, so a dangling edge or cycle that
  predates it still reaches `check` instead of blocking unrelated edits.
  """
  index = state.index
  after = replace(index, items=[
    replace(it, depends_on=proposed[it.id]) if it.id in proposed else it
    for it in index.items
  ] + ([new] if new is not None else []))
  problems: list[str] = []
  code = "state"
  dangling = {(item_id, dep) for item_id, dep in graph.dangling(after) if item_id in proposed}
  for item_id, deps in proposed.items():
    old = [] if new is not None and item_id == new.id else index.require(item_id).depends_on
    for dep in deps:
      if (item_id, dep) in dangling:
        code = "no_such_item"
        hint = ""
        if "," in dep or " " in dep:
          hint = "; --depends-on takes one id and is repeatable (--depends-on S1 --depends-on S2)"
        problems.append(f"{item_id}: depends on unknown id {dep!r}{hint}")
      elif dep == item_id:
        problems.append(f"{item_id}: cannot depend on itself")
      elif (
        state.config.retired_status
        and state.config.retired_status not in state.config.satisfying_statuses()
        and after.require(dep).status == state.config.retired_status
        and after.require(item_id).status not in {
          status for status in (state.config.retired_status, state.config.done_status) if status
        }
      ):
        problems.append(f"{item_id}: {dep} is retired and can never be done; restore it or drop the dependency")
      elif dep not in old:
        loop = graph.path(after, dep, item_id)
        if loop is not None:
          problems.append(f"{item_id}: depending on {dep} closes a cycle: " + " -> ".join([item_id] + loop))
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was changed.", code=code)


def filing_key(value: object) -> str:
  """Normalize an explicitly supplied filing identity."""
  if value is None:
    return ""
  if not isinstance(value, str) or not value.strip():
    raise StateError("key cannot be blank; omit it for an unkeyed item", code="blank_key")
  return value.strip()


def keyed_item(state: State, key: str) -> Item | None:
  """Look up identity across every status in this checkout."""
  return next((item for item in state.index.items if key and item.key == key), None)


def _check_parent(state: State, item_id: str | None, parent: str) -> None:
  """Refuse a parent that would break the one-level rule. Empty clears, so it passes.

  `item_id` is None while an item is being filed: it has no id yet and no slivers.
  """
  if not parent:
    return
  if parent == item_id:
    raise StateError(
      f"{item_id} cannot be its own parent; give it the slice it is a sliver of, "
      f"or clear it with `set {item_id} --parent ''`", code="parent_self",
    )
  target = state.index.require(parent)
  if target.parent:
    raise StateError(
      f"{parent} is itself a sliver of {target.parent}, so it cannot be a parent; "
      f"give {item_id or 'the new item'} {target.parent} as its parent instead, or clear "
      f"{parent}'s parent with `set {parent} --parent ''`", code="parent_nested",
    )
  kids = slivers_of(state, item_id) if item_id else []
  if kids:
    raise StateError(
      f"{item_id} has slivers ({', '.join(k.id for k in kids)}), so it cannot be a sliver "
      f"itself; clear their parents with `set {' '.join(k.id for k in kids)} --parent ''` "
      "first, or leave it without a parent", code="parent_nested",
    )


def _refuse_id_taken_elsewhere(state: State, item_id: str) -> None:
  """Refuse an explicit id that a sibling checkout filed itself, not inherited.

  Two checkouts that each file a new item under one id collide on merge, and
  `check` warns only after the write. Refusing here keeps the write from
  happening. An id both checkouts inherited from their merge base is one item,
  not a clash, so it is left to `ids.allocate`, which refuses it as present.
  """
  if not vcs.is_repo(state.root):
    return
  ours_head = vcs.resolve(state.root, "HEAD")
  for path, sibling in store.sibling_checkouts(state.root):
    folded = item_id.casefold()
    theirs = next((it for it in sibling.items if it.id.casefold() == folded), None)
    if theirs is None:
      continue
    inherited = {value.casefold() for value in verify.inherited_ids(state, ours_head, path)}
    if folded in inherited:
      continue
    if theirs.id != item_id:
      raise StateError(
        f"id {item_id} differs only in case from {theirs.id}, filed in worktree "
        f"{path.name} as {theirs.title!r}; on a case-insensitive filesystem they "
        "would be the same file. Use `slicer next-id` for a free id, or leave out --id",
        code="case_collision",
      )
    raise StateError(
      f"id {item_id} is already filed in worktree {path.name} as {theirs.title!r}, and this "
      "checkout did not inherit it from their merge base, so the two would collide on merge. "
      "Use `slicer next-id` for a free id, or leave out --id",
      code="id_taken_elsewhere",
    )


def add(
  state: State, title: str, *, item_id: str | None = None, id_floor: int = 0,
  section: str | None = None, body: str = "", **fields: object,
) -> Item:
  """Append a roadmap entry. It has no slice file until it is promoted.

  With `section`, the entry gets its slice in the same call: seeded as `promote`
  seeds it, with `body` in that section, so a follow-up keeps its evidence. The
  history is the add, promote and edit the three-command form leaves. A keyed
  retry returns the existing item and ignores `section` and `body`.
  """
  cfg = state.config
  key = filing_key(fields.get("key"))
  existing = keyed_item(state, key)
  if existing is not None:
    return existing
  _reject_bad_text(title=title, **fields)
  wave = valid_wave(fields.get("wave"))
  discovered_from = fields.get("discovered_from") or ""
  if discovered_from:
    state.index.require(discovered_from)
  parent = str(fields.get("parent") or "")
  _check_parent(state, None, parent)
  if item_id is not None:
    _refuse_id_taken_elsewhere(state, item_id)
  new_id = ids.allocate(state.index, item_id, floor=id_floor)
  # An omitted pass (None) inherits the previous item's; an explicit empty one
  # files the item with no pass, the same meaning `set --pass ''` has.
  pass_key = fields.get("pass_key")
  if pass_key is None:
    pass_key = state.index.items[-1].pass_key if state.index.items else ""
  item = Item(
    id=new_id,
    key=key,
    title=title,
    short_title=str(fields.get("short_title") or title),
    status=str(fields.get("status") or cfg.open_status),
    has_slice=section is not None,
    size=str(fields.get("size") or ""),
    trees=_clean(list(fields.get("trees") or [])),
    findings=str(fields.get("findings") or ""),
    discovered_from=discovered_from,
    parent=parent,
    pass_key=str(pass_key),
    wave=wave,
    depends_on=_clean(list(fields.get("depends_on") or [])),
    importance=_valid_score("importance", fields["importance"]) if fields.get("importance") is not None else 2,
    urgency=_valid_score("urgency", fields["urgency"]) if fields.get("urgency") is not None else 2,
    effort=_valid_score("effort", fields["effort"]) if fields.get("effort") is not None else None,
  )
  if item.status not in cfg.statuses:
    raise StateError(f"unknown status {item.status!r}; known: {sorted(cfg.statuses)}")
  if item.depends_on:
    _check_depends(state, {item.id: item.depends_on}, new=item)
  # In the index first: the slice's folder follows the item's status. The slice
  # is written before the index, the order `promote` writes them in.
  state.index.items.append(item)
  if section is not None:
    sl = _seeded_slice(cfg, item)
    filled = sl.section(section)
    if filled is None:
      sl.sections.append(Section(heading=section, body=body))
    else:
      filled.body = body
    state.save_slice(sl)
  state.save_index()
  _record(state, item.id, "add", to=item.status, note=title)
  if section is not None:
    _record(state, item.id, "promote")
    _record(state, item.id, "edit", note=section)
  return item


def _refuse_catalog_prefix(index: Index) -> None:
  """Catalog ids and item ids are different sequences and must not share a prefix."""
  if index.catalog.id_prefix.casefold() == index.id_prefix.casefold():
    raise StateError(
      f"catalog id prefix {index.catalog.id_prefix!r} matches the item prefix "
      f"{index.id_prefix!r}; catalog ids would collide with item ids",
      code="state",
    )


def _refuse_catalog_case(index: Index, new_id: str) -> None:
  folded = new_id.casefold()
  clash = next((item.id for item in index.items if item.id.casefold() == folded), None)
  if clash is None:
    clash = next(
      (record.id for record in index.catalog.records if record.id.casefold() == folded),
      None,
    )
  if clash is not None:
    raise StateError(
      f"id {new_id} differs from {clash} only in case; on a case-insensitive "
      f"filesystem they would be the same file",
      code="case_collision",
    )


def _allocate_catalog(index: Index, *, floor: int = 0) -> str:
  """The next catalog id. The counter only moves forward, and an id is never reused."""
  _refuse_catalog_prefix(index)
  catalog = index.catalog
  number = max(catalog.next_id, floor)
  new_id = ids.format_id(catalog.id_prefix, number, catalog.id_width)
  ids.require_valid(new_id)
  if catalog.get(new_id) is not None:
    raise StateError(
      f"next_id ({number}) would reuse the existing catalog id {new_id}; the "
      f"index is inconsistent -- run `slicer verify`",
      code="corrupt",
    )
  _refuse_catalog_case(index, new_id)
  catalog.next_id = number + 1
  return new_id


def _active_record(index: Index, record_id: str) -> CatalogRecord:
  record = index.catalog.require(record_id)
  if record.status != CATALOG_ACTIVE:
    raise StateError(
      f"{record.id} is retired; a retired record stays as it was", code="state",
    )
  return record


def catalog_add(
  state: State, kind: str, title: str, body: str = "", *, id_floor: int = 0,
) -> CatalogRecord:
  """Append one catalog record. `kind` accepts `non-goal` as well as `non_goal`."""
  stored = canonical_kind(kind)
  _reject_bad_text(title=title)
  record = CatalogRecord(
    id=_allocate_catalog(state.index, floor=id_floor),
    kind=stored,
    title=title,
    body=body,
  )
  state.index.catalog.records.append(record)
  state.save_index()
  _record(state, record.id, "catalog", note="add", to=title)
  return record


def catalog_edit(
  state: State, record_id: str, *, title: str | None = None, body: str | None = None,
) -> CatalogRecord:
  """Replace the title, the body, or both. A retired record is frozen."""
  record = _active_record(state.index, record_id)
  if title is None and body is None:
    return record
  _reject_bad_text(title=title)
  changed: list[str] = []
  if title is not None and title != record.title:
    record.title = title
    changed.append("title")
  if body is not None and body != record.body:
    record.body = body
    changed.append("body")
  if not changed:
    return record
  state.save_index()
  _record(state, record.id, "catalog", note="edit", to=",".join(changed))
  return record


def catalog_retire(
  state: State, record_id: str, reason: str, successor: str = "",
) -> CatalogRecord:
  """Retire a record in place. The id stays, and the statement freezes."""
  record = _active_record(state.index, record_id)
  if not str(reason).strip():
    raise StateError("a retire reason cannot be blank", code="usage")
  if "\n" in reason:
    raise StateError("reason cannot contain a newline", code="newline_in_field")
  successor = successor.strip()
  if successor:
    other = state.index.catalog.require(successor)
    if other.kind != record.kind:
      raise StateError(
        f"{other.id} is a {other.kind}; a successor has to be a {record.kind}",
        code="state",
      )
    if successor_would_cycle(state.index.catalog.records, record.id, successor):
      raise StateError(
        f"successor {successor} would cycle back to {record.id}", code="state",
      )
  record.status = CATALOG_RETIRED
  record.reason = reason.strip()
  record.successor = successor
  state.save_index()
  _record(state, record.id, "catalog", frm=CATALOG_ACTIVE, to=CATALOG_RETIRED, note="retire")
  return record


def catalog_move(
  state: State, record_id: str, *, before: str | None = None, after: str | None = None,
) -> CatalogRecord:
  """Move a record within its kind. Other kinds keep their relative order."""
  if (before is None) == (after is None):
    raise StateError("choose exactly one of --before or --after", code="usage")
  catalog = state.index.catalog
  record = catalog.require(record_id)
  anchor_id = before if before is not None else after
  if anchor_id is None:
    raise StateError("choose exactly one of --before or --after", code="usage")
  anchor = catalog.require(anchor_id)
  if record.id == anchor.id:
    raise StateError("a record cannot be moved relative to itself", code="usage")
  if record.kind != anchor.kind:
    raise StateError(
      f"{record.id} is a {record.kind} and {anchor.id} is a {anchor.kind}; "
      f"move stays inside one kind",
      code="state",
    )
  kind_ids = [item.id for item in catalog.records if item.kind == record.kind]
  old_at = kind_ids.index(record.id) + 1
  rest = [item for item in catalog.records if item.id != record.id]
  index = next(i for i, item in enumerate(rest) if item.id == anchor.id)
  insert_at = index if before is not None else index + 1
  rest.insert(insert_at, record)
  new_at = [item.id for item in rest if item.kind == record.kind].index(record.id) + 1
  if [item.id for item in rest] == [item.id for item in catalog.records]:
    return record
  catalog.records = rest
  state.save_index()
  _record(state, record.id, "catalog", frm=str(old_at), to=str(new_at), note="move")
  return record


def _require_records(state: State, record_ids: list[str]) -> None:
  """Refuse before any write when one id is not a catalog record."""
  for record_id in record_ids:
    state.index.catalog.require(record_id)


def catalog_cite(state: State, item_id: str, record_ids: list[str]) -> Item:
  """Append catalog ids the item does not already cite. An unknown id writes nothing."""
  item = state.index.require(item_id)
  _require_records(state, record_ids)
  seen = set(item.cites)
  added: list[str] = []
  for record_id in record_ids:
    if record_id in seen:
      continue
    seen.add(record_id)
    added.append(record_id)
  if not added:
    return item
  item.cites.extend(added)
  state.save_index()
  _record(state, item.id, "cite", to=",".join(added))
  return item


def catalog_uncite(state: State, item_id: str, record_ids: list[str]) -> Item:
  """Drop cited ids. An unknown id, or one the item does not cite, writes nothing."""
  item = state.index.require(item_id)
  _require_records(state, record_ids)
  missing = [record_id for record_id in record_ids if record_id not in item.cites]
  if missing:
    raise StateError(f"{item.id} does not cite {missing[0]}", code="state")
  dropping = set(record_ids)
  item.cites = [record_id for record_id in item.cites if record_id not in dropping]
  state.save_index()
  _record(state, item.id, "uncite", frm=",".join(record_ids))
  return item


def issue_key(repo: str, number: int) -> str:
  """The filing key `issues-pull` gives the row for one GitHub issue."""
  return f"github:{repo}#{number}"


def pull_issues(
  state: State, repo: str, issues: list[dict[str, object]], *, write: bool,
) -> list[dict[str, object]]:
  """File one open row per issue whose key is new; reuse the rest in any status.

  Every issue is checked before anything is added, so a bad one refuses the
  whole pull. With `write` false nothing is added and a new row's `item` is
  None. Rows land unscored and with no pass, in ascending issue number, and
  findings is the issue URL; the issue body never reaches this function.
  """
  seen: set[int] = set()
  checked: list[tuple[int, str, str]] = []
  for issue in issues:
    number, title, url = issue["number"], issue["title"], issue["url"]
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
      raise StateError(f"gh listed an issue whose number {number!r} is not a positive integer; "
        "nothing was filed", code="external")
    if number in seen:
      raise StateError(f"gh listed issue #{number} twice; nothing was filed", code="external")
    seen.add(number)
    if url != f"https://github.com/{repo}/issues/{number}":
      raise StateError(f"issue #{number} has URL {url!r}, not an issue URL on {repo}; "
        "nothing was filed", code="external")
    if not isinstance(title, str):
      raise StateError(f"issue #{number} has a title that is not text; nothing was filed",
        code="external")
    try:
      _reject_bad_text(title=title.strip(), findings=url)
    except StateError as exc:
      raise StateError(f"issue #{number}: {exc}; nothing was filed", code=exc.code) from None
    checked.append((number, title.strip(), url))
  pulled: list[dict[str, object]] = []
  for number, title, url in sorted(checked):
    key = issue_key(repo, number)
    item = keyed_item(state, key)
    existing = item is not None
    if item is None and write:
      item = add(state, title, key=key, findings=url, pass_key="")
    pulled.append({"number": number, "title": item.title if existing else title,
                   "key": key, "item": item, "existing": existing})
  return pulled


def promote(
  state: State,
  item_id: str,
  *,
  force: bool = False,
  source: str | None = None,
  source_path: str = "<promote>",
  boundary: str | None = None,
) -> Slice:
  """Give an item a slice file with the project's configured sections.

  With no `source` the sections are seeded empty, as they always were. With a
  `source` -- a one-item outline, the same shape `import` reads -- the entry's
  `###` sections and lead prose fill the slice in one call, so a fully-specified
  slice needs one command instead of a `promote` plus one `edit` per section.
  """
  cfg = state.config
  item = state.index.get(item_id)
  if item is None:
    raise StateError(f"no such item: {item_id}", code="no_such_item")
  if item.has_slice and not force and state.find_slice_file(item_id) is not None:
    raise StateError(f"{item_id} already has a slice; pass --force to overwrite it")
  if source is not None:
    sl = _slice_from_source(source, item, cfg, source_path)
  else:
    sl = _seeded_slice(cfg, item)
  if boundary is not None:
    sl.boundary = boundary
  item.has_slice = True
  state.save_slice(sl)
  state.save_index()
  _record(state, item.id, "promote")
  return sl


def _seeded_slice(cfg: object, item: Item) -> Slice:
  """The slice `promote` gives an item with no source: the configured sections, empty."""
  return Slice(
    id=item.id,
    title=item.title,
    findings_note=item.findings,
    size=item.size,
    flags=list(item.flags),
    trees_note=", ".join(item.trees),
    trees_plural=len(item.trees) > 1,
    sections=[Section(heading=h, body="") for h in cfg.sections],
    boundary=cfg.boundary,
  )


def _slice_from_source(source: str, item: Item, cfg: object, path: str) -> Slice:
  """Parse a one-item outline into a populated slice for `promote`.

  The source reuses the outline grammar -- `##` names the item, `###` its
  sections -- so there is no second slice format to learn or maintain. The item
  already owns its title and fields, so the source is sections and lead only:
  its `##` title is ignored, and any item-level key is refused rather than
  silently dropped, naming the command that changes it.
  """
  parsed = outline.parse(source, path=path)
  if parsed.preamble:
    raise StateError(
      f"{path}: leading prose is the roadmap preamble, not part of one slice; "
      "set it with `slicer prose edit preamble`",
      code="bad_promote_source",
    )
  specs = parsed.items
  if len(specs) != 1:
    raise StateError(
      f"{path}: a promote source is one item, but found {len(specs)}; "
      "an item is a '## ' heading and its sections are '### '",
      code="bad_promote_source",
    )
  spec = specs[0]
  _reject_promote_source_keys(spec, path)
  if not spec.has_slice:
    raise StateError(
      f"{path}: the source has no sections; write them as '### ' headings, "
      "or omit --file/--stdin to seed empty ones",
      code="bad_promote_source",
    )
  return _slice_from_spec(spec, item, cfg)


# Item fields an outline entry can carry, paired with their neutral default. A
# promote source names none of them -- the item already has them -- so any that
# is set is a mistake worth naming rather than dropping.
_SOURCE_FIELD_DEFAULTS = {
  "key": "",
  "short_title": "",
  "size": "",
  "trees": [],
  "findings": "",
  "pass_key": "",
  "wave": None,
  "group": "",
  "status": "",
  "depends": [],
  "discovered_from": "",
  "parent": "",
  "importance": 2,
  "urgency": 2,
  "effort": None,
}


# The `set` flag that changes each source key on an item that already exists.
# `key` has none: only `add --key` sets it, on a new item, so its refusal says
# the key is fixed once filed instead.
_SOURCE_FIELD_COMMANDS = {
  "short_title": "set --short-title",
  "size": "set --size",
  "trees": "set --tree",
  "findings": "set --findings",
  "pass_key": "set --release-target",
  "wave": "set --wave",
  "group": "set --group",
  "status": "set --status",
  "depends": "set --depends-on",
  "discovered_from": "set --discovered-from",
  "parent": "set --parent",
  "importance": "set --importance",
  "urgency": "set --urgency",
  "effort": "set --effort",
}


def _reject_promote_source_keys(spec: object, path: str) -> None:
  for name, default in _SOURCE_FIELD_DEFAULTS.items():
    if getattr(spec, name) != default:
      command = _SOURCE_FIELD_COMMANDS.get(name)
      fix = f"set it with `{command}`" if command else "its key is fixed once filed"
      raise StateError(
        f"{path}: a promote source cannot set {name!r}; the item already owns "
        f"its fields -- {fix}",
        code="field_in_promote_source",
      )


def move(
  state: State,
  item_id: str,
  *,
  before: str | None = None,
  after: str | None = None,
  to: int | None = None,
) -> int:
  """Reorder the queue. Position is priority; nothing else changes."""
  index = state.index
  at = index.position(item_id)
  if before == item_id or after == item_id:
    return at + 1  # moving an item relative to itself is a no-op
  item = index.items.pop(at)
  if before is not None:
    target = index.position(before)
  elif after is not None:
    target = index.position(after) + 1
  elif to is not None:
    last = len(index.items) + 1  # 1-based position over the full queue (item is popped)
    if not 1 <= to <= last:
      index.items.insert(at, item)
      raise StateError(f"position {to} is out of range 1..{last}", code="usage")
    target = to - 1
  else:
    index.items.insert(at, item)
    raise StateError("move needs --before, --after or --to")
  index.items.insert(target, item)
  state.save_index()
  _record(state, item_id, "move", frm=str(at + 1), to=str(target + 1))
  return target + 1


def sort_queue(state: State, by: str = "score") -> int:
  """Reorder the whole queue by effective score, matching `list --sort score`.

  Stable, so equal scores keep their current order; overwrites the manual move
  order with priority order. Returns how many items changed position.
  """
  index = state.index
  before = [it.id for it in index.items]
  if by == "effort":
    index.items.sort(key=effort_rank)
  else:
    eff = graph.effective_scores(index)
    index.items.sort(key=lambda it: eff[it.id], reverse=True)
  moved = sum(a != it.id for a, it in zip(before, index.items))
  if moved:
    state.save_index()
    _record(state, "*", "sort", note=f"by {by} ({moved} moved)")
  return moved


def set_id_prefix(state: State, new: str) -> tuple[str, bool]:
  """Change the prefix new ids get, in the index and the config together.

  Only the case can change (`ids.check_prefix_change`), so every existing id
  stays in the scheme and none is renamed. Returns the old prefix and whether
  anything was written. Running it again when the config lags the index (a
  hand edit, or a crash between the two writes) brings the config back in step.
  """
  ids.check_prefix_change(state.index, new)
  old = state.index.id_prefix
  if old == new and state.config.id_prefix == new:
    return old, False
  state.index.id_prefix = new
  state.save_index()
  state.save_config_prefix(new)
  _record(state, "*", "id_prefix", frm=old, to=new)
  return old, True


# ---- config ----------------------------------------------------------------

CONFIG_ACTION = "config"
# The fixed-shape objects a dotted key reaches into. A free-form object
# (`statuses`, `pointers.later`) is set whole, as JSON.
_CONFIG_OBJECTS = ("id", "pointers", "sync", "tui")
# `sync.targets` holds objects; every other list in the config holds strings.
_CONFIG_OBJECT_LISTS = ("sync.targets",)
_UNSET_TEXT = "(unset)"


@dataclass
class ConfigChange:
  key: str
  previous: object
  value: object
  changed: bool


def config_schema() -> dict:
  """Every settable key with its default, in config.json's own shape.

  `satisfies_dependencies` and `relay_contract` are omitted from `to_dict()` while
  unset, so each is added here as the type it takes (a list, a whole number).
  """
  defaults = Config().to_dict()
  defaults["satisfies_dependencies"] = []
  defaults["relay_contract"] = 0
  return defaults


def _config_default(key: str) -> object:
  """The default at a dotted key, or a `usage` error naming the keys that exist."""
  schema = config_schema()
  parts = key.split(".")
  if key == "version":
    raise StateError(
      "version is the schema number slicer writes; it is not set through `slicer config`",
      code="usage",
    )
  if key == "id.prefix":
    raise StateError(
      "id.prefix is set with `slicer id-prefix`, which also renames the index "
      "and refuses anything but a change of case",
      code="usage",
    )
  node: object = schema
  for depth, part in enumerate(parts):
    nested = depth == 0 or (depth == 1 and parts[0] in _CONFIG_OBJECTS)
    if not nested or not isinstance(node, dict) or part not in node:
      raise StateError(
        f"{key!r} is not a config key that can be set; the top-level keys are "
        f"{', '.join(schema)}",
        code="usage",
      )
    node = node[part]
  return node


def _bad_config_value(key: str, why: str) -> StateError:
  return StateError(f"{key}: {why}", code="bad_config_value")


def _coerce_config_value(key: str, text: str, default: object) -> object:
  """The text as the type the key has by default. A string is taken literally."""
  if isinstance(default, bool):
    if text not in ("true", "false"):
      raise _bad_config_value(key, f"{text!r} is not true or false")
    return text == "true"
  if isinstance(default, int):
    if not re.fullmatch(r"[+-]?\d+", text):
      raise _bad_config_value(key, f"{text!r} is not a whole number")
    return int(text)
  if isinstance(default, str):
    return text
  try:
    value = json.loads(text)
  except ValueError as exc:
    raise _bad_config_value(key, f"expected JSON ({exc})") from None
  if isinstance(default, list):
    element = dict if key in _CONFIG_OBJECT_LISTS else str
    if not isinstance(value, list) or any(not isinstance(v, element) for v in value):
      what = "objects" if element is dict else "strings"
      raise _bad_config_value(key, f"expected a JSON list of {what}")
    return value
  if not isinstance(value, dict):
    raise _bad_config_value(key, "expected a JSON object")
  if default and all(isinstance(v, str) for v in default.values()) and any(
    not isinstance(v, str) for v in value.values()
  ):
    raise _bad_config_value(key, "expected a JSON object whose values are strings")
  return value


def _config_at(data: object, parts: list[str]) -> object:
  for part in parts:
    if not isinstance(data, dict) or part not in data:
      return None
    data = data[part]
  return data


def _config_value_text(value: object) -> str:
  if value is None:
    return _UNSET_TEXT
  if isinstance(value, str):
    return value
  return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _guard_id_scheme(state: State, new: Config) -> None:
  """Refuse a write that changes the id scheme by any route, whole-object ones included.

  `id.prefix` is `slicer id-prefix`'s, which also updates the index. Once the index has
  items it owns the width too, as `init --force` enforces. Both are checked on the
  loaded result, so setting or unsetting the whole `id` object cannot get around them.
  """
  old = state.config
  if new.id_prefix != old.id_prefix:
    raise StateError(
      "this write would change id.prefix; set it with `slicer id-prefix`, which also "
      "updates the index and refuses anything but a change of case",
      code="usage",
    )
  if new.id_width != old.id_width and state.index.items:
    raise StateError(
      "this write would change id.width, but the index already has items and owns the id "
      "scheme; ids are never reused or renumbered. Set the width before the first item, "
      "or start a new queue",
      code="state",
    )


def config_set(state: State, key: str, value: str | None, *, unset: bool = False) -> ConfigChange:
  """Set one config key from text, or remove it so the default applies again.

  The file is patched, not rewritten, so only that key changes. The patched
  copy must load the way `Config.load` would, or nothing is written. A write that
  leaves the file as it was changes nothing and logs nothing. `previous` and
  `value` are effective values: what the key meant before, and what it means now.
  """
  default = _config_default(key)
  parts = key.split(".")
  new_value = None if unset else _coerce_config_value(key, value or "", default)
  before = state.config_raw()
  patched = deepcopy(before)
  parent = patched
  for part in parts[:-1]:
    child = parent.get(part)
    if not isinstance(child, dict):
      if unset:
        break
      child = parent[part] = {}
    parent = child
  else:
    if unset:
      # Prune an emptied object only when this call emptied it.
      if parts[-1] in parent:
        del parent[parts[-1]]
        if len(parts) > 1 and not parent:
          patched.pop(parts[0])
    else:
      parent[parts[-1]] = new_value
  try:
    config = Config.from_dict(patched)
  except ConfigError as exc:
    raise _bad_config_value(key, f"the config would no longer be valid: {exc}") from None
  except (KeyError, TypeError, ValueError, AttributeError) as exc:
    raise _bad_config_value(key, f"the config would no longer load: {exc!r}") from None
  _guard_id_scheme(state, config)
  previous = _config_at(state.config.to_dict(), parts)
  now = _config_at(config.to_dict(), parts)
  if patched == before:
    return ConfigChange(key, previous, now, False)
  state.save_config_raw(patched)
  state.config = config
  _record(
    state, f"{CONFIG_ACTION}.{key}", CONFIG_ACTION,
    frm=_config_value_text(previous), to=_config_value_text(now),
  )
  return ConfigChange(key, previous, now, True)


# ---- changelog entries -----------------------------------------------------
#
# These write files outside `.slicer/` (the entry files and the changelog), so they use
# `jsonio.write_text`, which replaces a file atomically, and keep no history. `main` holds the
# project lock around every `changelog` subcommand.


@dataclass
class ChangelogAdded:
  id: str
  path: str
  category: str
  replaced: bool


@dataclass
class ChangelogRun:
  """What `changelog assemble` or `import` did, or with `dry_run` would do."""

  changelog: str
  dry_run: bool
  entries: list[tuple[str, str]]  # (entry file, category), in the order the command acts
  text: str  # the changelog's text after the change


def _changelog_config(state: State) -> Config:
  cfg = state.config
  if not cfg.changelog_path:
    raise StateError(
      "the changelog entries are off for this project; set changelog_path to turn them on, "
      "for example `slicer config changelog_path CHANGELOG.md`",
      code="changelog_off",
    )
  return cfg


def _entry_rel(cfg: Config, name: str) -> str:
  """An entry file as a project-relative path with forward slashes."""
  folder = cfg.changelog_entries_dir.replace("\\", "/").strip("/")
  return f"{folder}/{name}{changelog.ENTRY_SUFFIX}"


def _entries_dir(state: State) -> Path:
  return state.root / state.config.changelog_entries_dir


def _entry_path(state: State, name: str) -> Path:
  return state.root / _entry_rel(state.config, name)


def changelog_add(
  state: State, item_id: str, *, category: str | None, text: str, replace: bool = False,
) -> ChangelogAdded:
  """Write one item's changelog entry. Every refusal comes before the write.

  The text is parsed back the way `check` reads the file, so a layout `check` would call
  malformed is never written. An entry that exists is kept unless `replace`; a file for the
  same id in another case is never replaced, because the two would collide on merge.
  """
  cfg = _changelog_config(state)
  state.index.require(item_id)
  categories = cfg.changelog_categories
  if categories and category not in categories:
    shown = "none" if category is None else repr(category)
    raise StateError(
      f"changelog category must be one of {', '.join(categories)}, not {shown}; "
      "pass --category", code="changelog_category",
    )
  if not categories and category is not None:
    raise StateError(
      "this project configures no changelog_categories, so an entry has no category; "
      "leave --category out", code="changelog_category",
    )
  body = text.replace("\r\n", "\n").strip()
  rel = _entry_rel(cfg, item_id)
  content = changelog.format_entry(category or "", body)
  changelog.parse_entry(item_id, content, categories, where=rel)
  path = _entry_path(state, item_id)
  folder = _entries_dir(state)
  if folder.is_dir():
    for other in sorted(folder.glob(f"*{changelog.ENTRY_SUFFIX}")):
      if other.stem != item_id and other.stem.casefold() == item_id.casefold():
        raise StateError(
          f"{_entry_rel(cfg, other.stem)} is already the entry for this item in another case; "
          "keep one file", code="changelog_entry_exists",
        )
  replaced = path.is_file()
  if replaced and not replace:
    raise StateError(
      f"{rel} already exists; pass --replace to overwrite it", code="changelog_entry_exists",
    )
  jsonio.write_text(path, content)
  return ChangelogAdded(item_id, rel, category or "", replaced)


def _scan_entries(state: State) -> tuple[list[tuple[Path, changelog.Entry]], list[str]]:
  """Every entry file, and every problem with the folder, as `FILE:LINE: message`.

  A file is a problem when it is not named for an item (or `entry-NNN`), when two files
  name one item in different case, and when its text does not parse. Only `*.md` files that
  do not start with a dot are entries; anything else in the folder is left alone.
  """
  cfg = state.config
  folder = _entries_dir(state)
  if not folder.is_dir():
    return [], []
  files = sorted(
    p for p in folder.glob(f"*{changelog.ENTRY_SUFFIX}")
    if p.is_file() and not p.name.startswith(".")
  )
  known = {item.id for item in state.index.items}
  problems: list[str] = []
  by_fold: dict[str, list[Path]] = {}
  for path in files:
    by_fold.setdefault(path.stem.casefold(), []).append(path)
  doubled: set[Path] = set()
  for group in by_fold.values():
    if len(group) > 1:
      doubled.update(group)
      problems.append(
        f"{' and '.join(_entry_rel(cfg, p.stem) for p in group)} are two entries for one item "
        "(ids that differ only in case); keep one"
      )
  found: list[tuple[Path, changelog.Entry]] = []
  for path in files:
    if path in doubled:
      continue
    name, rel = path.stem, _entry_rel(cfg, path.stem)
    named = name in known or changelog.is_imported_name(name)
    if not named:
      problems.append(
        f"{rel}: names no item; an entry file is named for its item id, or `entry-NNN` when "
        "`slicer changelog import` made it"
      )
    try:
      entry = changelog.parse_entry(
        name, path.read_text(encoding="utf-8"), cfg.changelog_categories, where=rel,
      )
    except UnicodeDecodeError as exc:
      problems.append(f"{rel}: not valid UTF-8: {exc}")
    except ChangelogError as exc:
      problems.append(str(exc))
    else:
      if named:
        found.append((path, entry))
  return found, problems


def changelog_problems(state: State) -> list[str]:
  """What `check` reports about the entry files; nothing while the feature is off."""
  if not state.config.changelog_path:
    return []
  return _scan_entries(state)[1]


def changelog_missing_entries(state: State, item_ids: list[str]) -> list[str]:
  """Stderr lines for items with no entry file, when `changelog_require_entry` is on."""
  cfg = state.config
  if not (cfg.changelog_path and cfg.changelog_require_entry):
    return []
  lines: list[str] = []
  for item_id in item_ids:
    if _entry_path(state, item_id).is_file():
      continue
    category = " --category NAME" if cfg.changelog_categories else ""
    lines.append(
      f"slicer: {item_id} has no changelog entry {_entry_rel(cfg, item_id)}; write it with "
      f"`slicer changelog add {item_id}{category} --text TEXT`"
    )
  return lines


def _read_changelog(state: State) -> tuple[Path, str]:
  cfg = state.config
  path = state.root / cfg.changelog_path
  try:
    return path, path.read_bytes().decode("utf-8")
  except FileNotFoundError:
    raise StateError(
      f"{cfg.changelog_path}: not found; changelog_path names the file the entries go into",
      code="changelog_missing",
    ) from None
  except UnicodeDecodeError as exc:
    raise StateError(f"{cfg.changelog_path}: not valid UTF-8: {exc}", code="io") from None


def _unreleased(state: State, text: str) -> tuple[str, int]:
  cfg = state.config
  located = changelog.unreleased_body(text, cfg.changelog_unreleased_heading)
  if located is None:
    raise StateError(
      f"{cfg.changelog_path}: no line is exactly {cfg.changelog_unreleased_heading!r}; add it "
      "where the unreleased changes go, or set changelog_unreleased_heading",
      code="changelog_no_heading",
    )
  return located


def changelog_assemble(state: State, *, dry_run: bool = False) -> ChangelogRun:
  """Write every entry file into the Unreleased section in one layout, then delete the files.

  Refuses, before writing anything, a changelog with no Unreleased heading, an entry file
  that is a problem, and an Unreleased section that already holds text (`import` first). The
  changelog is replaced before the files go, so a failure part way leaves entries to assemble
  again, never lost.
  """
  cfg = _changelog_config(state)
  path, text = _read_changelog(state)
  body, _ = _unreleased(state, text)
  found, problems = _scan_entries(state)
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was changed.", code="changelog_entry")
  entries = [entry for _, entry in found]
  if not entries:
    return ChangelogRun(cfg.changelog_path, dry_run, [], text)
  if body.strip():
    raise StateError(
      f"{cfg.changelog_path}: the Unreleased section already holds text; run "
      "`slicer changelog import` to turn it into entry files first. Nothing was changed.",
      code="changelog_unreleased_not_empty",
    )
  item_ids = {item.id for item in state.index.items}
  ordered = changelog.ordered(entries, cfg.changelog_categories, item_ids)
  new_text = changelog.replace_unreleased(
    text, cfg.changelog_unreleased_heading,
    changelog.format_unreleased(entries, cfg.changelog_categories, item_ids),
  )
  listed = [(_entry_rel(cfg, e.name), e.category) for e in ordered]
  if not dry_run:
    jsonio.write_text(path, new_text)
    for file, _entry in found:
      file.unlink()
  return ChangelogRun(cfg.changelog_path, dry_run, listed, new_text)


def changelog_import(state: State, *, dry_run: bool = False) -> ChangelogRun:
  """Split the Unreleased section into one entry file per bullet, and leave the section empty.

  A bullet that ends with the id of an item, in parentheses, is named for it, once; every
  other bullet is `entry-NNN` in body order. Every problem (a bullet outside a configured
  category, prose, an entry file that already exists) is collected and refuses the whole
  import before anything is written. A write that fails removes the files it made.
  """
  cfg = _changelog_config(state)
  path, text = _read_changelog(state)
  body, first_line = _unreleased(state, text)
  entries, found = changelog.split_unreleased(body, cfg.changelog_categories, first_line=first_line)
  problems = [f"{cfg.changelog_path}:{line}" for line in found]
  folder = _entries_dir(state)
  taken = (
    {p.stem.casefold() for p in folder.glob(f"*{changelog.ENTRY_SUFFIX}")}
    if folder.is_dir() else set()
  )
  canonical = {item.id.casefold(): item.id for item in state.index.items}
  used: set[str] = set()  # every stem chosen in this run, folded: no two bullets share a file
  number = 0
  planned: list[tuple[str, changelog.Entry]] = []
  for entry in entries:
    name = canonical.get(entry.name.casefold(), "") if entry.name else ""
    if name and name.casefold() in used:
      name = ""
    if name:
      if name.casefold() in taken:
        problems.append(f"{_entry_rel(cfg, name)} already exists; import would overwrite it")
    else:
      # An `entry-NNN` that is an item id belongs to that item, so it is never a fallback.
      while True:
        number += 1
        name = f"entry-{number:03d}"
        if name.casefold() not in taken | used | canonical.keys():
          break
    used.add(name.casefold())
    planned.append((name, entry))
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was written.", code="changelog_import")
  new_text = changelog.replace_unreleased(text, cfg.changelog_unreleased_heading, "")
  listed = [(_entry_rel(cfg, name), entry.category) for name, entry in planned]
  if not planned:
    return ChangelogRun(cfg.changelog_path, dry_run, [], text)
  if not dry_run:
    made: list[Path] = []
    try:
      for name, entry in planned:
        target = _entry_path(state, name)
        jsonio.write_text(target, changelog.format_entry(entry.category, entry.text))
        made.append(target)
      jsonio.write_text(path, new_text)
    except BaseException:
      for target in made:
        target.unlink(missing_ok=True)
      raise
  return ChangelogRun(cfg.changelog_path, dry_run, listed, new_text)


# ---- templates -------------------------------------------------------------

TEMPLATE_ACTION = "template"


@dataclass
class TemplateChange:
  name: str
  changed: bool
  customized: bool


def _template_kind(text: str | None, name: str) -> str:
  """How a template reads in history: absent, the built-in text, or the project's own."""
  if text is None:
    return "missing"
  return "default" if text == templates.default(name) else "custom"


def template_set(state: State, name: str, text: str) -> TemplateChange:
  """Replace one project template, refusing text that names an unknown placeholder.

  The proposed text is expanded before anything is staged, so a refusal writes
  nothing. Text equal to what the file already holds changes nothing and logs
  nothing. `customized` is whether the file now differs from the built-in text.
  """
  templates.require(name)
  try:
    render.validate_template(name, text, state.config, state.index)
  except RenderError as exc:
    raise StateError(f"{name}: {exc}; nothing was written", code="bad_template") from None
  before = state.template_exact(name)
  customized = text != templates.default(name)
  if before == text:
    return TemplateChange(name, False, customized)
  state.save_template(name, text)
  _record(
    state, f"{TEMPLATE_ACTION}.{name}", TEMPLATE_ACTION,
    frm=_template_kind(before, name), to=_template_kind(text, name),
  )
  return TemplateChange(name, True, customized)


def template_reset(state: State, name: str) -> TemplateChange:
  """Restore one template to the built-in text, recreating it if it was deleted."""
  templates.require(name)
  return template_set(state, name, templates.default(name))


# ---- prompt overrides ------------------------------------------------------

PROMPT_ACTION = "prompt"


@dataclass
class PromptChange:
  name: str
  changed: bool
  customized: bool


def require_prompt(name: str) -> str:
  if name not in ai.PROMPT_NAMES:
    raise StateError(
      f"unknown prompt {name!r}; choose {', '.join(ai.PROMPT_NAMES)}",
      code="unknown_prompt",
    )
  return name


def prompt_set(state: State, name: str, text: str) -> PromptChange:
  """Replace a prompt literally, keeping the built-in text unpinned on disk."""
  require_prompt(name)
  if not text.strip():
    raise StateError(
      f"{name}: prompt text must not be blank; use `slicer ai reset {name}` "
      "to restore the built-in; nothing was written", code="bad_prompt",
    )
  if text == ai.prompt_text(name):
    return prompt_reset(state, name)
  before = state.prompt_exact(name)
  if before == text:
    return PromptChange(name, False, True)
  state.save_prompt(name, text)
  _record(state, f"prompt.{name}", PROMPT_ACTION,
          frm="default" if before is None else "custom", to="custom")
  return PromptChange(name, True, True)


def prompt_reset(state: State, name: str) -> PromptChange:
  """Delete an override rather than pinning today's built-in text."""
  require_prompt(name)
  if state.prompt_exact(name) is None:
    return PromptChange(name, False, False)
  state.delete_prompt(name)
  _record(state, f"prompt.{name}", PROMPT_ACTION, frm="custom", to="default")
  return PromptChange(name, True, False)


def relay_brief(
  state: State, item_id: str, *, worktree: str, branch: str, run: str,
  step: str, parallel: Sequence[str], well_specified: bool, split: bool,
  prefer_agent: str | None = None, select: Mapping[str, str] | None = None,
) -> dict[str, object]:
  """Fill the project's orchestrator brief without starting or recording a run."""
  item = state.index.require(item_id)
  if item.id not in state.slices:
    raise StateError(f"{item.id} has no slice; run `slicer promote {item.id}` first", code="no_slice")
  missing = _missing_spec(state, item)
  if missing:
    raise StateError(
      f"{item.id} is unspecified: missing {', '.join(missing)}; promote or edit the slice first",
      code="unspecified",
    )
  matrix = roles.require_matrix(
    store.read_roles(state.root), state.root / store.DIR_NAME / store.ROLES_NAME,
  )
  picks = roles.resolve(
    matrix, item, well_specified, split, prefer_agent=prefer_agent, select=select,
  )
  role_lines = []
  for pick in picks:
    row = pick.row
    if row is None:
      role_lines.append("- no architect" if pick.role == "architect" else f"- {pick.role}: no matching row")
    else:
      role_lines.append(
        f"- {pick.role}: {row.id} | {row.agent} | {row.vendor} | {row.model} | {row.reasoning}"
      )
  other_ids = []
  for other_id in parallel:
    other = state.index.require(other_id)
    if other.id != item.id and other.id not in other_ids:
      other_ids.append(other.id)
  finish_override = ""
  if state.config.implement_finish == "handoff":
    kind = state.config.handoff_requires_note_kind
    kind_flag = f" --kind {shlex.quote(kind)}" if kind else ""
    finish_override = (
      "## Finish override\n\n"
      f"Before work, run `slicer start {item.id} --render --strict`.\n"
      f'After VERDICT: PASS, run `slicer note {item.id}{kind_flag} --text "Ready for review: ..." --render`, '
      f"then `slicer handoff {item.id} --render --check`.\n"
      "Never run done in the worktree."
    )
  contract = ai.contract_line()
  context = {
    "id": item.id, "title": item.title,
    "size": str(item.size or "unset"),
    "effort": str(item.effort) if item.effort is not None else "unset",
    "worktree": worktree, "branch": branch, "run": run, "step": str(step),
    "roles": "\n".join(role_lines), "finish_override": finish_override,
    "commit_title": f"{item.id}: {item.title}",
    "parallel": "Parallel slices: " + (", ".join(other_ids) if other_ids else "none"),
    "contract": contract,
  }
  template = templates.effective("relay-brief.md", state.template_exact("relay-brief.md"))
  text = render.expand(template, context)
  return {"brief": text, "roles": [pick.to_dict() for pick in picks], "contract": contract,
          "check_command": state.config.check_command}


def _relocate_slice(state: State, item_id: str) -> None:
  """Move a slice file to wherever its item's status now says it belongs.

  The folder is the status made visible on disk, so every path that changes a
  status has to come through here. It logs nothing: the caller owns the
  history, because `set` and `done` record the same move differently.
  """
  src = state.find_slice_file(item_id)
  if src is None:
    return
  dst = state.slice_path(item_id)
  if src != dst:
    state.move_slice(src, dst)


def _sync_slice(state: State, item: Item) -> None:
  """Push the fields a slice duplicates from its item back down onto it.

  `promote` seeds these five from the item and nothing kept them in step
  afterwards, so editing the roadmap row left the rendered slice showing the
  old value. `short_title` is not among them: the index cell and the slice H1
  differ deliberately, and only the H1 is the slice's own title.

  Only an explicit `set` syncs. `migrate` allows an imported index and slice
  to disagree and says so in its report; reconciling those is not this.
  """
  sl = state.slices.get(item.id)
  if sl is None:
    return
  wanted = {
    "title": item.title,
    "findings_note": item.findings,
    "size": item.size,
    "flags": list(item.flags),
    "trees_note": ", ".join(item.trees),
    "trees_plural": len(item.trees) > 1,
  }
  if all(getattr(sl, key) == value for key, value in wanted.items()):
    return
  for key, value in wanted.items():
    setattr(sl, key, value)
  state.save_slice(sl)


def _batch_items(state: State, item_ids: list[str]) -> list[Item]:
  if not item_ids:
    raise StateError("provide at least one item id", code="usage")
  return [state.index.require(item_id) for item_id in dict.fromkeys(item_ids)]


def _merged_flags(current: list[str], remove: list[str], add: list[str]) -> list[str]:
  """Keep `current` order, drop `remove`, then append new flags from `add`."""
  dropped = set(remove)
  merged = [flag for flag in current if flag not in dropped]
  for flag in add:
    if flag not in merged:
      merged.append(flag)
  return merged


def set_fields_many(
  state: State, item_ids: list[str], *,
  add_flags: list[str] | None = None, remove_flags: list[str] | None = None,
  **fields: object,
) -> list[Item]:
  """Validate the request before saving once; omitted fields stay unchanged."""
  adjusting = add_flags is not None or remove_flags is not None
  for flag in (add_flags or []) + (remove_flags or []):
    if "\n" in str(flag):
      raise StateError("a flag cannot contain a newline", code="newline_in_field")
  add_flags = list(_clean(add_flags or []))
  remove_flags = list(_clean(remove_flags or []))
  items = _batch_items(state, item_ids)
  known = {"title", "short_title", "status", "size", "trees", "findings", "pass_key", "depends_on", "flags", "group", "parent", "discovered_from", "importance", "urgency", "effort", "attempts", "wave"}
  _reject_bad_text(**fields)
  values = {}
  for key, value in fields.items():
    if key not in known:
      raise StateError(f"unknown field {key!r}; known: {sorted(known)}")
    if value is None and key not in ("effort", "wave"):
      raise StateError(f"{key} cannot be null", code="state")
    if key == "status" and value not in state.config.statuses:
      raise StateError(f"unknown status {value!r}; known: {sorted(state.config.statuses)}")
    elif key in ("importance", "urgency", "effort") and value is not None:
      value = _valid_score(key, value)
    elif key == "wave":
      value = valid_wave(value)
    elif key == "attempts" and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
      raise StateError(f"attempts must be an integer >= 0, not {value!r}", code="usage")
    values[key] = _clean(value)
  if "depends_on" in values:
    _check_depends(state, {item.id: list(values["depends_on"]) for item in items})
  if "parent" in values:
    for item in items:
      _check_parent(state, item.id, values["parent"])
  # The same check `add` makes: an empty source clears it, any other must exist.
  if values.get("discovered_from"):
    source = values["discovered_from"]
    if any(item.id == source for item in items):
      raise StateError(
        f"{source} cannot be its own discovery source; name the item it was found "
        f"while working on, or clear it with `set {source} --discovered-from ''`",
        code="discovered_from_self",
      )
    state.index.require(source)

  # Every explicit set syncs duplicated slice fields. Refuse unreadable targets
  # before changing any status or moving any file in the batch.
  for item in items:
    state.slices.get(item.id)

  transitions = []
  for item in items:
    previous = item.status
    changes = []
    # A short title that still equals the title was never chosen. Keep it in
    # step, per item, so a batch does not turn the follow-on into an explicit
    # short-title edit for the next id.
    item_values = dict(values)
    if (
      "title" in item_values
      and "short_title" not in values
      and item.short_title == item.title
    ):
      item_values["short_title"] = item_values["title"]
    if adjusting:
      item_values["flags"] = _merged_flags(item.flags, remove_flags, add_flags)
    for key, value in item_values.items():
      old = getattr(item, key)
      new = list(value) if isinstance(value, list) else value
      if old != new:
        changes.append(f"{key} {_fmt(old)}→{_fmt(new)}")
      setattr(item, key, new)
    if item.status == state.config.done_status and item.claim_owner:
      _clear_claim(item)
    moved = item.status != previous
    if moved:
      _relocate_slice(state, item.id)
    _sync_slice(state, item)
    transitions.append((item, previous, moved, changes))
  # An add/remove that matches every item's list is a no-op: no save, no log.
  # A plain `set` of the same value still records the field names.
  if adjusting and not values and not any(changes for _, _, _, changes in transitions):
    return items
  state.save_index()
  for item, previous, moved, changes in transitions:
    if adjusting and not values and not changes:
      continue
    # Record what changed, not just which fields, so metadata history replays
    # from slicer; a no-op set falls back to the field names it was asked to set.
    note = "; ".join(changes) if changes else ",".join(sorted(values))
    _record(state, item.id, "set", frm=previous if moved else "",
            to=item.status if moved else "", note=note)
  return items


def set_fields(state: State, item_id: str, **fields: object) -> Item:
  return set_fields_many(state, [item_id], **fields)[0]


def render_gated(state: State, mutate: Callable[[], object]) -> tuple[object, int]:
  """Run `mutate`, render the proposed state, and only then let the change land.

  The mutation runs inside a staging transaction, so its saves and slice moves
  are buffered while the proposed state is rendered. A render failure discards
  the whole batch -- leaving both state and `render/` untouched -- and re-raises,
  so a change that cannot be rendered never lands. This is the shared way any
  mutation opts into "render must succeed first"; `done --render` uses it, and so
  does the CLI's `--strict`. Returns the mutation's result and the number of
  render files written.
  """
  with state.staged():
    result = mutate()
    expected = render.plan(state)
    # write_atomic, not write: a render write that fails partway restores the
    # render tree, so state (staged) and render/ roll back together as one unit.
    written = len(render.write_atomic(expected, state.render_dir, render.compare(expected, state.render_dir)))
  return result, written


def heal_render(state: State) -> list[str]:
  """Rewrite the stale, conflicted or missing files of `render/` and drop its orphans.

  `render/` is generated output that is never parsed back, so once `index.json` has loaded
  cleanly it can always be rebuilt, as after a merge in a clone without the merge drivers.
  Every locked write runs this first (`cli_common._begin_write`). It costs the one render comparison
  `check` makes. A project with no `render/` directory has not opted in, so nothing is
  created. Returns the relative paths it wrote or removed, sorted.
  """
  if not state.render_dir.is_dir():
    return []
  expected = render.plan(state)
  diff = render.compare(expected, state.render_dir)
  if not diff.stale:
    return []
  touched = render.write_atomic(expected, state.render_dir, diff)
  return sorted(touched)


def _clear_claim(item: Item) -> None:
  item.claim_owner = ""
  item.claim_at = ""


def _check_slivers(
  state: State, items: list[Item], needed: frozenset[str], *, verb: str, remedy: str,
) -> None:
  """Refuse a parent's finish while a sliver is short of `needed`.

  A sliver named in the same call counts: the call finishes it too, or fails whole.
  Nothing is changed. There is no force; finish the slivers first.
  """
  in_call = {item.id for item in items}
  problems = []
  for item in items:
    short = [k for k in slivers_of(state, item.id)
             if k.status not in needed and k.id not in in_call]
    if short:
      listed = ", ".join(f"{k.id} ({k.status})" for k in short)
      problems.append(
        f"{item.id} cannot be {verb} while its slivers are unfinished: {listed}; "
        f"{remedy.format(ids=' '.join(k.id for k in short))}")
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was changed.", code="slivers_open")


def set_status_many(
  state: State, item_ids: list[str], status: str, *, note: str = "", by: str = ""
) -> list[Item]:
  """Move a batch to one status, preserving no-op and per-item history semantics.

  Finishing clears a claim in the same save. A done item is never claimed.
  """
  items = _batch_items(state, item_ids)
  if status not in state.config.statuses:
    raise StateError(f"unknown status {status!r}; known: {sorted(state.config.statuses)}")
  finishing = status == state.config.done_status
  if finishing:
    _check_slivers(
      state, [item for item in items if item.status != status], state.config.finished_statuses(),
      verb="marked done", remedy="finish them first with `slicer done {ids}`, or name them in this call",
    )
  transitions = []
  for item in items:
    previous = item.status
    status_changed = previous != status
    clear = finishing and bool(item.claim_owner)
    if not status_changed and not clear:
      continue
    if status_changed:
      item.status = status
    if clear:
      _clear_claim(item)
    transitions.append((item, previous, status_changed))
  if transitions:
    for item, _previous, status_changed in transitions:
      if status_changed:
        _relocate_slice(state, item.id)
    state.save_index()
    for item, previous, status_changed in transitions:
      if status_changed:
        _record(state, item.id, "status", frm=previous, to=status, note=note, by=by)
  return items


def done_and_render(
  state: State, item_ids: list[str], *, note: str = "", by: str = ""
) -> tuple[list[Item], int]:
  """Render the proposed done state before moving slices or saving the index."""
  items, written = render_gated(
    state, lambda: set_status_many(state, item_ids, state.config.done_status, note=note, by=by)
  )
  return items, written  # type: ignore[return-value]


def set_status(state: State, item_id: str, status: str, *, note: str = "") -> Item:
  return set_status_many(state, [item_id], status, note=note)[0]


def done(state: State, item_id: str, *, note: str = "", by: str = "") -> Item:
  return set_status_many(state, [item_id], state.config.done_status, note=note, by=by)[0]


def park(state: State, item_id: str, *, note: str = "") -> Item:
  cfg = state.config
  if not cfg.parked_status:
    raise StateError("this project declares no parked status; set parked_status in config")
  return set_status(state, item_id, cfg.parked_status, note=note)


def unpark(state: State, item_id: str) -> Item:
  return set_status(state, item_id, state.config.open_status)


def _fresh_implementation_start(state: State, previous: str, target: str) -> bool:
  """Count queue-to-implementation starts, never resumes or review claims."""
  cfg = state.config
  roles = {cfg.started_status, cfg.review_status, cfg.reviewing_status,
           cfg.done_status, cfg.retired_status, cfg.parked_status} - {""}
  return (
    target == cfg.started_status and previous != target
    and (previous == cfg.open_status or previous not in roles)
    and previous not in {cfg.review_status, cfg.reviewing_status}
  )


def start_many(
  state: State, item_ids: list[str], *, note: str = "", owner: str | None = None
) -> list[Item]:
  """Mark items started and claim any that do not already have an owner.

  A review item (or a reviewing one whose claim was released) goes to
  `reviewing_status` instead, when the project has one. The claim time is taken once here and stored on the item. A later render
  does not refresh it. Starting something already started and claimed writes
  nothing, so a repeated `start` stays a silent no-op.
  """
  cfg = state.config
  if not cfg.started_status:
    raise StateError("this project declares no started status; set started_status in config")
  items = _batch_items(state, item_ids)
  owner = actor(state, owner)
  # A reviewer claiming review work moves it to reviewing, not started, so an
  # implementer's `next` never resumes a review in progress.
  reviewable = {cfg.review_status, cfg.reviewing_status} - {""}
  at = _now()
  changed: list[tuple[Item, str, bool]] = []
  for item in items:
    previous = item.status
    status = (
      cfg.reviewing_status if cfg.reviewing_status and previous in reviewable
      else cfg.started_status
    )
    status_changed = previous != status
    if item.claim_owner:
      claim_changed = False
    else:
      item.claim_owner = owner
      item.claim_at = at
      claim_changed = True
    if not status_changed and not claim_changed:
      continue
    if _fresh_implementation_start(state, previous, status):
      item.attempts += 1
    if status_changed:
      item.status = status
    changed.append((item, previous, status_changed))
  if not changed:
    return items
  for item, _previous, status_changed in changed:
    if status_changed:
      _relocate_slice(state, item.id)
  state.save_index()
  for item, previous, status_changed in changed:
    if status_changed:
      _record(state, item.id, "status", frm=previous, to=item.status, note=note, by=owner)
    else:
      _record(state, item.id, "claim", to=item.claim_owner, note=note, by=owner)
  return items


def start(state: State, item_id: str, *, note: str = "", owner: str | None = None) -> Item:
  return start_many(state, [item_id], note=note, owner=owner)[0]


def claim_in_queue(
  state: State, item_id: str, *, queue: str, owner: str | None = None,
  to: str | None = None, note: str = "",
) -> Item:
  """Claim an item of a custom queue in place, or move it to `to` as well.

  A claim alone leaves the status and the attempt count as they are. Moving to
  the started role begins one implementation attempt. Resuming an item the
  actor already holds writes nothing. Every check runs before anything is
  changed, so a refusal leaves the state as it was.
  """
  cfg = state.config
  custom_queue(cfg, queue)
  check_start_to(cfg, to)
  item = state.index.require(item_id)
  by = actor(state, owner)
  if item.status != queue:
    raise StateError(
      f"{item.id} is {cfg.status_label(item.status)!r}, not in {queue!r}", code="state")
  if item.claim_owner and item.claim_owner != by:
    raise StateError(f"{item.id} is claimed by {item.claim_owner}", code="state")
  previous = item.status
  status = to if to is not None else previous
  status_changed = status != previous
  claim_changed = not item.claim_owner
  if not status_changed and not claim_changed:
    return item
  if claim_changed:
    item.claim_owner = by
    item.claim_at = _now()
  if _fresh_implementation_start(state, previous, status):
    item.attempts += 1
  if status_changed:
    item.status = status
    _relocate_slice(state, item.id)
  state.save_index()
  if status_changed:
    _record(state, item.id, "status", frm=previous, to=status, note=note, by=by)
  else:
    _record(state, item.id, "claim", to=by, note=note, by=by)
  return item


def release_many(state: State, item_ids: list[str], *, owner: str | None = None) -> list[Item]:
  """Drop claims without changing status. An item with no claim is left alone."""
  items = _batch_items(state, item_ids)
  by = actor(state, owner)
  released: list[tuple[Item, str]] = []
  for item in items:
    if not item.claim_owner:
      continue
    held_by = item.claim_owner
    _clear_claim(item)
    released.append((item, held_by))
  if not released:
    return items
  state.save_index()
  for item, held_by in released:
    _record(state, item.id, "release", frm=held_by, to="", by=by)
  return items


def release(state: State, item_id: str, *, owner: str | None = None) -> Item:
  return release_many(state, [item_id], owner=owner)[0]


def handoff_many(
  state: State, item_ids: list[str], *, note: str = "", owner: str | None = None
) -> list[Item]:
  """Mark started slices ready for review and clear their claims in one save.

  Review sits between implementation and completion: the item leaves `next`
  (which offers only open and started work) but stays unfinished, so its
  dependents stay blocked until `done`. A reviewer claims it with `start`.
  Every id is checked before anything is written. An item already in review
  with no claim is a no-op.
  """
  cfg = state.config
  if not cfg.review_status:
    raise StateError("this project declares no review status; set review_status in config")
  items = _batch_items(state, item_ids)
  by = actor(state, owner)
  problems: list[str] = []
  for item in items:
    if cfg.reviewing_status and item.status == cfg.reviewing_status:
      problems.append(
        f"{item.id} is already being reviewed; finish it with `slicer done {item.id}`, "
        f"or send it back with `slicer set {item.id} --status {cfg.started_status}`"
      )
    elif item.status not in (cfg.started_status, cfg.review_status):
      problems.append(
        f"{item.id} is {cfg.status_label(item.status)!r}, not started; "
        f"only started work can be handed off (run `slicer start {item.id}` first)"
      )
    elif not item.has_slice:
      problems.append(f"{item.id} has no slice to review; run `slicer promote {item.id}` first")
    if (item.status == cfg.started_status and cfg.handoff_requires_note_kind
        and not any(record.kind == cfg.handoff_requires_note_kind
                    and record.text.strip() and record.attempt == item.attempts
                    and not record.retracted
                    for record in item.note_records)):
      problems.append(
        f"{item.id} needs a nonempty {cfg.handoff_requires_note_kind!r} note for "
        f"current attempt {item.attempts}; run `slicer note {item.id} "
        f"--kind {shlex.quote(cfg.handoff_requires_note_kind)} --text \"Describe the verified outcome\" --render`"
      )
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was changed.", code="state")
  _check_slivers(
    state, [item for item in items if not (item.status == cfg.review_status and not item.claim_owner)],
    cfg.handed_off_statuses(), verb="handed off",
    remedy="hand them off first with `slicer handoff {ids}`, or name them in this call",
  )
  changed: list[tuple[Item, str, str]] = []
  for item in items:
    if item.status == cfg.review_status and not item.claim_owner:
      continue
    previous, held_by = item.status, item.claim_owner
    item.status = cfg.review_status
    _clear_claim(item)
    changed.append((item, previous, held_by))
  if not changed:
    return items
  for item, previous, _owner in changed:
    if previous != item.status:
      _relocate_slice(state, item.id)
  state.save_index()
  for item, previous, held_by in changed:
    detail = f"claim {held_by} cleared" if held_by else ""
    _record(state, item.id, "handoff", frm=previous, to=item.status,
            note="; ".join(part for part in (note, detail) if part), by=by)
  return items


def handoff(state: State, item_id: str, *, note: str = "", owner: str | None = None) -> Item:
  return handoff_many(state, [item_id], note=note, owner=owner)[0]


def reject_many(
  state: State, item_ids: list[str], *, note: str, to: str | None = None,
  owner: str | None = None,
) -> list[Item]:
  """Send failed reviews back, with the verdict recorded, in one save.

  The counterpart of `handoff`. The verdict becomes a dated note on the item
  and the note of a single `reject` history entry, and the reviewer's claim is
  cleared so the item goes back to the queue unclaimed. The target defaults to
  the open status; it may be any other configured status that is not a
  lifecycle role (a project's own `blocked`, say). Every id is checked before
  anything is written.
  """
  cfg = state.config
  verdict = note.strip()
  if not verdict:
    raise StateError("a reject needs a verdict; pass --note", code="usage")
  target = to if to is not None else cfg.open_status
  roles = {cfg.done_status, cfg.retired_status, cfg.started_status,
           cfg.review_status, cfg.reviewing_status} - {""}
  if target not in cfg.statuses or target in roles:
    allowed = sorted(set(cfg.statuses) - roles)
    raise StateError(
      f"cannot reject to {target!r}; choose one of {allowed}", code="usage"
    )
  reviewable = {cfg.review_status, cfg.reviewing_status} - {""}
  items = _batch_items(state, item_ids)
  by = actor(state, owner)
  problems = [
    f"{item.id} is {cfg.status_label(item.status)!r}, not in review; only review work can be rejected"
    for item in items if item.status not in reviewable
  ]
  if problems:
    raise StateError("; ".join(problems) + ". Nothing was changed.", code="state")
  changed: list[tuple[Item, str]] = []
  for item in items:
    previous = item.status
    item.status = target
    _clear_claim(item)
    _append_note(item, verdict, by=by)
    changed.append((item, previous))
  for item, previous in changed:
    if previous != item.status:
      _relocate_slice(state, item.id)
  state.save_index()
  for item, previous in changed:
    _record(state, item.id, "reject", frm=previous, to=item.status, note=verdict, by=by)
  return items


def reject(state: State, item_id: str, *, note: str, to: str | None = None,
           owner: str | None = None) -> Item:
  return reject_many(state, [item_id], note=note, to=to, owner=owner)[0]


def edit_section(state: State, item_id: str, heading: str, body: str, *, append: bool = False) -> Slice:
  sl = state.slices.get(item_id)
  if sl is None:
    raise StateError(f"{item_id} has no slice; run `slicer promote {item_id}` first", code="no_slice")
  section = sl.section(heading)
  if append:
    body = body.lstrip("\n")
    if not body:
      return sl
    previous = section.body.rstrip("\n") if section else ""
    if previous:
      body = previous + "\n\n" + body
  if section is None:
    sl.sections.append(Section(heading=heading, body=body))
  else:
    section.body = body
  state.save_slice(sl)
  _record(state, item_id, "edit", note=heading)
  return sl


def mark_ready(state: State, item_id: str, *, by: str, note: str = "") -> Item:
  """Record that a spec check passed, tied to a digest of the slice as it is now.

  The record is a verdict, not a gate: nothing refuses an item for lacking one.
  Running it again refreshes the record, which is also how a stale one is renewed.
  `by` and `note` are one line each, so the history entry stays one line. An unspecified
  slice, by the test `next` skips on, has nothing to check and is refused whatever its status.
  """
  item = state.index.require(item_id)
  by, note = (by or "").strip(), (note or "").strip()
  if not by:
    raise StateError("ready needs --by NAME, the one who ran the spec check", code="usage")
  if "\n" in by or "\n" in note:
    raise StateError("--by and --note must each be one line", code="newline_in_field")
  sl = state.slices.get(item_id)
  if sl is None:
    raise StateError(f"{item_id} has no slice; run `slicer promote {item_id}` first", code="no_slice")
  missing = _missing_spec(state, item)
  if missing:
    raise StateError(
      f"{item_id} is unspecified: missing {', '.join(missing)}; fill them with "
      f"slicer edit {item_id} --section NAME before recording a spec check",
      code="unspecified",
    )
  item.readiness = Readiness(by=by, at=_now(), note=note, digest=spec_digest(sl))
  state.save_index()
  _record(state, item_id, "ready", note=note, by=by)
  return item


def _dated(text: str) -> str:
  """An item note as `note` writes it: the date in bold, then the text."""
  return f"**{_now()[:10]}** — {text}"


def _append_note(item: Item, text: str, kind: str = "", by: str = "", stale_after: str = "") -> None:
  created_at = _now()
  item.note_records.append(NoteRecord(str(uuid4()), kind,
    f"**{created_at[:10]}** — {text}", created_at, item.attempts,
    by=by, stale_after=stale_after))


def _note_actor(value: str) -> str:
  value = value.strip()
  if not value or value.startswith("human:") or "\n" in value or "\r" in value:
    raise StateError("note actor must be a nonempty, one-line name without the reserved human: prefix", code="usage")
  return value


def _note_expiry(value: str) -> str:
  if not value:
    return ""
  try:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
      raise ValueError("timezone required")
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
  except (ValueError, OverflowError):
    raise StateError("--stale-after must be a timezone-aware ISO8601 timestamp", code="usage") from None


def add_note(state: State, item_id: str, text: str, kind: str | None = None, *,
             owner: str | None = None, stale_after: str = "") -> Item:
  """Append a dated note to the item itself — no slice required — visible in
  `show` and (once promoted) the rendered slice."""
  item = state.index.require(item_id)
  text = text.strip()
  if not text:
    raise StateError("a note cannot be blank", code="usage")
  if kind is not None:
    if not isinstance(kind, str) or not kind.strip():
      raise StateError("a note kind cannot be blank", code="usage")
    if state.config.note_kinds and kind not in state.config.note_kinds:
      raise StateError(f"unknown note kind {kind!r}; choose from {state.config.note_kinds}", code="usage")
  by = _note_actor(actor(state, owner))
  expiry = _note_expiry(stale_after)
  _append_note(item, text, kind or "", by, expiry)
  state.save_index()
  _record(state, item_id, "note", note=text.splitlines()[0][:60], by=by)
  return item


def decide(state: State, item_id: str, text: str) -> Item:
  """Keep an owner's answer and release all configured holds in one index save."""
  item = state.index.require(item_id)
  if not held_flags(state, item):
    raise StateError(
      f"{item_id} has no hold flag; configured hold_flags: {state.config.hold_flags}", code="usage")
  text = text.strip()
  if not text:
    raise StateError("an owner answer cannot be blank", code="usage")
  by = _note_actor(actor(state))
  _append_note(item, text, "decision", by)
  item.flags = [flag for flag in item.flags if flag not in state.config.hold_flags]
  sl = state.slices.get(item_id)
  if sl is not None:
    sl.flags = list(item.flags)
    state.save_slice(sl)
  state.save_index()
  _record(state, item_id, "decide", note=text.splitlines()[0][:60], by=by)
  return item


def verify_note(state: State, item_id: str, note_id: str, *, owner: str | None,
                attest: bool = False) -> tuple[NoteRecord, bool]:
  """Record workflow verification; this does not authenticate the caller.

  Attestation needs an explicit owner. Machine verification falls back to the
  usual actor precedence. Returns the record and whether anything was written."""
  item = state.index.require(item_id)
  record = next((n for n in item.note_records if n.id == note_id), None)
  if record is None:
    raise StateError(f"{item_id} has no item note {note_id!r}; use show --json to find its ID", code="usage")
  if owner is not None and not owner.strip():
    raise StateError("--owner cannot be blank", code="usage")
  if attest and owner is None:
    raise StateError("note-attest needs an explicit --owner name", code="usage")
  name = _note_actor(owner if attest else actor(state, owner))
  verifier = f"human:{name}" if attest else name
  if record.verified_by == verifier:
    return record, False
  previous = record.verified_by
  record.verified_by = verifier
  record.verified_at = _now()
  state.save_index()
  _record(state, item_id, "note-attest" if attest else "note-verify",
    frm=previous, to=verifier, note=record.id, by=verifier)
  return record, True


def retract_note(state: State, item_id: str, note_id: str, reason: str, *,
                 owner: str | None) -> NoteRecord:
  """Mark one item note as wrong. The text stays; the record gains who, when and why.

  A retraction is a correction, not a deletion, so the audit trail keeps the note.
  Like `verify_note`, this does not authenticate the caller."""
  item = state.index.require(item_id)
  record = next((n for n in item.note_records if n.id == note_id), None)
  if record is None:
    raise StateError(f"{item_id} has no item note {note_id!r}; use show --json to find its ID", code="usage")
  if owner is not None and not owner.strip():
    raise StateError("--owner cannot be blank", code="usage")
  reason = reason.strip()
  if not reason or "\n" in reason or "\r" in reason:
    raise StateError("--reason must be one nonblank line saying why the note is wrong", code="usage")
  if record.retracted:
    raise StateError(
      f"{item_id} note {note_id!r} was already retracted by {record.retracted_by} at {record.retracted_at}",
      code="usage")
  by = _note_actor(actor(state, owner))
  record.retracted_by = by
  record.retracted_at = _now()
  record.retracted_reason = reason
  state.save_index()
  _record(state, item_id, "note-retract", note=record.id, by=by)
  return record


def _note_index(item: Item, index: int) -> None:
  if not 0 <= index < len(item.notes):
    raise StateError(f"{item.id} has no note {index}", code="usage")


def set_note(state: State, item_id: str, index: int, text: str) -> Item:
  """Replace one note verbatim (the caller edited the full dated paragraph)."""
  item = state.index.require(item_id)
  _note_index(item, index)
  record = item.note_records[index]
  if record.text == text:
    return item
  previous_verifier, previous_time = record.verified_by, record.verified_at
  record.text = text
  record.verified_by = ""
  record.verified_at = ""
  state.save_index()
  _record(state, item_id, "note", note=f"edit {record.id}; cleared verified_by={previous_verifier}; verified_at={previous_time}")
  return item


def remove_note(state: State, item_id: str, index: int) -> Item:
  """Drop one note."""
  item = state.index.require(item_id)
  _note_index(item, index)
  del item.note_records[index]
  state.save_index()
  _record(state, item_id, "note", note="remove")
  return item


def edit_boundary(state: State, item_id: str, body: str) -> Slice:
  """Change scope independently of section edits."""
  state.index.require(item_id)
  sl = state.slices.get(item_id)
  if sl is None:
    raise StateError(f"{item_id} has no slice; run `slicer promote {item_id}` first", code="no_slice")
  sl.boundary = body
  state.save_slice(sl)
  _record(state, item_id, "edit", note="boundary")
  return sl


def edit_lead(state: State, item_id: str, lead: list[str]) -> Slice:
  """Replace the lead paragraphs, independently of the sections."""
  state.index.require(item_id)
  sl = state.slices.get(item_id)
  if sl is None:
    raise StateError(f"{item_id} has no slice; run `slicer promote {item_id}` first", code="no_slice")
  sl.lead = list(lead)
  state.save_slice(sl)
  _record(state, item_id, "edit", note="lead")
  return sl


def fix_refs(state: State, located: list[refs.Located]) -> int:
  """Rewrite the `moved` references in `located` and mark them `fixed`.

  Only the numbers change: the lead, the boundary and the sections are saved
  through their own edit ops, so each logs the history entry an ordinary edit
  does. Notes are never rewritten, and neither is a section that shares its
  heading with an earlier one, because `edit_section` finds a section by
  heading and would overwrite the first. Returns how many references it fixed.
  """
  fixed = 0
  for item_id in dict.fromkeys(loc.item for loc in located):
    sl = state.slices.get(item_id)
    if sl is None:
      continue
    groups: dict[tuple[str, int], list[refs.Located]] = {}
    for loc in located:
      if loc.item == item_id and loc.finding.status == refs.MOVED and loc.place.rewritable:
        groups.setdefault((loc.place.kind, loc.place.index), []).append(loc)
    done: list[refs.Located] = []
    lead = list(sl.lead)
    lead_moved = False
    for (kind, at), group in groups.items():
      if kind == "lead":
        lead[at] = refs.rewrite(lead[at], group)
        lead_moved = True
      elif kind == "boundary":
        edit_boundary(state, item_id, refs.rewrite(sl.boundary, group))
      else:  # a section: the lead, the boundary and sections are the rewritable places
        section = sl.sections[at]
        if sl.section(section.heading) is not section:
          continue
        edit_section(state, item_id, section.heading, refs.rewrite(section.body, group))
      done += group
    if lead_moved:
      edit_lead(state, item_id, lead)
    for loc in done:
      loc.fixed = True
    fixed += len(done)
  return fixed


def edit_prose(state: State, ref: str, text: str) -> str:
  """Replace one roadmap prose block. Returns the text now stored."""
  prose.put(state.index, ref, text)
  state.save_index()
  _record(state, ref, "prose", note="edit")
  return prose.get(state.index, ref)


def add_pass(
  state: State, key: str, *, heading: str = "", after: str | None = None
) -> PassInfo:
  """Declare a new pass group, so items can be filed under it.

  A pass is normally opened before it has any slices, which is why the
  renderer takes its order from the declared list rather than from the
  items.
  """
  if state.index.pass_info(key) is not None:
    raise StateError(f"pass {key!r} already exists")
  info = PassInfo(key=key, heading=heading)
  if after is None:
    state.index.passes.append(info)
  else:
    if state.index.pass_info(after) is None:
      known = ", ".join(p.key for p in state.index.passes) or "none"
      raise StateError(f"no pass {after!r} to insert after; declared passes: {known}")
    at = [p.key for p in state.index.passes].index(after)
    state.index.passes.insert(at + 1, info)
  state.save_index()
  _record(state, f"pass.{key}", "prose", to=key, note="add-pass")
  return info


def drop_pass(state: State, key: str) -> None:
  """Remove an empty release target (pass group). Refuses while anything still points at it."""
  if state.index.pass_info(key) is None:
    known = ", ".join(p.key for p in state.index.passes) or "none"
    raise StateError(f"no pass {key!r}; declared passes: {known}")
  members = [i.id for i in state.index.items if i.pass_key == key]
  if members:
    shown = ", ".join(members[:5]) + ("\u2026" if len(members) > 5 else "")
    raise StateError(
      f"pass {key!r} still has {len(members)} item(s): {shown}. "
      f"Move them first with `slicer set <id> --release-target <other>`."
    )
  state.index.passes = [p for p in state.index.passes if p.key != key]
  state.save_index()
  _record(state, f"pass.{key}", "prose", frm=key, note="drop-pass")


@dataclass
class PurgeResult:
  """What a purge did, and whether the id came back."""

  id: str
  id_freed: bool
  reason: str
  file_removed: bool


def _guard(state: State, item_id: str, action: str, force: bool) -> None:
  reasons = _blockers(state, item_id, purge=action == "purge")
  if reasons and not force:
    raise StateError(f"cannot {action} {item_id}: " + "; ".join(reasons) + ". Pass --force.")


def retire(state: State, item_id: str, *, reason: str, force: bool = False) -> Item:
  """Mark an item obsolete, keeping its id and saying why.

  The id stays claimed and the row keeps rendering, because a commit or a
  review that cites it must still resolve to something that explains itself.
  """
  if not reason.strip():
    raise StateError("retiring needs a reason; pass --reason")
  cfg = state.config
  if not cfg.retired_status:
    raise StateError("this project declares no retired status; set retired_status in config")
  _guard(state, item_id, "retire", force)
  item = state.index.require(item_id)
  previous = item.status
  item.reason = reason.strip()

  item.status = cfg.retired_status
  _relocate_slice(state, item_id)
  state.save_index()
  _record(state, item_id, "retire", frm=previous, to=item.status, note=item.reason)
  return item


def purge(state: State, item_id: str, *, force: bool = False) -> PurgeResult:
  """Delete an item outright, for something that should never have existed.

  The id is only reclaimed when this was the last one allocated and nothing
  refers to it. Anything else keeps its id burned: reusing an identifier that
  has been published would make an old citation resolve to the wrong slice.
  """
  _guard(state, item_id, "purge", force)
  item = state.index.require(item_id)

  path = state.find_slice_file(item_id)

  state.index.items = [i for i in state.index.items if i.id != item_id]

  freed, why = _reclaim_check(state, item_id)
  if freed:
    state.index.next_id = ids.parse_id(item_id, state.index.id_prefix)

  # Index first, then the file: a crash between leaves at worst an orphan slice
  # file, never an index still naming a slice that has already been deleted.
  state.save_index()
  removed = False
  if path is not None:
    state.delete_slice(path)
    removed = True

  _record(state, item_id, "purge", frm=item.status, note=why)
  return PurgeResult(id=item_id, id_freed=freed, reason=why, file_removed=removed)


@dataclass
class OutlineReport:
  """What an outline would do, or did. Mirrors the migrate report's shape."""

  items: int = 0
  created: int = 0
  reused: int = 0
  entries: list[dict[str, object]] = field(default_factory=list)
  promoted: int = 0
  by_status: dict[str, int] = field(default_factory=dict)
  ids: list[str] = field(default_factory=list)
  depends_edges: int = 0
  off_schema_sections: dict[str, int] = field(default_factory=dict)
  warnings: list[str] = field(default_factory=list)
  problems: list[str] = field(default_factory=list)
  preamble: str | None = None
  # Resolved dependency titles or existing IDs per new spec (keyed by `id(spec)`), so applying
  # saves exactly the edges the census counted. Not part of the JSON report.
  depends: dict[int, list[str]] = field(default_factory=dict, repr=False)
  # Resolved parent id per new spec (keyed by `id(spec)`), set once ids are allocated.
  parents: dict[int, str] = field(default_factory=dict, repr=False)

  def to_dict(self) -> dict[str, object]:
    return {
      "items": self.items,
      "created": self.created,
      "reused": self.reused,
      "entries": self.entries,
      "promoted": self.promoted,
      "by_status": self.by_status,
      "ids": self.ids,
      "depends_edges": self.depends_edges,
      "off_schema_sections": self.off_schema_sections,
      "warnings": self.warnings,
      "problems": self.problems,
      "preamble": self.preamble,
    }


def _allocate_outline_ids(index: Index, count: int, floor: int = 0) -> list[str]:
  """Allocate one id per outline entry against the supplied index."""
  return [ids.allocate(index, floor=floor) for _ in range(count)]


def _existing_titles(index: Index) -> dict[str, str]:
  """Item id by title and by short title, the names `depends:` already matches."""
  titles = {it.title: it.id for it in index.items}
  titles.update({it.display_title(): it.id for it in index.items})
  return titles


def _existing_item_named(index: Index, value: str) -> Item | None:
  """The existing item named by a `depends:` or `parent:` value: a title first, then an ID."""
  titles = _existing_titles(index)
  return index.get(titles[value]) if value in titles else index.get(value)


def _outline_parent_problems(
  spec: object, specs: list[object], reused: dict[int, Item | None], index: Index,
) -> list[str]:
  """What is wrong with a spec's `parent:`, or nothing.

  Resolved like `depends:`: a known title wins, whether it names another entry
  of the outline (filed before or after it) or an existing item; otherwise the
  value must be an existing item ID. Either way the target must not itself be a
  sliver, so the outline stays one level deep.
  """
  value = spec.parent
  if not value:
    return []
  nested = (f"{spec.title!r}: parent {value!r} is itself a sliver of %s; "
            "a sliver cannot have slivers, so name the parent of that sliver instead")
  match = next((s for s in specs if s.title == value), None)
  if match is not None:
    if match is spec:
      return [f"{spec.title!r}: parent cannot be the entry itself; name the slice it is a sliver of"]
    existing = reused[id(match)]
    grandparent = existing.parent if existing is not None else match.parent
    return [nested % grandparent] if grandparent else []
  target = _existing_item_named(index, value)
  if target is None:
    return [f"{spec.title!r}: parent {value!r} is neither a title in this outline or the "
            "roadmap nor an existing item ID"]
  return [nested % target.parent] if target.parent else []


def _resolve_outline_depends(
  raw: list[str], known: set[str], index: Index,
) -> tuple[list[str], list[str]]:
  """Turn raw `depends:` values into titles or existing IDs, plus the unmatched references.

  A whole value that is a known title wins, so a title may contain commas.
  Any other value is split on commas, as it always was, and each piece must be
  a known title or, as `parent:` allows, the ID of an existing item. An ID is
  kept as it is: `apply` passes a value through when no title key matches it,
  and an ID that is not a known title is never such a key. Order is declared
  order across lines; nothing is deduplicated.
  """
  resolved: list[str] = []
  unknown: list[str] = []
  for value in raw:
    value = value.strip()
    pieces = [value] if value in known else outline.split_list(value)
    for piece in pieces:
      if piece in known or _existing_item_named(index, piece) is not None:
        resolved.append(piece)
      else:
        unknown.append(piece)
  return resolved, unknown


def outline_report(
  state: State, specs: list[object], *, force: bool = False, promote_all: bool = False,
  preamble: str | None = None, replace_preamble: bool = False, id_floor: int = 0,
) -> OutlineReport:
  """What this outline says, and everything wrong with it. Writes nothing.

  `apply_outline` calls this first and refuses when `problems` is non-empty,
  and `--dry-run` calls it alone, so the census a person reads before
  applying is the same one produced by applying.
  """
  cfg = state.config
  report = OutlineReport()
  report.items = len(specs)
  reused = {id(spec): keyed_item(state, spec.key) for spec in specs}
  new_specs = [spec for spec in specs if reused[id(spec)] is None]
  report.created = len(new_specs)
  report.reused = len(specs) - report.created
  report.promoted = sum(1 for spec in new_specs if promote_all or spec.has_slice)
  known = {s.title for s in specs} | {it.title for it in state.index.items}
  known |= {it.display_title() for it in state.index.items}
  unknown_deps: dict[int, list[str]] = {}
  for spec in new_specs:
    report.depends[id(spec)], unknown_deps[id(spec)] = _resolve_outline_depends(
      spec.depends, known, state.index)
  for spec in specs:
    item = reused[id(spec)]
    status = item.status if item is not None else spec.status or cfg.open_status
    report.by_status[status] = report.by_status.get(status, 0) + 1
    if item is not None:
      continue
    report.depends_edges += len(report.depends[id(spec)])
    for section in spec.sections:
      if section.heading not in cfg.sections:
        report.off_schema_sections[section.heading] = (
          report.off_schema_sections.get(section.heading, 0) + 1
        )
  problems: list[str] = []

  keys: set[str] = set()
  for spec in specs:
    if spec.key:
      if spec.key in keys:
        problems.append(f"key {spec.key!r} appears twice in the outline")
      keys.add(spec.key)
  titles = [s.title for s in specs]
  seen: set[str] = set()
  for title in titles:
    if title in seen:
      problems.append(f"{title!r} appears twice in the outline")
    seen.add(title)

  if not force:
    existing = {it.display_title(): it.id for it in state.index.items}
    existing.update({it.title: it.id for it in state.index.items})
    for title in dict.fromkeys(s.title for s in new_specs):
      if title in existing:
        problems.append(
          f"{title!r} already exists as {existing[title]}; pass --force to add it anyway"
        )

  for spec in new_specs:
    try:
      _reject_bad_text(title=spec.title, short_title=spec.short_title, size=spec.size,
                       findings=spec.findings, pass_key=spec.pass_key, group=spec.group, trees=spec.trees)
      _valid_score("importance", spec.importance)
      _valid_score("urgency", spec.urgency)
    except StateError as exc:
      problems.append(f"{spec.title!r}: {exc}")
    if spec.status and spec.status not in cfg.statuses:
      problems.append(
        f"{spec.title!r}: unknown status {spec.status!r}; known: {sorted(cfg.statuses)}"
      )
    if spec.discovered_from and state.index.get(spec.discovered_from) is None:
      problems.append(
        f"{spec.title!r}: discovered_from unknown id {spec.discovered_from!r}; "
        "use an existing item ID"
      )
    problems.extend(_outline_parent_problems(spec, specs, reused, state.index))
    for dep in unknown_deps[id(spec)]:
      problems.append(
        f"{spec.title!r}: depends on {dep!r}, which is neither a title in the outline or roadmap "
        "nor an existing item ID"
      )
    heading = _boundary_in_both(spec.lead, spec.sections, cfg.boundary)
    if heading:
      problems.append(
        f"{spec.title!r}: boundary paragraph in the lead and in section {heading!r}"
      )
  active = {cfg.open_status, cfg.started_status}
  unscored = [
    spec.title for spec in new_specs
    if (spec.status or cfg.open_status) in active
    and is_unscored(spec.importance, spec.urgency, spec.effort)
  ]
  if unscored:
    report.warnings.append(
      f"{len(unscored)} item(s) unscored (importance 2, urgency 2, no effort), so they rank "
      "on nothing; add importance:, urgency: and effort: keys: "
      + ", ".join(repr(t) for t in unscored)
    )
  stored_preamble = state.index.preamble
  if (
    report.created and preamble is not None and stored_preamble and stored_preamble != preamble
    and not force and not replace_preamble
  ):
    problems.append("preamble differs from the one already stored; pass --force to replace it")
  report.preamble = preamble
  report.problems = problems
  if not problems:
    draft = deepcopy(state.index)
    for spec in specs:
      item = reused[id(spec)]
      mapped_id = item.id if item is not None else ids.allocate(draft, floor=id_floor)
      report.ids.append(mapped_id)
      report.entries.append({"title": spec.title, "id": mapped_id, "existing": item is not None})
    by_title = _existing_titles(state.index)
    by_title.update({spec.title: mapped for spec, mapped in zip(specs, report.ids)})
    for spec in new_specs:
      if spec.parent:
        report.parents[id(spec)] = by_title.get(spec.parent, spec.parent)
  return report


class OutlineCommittedError(StateError):
  """The index was saved; callers must not retry adding the same batch."""

  def __init__(self, report: OutlineReport, error: OSError) -> None:
    super().__init__(f"items saved, but history could not be written: {error}", code="io")
    self.report = report


def apply_outline(
  state: State, specs: list[object], *, force: bool = False,
  preamble: str | None = None, promote_all: bool = False,
  replace_preamble: bool = False, id_floor: int = 0,
) -> OutlineReport:
  """Append every entry in a parsed outline, or write nothing at all.

  Validation failures write nothing. Items and an optional preamble update
  are staged together; slice/index write failures leave caller state intact.
  `promote_all` also creates slices for specs with no sections or lead.
  History follows the index commit, so a history failure raises
  OutlineCommittedError: the batch is saved and must not be retried.
  """
  cfg = state.config
  report = outline_report(
    state, specs, force=force, promote_all=promote_all, preamble=preamble,
    replace_preamble=replace_preamble, id_floor=id_floor,
  )
  if report.problems or not report.created:
    return report

  # Publish the in-memory draft only after the index is saved. A failed
  # interactive save must leave the caller able to correct and retry it.
  original = state
  slices = state.slices.copy()
  state = State(state.root, cfg, deepcopy(state.index), slices,
                SliceFiles(slices) if isinstance(slices, LazySlices) else dict(state.slice_files))
  # A strict import renders this draft before anything hits disk. The copy
  # has to share the caller's stage, or save_slice writes immediately.
  if original._stage is not None:
    state._stage = original._stage
  if preamble is not None:
    state.index.preamble = preamble

  # Titles resolve to ids only once every entry has one, so allocate first.
  by_title: dict[str, str] = {it.title: it.id for it in state.index.items}
  by_title.update({it.display_title(): it.id for it in state.index.items})
  allocated = list(zip(specs, report.ids))
  _allocate_outline_ids(state.index, report.created, id_floor)
  for spec, new_id in allocated:
    by_title[spec.title] = new_id

  # Build every item and slice against the staged index before writing.
  pending: list[Slice] = []
  for spec, new_id in allocated:
    if state.index.get(new_id) is not None:
      continue
    status = spec.status or cfg.open_status
    item = Item(
      id=new_id,
      key=spec.key,
      title=spec.title,
      short_title=spec.short_title or spec.title,
      status=status,
      size=spec.size,
      trees=list(spec.trees),
      findings=spec.findings,
      discovered_from=spec.discovered_from,
      parent=report.parents.get(id(spec), ""),
      # Never inherited from the previous item: an outline says where its own
      # entries belong, and silently filing them under the tail item's pass
      # would be wrong in exactly the case bulk loading is for.
      pass_key=spec.pass_key,
      wave=spec.wave,
      group=spec.group,
      depends_on=[by_title.get(d, d) for d in report.depends[id(spec)]],
      importance=spec.importance,
      urgency=spec.urgency,
      effort=spec.effort,
    )
    state.index.items.append(item)

    if promote_all or spec.has_slice:
      item.has_slice = True
      pending.append(_slice_from_spec(spec, item, cfg))

  # Flush: slice files first, the index last, so a crash never leaves the index
  # naming a slice that is not there. If a slice write fails, unwind the ones
  # already written and leave the index untouched -- all or nothing.
  written: list[Path] = []
  try:
    for sl in pending:
      written.append(state.save_slice(sl))
    state.save_index()
  except BaseException:
    # A staged save recorded the path and wrote nothing. Unlink would delete
    # a file that was already there.
    if state._stage is None:
      for path in written:
        path.unlink(missing_ok=True)
    raise
  original.index, original.slices = state.index, state.slices
  original.slice_files = state.slice_files
  try:
    for (spec, new_id), entry in zip(allocated, report.entries):
      if entry["existing"]:
        continue
      _record(state, new_id, "add", to=spec.status or cfg.open_status, note=spec.title)
  except OSError as exc:
    raise OutlineCommittedError(report, exc) from exc
  return report


def _boundary_in_both(lead: list[str], sections: list[object], marker: str) -> str:
  """The section heading that also carries a boundary, when the lead does too."""
  if not marker or not any(paragraph.startswith(marker) for paragraph in lead):
    return ""
  for section in sections:
    for paragraph in section.body.split("\n\n"):
      if paragraph.startswith(marker):
        return section.heading
  return ""


def _slice_from_spec(spec: object, item: Item, cfg: object) -> Slice:
  """Build a slice from an outline entry, filling in the configured sections.

  Configured headings the outline did not name are kept, empty, so a
  slice created this way has the same shape as a promoted one.
  """
  supplied = {s.heading: s.body for s in spec.sections}
  # Configured headings first, in the project's own order, so a slice made
  # from an outline has the same shape as a promoted one however the outline
  # happened to order them. Headings the config does not name follow.
  order = [h for h in cfg.sections]
  order += [s.heading for s in spec.sections if s.heading not in cfg.sections]
  sections = [Section(heading=h, body=supplied.get(h, "")) for h in order]
  heading = _boundary_in_both(spec.lead, sections, cfg.boundary)
  if heading:
    raise StateError(
      f"{item.id}: boundary paragraph in the lead and in section {heading!r}",
      code="bad_promote_source",
    )
  boundary = extract_boundary(sections, cfg.boundary, spec.lead) or cfg.boundary
  return Slice(
    id=item.id,
    title=item.title,
    lead=list(spec.lead),
    findings_note=item.findings,
    size=item.size,
    flags=list(item.flags),
    trees_note=", ".join(item.trees),
    trees_plural=len(item.trees) > 1,
    sections=sections,
    boundary=boundary,
  )


# ---- relay role matrix ----------------------------------------------------
# Every change to `.slicer/relay-roles.json` goes through these. Each validates
# before it mutates, so a refused call leaves memory and disk as they were.

ROLES_ACTION = "relay-roles"


def _record_role(
  state: State, suffix: str, note: str, *, frm: str = "", to: str = "",
) -> None:
  """History for a matrix edit, under `relay-roles.r1` or `relay-roles.u1` (`relay-roles` for init)."""
  item = f"{ROLES_ACTION}.{suffix}" if suffix else ROLES_ACTION
  _record(state, item, ROLES_ACTION, frm=frm, to=to, note=note)


def _require_roles(state: State) -> RoleMatrix:
  matrix = state.roles
  if matrix is None:
    raise StateError(
      f"{state.dir / store.ROLES_NAME} does not exist; run `slicer relay-roles init` "
      "to write the example matrix",
      code="no_relay_roles",
    )
  return matrix


def _bad_role_field(message: str) -> StateError:
  return StateError(message, code="bad_role_field")


def _parse_sizes(values: list[str]) -> list[str]:
  """Sizes are free text: any nonblank single-line value, de-duplicated and ordered."""
  sizes: list[str] = []
  for value in values:
    _reject_bad_role_text(size=value)
    if value.strip():
      sizes.append(value.strip())
  return roles.normalize_sizes(sizes)


def _parse_scores(name: str, values: list[str | int]) -> list[int]:
  out: list[int] = []
  for value in values:
    try:
      n = int(value)
    except (TypeError, ValueError):
      raise _bad_role_field(f"{name} must be 1, 2 or 3, not {value!r}") from None
    if n not in roles.SCORES:
      raise _bad_role_field(f"{name} must be 1, 2 or 3, not {n}")
    if n not in out:
      out.append(n)
  return sorted(out)


def _parse_yes_no_any(flag: str, value: str) -> bool | None:
  choices = {"yes": True, "no": False, "any": None}
  if value not in choices:
    raise _bad_role_field(f"{flag} must be yes, no or any, not {value!r}")
  return choices[value]


def parse_yes_no(flag: str, value: str) -> bool:
  """A required yes or no answer, such as `relay-roles recommend --split`."""
  choices = {"yes": True, "no": False}
  if value not in choices:
    raise _bad_role_field(f"{flag} must be yes or no, not {value!r}")
  return choices[value]


def _check_role(role: str) -> str:
  if role not in roles.ROLE_NAMES:
    raise _bad_role_field(f"role {role!r} is not one of {', '.join(roles.ROLE_NAMES)}")
  return role


def _reject_bad_role_text(**fields: str | None) -> None:
  for name, value in fields.items():
    if value is not None and "\n" in value:
      raise StateError(f"{name} cannot contain a newline", code="newline_in_field")


def _rule_text(text: str) -> str:
  if not text.strip():
    raise StateError("a rule cannot be blank", code="blank_title")
  _reject_bad_role_text(rule=text)
  return text.strip()


def _allocate_role_id(prefix: str, number: int, taken: set[str]) -> str:
  new_id = f"{prefix}{number}"
  if new_id in taken:
    raise StateError(
      f"next_{'row' if prefix == 'r' else 'rule'} ({number}) would reuse the existing id "
      f"{new_id}; relay-roles.json is inconsistent",
      code="corrupt",
    )
  return new_id


def roles_init(
  state: State, *, force: bool = False, replace_legacy: bool = False,
) -> tuple[list[Path], list[Path]]:
  """Write the example matrix, or just drop the old Markdown file when a matrix exists.

  Returns the paths written and the paths removed. The JSON is saved before the
  Markdown file is deleted, so a failed write leaves the Markdown file where it was.
  `--force` replaces a matrix and numbers the example rows and rules from its id
  counters, so no row or rule id is ever issued twice; a corrupt matrix has no
  counters, so the example starts at `r1` and `u1`.
  """
  path = state.dir / store.ROLES_NAME
  legacy = state.dir / store.LEGACY_ROLES_NAME
  if path.exists() and not path.is_file():
    raise StateError(f"{path} is not a file", code="io")
  has_legacy = legacy.is_file()
  if path.exists() and not force:
    if not (replace_legacy and has_legacy):
      raise StateError(
        f"{path} already exists; pass --force to replace it. Nothing was written.",
        code="state",
      )
    # The matrix stays; only the file it replaced goes.
    state.delete_file(legacy)
    _record_role(state, "", "remove-legacy")
    return [], [legacy]
  old = None
  if path.exists():
    try:
      old = state.roles
    except StateError as exc:
      if exc.code != "corrupt":
        raise
  fresh = (
    roles.skeleton(first_row=old.next_row, first_rule=old.next_rule)
    if old is not None else roles.skeleton()
  )
  removed = [legacy] if replace_legacy and has_legacy else []
  state.roles = fresh
  state.save_roles()
  for old_file in removed:
    state.delete_file(old_file)
  _record_role(state, "", "init")
  return [path], removed


@dataclass
class _RoleChange:
  """What one matrix edit did, with what its history entry records. No I/O produced it."""

  # the history note: add, set, remove, move, rule-add, rule-edit or rule-remove, or the
  # rule-move that only a replace derives
  op: str
  id: str
  target: RoleRow | RoleRule
  changed: bool = True
  frm: str = ""
  to: str = ""


def _record_change(state: State, change: _RoleChange) -> None:
  if change.changed:
    _record_role(state, change.id, change.op, frm=change.frm, to=change.to)


def _matrix_add(
  matrix: RoleMatrix, role: str, *, size: list[str] | None = None,
  effort: list[str | int] | None = None, importance: list[str | int] | None = None,
  urgency: list[str | int] | None = None, well_specified: str | None = None,
  split: str | None = None, sliver: str | None = None, agent: str = "", vendor: str = "",
  model: str = "", reasoning: str = "", note: str = "",
) -> _RoleChange:
  """Check a new row, then append it with the next id. Nothing changes if a check fails."""
  _check_role(role)
  when = RoleWhen(
    size=_parse_sizes(size or []),
    effort=_parse_scores("effort", effort or []),
    importance=_parse_scores("importance", importance or []),
    urgency=_parse_scores("urgency", urgency or []),
    well_specified=_parse_yes_no_any("well-specified", well_specified or "any"),
    split=_parse_yes_no_any("split", split or "any"),
    sliver=_parse_yes_no_any("sliver", sliver or "any"),
  )
  _reject_bad_role_text(agent=agent, vendor=vendor, model=model, reasoning=reasoning, note=note)
  row = RoleRow(
    id=_allocate_role_id("r", matrix.next_row, {r.id for r in matrix.rows}),
    role=role, when=when, agent=agent, vendor=vendor, model=model, reasoning=reasoning,
    note=note,
  )
  matrix.next_row += 1
  matrix.rows.append(row)
  return _RoleChange("add", row.id, row, to=role)


def role_add(
  state: State, role: str, *, size: list[str] | None = None,
  effort: list[str | int] | None = None, importance: list[str | int] | None = None,
  urgency: list[str | int] | None = None, well_specified: str | None = None,
  split: str | None = None, sliver: str | None = None, agent: str = "", vendor: str = "",
  model: str = "", reasoning: str = "", note: str = "",
) -> RoleRow:
  """Append a row with the next id. The counter only moves forward."""
  change = _matrix_add(
    _require_roles(state), role, size=size, effort=effort, importance=importance,
    urgency=urgency, well_specified=well_specified, split=split, sliver=sliver, agent=agent,
    vendor=vendor, model=model, reasoning=reasoning, note=note,
  )
  state.save_roles()
  _record_change(state, change)
  assert isinstance(change.target, RoleRow)
  return change.target


def _matrix_set(
  matrix: RoleMatrix, row_id: str, *, role: str | None = None, size: list[str] | None = None,
  effort: list[str | int] | None = None, importance: list[str | int] | None = None,
  urgency: list[str | int] | None = None, well_specified: str | None = None,
  split: str | None = None, sliver: str | None = None, agent: str | None = None,
  vendor: str | None = None, model: str | None = None, reasoning: str | None = None,
  note: str | None = None,
) -> tuple[_RoleChange, list[str]]:
  """Check and apply only the fields given. Returns the change and the names that changed."""
  row = matrix.row(row_id)
  if role is not None:
    _check_role(role)
  when = RoleWhen.from_dict(row.when.to_dict())
  if size is not None:
    when.size = _parse_sizes(size)
  if effort is not None:
    when.effort = _parse_scores("effort", effort)
  if importance is not None:
    when.importance = _parse_scores("importance", importance)
  if urgency is not None:
    when.urgency = _parse_scores("urgency", urgency)
  if well_specified is not None:
    when.well_specified = _parse_yes_no_any("well-specified", well_specified)
  if split is not None:
    when.split = _parse_yes_no_any("split", split)
  if sliver is not None:
    when.sliver = _parse_yes_no_any("sliver", sliver)
  texts = {"agent": agent, "vendor": vendor, "model": model, "reasoning": reasoning, "note": note}
  _reject_bad_role_text(**texts)
  wanted: dict[str, object] = {"role": role, **texts}
  changed = [
    name for name, value in wanted.items() if value is not None and value != getattr(row, name)
  ]
  when_changed = [
    name for name, value in when.to_dict().items() if value != row.when.to_dict()[name]
  ]
  if not changed and not when_changed:
    return _RoleChange("set", row.id, row, changed=False), []
  for name in changed:
    setattr(row, name, wanted[name])
  row.when = when
  changed += when_changed
  return _RoleChange("set", row.id, row, to=",".join(changed)), changed


def role_set(
  state: State, row_id: str, *, role: str | None = None, size: list[str] | None = None,
  effort: list[str | int] | None = None, importance: list[str | int] | None = None,
  urgency: list[str | int] | None = None, well_specified: str | None = None,
  split: str | None = None, sliver: str | None = None, agent: str | None = None,
  vendor: str | None = None, model: str | None = None, reasoning: str | None = None,
  note: str | None = None,
) -> tuple[RoleRow, list[str]]:
  """Change only the fields given. Returns the row and the names that changed."""
  change, names = _matrix_set(
    _require_roles(state), row_id, role=role, size=size, effort=effort, importance=importance,
    urgency=urgency, well_specified=well_specified, split=split, sliver=sliver, agent=agent,
    vendor=vendor, model=model, reasoning=reasoning, note=note,
  )
  if change.changed:
    state.save_roles()
    _record_change(state, change)
  assert isinstance(change.target, RoleRow)
  return change.target, names


def _matrix_remove(matrix: RoleMatrix, row_id: str) -> _RoleChange:
  row = matrix.row(row_id)
  matrix.rows.remove(row)
  return _RoleChange("remove", row.id, row, to=row.role)


def role_remove(state: State, row_id: str) -> RoleRow:
  change = _matrix_remove(_require_roles(state), row_id)
  state.save_roles()
  _record_change(state, change)
  assert isinstance(change.target, RoleRow)
  return change.target


def _check_move_choice(before: str | None, last: bool) -> None:
  if (before is None) == (not last):
    raise StateError("choose exactly one of --before or --last", code="usage")


def _matrix_move(
  matrix: RoleMatrix, row_id: str, *, before: str | None = None, last: bool = False,
) -> _RoleChange:
  """Place a row before another, or at the end. `changed` says whether it moved."""
  _check_move_choice(before, last)
  row = matrix.row(row_id)
  anchor = matrix.row(before) if before is not None else None
  if anchor is not None and anchor.id == row.id:
    raise StateError("a row cannot be moved before itself", code="usage")
  old_order = [r.id for r in matrix.rows]
  rest = [r for r in matrix.rows if r.id != row.id]
  at = len(rest) if anchor is None else [r.id for r in rest].index(anchor.id)
  rest.insert(at, row)
  if [r.id for r in rest] == old_order:
    return _RoleChange("move", row.id, row, changed=False)
  matrix.rows = rest
  return _RoleChange(
    "move", row.id, row, frm=str(old_order.index(row.id) + 1),
    to=str([r.id for r in rest].index(row.id) + 1),
  )


def role_move(
  state: State, row_id: str, *, before: str | None = None, last: bool = False,
) -> tuple[RoleRow, bool]:
  """Place a row before another, or at the end. Returns the row and whether it moved."""
  _check_move_choice(before, last)  # before the matrix is looked up, as a usage error is
  change = _matrix_move(_require_roles(state), row_id, before=before, last=last)
  if change.changed:
    state.save_roles()
    _record_change(state, change)
  assert isinstance(change.target, RoleRow)
  return change.target, change.changed


def _matrix_rule_add(matrix: RoleMatrix, text: str) -> _RoleChange:
  text = _rule_text(text)
  rule = RoleRule(
    id=_allocate_role_id("u", matrix.next_rule, {r.id for r in matrix.rules}), text=text,
  )
  matrix.next_rule += 1
  matrix.rules.append(rule)
  return _RoleChange("rule-add", rule.id, rule)


def rule_add(state: State, text: str) -> RoleRule:
  change = _matrix_rule_add(_require_roles(state), text)
  state.save_roles()
  _record_change(state, change)
  assert isinstance(change.target, RoleRule)
  return change.target


def _matrix_rule_edit(matrix: RoleMatrix, rule_id: str, text: str) -> _RoleChange:
  rule = matrix.rule(rule_id)
  text = _rule_text(text)
  if text == rule.text:
    return _RoleChange("rule-edit", rule.id, rule, changed=False)
  rule.text = text
  return _RoleChange("rule-edit", rule.id, rule)


def rule_edit(state: State, rule_id: str, text: str) -> tuple[RoleRule, bool]:
  change = _matrix_rule_edit(_require_roles(state), rule_id, text)
  if change.changed:
    state.save_roles()
    _record_change(state, change)
  assert isinstance(change.target, RoleRule)
  return change.target, change.changed


def _matrix_rule_move(matrix: RoleMatrix, rule_id: str, *, before: str) -> _RoleChange:
  """Place a rule before another. Only a replace derives this step; no verb or `ops` step has it."""
  rule = matrix.rule(rule_id)
  anchor = matrix.rule(before)
  if anchor.id == rule.id:
    raise StateError("a rule cannot be moved before itself", code="usage")
  old_order = [r.id for r in matrix.rules]
  rest = [r for r in matrix.rules if r.id != rule.id]
  rest.insert([r.id for r in rest].index(anchor.id), rule)
  if [r.id for r in rest] == old_order:
    return _RoleChange("rule-move", rule.id, rule, changed=False)
  matrix.rules = rest
  return _RoleChange(
    "rule-move", rule.id, rule, frm=str(old_order.index(rule.id) + 1),
    to=str([r.id for r in rest].index(rule.id) + 1),
  )


def _matrix_rule_remove(matrix: RoleMatrix, rule_id: str) -> _RoleChange:
  rule = matrix.rule(rule_id)
  matrix.rules.remove(rule)
  return _RoleChange("rule-remove", rule.id, rule)


def rule_remove(state: State, rule_id: str) -> RoleRule:
  change = _matrix_rule_remove(_require_roles(state), rule_id)
  state.save_roles()
  _record_change(state, change)
  assert isinstance(change.target, RoleRule)
  return change.target


@dataclass
class RolesApplied:
  """The outcome of a change set: what each step did, and the matrix it leaves."""

  dry_run: bool
  changed: bool
  revision_before: str
  revision: str
  steps: list[dict[str, object]]
  rows: list[dict[str, object]]
  rules: list[dict[str, object]]

  def to_dict(self) -> dict[str, object]:
    return {
      "dry_run": self.dry_run,
      "changed": self.changed,
      "revision_before": self.revision_before,
      "revision": self.revision,
      "steps": self.steps,
      "rows": self.rows,
      "rules": self.rules,
    }


def _run_role_op(matrix: RoleMatrix, step: roles.RoleOp, ids: dict[str, str]) -> _RoleChange | None:
  """Run one step on the copy. None when it names a ref whose `add` was itself refused."""
  args = dict(step.args)
  for key in ("id", "before"):
    value = args.get(key)
    if isinstance(value, str) and value.startswith("@"):
      if value[1:] not in ids:
        return None
      args[key] = ids[value[1:]]
  fields = {k: v for k, v in args.items() if k in roles.ROW_FIELDS}
  if step.op == "add":
    return _matrix_add(matrix, args["role"], **fields)
  if step.op == "set":
    return _matrix_set(matrix, args["id"], role=args.get("role"), **fields)[0]
  if step.op == "remove":
    return _matrix_remove(matrix, args["id"])
  if step.op == "move":
    return _matrix_move(
      matrix, args["id"], before=args.get("before"), last=bool(args.get("last", False)),
    )
  if step.op == "rule-add":
    return _matrix_rule_add(matrix, args["text"])
  if step.op == "rule-edit":
    return _matrix_rule_edit(matrix, args["id"], args["text"])
  if step.op == "rule-move":
    return _matrix_rule_move(matrix, args["id"], before=args["before"])
  return _matrix_rule_remove(matrix, args["id"])


def roles_apply(
  state: State, change_set: roles.ChangeSet, *, dry_run: bool = False,
) -> RolesApplied:
  """Check every step of a change set against a copy of the matrix; then save it once.

  All-or-nothing, like `import`: every problem is collected and the whole set refused, each
  naming its step (`ops[3]: ...`), and the refusal carries the code of the first one. A set
  that names a stale `expect` is refused before any step runs. A set whose steps all change
  nothing saves nothing. A dry run stops before the save and records nothing; the caller
  takes no lock for it.

  A set with `replace` has no steps of its own: `roles.replace_steps` derives them from the
  matrix as it is, once `expect` has held, and they run through this same path, named by the
  part of the replace at fault (`replace.rows[3]: ...`).
  """
  matrix = _require_roles(state)
  before = roles.revision(matrix)
  if change_set.expect is not None and change_set.expect != before:
    raise StateError(
      f"the matrix is at revision {before}, not {change_set.expect}; it changed after it was "
      "read. Run `slicer relay-roles show --json` again and rebuild the change set. "
      "Nothing was written.",
      code="stale_revision",
    )
  work = RoleMatrix.from_dict(matrix.to_dict())
  ids: dict[str, str] = {}  # ref name -> the id the step that named it was given
  problems: list[tuple[str, str]] = []
  done: list[tuple[roles.RoleOp, _RoleChange]] = []
  steps = (
    change_set.ops if change_set.replace is None
    else roles.replace_steps(matrix, change_set.replace)
  )
  for i, step in enumerate(steps):
    where = step.where or f"ops[{i}]"
    if step.problem:
      problems.append(("usage", f"{where}: {step.problem}"))
      continue
    try:
      change = _run_role_op(work, step, ids)
    except StateError as exc:
      problems.append((exc.code, f"{where}: {exc}"))
      continue
    if change is None:
      continue  # its cause is reported at the step that failed
    if step.ref:
      ids[step.ref] = change.id
    done.append((step, change))
  if problems:
    noun = "problem" if len(problems) == 1 else "problems"
    raise StateError(
      f"the change set has {len(problems)} {noun}; nothing was written:\n"
      + "\n".join(f"  {message}" for _, message in problems),
      code=problems[0][0],
    )
  changed = any(change.changed for _, change in done)
  result = RolesApplied(
    dry_run=dry_run, changed=changed, revision_before=before, revision=roles.revision(work),
    steps=[{"op": step.op, "id": change.id, "changed": change.changed} for step, change in done],
    rows=[row.to_dict() for row in work.rows], rules=[rule.to_dict() for rule in work.rules],
  )
  if dry_run or not changed:
    return result
  state.roles = work
  state.save_roles()
  for _, change in done:
    _record_change(state, change)
  return result


# ---- relay run ledger -----------------------------------------------------
# The ledger (`<git common dir>/slicer/relay-runs.jsonl`, or `.slicer/relay-runs.jsonl`
# outside git) is an untracked, append-only log, not roadmap state: nothing here touches
# the index, history or render. Each call validates before it appends, so a refused call
# leaves the ledger as it was, and holds the ledger lock across the append.
#
# A role whose sandbox may write only inside its slice worktree cannot write the common
# dir. A write the shared ledger or its lock refuses goes to the checkout's own
# `.slicer/relay-runs.jsonl` under the project lock instead, one write at a time; the
# readers fold both, and `relay_run_end` copies a run's local events into the shared ledger.

@dataclass
class LedgerReport:
  """What a relay-run write did beyond the write, for the CLI to tell the caller."""

  fell_back_from: Path | None = None  # the shared ledger it could not write
  wrote_to: Path | None = None  # the checkout's own file that took the events instead
  absorbed: int = 0  # local events copied into the shared ledger
  unreadable: list[Path] = field(default_factory=list)  # local ledgers skipped as damaged
  invalid: int = 0  # local events not copied because they would not fold
  # (step, parent) pairs copied without a parent that no copied event holds
  orphaned: list[tuple[str, str]] = field(default_factory=list)


def _denied(exc: OSError) -> bool:
  """A sandbox or a read-only mount said no, as opposed to a ledger that is broken."""
  return isinstance(exc, PermissionError) or exc.errno in (errno.EPERM, errno.EACCES, errno.EROFS)


class Ledger:
  """Where this call's events go: the shared ledger, or after a refusal the local file."""

  def __init__(self, root: Path, report: LedgerReport, stack: ExitStack, shared: bool) -> None:
    self.root = root
    self.report = report
    self.stack = stack
    self.can_fall_back = shared
    self.fallback = False

  def fall_back(self) -> None:
    """Switch to the checkout's own file, serialised by the project lock."""
    if self.fallback:
      return
    self.stack.enter_context(store.project_lock(self.root))
    self.fallback = True
    self.report.fell_back_from = relayrun.ledger_path(self.root)
    self.report.wrote_to = relayrun.legacy_ledger_path(self.root)

  def append_shared(self, event: dict[str, object], *, absorbing: bool = False) -> bool:
    """Append to the shared ledger. False once it is refused and the call is local.

    The shared ledger is read strictly, so an event for a run it holds no begin of, or a step
    whose parent it holds no step for, would make it `corrupt` once the file that does is gone.
    An update of a step held only locally would lose its role and agent. The run's local
    events are copied first in these cases, preserving the step's creation.
    """
    if self.fallback:
      return False
    if self.can_fall_back and not absorbing and event["event"] != "begin":
      shared = relayrun.ledger_path(self.root)
      run_id = str(event["run"])
      held = [e for _, e in relayrun.read_events(shared) if e["run"] == run_id]
      parent = str(event.get("parent") or "")
      parent_held = not parent or any(e["event"] == "step" and e["step"] == parent for e in held)
      # An answer for a question only a local file holds would dangle once that file is gone.
      answer = event.get("answer")
      question_held = not isinstance(answer, dict) or any(
        isinstance(e.get("question"), dict) and e["question"].get("id") == answer.get("question")
        for e in held
      )
      local_step = False
      if event["event"] == "step" and not any(
        e["event"] == "step" and e["step"] == event["step"] for e in held
      ):
        local, _, _ = relayrun.local_run_events(self.root, run_id)
        local_step = any(e["event"] == "step" and e["step"] == event["step"] for e in local)
      if not any(e["event"] == "begin" for e in held) or not parent_held or local_step \
          or not question_held:
        _absorb(self.root, self, run_id)
        if self.fallback:
          return False
    try:
      relayrun.append(self.root, event)
      return True
    except OSError as exc:
      if not (self.can_fall_back and _denied(exc)):
        raise
    self.fall_back()
    return False

  def append(self, event: dict[str, object]) -> None:
    self.append_planned(lambda prefix: event)

  def append_planned(self, plan: Callable[[str], dict[str, object]]) -> dict[str, object]:
    """Append the event `plan` builds for whichever ledger this call writes to, and return it.

    `plan` takes the step-id prefix of that ledger (`""` for the shared one). It runs under the
    lock of the ledger it is for: the shared lock, or the project lock once the write has fallen
    back. After a refused shared write it runs again, so a step is numbered from what the
    checkout's own file holds when the step is written.
    """
    if not self.fallback:
      event = plan("")
      if self.append_shared(event):
        return event
    event = plan(relayrun.fallback_step_prefix(self.root))
    local = relayrun.legacy_ledger_path(self.root)
    relayrun.read_events(local)  # a damaged file is refused before anything is added to it
    relayrun.append(self.root, event, path=local)
    return event


@contextmanager
def ledger_lock(root: Path, report: LedgerReport | None = None) -> Iterator[Ledger]:
  """Serialise appenders to the ledger `root` writes to, and say where an event goes.

  The shared ledger is written from every worktree, and worktrees do not share
  `.slicer/lock`, so it has a lock file beside it, taken like `store.project_lock`. A ledger
  inside the checkout is guarded by the project lock as before. When the lock file cannot be
  opened because the sandbox refuses writes there, the yielded `Ledger` is already on the
  checkout's own file under the project lock.
  """
  common = relayrun.common_ledger_path(root)
  with ExitStack() as stack:
    ledger = Ledger(root, report if report is not None else LedgerReport(), stack, common is not None)
    if common is None:
      stack.enter_context(store.project_lock(root))
    elif store.fcntl is not None:
      try:
        stack.enter_context(store.file_lock(common.with_name(relayrun.COMMON_LOCK_NAME)))
      except OSError as exc:
        if not _denied(exc):
          raise
        ledger.fall_back()
    yield ledger


def _open_run(
  root: Path, run_id: str, now: datetime, *, reading: bool = False,
) -> relayrun.Run:
  """The run, in any ledger `root` reads, that a step or end may extend.

  With `reading` the run may have ended and a torn last line is an append in progress: what a
  read that takes no lock needs."""
  runs = relayrun.load_all(root, now, tolerate_torn_tail=reading)
  run = next((r for r in runs if r.id == run_id), None)
  if run is None:
    raise StateError(
      f"no relay run {run_id!r} in {relayrun.ledger_path(root)} or the checkouts' own "
      f"{relayrun.LEDGER_NAME}; `relay-run begin` makes one and `relay-run list` shows them. "
      "In a git repo every worktree shares that ledger",
      code="unknown_run",
    )
  if run.state == "ended" and not reading:
    raise StateError(
      f"relay run {run_id} ended with outcome {run.outcome}; begin a new run instead",
      code="run_ended",
    )
  return run


def _absorb(root: Path, ledger: Ledger, run_id: str) -> None:
  """Copy the run's events from the local ledgers into the shared one, those not yet there.

  A step whose parent no copied event holds is copied without that parent, and listed in
  `ledger.report.orphaned`. The shared ledger folds a step only beside its parent, so the
  dangling reference would make the whole ledger `corrupt`; the parent's own record sits in a
  local file this call could not read, or in none.
  """
  shared = relayrun.read_events(relayrun.ledger_path(root))
  have = {relayrun.event_key(event) for _, event in shared}
  events, damaged, invalid = relayrun.local_run_events(root, run_id)
  ledger.report.unreadable = damaged
  ledger.report.invalid = invalid
  held = [event for _, event in shared if event["run"] == run_id]
  steps = {str(event["step"]) for event in [*held, *events] if event["event"] == "step"}
  for event in events:
    lost = ""
    if event["event"] == "step" and event["parent"] and str(event["parent"]) not in steps:
      lost = str(event["parent"])
      event = {**event, "parent": ""}
    key = relayrun.event_key(event)
    if key in have:
      continue
    if not ledger.append_shared(event, absorbing=True):
      return
    have.add(key)
    ledger.report.absorbed += 1
    if lost:
      ledger.report.orphaned.append((str(event["step"]), lost))


def relay_run_begin(
  root: Path, items: list[str], worktree: str | None = None, *, now: datetime | None = None,
  report: LedgerReport | None = None,
) -> relayrun.Run:
  """Start a run on these items. `worktree` defaults to the checkout it is recorded in."""
  now = now or relayrun.utcnow()
  items = [relayrun.one_line("item", item, required=True) for item in items]
  if not items:
    raise relayrun.bad_field("a run needs at least one item")
  if any(re.search(r"\s", item) for item in items):
    raise relayrun.bad_field("an item id may not contain whitespace")
  if worktree is not None:
    relayrun.one_line("worktree", worktree, required=True)
  name = Path(worktree).resolve().name if worktree is not None else Path(root).resolve().name
  name = relayrun.one_line("worktree", name, required=True)
  with ledger_lock(root, report) as ledger:
    # A damaged ledger is refused before anything is added to it.
    taken = {run.id for run in relayrun.load_all(root, now)}
    while True:
      run_id = f"run-{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{uuid4().hex[:4]}"
      if run_id not in taken:
        break
    ledger.append(relayrun.begin_event(run_id, now, items, name))
    return next(r for r in relayrun.load_all(root, now) if r.id == run_id)


def relay_run_step(
  root: Path, run_id: str, *, phase: str, step: str | None = None, role: str = "",
  agent: str = "", vendor: str = "", model: str = "", reasoning: str = "", task: str = "",
  parent: str = "", waiting_on: str = "", reason: str = "", verdict: str | None = None,
  now: datetime | None = None, report: LedgerReport | None = None,
) -> tuple[relayrun.Run, relayrun.Step]:
  """Record an agent's step, or with `step` a later phase of one already recorded.

  A new step needs a role and an agent. `parent` nests a subagent under the step that
  spawned it. An update names only what changes; the rest stays as recorded. A task that
  differs from the one the step was recorded with is refused, though a step recorded
  without one may take its first: a new task is a new step. A new step's id is a plain
  number in the shared ledger and carries `relayrun.fallback_step_prefix` in the checkout's
  own file, so the two writers never issue the same id.

  Phase `wait` says the step waits on the owner (`waiting_on` `owner`, the default, or
  `approval`), and a run with a waiting step is never stale. It is written as a `start` event
  that carries `waiting_on`, which an older slicer folds as a heartbeat (see `relayrun`). Any
  later event of the step, `start`, `done` or `fail`, ends the wait. `waiting_on` with another
  phase is `usage`: it would be dropped, and the caller meant a wait.

  `reason` says why a step failed, such as a classified vendor limit; it goes with phase
  `fail` and is `usage` with another, for the same reason. The event carries it only when
  given, so an older slicer reads the line as a plain `fail`.

  `verdict` (`pass` or `fail`) closes a gate round: it goes with phase `done` on a gate step
  and is `bad_run_field` on any other step or phase. The event carries it only when given.
  """
  now = now or relayrun.utcnow()
  relayrun.choice("phase", phase, relayrun.STEP_PHASES)
  waiting_on = waiting_on.strip()
  if phase == "wait":
    waiting_on = relayrun.choice(
      "waiting_on", waiting_on or relayrun.DEFAULT_WAITING_ON, relayrun.WAITING_ON,
    )
  elif waiting_on:
    raise StateError("--waiting-on needs --phase wait", code="usage")
  reason = relayrun.one_line("reason", reason)
  if reason and phase != "fail":
    raise StateError("--reason needs --phase fail", code="usage")
  if verdict is not None:
    verdict = relayrun.choice("verdict", verdict.strip(), relayrun.VERDICTS)
    if phase != "done":
      raise relayrun.bad_field("--verdict needs --phase done, which closes a gate round")
  fields = {
    "role": relayrun.one_line("role", role), "agent": relayrun.one_line("agent", agent),
    "vendor": relayrun.one_line("vendor", vendor), "model": relayrun.one_line("model", model),
    "reasoning": relayrun.one_line("reasoning", reasoning), "task": relayrun.one_line("task", task),
  }
  parent = relayrun.one_line("parent", parent)
  if fields["role"]:
    relayrun.choice("role", fields["role"], roles.LEDGER_ROLE_NAMES)

  def plan(prefix: str) -> dict[str, object]:
    """The event for this call, numbered with `prefix` and checked against the run as it is."""
    run = _open_run(root, run_id, now)
    if step is None:
      for name in ("role", "agent"):
        if not fields[name]:
          raise relayrun.bad_field(f"a new step needs --{name}")
      if parent and run.step(parent) is None:
        raise relayrun.bad_field(f"parent step {parent!r} is not in run {run_id}")
      step_id = relayrun.next_step_id(run, prefix)
      recorded_role = ""
    else:
      recorded = run.step(step)
      if recorded is None:
        raise relayrun.bad_field(f"step {step!r} is not in run {run_id}")
      if parent:
        raise relayrun.bad_field("a step's parent is set when it is created, not on update")
      if fields["task"] and recorded.task and fields["task"] != recorded.task:
        raise relayrun.bad_field(
          f"step {step} is recorded with task {recorded.task!r}, not {fields['task']!r}. "
          "Record a new step without --step for another task, or leave out --task to keep this one"
        )
      step_id = step
      recorded_role = recorded.role
    if verdict is not None:
      gate_role = fields["role"] or recorded_role
      if gate_role != "gate":
        raise relayrun.bad_field(
          f"--verdict closes a gate round, and this step is role {gate_role or 'unknown'!r}"
        )
    wire = "start" if phase == "wait" else phase
    return relayrun.step_event(
      run_id, now, step_id, wire, parent, waiting_on, reason=reason, verdict=verdict or "",
      **fields,
    )

  with ledger_lock(root, report) as ledger:
    written = ledger.append_planned(plan)
    run = _open_run(root, run_id, now)
    return run, run.step(str(written["step"]))


def _located(run: relayrun.Run, question_id: str) -> tuple[relayrun.Step, relayrun.Question]:
  found = run.find_question(question_id)
  if found is None:
    known = [q.id for s in run.steps for q in s.questions]
    raise StateError(
      f"relay run {run.id} has no question {question_id!r}"
      + (f"; its questions are {', '.join(known)}" if known else "; it has asked none")
      + ". `relay-run ask` asks one and `relay-run list` shows them",
      code="unknown_question",
    )
  return found


def relay_run_ask(
  root: Path, run_id: str, *, step: str, title: str, options: list[str], recommend: str = "",
  blocker: bool = False, key: str = "", reasoning: str = "", now: datetime | None = None,
  report: LedgerReport | None = None,
) -> tuple[relayrun.Run, relayrun.Step, relayrun.Question]:
  """Ask the owner a question on a step of the run. A `blocker` puts the step in the owner wait.

  The fields are those of the run report's `owner needed` line (`relayrun.question_fields`
  checks them). The event is a `start` step event with a `question` object, and with
  `waiting_on` `owner` for a blocker, so an older slicer folds it as a heartbeat (see
  `relayrun`). A question that is not a blocker leaves the step running, so the orchestrator
  asks it as it arises and goes on; it keeps a wait the step is already in (an approval, or
  a blocker still open) and never starts one. The question's id is `q` and a number, run-wide;
  a fallback file's carries its checkout prefix, as a step id does. A step that is done or
  failed asks nothing (`bad_run_field`). A blocker asked on a step that waits on an approval is
  `bad_run_field`, and one asked on a step that waits on an unanswered blocker is
  `question_open`: answer the first.
  """
  now = now or relayrun.utcnow()
  title, parsed, recommend, key, reasoning = relayrun.question_fields(
    title, options, recommend, key, reasoning,
  )
  step = relayrun.one_line("step", step, required=True)

  def plan(prefix: str) -> dict[str, object]:
    run = _open_run(root, run_id, now)
    recorded = run.step(step)
    if recorded is None:
      raise relayrun.bad_field(f"step {step!r} is not in run {run_id}")
    if recorded.phase not in ("start", "wait"):
      raise relayrun.bad_field(f"step {step} is {recorded.phase}; a question needs a step in progress")
    payload = relayrun.question_payload(
      relayrun.next_question_id(run, prefix), title, parsed, recommend, blocker, key, reasoning,
    )
    if not blocker:
      # A heartbeat that keeps whatever wait the step is in and starts none.
      return relayrun.step_event(
        run_id, now, step, "start", "", recorded.waiting_on if recorded.waiting else "",
        question=payload,
      )
    if recorded.waiting and recorded.waiting_on != relayrun.DEFAULT_WAITING_ON:
      raise relayrun.bad_field(
        f"step {step} waits on {recorded.waiting_on}, which a question would replace; "
        "end that wait with `relay-run step --phase start` first"
      )
    held = _open_blockers(recorded)
    if recorded.waiting and held:
      raise StateError(
        f"step {step} already waits on the owner and its question {held[0].id} is not "
        "answered; `relay-run answer` answers it, or `relay-run step --phase start` ends the wait",
        code="question_open",
      )
    return relayrun.step_event(
      run_id, now, step, "start", "", relayrun.DEFAULT_WAITING_ON, question=payload,
    )

  with ledger_lock(root, report) as ledger:
    written = ledger.append_planned(plan)
    run = _open_run(root, run_id, now)
    question_id = str(written["question"]["id"])  # type: ignore[index]
    asked, question = _located(run, question_id)
    return run, asked, question


def _open_blockers(step: relayrun.Step, *, besides: str = "") -> list[relayrun.Question]:
  """The unanswered blocker questions asked on the step, except the one named `besides`."""
  return [
    question for question in step.questions
    if question.blocker and question.answer is None and question.id != besides
  ]


def relay_run_answer(
  root: Path, run_id: str, question_id: str, *, option: str | None = None,
  text: str | None = None, why: str = "", by: str = "", now: datetime | None = None,
  report: LedgerReport | None = None,
) -> tuple[relayrun.Run, relayrun.Step, relayrun.Question]:
  """Record the owner's answer to a question: one of its options, or free text.

  Exactly one of `option` and `text` (`usage` otherwise). `why` and `by` are optional notes.
  The first answer stands: a question already answered is `question_answered`, an id the run
  never asked is `unknown_question`, and an ended run is `run_ended`. The event is a step event
  without `waiting_on`, so it ends the owner wait on the step, and the run's 30 minutes count
  from it again (an orchestrator that is never resumed shows as stale, not as waiting forever).
  A step that waits on something else, an approval, keeps that wait, and so does one that still
  has another blocker unanswered. An answer to a question that is not a blocker leaves the
  step's phase and wait alone, and a step that is done or failed keeps its phase.
  """
  now = now or relayrun.utcnow()
  if (option is None) == (text is None):
    raise StateError("an answer takes --option LABEL or --text TEXT, not both and not neither", code="usage")
  if text is not None:
    text = text.strip()
    if not text:
      raise relayrun.bad_field("--text may not be blank")
  why = why.strip()
  by = relayrun.one_line("by", by)

  def plan(prefix: str) -> dict[str, object]:
    run = _open_run(root, run_id, now)
    asked, question = _located(run, question_id)
    if question.answer is not None:
      raise StateError(
        f"question {question_id} was answered at {question.answered_at}; the first answer stands",
        code="question_answered",
      )
    if option is not None and option not in [o["label"] for o in question.options]:
      raise relayrun.bad_field(
        f"--option {option!r} is not an option of question {question_id}: "
        f"{', '.join(o['label'] for o in question.options)}"
      )
    # Another wait stays: an approval, or the owner wait of another blocker still open. A
    # question that is not a blocker never ended a wait, so its answer leaves the step as it is.
    keep = ""
    if asked.waiting and (
      not question.blocker
      or asked.waiting_on != relayrun.DEFAULT_WAITING_ON
      or _open_blockers(asked, besides=question.id)
    ):
      keep = asked.waiting_on
    wire = "start" if asked.phase in ("start", "wait") else asked.phase
    payload = relayrun.answer_payload(question_id, option or "", text or "", why, by)
    # An answer that lands after a gate round was closed must not erase its verdict.
    return relayrun.step_event(
      run_id, now, asked.id, wire, "", keep, answer=payload,
      verdict=asked.verdict if wire == "done" else "",
    )

  with ledger_lock(root, report) as ledger:
    ledger.append_planned(plan)
    run = _open_run(root, run_id, now)
    answered, question = _located(run, question_id)
    return run, answered, question


def relay_run_question(
  root: Path, run_id: str, question_id: str, *, now: datetime | None = None,
) -> tuple[relayrun.Run, relayrun.Step, relayrun.Question]:
  """Read a question and its answer, if any. No lock and no write; the run may have ended."""
  run = _open_run(root, run_id, now or relayrun.utcnow(), reading=True)
  step, question = _located(run, question_id)
  return run, step, question


def relay_run_end(
  root: Path, run_id: str, outcome: str, *, close_steps: str | None = None, reason: str = "",
  now: datetime | None = None, report: LedgerReport | None = None,
) -> tuple[relayrun.Run, list[str]]:
  """Close the run, and return it with the ids of the steps this call closed.

  When the shared ledger can be written, the run's events from the local ledgers are copied
  into it first, so removing a worktree afterwards loses none of them. With `close_steps`
  (`done` or `fail`), each step still running or waiting then gets one step event with that phase (and `reason`, when given) and
  no other field, before the end event. They are all written under the one ledger lock; a
  refused write stops the call before the end event, so the run is not ended. `reason` says why
  the closed steps failed, so it goes with `close_steps` `fail` only, as `relay_run_step` gives a
  failed step its reason; it is checked before the lock, so a refusal writes nothing.
  """
  now = now or relayrun.utcnow()
  relayrun.choice("outcome", outcome, relayrun.OUTCOMES)
  if close_steps is not None:
    relayrun.choice("close_steps", close_steps, ("done", "fail"))
  reason = relayrun.one_line("reason", reason)
  if reason and close_steps != "fail":
    raise relayrun.bad_field(
      "--reason needs --close-steps fail; for one step, use relay-run step --phase fail --reason"
    )
  with ledger_lock(root, report) as ledger:
    _open_run(root, run_id, now)
    if ledger.can_fall_back and not ledger.fallback:
      _absorb(root, ledger, run_id)
    closed: list[str] = []
    if close_steps is not None:
      # The fold reads the local files too, and `append` copies a local-only step before it
      # updates it, so a step recorded in a sandbox's file is closed in the shared ledger.
      running = [s.id for s in _open_run(root, run_id, now).unfinished_steps()]
      for step_id in running:
        ledger.append(relayrun.step_event(run_id, now, step_id, close_steps, reason=reason))
        closed.append(step_id)
    ledger.append(relayrun.end_event(run_id, now, outcome))
    return next(r for r in relayrun.load_all(root, now) if r.id == run_id), closed
