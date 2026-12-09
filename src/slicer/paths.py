"""The project paths a section body names, so two items can be compared by file.

A slice's Files section lists the paths it will touch in backticks. Which section
that is belongs to the project (`files_section`), so this module only reads text:
a body in, an ordered list of paths out. No I/O, and no check that a path exists.
A span may anchor its path to lines with `:N`, `:N-M`, `:~N` or `:~N-M`; a span
with any other anchor names no path, and `bad_anchors` says which ones those are.
"""

from __future__ import annotations

import re
from collections.abc import Collection

_SPAN = re.compile(r"`([^`\n]+)`")
# A path is made of name characters and slashes. Anything with a space, a quote
# or a bracket is code or prose, not a path.
_TOKEN = re.compile(r"[\w.@+\-/]+")
# A `:12` or `:12-20` after the name points at lines, not at another file; so does
# the approximate `:~12` or `:~12-20` that `slicer refs` accepts.
_LINE_SUFFIX = re.compile(r":~?\d+(?:-\d+)?$")
# A file extension: a dot and a letter-led name at the end of the last component.
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]*$")


def extract(body: str, *, top_level: Collection[str] = ()) -> list[str]:
  """Backticked paths in `body`, first appearance first, each once.

  A token needs a slash plus a file extension, a trailing directory slash,
  or a slash and a first component in the supplied project root names. A token
  without a slash needs both a file extension and a match in those names.
  This admits root files without treating bare directory names as paths.
  A span is trimmed of surrounding spaces; a space inside it is not a path.
  A `:line` suffix (`:N`, `:N-M`, `:~N` or `:~N-M`) is dropped and a leading `./`
  is not part of the name; a span with any other anchor names no path. A span
  that starts with `./` marks a path outright, with no extension and no root
  match needed, so a root file that is not there yet (or no longer) can be named
  `./NEWS.md`; a bare `NEWS.md` still needs the root match.
  No filesystem I/O.
  """
  found: list[str] = []
  for span in _SPAN.findall(body):
    token = path_token(span, top_level=top_level)
    if token is not None and token not in found:
      found.append(token)
  return found


def bad_anchors(body: str, *, top_level: Collection[str] = ()) -> list[tuple[str, str]]:
  """`(span, path)` for each backticked span whose anchor drops its path from `extract`.

  A span is reported when it names no path, holds a `:`, and the text before its
  first `:` is a path under `extract`'s rule: a comma list of ranges, `:12:30`,
  `:L12` or `::Cls`. A URL is not reported, since its head is no path. The span
  is trimmed as `path_token` trims it; first appearance first, each once.
  No filesystem I/O.
  """
  found: list[tuple[str, str]] = []
  for raw in _SPAN.findall(body):
    span = raw.strip()
    if ":" not in span or path_token(span, top_level=top_level) is not None:
      continue
    path = path_token(span.split(":", 1)[0], top_level=top_level)
    if path is not None and all(seen != span for seen, _ in found):
      found.append((span, path))
  return found


def path_token(word: str, *, top_level: Collection[str] = ()) -> str | None:
  """The path one word names under `extract`'s rule, or None when it names none.

  The word is trimmed, its `:line` suffix dropped and a leading `./` removed, as
  `extract` does for each backticked span; `extract` calls this, so the two agree.
  No filesystem I/O.
  """
  token = _LINE_SUFFIX.sub("", word.strip())
  if not _TOKEN.fullmatch(token):
    return None
  marked = token.startswith("./")
  if marked:
    token = token[2:]
  if not token.strip("/") or not (
    marked
    or ("/" in token and _EXTENSION.search(token))
    or token.endswith("/")
    or (token.split("/", 1)[0] in top_level and ("/" in token or _EXTENSION.search(token)))
  ):
    return None
  return token
