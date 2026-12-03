"""The project paths a section body names, so two items can be compared by file.

A slice's Files section lists the paths it will touch in backticks. Which section
that is belongs to the project (`files_section`), so this module only reads text:
a body in, an ordered list of paths out. No I/O, and no check that a path exists.
"""

from __future__ import annotations

import re
from collections.abc import Collection

_SPAN = re.compile(r"`([^`\n]+)`")
# A path is made of name characters and slashes. Anything with a space, a quote
# or a bracket is code or prose, not a path.
_TOKEN = re.compile(r"[\w.@+\-/]+")
# A `:12` or `:12-20` after the name points at lines, not at another file.
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")
# A file extension: a dot and a letter-led name at the end of the last component.
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]*$")


def extract(body: str, *, top_level: Collection[str] = ()) -> list[str]:
  """Backticked paths in `body`, first appearance first, each once.

  A token needs a slash plus a file extension, a trailing directory slash,
  or a slash and a first component in the supplied project root names. A token
  without a slash needs both a file extension and a match in those names.
  This admits root files without treating bare directory names as paths.
  A span is trimmed of surrounding spaces; a space inside it is not a path.
  A `:line` suffix is dropped and a leading `./` is not part of the name. A span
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
