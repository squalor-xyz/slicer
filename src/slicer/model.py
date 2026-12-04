"""Canonical in-memory state. Dataclasses only — no I/O lives here.

Every `to_dict` writes keys in a fixed order so that serialising twice
produces identical bytes; `slicer check` compares bytes, and a dict whose
key order wandered would make that check lie.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from slicer.errors import StateError, reject_future_schema

SCHEMA_VERSION = 11

# Project knowledge, the same six kinds in every project. Not items, and not
# a project's review vocabulary: an agent can rely on these names.
CATALOG_KINDS = (
  "goal",
  "non_goal",
  "requirement",
  "constraint",
  "decision",
  "assumption",
)
CATALOG_HEADINGS = (
  ("goal", "Goals"),
  ("non_goal", "Non-goals"),
  ("requirement", "Requirements"),
  ("constraint", "Constraints"),
  ("decision", "Decisions"),
  ("assumption", "Assumptions"),
)
CATALOG_ACTIVE = "active"
CATALOG_RETIRED = "retired"
# Kinds whose retirement stays visible on a citing slice and roadmap row.
CATALOG_CALLOUT_KINDS = ("assumption", "decision")


@dataclass
class Section:
  """One `## heading` block of a slice, body verbatim."""

  heading: str
  body: str

  def to_dict(self) -> dict[str, Any]:
    return {"heading": self.heading, "body": self.body}

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "Section":
    return Section(heading=d["heading"], body=d.get("body", ""))


def extract_boundary(
  sections: list[Section], marker: str, lead: list[str] | None = None,
) -> str:
  """Lift the first inline boundary out of a lead, then out of section bodies.

  An empty marker lifts nothing. `lead` defaults to empty so callers that only
  have sections, including the migrator, keep the old scan.
  """
  if not marker:
    return ""
  if lead:
    for at, paragraph in enumerate(lead):
      if paragraph.startswith(marker):
        del lead[at]
        return paragraph
  for section in sections:
    paragraphs = section.body.split("\n\n")
    for at, paragraph in enumerate(paragraphs):
      if paragraph.startswith(marker):
        del paragraphs[at]
        section.body = "\n\n".join(paragraphs)
        return paragraph
  return ""


@dataclass
class Slice:
  """The prose of one slice. Sections are an ordered list, never a map.

  Slices in the wild carry headings no schema names, sometimes more than
  once (`## Pick (landed)` appears twice across this repo's done slices).
  A map would lose both their order and the repeats.
  """

  id: str
  title: str
  lead: list[str] = field(default_factory=list)
  depends_note: str | None = None
  sections: list[Section] = field(default_factory=list)
  notes: list[str] = field(default_factory=list)
  findings_note: str = ""
  size: str = ""
  flags: list[str] = field(default_factory=list)
  trees_note: str = ""
  trees_plural: bool = False
  boundary: str = ""

  def section(self, heading: str) -> Section | None:
    for s in self.sections:
      if s.heading == heading:
        return s
    return None

  def to_dict(self) -> dict[str, Any]:
    return {
      "id": self.id,
      "title": self.title,
      "lead": list(self.lead),
      "depends_note": self.depends_note,
      "findings_note": self.findings_note,
      "size": self.size,
      "flags": list(self.flags),
      "trees_note": self.trees_note,
      "trees_plural": self.trees_plural,
      "boundary": self.boundary,
      "sections": [s.to_dict() for s in self.sections],
      "notes": list(self.notes),
    }

  @staticmethod
  def from_dict(d: Mapping[str, Any], *, boundary_marker: str = "") -> "Slice":
    sections = [Section.from_dict(s) for s in d.get("sections", [])]
    boundary = d["boundary"] if "boundary" in d else extract_boundary(sections, boundary_marker)
    if not isinstance(boundary, str):
      raise TypeError("boundary must be a string")
    return Slice(
      id=d["id"],
      title=d["title"],
      lead=list(d.get("lead", [])),
      depends_note=d.get("depends_note"),
      findings_note=d.get("findings_note", ""),
      size=d.get("size", ""),
      flags=list(d.get("flags", [])),
      trees_note=d.get("trees_note", ""),
      trees_plural=bool(d.get("trees_plural", False)),
      boundary=boundary,
      sections=sections,
      notes=list(d.get("notes", [])),
    )


def is_unscored(importance: int, urgency: int, effort: int | None) -> bool:
  """True when importance and urgency are the default 2 and effort is unset.

  A deliberate 2/2 with an effort estimate is scored; only the untouched
  defaults are, because they leave the queue with nothing to sort on.
  """
  return importance == 2 and urgency == 2 and effort is None


@dataclass
class NoteRecord:
  """Keep note identity and provenance independent of its display paragraph."""

  id: str
  kind: str
  text: str
  created_at: str
  attempt: int | None
  by: str = ""
  verified_by: str = ""
  verified_at: str = ""
  stale_after: str = ""
  # Set together by `note-retract`: the text stays, and the record says it is wrong.
  retracted_by: str = ""
  retracted_at: str = ""
  retracted_reason: str = ""

  @property
  def trust(self) -> str:
    if not self.verified_by:
      return "unverified"
    return "human-reviewed" if self.verified_by.startswith("human:") else "machine-confirmed"

  @property
  def retracted(self) -> bool:
    return bool(self.retracted_at)

  def rendered(self) -> str:
    metadata = []
    for key in ("by", "verified_by", "verified_at", "stale_after",
                "retracted_by", "retracted_at", "retracted_reason"):
      value = getattr(self, key)
      if value:
        metadata.append(f"{key}: {value}")
    if not metadata:
      return self.display()
    return self.display() + "\n\n" + "; ".join([f"trust: {self.trust}", *metadata])

  def display(self) -> str:
    label = "[retracted] " if self.retracted else ""
    if self.kind:
      label += f"[{self.kind}] "
    if not label:
      return self.text
    before, separator, after = self.text.partition(" — ")
    return before + separator + label + after if separator else label + self.text

  def persisted_dict(self) -> dict[str, Any]:
    return {"id": self.id, "kind": self.kind, "text": self.text,
            "created_at": self.created_at, "attempt": self.attempt,
            "by": self.by, "verified_by": self.verified_by,
            "verified_at": self.verified_at, "stale_after": self.stale_after,
            "retracted_by": self.retracted_by, "retracted_at": self.retracted_at,
            "retracted_reason": self.retracted_reason}

  def to_dict(self) -> dict[str, Any]:
    """Public shape: the stored fields plus the derived, never-stored trust tier."""
    return self.persisted_dict() | {"trust": self.trust}

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "NoteRecord":
    if not isinstance(d, Mapping) or any(
      not isinstance(d.get(k), str) for k in ("id", "kind", "text", "created_at")
    ) or not d["id"]:
      raise StateError("note record must have string id, kind, text and created_at", code="corrupt")
    attempt = d.get("attempt")
    if attempt is not None:
      attempt = _attempts(attempt)
    metadata = {k: d.get(k, "") for k in ("by", "verified_by", "verified_at", "stale_after",
                                          "retracted_by", "retracted_at", "retracted_reason")}
    if any(not isinstance(v, str) for v in metadata.values()):
      raise StateError("note metadata must be strings", code="corrupt")
    return NoteRecord(d["id"], d["kind"], d["text"], d["created_at"], attempt, **metadata)


def spec_digest(sl: Slice) -> str:
  """A digest of what a spec check read: title, lead, boundary, ordered sections.

  The canonical form is the compact UTF-8 JSON of `[title, lead, boundary,
  [[heading, body], ...]]`, hashed with SHA-256. JSON strings are length-framed
  by their quotes, so no two different slices share a form. Notes and the
  scheduling fields a slice mirrors (size, flags, trees, findings, dependency
  note) stay out: they are not the spec, and editing them must not undo a check.
  """
  canonical = [
    sl.title, list(sl.lead), sl.boundary, [[s.heading, s.body] for s in sl.sections],
  ]
  text = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
  return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Readiness:
  """One recorded spec-check verdict: who passed it, when, and the spec it judged.

  The verdict is only a record. Whether it still holds is derived by comparing
  `digest` with the slice as it is now (`readiness_of`), so no edit has to
  remember to invalidate anything.
  """

  by: str
  at: str
  note: str
  digest: str

  def to_dict(self) -> dict[str, Any]:
    return {"by": self.by, "at": self.at, "note": self.note, "digest": self.digest}

  @staticmethod
  def from_dict(d: object) -> "Readiness":
    if not isinstance(d, Mapping):
      raise StateError(f"readiness must be an object, not {d!r}", code="corrupt")
    values = {key: d.get(key, "") for key in ("by", "at", "note", "digest")}
    if any(not isinstance(v, str) for v in values.values()):
      raise StateError("readiness by, at, note and digest must be strings", code="corrupt")
    if not values["by"] or not values["digest"]:
      raise StateError("readiness needs a by and a digest", code="corrupt")
    return Readiness(**values)


def readiness_of(item: "Item", sl: Slice | None) -> bool | str:
  """`True` when the recorded check still matches the slice, `"stale"` when the
  slice changed (or went missing) since, `False` when it was never checked."""
  if item.readiness is None:
    return False
  if sl is None:
    return "stale"
  return True if item.readiness.digest == spec_digest(sl) else "stale"


def readiness_reason(item: "Item", sl: Slice | None) -> str:
  """Why `readiness_of` gives what it gives: `"no_slice"` or `"not_checked"` (`False`),
  `"checked"` (`True`), `"spec_changed"` or `"slice_missing"` (`"stale"`)."""
  if item.readiness is None:
    return "not_checked" if item.has_slice else "no_slice"
  if sl is None:
    return "slice_missing"
  return "checked" if item.readiness.digest == spec_digest(sl) else "spec_changed"


@dataclass
class Item:
  """One roadmap entry. May exist with no slice file (`has_slice=False`).

  `title` and `short_title` are two fields, not one with a discrepancy:
  the index cell and the slice H1 differ in 35 of this repo's 49 slices,
  deliberately — the index is scannable, the file is explicit.
  """

  id: str
  title: str
  status: str
  has_slice: bool = False
  short_title: str = ""
  size: str = ""
  flags: list[str] = field(default_factory=list)
  trees: list[str] = field(default_factory=list)
  trees_literal: bool = False
  findings: str = ""
  discovered_from: str = ""
  # The slice this item is a sliver of. One level: a parent has no parent.
  parent: str = ""
  key: str = ""
  pass_key: str = ""
  group: str = ""
  reason: str = ""
  depends_on: list[str] = field(default_factory=list)
  # Structured item notes; legacy slice notes remain strings.
  note_records: list[NoteRecord] = field(default_factory=list)
  # Eisenhower axes, 1-3, defaulting to a neutral 2 so unscored items interleave
  # rather than sinking or floating. Base score is importance-first (below).
  importance: int = 2
  urgency: int = 2
  # Optional implementation weight, 1-3. Unset stays out of priority.
  effort: int | None = None
  # Starts from open, plus rejected reviews. Restart-safe; the log is not.
  attempts: int = 0
  # Who has this item, and when that was recorded. Empty means unclaimed.
  # The time is stored on the item so render never invents one.
  claim_owner: str = ""
  claim_at: str = ""
  # Catalog ids this item cites. A reference, not a dependency.
  cites: list[str] = field(default_factory=list)
  # The latest spec-check verdict, or None. Absent from the JSON while unset.
  readiness: Readiness | None = None
  # The owner's planned wave inside the release target: an integer >= 1, or None.
  # A label the owner sets, not the parallel sets `plan-parallel` computes.
  wave: int | None = None

  @property
  def release_target(self) -> str:
    """The person-facing name of `pass_key`: the release this item is aimed at."""
    return self.pass_key

  @property
  def notes(self) -> list[str]:
    return [record.display() for record in self.note_records]

  @property
  def rendered_notes(self) -> list[str]:
    return [record.rendered() for record in self.note_records]

  def persisted_dict(self) -> dict[str, Any]:
    data = self.to_dict()
    del data["notes"]
    data["note_records"] = [n.persisted_dict() for n in self.note_records]
    # The stored key stays `pass`, so the output-only alias is not written, and
    # `wave` appears only once set: an index with no waves is byte-identical.
    del data["fields"]["release_target"]
    if self.wave is None:
      del data["fields"]["wave"]
    return data

  def display_title(self) -> str:
    return self.short_title or self.title

  @property
  def unscored(self) -> bool:
    """Every priority field still at its default, so the item ranks on nothing."""
    return is_unscored(self.importance, self.urgency, self.effort)

  @property
  def score(self) -> int:
    """Base priority: importance leads, urgency breaks ties. 11..33."""
    return self.importance * 10 + self.urgency

  @property
  def quadrant(self) -> str:
    """The Eisenhower quadrant, or '-' when either axis is the neutral 2.

    The four quadrants are a 2x2 (high/low); a 1-3 axis has no clean high or
    low at 2, so the label appears only once both axes are decisively 1 or 3.
    That keeps the default 2/2 honestly unlabelled rather than calling every
    unscored item 'do-now'. The score still orders it.
    """
    if self.importance == 2 or self.urgency == 2:
      return "-"
    important, urgent = self.importance == 3, self.urgency == 3
    if important and urgent:
      return "do-now"
    if important:
      return "schedule"
    if urgent:
      return "delegate"
    return "drop"

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {
      "id": self.id,
      "title": self.title,
      "short_title": self.short_title,
      "status": self.status,
      "has_slice": self.has_slice,
      "depends_on": list(self.depends_on),
      "notes": list(self.notes),
      "note_records": [n.to_dict() for n in self.note_records],
      "claim": (
        {"owner": self.claim_owner, "at": self.claim_at} if self.claim_owner else None
      ),
    }
    if self.readiness is not None:
      out["readiness"] = self.readiness.to_dict()
    out["fields"] = {
      "size": self.size,
      "flags": list(self.flags),
      "trees": list(self.trees),
      "trees_literal": self.trees_literal,
      "findings": self.findings,
      "discovered_from": self.discovered_from,
      "parent": self.parent,
      "cites": list(self.cites),
      "key": self.key,
      "pass": self.pass_key,
      "release_target": self.pass_key,
      "wave": self.wave,
      "group": self.group,
      "reason": self.reason,
      "importance": self.importance,
      "urgency": self.urgency,
      "effort": self.effort,
      "attempts": self.attempts,
    }
    return out

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "Item":
    f = d.get("fields", {})
    return Item(
      id=d["id"],
      title=d["title"],
      short_title=d.get("short_title", ""),
      status=d["status"],
      has_slice=bool(d.get("has_slice", False)),
      depends_on=list(d.get("depends_on", [])),
      note_records=(
        [NoteRecord.from_dict(n) for n in d["note_records"]] if "note_records" in d else
        [NoteRecord(f"{d['id']}:legacy:{i}", "", text, "", None)
         for i, text in enumerate(d.get("notes", []))]
      ),
      claim_owner=_claim_owner(d.get("claim")),
      claim_at=_claim_at(d.get("claim")),
      readiness=Readiness.from_dict(d["readiness"]) if "readiness" in d else None,
      size=f.get("size", ""),
      flags=list(f.get("flags", [])),
      trees=list(f.get("trees", [])),
      trees_literal=bool(f.get("trees_literal", False)),
      findings=f.get("findings", ""),
      discovered_from=_discovered_from(f.get("discovered_from", "")),
      parent=_parent(f.get("parent", "")),
      cites=_string_list(f.get("cites", []), "cites"),
      key=_stored_key(f.get("key", "")),
      pass_key=f.get("pass", ""),
      wave=_optional_wave(f["wave"]) if "wave" in f else None,
      group=f.get("group", ""),
      reason=f.get("reason", ""),
      importance=int(f.get("importance", 2)),
      urgency=int(f.get("urgency", 2)),
      effort=_optional_effort(f["effort"]) if "effort" in f else None,
      attempts=_attempts(f["attempts"]) if "attempts" in f else 0,
    )


def _discovered_from(value: object) -> str:
  """Historical items have no source; stored references must be strings."""
  if not isinstance(value, str):
    raise StateError("discovered_from must be a string", code="corrupt")
  return value


def _optional_wave(value: object) -> int | None:
  """A stored wave is an integer >= 1; anything else is a corrupt index."""
  if value is None:
    return None
  if isinstance(value, bool) or not isinstance(value, int) or value < 1:
    raise StateError(f"wave must be an integer >= 1, not {value!r}", code="corrupt")
  return value


def _parent(value: object) -> str:
  """Historical items have no parent; a stored parent must be a string."""
  if not isinstance(value, str):
    raise StateError("parent must be a string", code="corrupt")
  return value


def _string_list(value: object, name: str) -> list[str]:
  """A stored list of strings. Missing loads as empty; a wrong shape is corrupt."""
  if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
    raise StateError(f"{name} must be a list of strings", code="corrupt")
  return list(value)


def canonical_kind(value: str) -> str:
  """The stored kind for user input. `non-goal` and `non_goal` are one kind."""
  kind = value.strip().casefold().replace("-", "_")
  if kind not in CATALOG_KINDS:
    known = ", ".join(CATALOG_KINDS)
    raise StateError(f"unknown catalog kind {value!r}; known: {known}", code="usage")
  return kind


def successor_would_cycle(records: list["CatalogRecord"], origin: str, successor: str) -> bool:
  """Whether pointing `origin` at `successor` loops, including a self-pointer."""
  if not successor:
    return False
  by_id = {record.id: record.successor for record in records}
  seen = {origin}
  current = successor
  while current:
    if current in seen:
      return True
    seen.add(current)
    current = by_id.get(current, "")
  return False


def successor_cycles(records: list["CatalogRecord"]) -> list[list[str]]:
  """Stored successor loops. Each cycle repeats its first id at the end."""
  by_id = {record.id: record.successor for record in records}
  found: list[list[str]] = []
  seen: set[str] = set()
  for start in by_id:
    if start in seen:
      continue
    path: list[str] = []
    pos: dict[str, int] = {}
    node = start
    while node and node not in seen:
      if node in pos:
        found.append(path[pos[node]:] + [node])
        break
      pos[node] = len(path)
      path.append(node)
      node = by_id.get(node, "")
    seen.update(path)
  return found


@dataclass
class CatalogRecord:
  """One project-knowledge statement. Not a roadmap item.

  `status` is `active` or `retired`. Retire freezes the statement. `successor`
  names one later record of the same kind, or is empty.
  """

  id: str
  kind: str
  title: str
  body: str = ""
  status: str = CATALOG_ACTIVE
  reason: str = ""
  successor: str = ""

  def to_dict(self) -> dict[str, Any]:
    return {
      "id": self.id,
      "kind": self.kind,
      "title": self.title,
      "body": self.body,
      "status": self.status,
      "reason": self.reason,
      "successor": self.successor,
    }

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "CatalogRecord":
    kind = d.get("kind")
    status = d.get("status", CATALOG_ACTIVE)
    if kind not in CATALOG_KINDS:
      raise StateError(
        f"catalog kind must be one of {', '.join(CATALOG_KINDS)}", code="corrupt",
      )
    if status not in (CATALOG_ACTIVE, CATALOG_RETIRED):
      raise StateError("catalog status must be active or retired", code="corrupt")
    for name in ("id", "title", "body", "reason", "successor"):
      if name in d and not isinstance(d[name], str):
        raise StateError(f"catalog {name} must be a string", code="corrupt")
    if "id" not in d or "title" not in d:
      raise StateError("a catalog record needs an id and a title", code="corrupt")
    return CatalogRecord(
      id=d["id"],
      kind=kind,
      title=d["title"],
      body=d.get("body", ""),
      status=status,
      reason=d.get("reason", ""),
      successor=d.get("successor", ""),
    )


@dataclass
class Catalog:
  """The ordered project-knowledge records. Position is editorial, per kind.

  `get` answers from a dict keyed by id, rebuilt when `records` is a different list
  or has a different length. `append`, `pop`, `insert`, `sort` and reassignment all
  keep it right; a same-length replacement of one record by another (a `pop` then
  an `append` of a different record) must go through reassignment of `records`.
  """

  next_id: int = 1
  id_prefix: str = "C"
  id_width: int = 2
  records: list[CatalogRecord] = field(default_factory=list)
  # (the list, its length, id -> record) at the last build. Not state: out of
  # `to_dict`, `==` and `repr`. Holding the list keeps its identity from being reused.
  _lookup: tuple[list[CatalogRecord], int, dict[str, CatalogRecord]] | None = field(
    default=None, init=False, repr=False, compare=False,
  )

  def get(self, record_id: str) -> CatalogRecord | None:
    lookup = self._lookup
    if lookup is None or lookup[0] is not self.records or lookup[1] != len(self.records):
      keyed: dict[str, CatalogRecord] = {}
      for record in self.records:
        keyed.setdefault(record.id, record)  # the first of a duplicate id, as a scan finds
      lookup = self._lookup = (self.records, len(self.records), keyed)
    found = lookup[2].get(record_id)
    if found is not None and found.id != record_id:
      self._lookup = None  # an id was rewritten in place; answer from a fresh build
      return self.get(record_id)
    return found

  def require(self, record_id: str) -> CatalogRecord:
    record = self.get(record_id)
    if record is None:
      raise StateError(f"no such record: {record_id}", code="no_such_record")
    return record

  def of_kind(self, kind: str, *, retired: bool = False) -> list[CatalogRecord]:
    """Active records of `kind`, in stored order, then retired ones when asked."""
    active = [
      record for record in self.records
      if record.kind == kind and record.status == CATALOG_ACTIVE
    ]
    if not retired:
      return active
    done = [
      record for record in self.records
      if record.kind == kind and record.status == CATALOG_RETIRED
    ]
    return active + done

  def to_dict(self) -> dict[str, Any]:
    return {
      "next_id": self.next_id,
      "id_prefix": self.id_prefix,
      "id_width": self.id_width,
      "records": [record.to_dict() for record in self.records],
    }

  @staticmethod
  def from_dict(d: Mapping[str, Any] | None) -> "Catalog":
    if d is None:
      return Catalog()
    if not isinstance(d, Mapping):
      raise StateError("catalog must be an object", code="corrupt")
    records = d.get("records", [])
    if not isinstance(records, list):
      raise StateError("catalog records must be a list", code="corrupt")
    prefix = d.get("id_prefix", "C")
    if not isinstance(prefix, str) or not prefix:
      raise StateError("catalog id_prefix must be a nonempty string", code="corrupt")
    return Catalog(
      next_id=int(d.get("next_id", 1)),
      id_prefix=prefix,
      id_width=int(d.get("id_width", 2)),
      records=[CatalogRecord.from_dict(record) for record in records],
    )


def _stored_key(value: object) -> str:
  """Reject malformed identity rather than silently losing it on load."""
  if not isinstance(value, str):
    raise StateError("key must be a string", code="corrupt")
  return value


def _claim_parts(value: object) -> tuple[str, str]:
  """Owner and time from a stored claim. Missing is unclaimed."""
  if value is None:
    return "", ""
  if not isinstance(value, Mapping):
    raise StateError(f"claim must be an object, not {value!r}", code="corrupt")
  owner = value.get("owner", "")
  at = value.get("at", "")
  if not isinstance(owner, str) or not isinstance(at, str):
    raise StateError("claim owner and at must be strings", code="corrupt")
  if bool(owner) != bool(at):
    raise StateError("claim needs both an owner and a time", code="corrupt")
  return owner, at


def _claim_owner(value: object) -> str:
  return _claim_parts(value)[0]


def _claim_at(value: object) -> str:
  return _claim_parts(value)[1]


def _attempts(value: object) -> int:
  """Load a stored attempt count. Missing is handled by the caller."""
  if isinstance(value, bool) or not isinstance(value, int) or value < 0:
    raise StateError(
      f"attempts must be a non-negative integer, not {value!r}", code="corrupt",
    )
  return value


def _optional_effort(value: object) -> int | None:
  """Load a stored effort. Missing is handled by the caller; null is unset."""
  if value is None:
    return None
  try:
    n = int(value)  # type: ignore[arg-type]
  except (TypeError, ValueError):
    raise StateError(f"effort must be a number 1-3, not {value!r}", code="corrupt") from None
  if not 1 <= n <= 3:
    raise StateError(f"effort must be 1, 2 or 3, not {n}", code="corrupt")
  return n


def effort_rank(item: Item) -> tuple[int, int]:
  """Assigned effort ascending, then unset. A stable sort keeps tie order."""
  if item.effort is None:
    return (1, 0)
  return (0, item.effort)


@dataclass
class PassInfo:
  """A grouping heading plus the prose that surrounds its table.

  slicer does not model review passes as a concept — this only carries the
  author's own words through so that rendering cannot silently drop them.
  """

  key: str
  heading: str = ""
  intro: str = ""
  outro: str = ""

  def to_dict(self) -> dict[str, Any]:
    return {"key": self.key, "heading": self.heading, "intro": self.intro, "outro": self.outro}

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "PassInfo":
    return PassInfo(
      key=d["key"], heading=d.get("heading", ""), intro=d.get("intro", ""), outro=d.get("outro", "")
    )


@dataclass
class Index:
  """The ordered queue. Position in `items` is the priority.

  `get` answers from a dict keyed by id, rebuilt when `items` is a different list or
  has a different length. `append`, `pop`, `insert`, `sort` and reassignment all keep
  it right; a same-length replacement of one item by another (a `pop` then an
  `append` of a different item) must go through reassignment of `items`.
  """

  next_id: int = 1
  id_prefix: str = "S"
  id_width: int = 2
  items: list[Item] = field(default_factory=list)
  passes: list[PassInfo] = field(default_factory=list)
  preamble: str = ""
  epilogue: str = ""
  goals: str = ""
  non_goals: str = ""
  catalog: Catalog = field(default_factory=Catalog)
  version: int = SCHEMA_VERSION
  # (the list, its length, id -> item) at the last build. Not state: out of
  # `to_dict`, `==` and `repr`. Holding the list keeps its identity from being reused.
  _lookup: tuple[list[Item], int, dict[str, Item]] | None = field(
    default=None, init=False, repr=False, compare=False,
  )

  def get(self, item_id: str) -> Item | None:
    lookup = self._lookup
    if lookup is None or lookup[0] is not self.items or lookup[1] != len(self.items):
      keyed: dict[str, Item] = {}
      for it in self.items:
        keyed.setdefault(it.id, it)  # the first of a duplicate id, as a scan finds
      lookup = self._lookup = (self.items, len(self.items), keyed)
    found = lookup[2].get(item_id)
    if found is not None and found.id != item_id:
      self._lookup = None  # an id was rewritten in place; answer from a fresh build
      return self.get(item_id)
    return found

  def require(self, item_id: str) -> Item:
    it = self.get(item_id)
    if it is None:
      raise StateError(f"no such item: {item_id}", code="no_such_item")
    return it

  def position(self, item_id: str) -> int:
    for i, it in enumerate(self.items):
      if it.id == item_id:
        return i
    raise StateError(f"no such item: {item_id}", code="no_such_item")

  def by_status(self, status: str) -> list[Item]:
    return [it for it in self.items if it.status == status]

  def pass_info(self, key: str) -> PassInfo | None:
    for p in self.passes:
      if p.key == key:
        return p
    return None

  def pass_keys(self) -> list[str]:
    """Declared pass order, then any pass only an item mentions.

    Both the renderer and the prose commands ask here, so they cannot
    disagree about which passes exist. Declared-but-empty passes come
    first because a pass is usually opened before it has any slices;
    undeclared ones are appended rather than dropped, so an item can
    never become invisible by naming a pass nobody declared.
    """
    keys = [p.key for p in self.passes]
    for item in self.items:
      if item.pass_key not in keys:
        keys.append(item.pass_key)
    return keys

  def undeclared_pass_keys(self, items: Iterable[Item]) -> list[str]:
    """The non-empty pass keys the items name that no declared pass heads.

    First-seen order, each key once. The queue cannot place such a key among
    the declared passes, so `add`, `set`, `import` and `check` report it.
    """
    declared = {p.key for p in self.passes}
    return list(dict.fromkeys(
      it.pass_key for it in items if it.pass_key and it.pass_key not in declared
    ))

  def to_dict(self) -> dict[str, Any]:
    return {
      "version": self.version,
      "id_prefix": self.id_prefix,
      "id_width": self.id_width,
      "next_id": self.next_id,
      "preamble": self.preamble,
      "passes": [p.to_dict() for p in self.passes],
      "items": [it.persisted_dict() for it in self.items],
      "epilogue": self.epilogue,
      "goals": self.goals,
      "non_goals": self.non_goals,
      "catalog": self.catalog.to_dict(),
    }

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "Index":
    version = int(d.get("version", SCHEMA_VERSION))
    reject_future_schema("index.json", version, SCHEMA_VERSION)
    return Index(
      version=version,
      id_prefix=d.get("id_prefix", "S"),
      id_width=int(d.get("id_width", 2)),
      next_id=int(d.get("next_id", 1)),
      preamble=d.get("preamble", ""),
      passes=[PassInfo.from_dict(p) for p in d.get("passes", [])],
      items=[Item.from_dict(i) for i in d.get("items", [])],
      epilogue=d.get("epilogue", ""),
      goals=d.get("goals", ""),
      non_goals=d.get("non_goals", ""),
      catalog=Catalog.from_dict(d["catalog"]) if "catalog" in d else Catalog(),
    )


@dataclass
class LogEntry:
  """One recorded transition. Append-only; slicer never rewrites history."""

  when: str
  item: str
  action: str
  frm: str = ""
  to: str = ""
  note: str = ""
  # Who acted, on lifecycle actions (start, claim, handoff, release, done).
  # Written only when set, so every other line keeps its old shape.
  by: str = ""

  def to_dict(self) -> dict[str, Any]:
    out = {
      "when": self.when,
      "item": self.item,
      "action": self.action,
      "from": self.frm,
      "to": self.to,
      "note": self.note,
    }
    if self.by:
      out["by"] = self.by
    return out

  @staticmethod
  def from_dict(d: Mapping[str, Any]) -> "LogEntry":
    return LogEntry(
      when=d["when"],
      item=d["item"],
      action=d["action"],
      frm=d.get("from", ""),
      to=d.get("to", ""),
      note=d.get("note", ""),
      by=d.get("by", ""),
    )

  def text(self) -> str:
    """The line `slicer log` and the TUI history pane print for this entry."""
    return (f"{self.when}  {self.item:<5} {self.action:<8} {self.frm or '-'} -> {self.to or '-'}  "
            f"{self.note}".rstrip() + (f"  by {self.by}" if self.by else ""))


def newest_first(entries: Iterable[LogEntry]) -> list[LogEntry]:
  """Entries newest first by timestamp, so union-merged history still reads in order.

  The append order is reversed first so that, among entries sharing a timestamp,
  the later-appended one is shown first; a stable sort keeps that tie-break.
  """
  return sorted(reversed(list(entries)), key=lambda e: e.when, reverse=True)


def lean(payload: Any) -> Any:
  """A smaller copy of a JSON payload for `--json --lean`.

  Files on disk keep the full `to_dict` shape. This only drops values that
  say nothing: empty strings, lists, and dicts, nulls other than the
  `item: null` sentinel, `trees_literal: false`, a `short_title` that
  repeats `title`, `attempts` when it is 0, and `path` on an item. Other
  false booleans and every other number stay, so `has_slice: false` and a
  default score are still visible.
  """
  if isinstance(payload, list):
    return [lean(item) for item in payload]
  if not isinstance(payload, dict):
    return payload
  item = "id" in payload and "title" in payload
  title = payload.get("title")
  out: dict[str, Any] = {}
  for key, value in payload.items():
    if key == "note_pack":
      out[key] = value
      continue
    if item and key == "path":
      continue
    if key == "trees_literal" and value is False:
      continue
    if key == "short_title" and value == title:
      continue
    if key == "attempts" and value == 0:
      continue
    cleaned = lean(value)
    if cleaned == "" or cleaned == [] or cleaned == {}:
      continue
    if cleaned is None and key != "item":
      continue
    out[key] = cleaned
  return out


def counts(items: Iterable[Item], key: str) -> dict[str, int]:
  """Tally items by a named attribute, for `stats`. List values count once each."""
  out: dict[str, int] = {}
  for it in items:
    value = getattr(it, key)
    values = value if isinstance(value, list) else [value]
    for v in values:
      if v == "":
        continue
      out[str(v)] = out.get(str(v), 0) + 1
  return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def cross_counts(items: Iterable[Item], row_key: str, col_key: str) -> dict[str, dict[str, int]]:
  """Tally items by two attributes, e.g. status within each tree. A list-valued
  row (like `trees`) counts under each of its values; empty rows are skipped.
  Rows are name-sorted for a deterministic render."""
  out: dict[str, dict[str, int]] = {}
  for it in items:
    value = getattr(it, row_key)
    rows = value if isinstance(value, list) else [value]
    col = str(getattr(it, col_key))
    for r in rows:
      if r == "":
        continue
      bucket = out.setdefault(str(r), {})
      bucket[col] = bucket.get(col, 0) + 1
  return {r: out[r] for r in sorted(out)}


def completion(items: Iterable[Item], done_status: str) -> dict[str, int]:
  """Done and total item counts with the rounded percent `stats`, `status` and the
  TUI overview line all show. An empty roadmap is 0% rather than a division error."""
  items = list(items)
  total = len(items)
  done = sum(1 for it in items if it.status == done_status)
  return {"done": done, "total": total, "percent": round(done * 100 / total) if total else 0}
