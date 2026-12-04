"""The tests `python -m unittest discover -k` would select, read without running them.

`check` compares the test count a Check line states for a unittest `-k` command with
what that command selects (s524). Importing a project's test modules would run its
code, so this module mirrors `unittest.TestLoader.discover` over the source with `ast`
instead: the same files, the same module names, the same classes and methods. What the
source alone cannot settle is listed as uncertain, so the caller can stay silent.
"""

from __future__ import annotations

import ast
import builtins
import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

# `unittest.loader.VALID_MODULE_NAME`: the files discovery may import.
_MODULE_FILE = re.compile(r"[_a-z]\w*\.py$", re.IGNORECASE)
_PREFIX = "test"  # `TestLoader.testMethodPrefix`


@dataclass
class TestScan:
  """Full ids `module.Class.method` in load order, and what the scan cannot settle."""

  ids: list[str] = field(default_factory=list)
  uncertain: list[str] = field(default_factory=list)


def select_pattern(value: str) -> str:
  """unittest's `-k` wrapping (`main._convert_select_pattern`): `*VALUE*` when it holds no `*`."""
  return value if "*" in value else f"*{value}*"


@dataclass
class _Class:
  module: str
  name: str
  bases: list[ast.expr]
  own: list[str]  # test methods defined in the body, in order
  assigned: bool  # a `test*` name bound by assignment in the body


@dataclass
class _Module:
  name: str
  classes: dict[str, _Class]
  # Each top-level name the module binds, in source order, as ("class", module, name)
  # for a class or a `from` import, or ("module", dotted name, "") for an `import`.
  bindings: dict[str, tuple[str, str, str]]
  load_tests: bool


class _Scanner:
  def __init__(self, top: Path) -> None:
    self.top = top
    self.parsed: dict[str, _Module | None] = {}

  def module_path(self, name: str) -> Path | None:
    rel = Path(*name.split("."))
    for path in (self.top / rel.with_suffix(".py"), self.top / rel / "__init__.py"):
      if path.is_file():
        return path
    return None

  def module(self, name: str, path: Path | None = None) -> _Module | None:
    """The parsed module `name`, or None when it is not a file under top or does not parse."""
    if name in self.parsed:
      return self.parsed[name]
    self.parsed[name] = None  # an import cycle resolves to nothing
    path = path or self.module_path(name)
    if path is None:
      return None
    try:
      tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
      return None
    self.parsed[name] = _read_module(name, path.name == "__init__.py", tree)
    return self.parsed[name]

  def resolve(self, module: _Module, base: ast.expr) -> tuple[str, str] | None:
    """`(module, class)` a base names when it is a class in a module file under top."""
    dotted = _dotted(base)
    if dotted is None:
      return None
    head, *rest = dotted.split(".")
    bound = module.bindings.get(head)
    if bound is None:
      return None
    if not rest:
      return (bound[1], bound[2]) if bound[0] == "class" else None
    # `M.C` after `import M`, or after `from P import M` when M is a module of P.
    prefix = bound[1] if bound[0] == "module" else f"{bound[1]}.{bound[2]}"
    target = ".".join([prefix, *rest[:-1]])
    if self.module(target) is None:
      return None
    return target, rest[-1]

  def lookup(self, ref: tuple[str, str]) -> tuple[_Module, _Class] | None:
    module = self.module(ref[0])
    if module is None:
      return None
    cls = module.classes.get(ref[1])
    return (module, cls) if cls is not None else None

  def kind(self, module: _Module, cls: _Class, seen: frozenset[tuple[str, str]] = frozenset()) -> str:
    """`testcase`, `plain` or `unknown`: whether the class derives from a TestCase."""
    key = (cls.module, cls.name)
    unknown = False
    for base in cls.bases:
      dotted = _dotted(base)
      if dotted is not None and dotted.rsplit(".", 1)[-1].endswith("TestCase"):
        return "testcase"
      ref = self.resolve(module, base)
      if ref is not None and ref[1].endswith("TestCase"):
        return "testcase"  # `from unittest import TestCase as TC`
      found = self.lookup(ref) if ref is not None and ref not in seen else None
      if found is not None:
        sub = self.kind(found[0], found[1], seen | {key})
        if sub == "testcase":
          return "testcase"
        unknown = unknown or sub == "unknown"
      elif not (dotted is not None and "." not in dotted and hasattr(builtins, dotted)):
        unknown = True
    return "unknown" if unknown else "plain"

  def test_methods(self, module: _Module, cls: _Class, seen: frozenset[tuple[str, str]] = frozenset()) -> list[str]:
    """Own and inherited `test*` methods, each name once, own ones first."""
    key = (cls.module, cls.name)
    names = list(cls.own)
    for base in cls.bases:
      ref = self.resolve(module, base)
      found = self.lookup(ref) if ref is not None and ref not in seen else None
      if found is None:
        continue
      for name in self.test_methods(found[0], found[1], seen | {key}):
        if name not in names:
          names.append(name)
    return names

  def assigned(self, module: _Module, cls: _Class, seen: frozenset[tuple[str, str]] = frozenset()) -> bool:
    key = (cls.module, cls.name)
    if cls.assigned:
      return True
    for base in cls.bases:
      ref = self.resolve(module, base)
      found = self.lookup(ref) if ref is not None and ref not in seen else None
      if found is not None and self.assigned(found[0], found[1], seen | {key}):
        return True
    return False


def _dotted(node: ast.expr) -> str | None:
  if isinstance(node, ast.Name):
    return node.id
  if isinstance(node, ast.Attribute):
    inner = _dotted(node.value)
    return f"{inner}.{node.attr}" if inner is not None else None
  return None


def _absolute(module: str, package: bool, level: int, name: str | None) -> str | None:
  """The absolute name a `from` import names, `level` dots up from `module`."""
  if level == 0:
    return name
  parts = module.split(".") if package else module.split(".")[:-1]
  if level - 1 > len(parts):
    return None
  base = parts[: len(parts) - (level - 1)]
  return ".".join([*base, name] if name else base) or None


def _read_module(name: str, package: bool, tree: ast.Module) -> _Module:
  classes: dict[str, _Class] = {}
  bindings: dict[str, tuple[str, str, str]] = {}
  load_tests = False
  for node in tree.body:
    if isinstance(node, ast.ClassDef):
      own: list[str] = []
      assigned = False
      for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
          if item.name.startswith(_PREFIX) and item.name not in own:
            own.append(item.name)
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
          targets = item.targets if isinstance(item, ast.Assign) else [item.target]
          assigned = assigned or any(
            isinstance(target, ast.Name) and target.id.startswith(_PREFIX) for target in targets
          )
      classes[node.name] = _Class(name, node.name, list(node.bases), own, assigned)
      bindings[node.name] = ("class", name, node.name)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
      load_tests = load_tests or node.name == "load_tests"
      bindings.pop(node.name, None)
    elif isinstance(node, ast.Import):
      for alias in node.names:
        if alias.asname:
          bindings[alias.asname] = ("module", alias.name, "")
        else:
          head = alias.name.split(".", 1)[0]
          bindings[head] = ("module", head, "")
    elif isinstance(node, ast.ImportFrom):
      source = _absolute(name, package, node.level, node.module)
      for alias in node.names:
        if alias.name == "*" or source is None:
          continue
        bindings[alias.asname or alias.name] = ("class", source, alias.name)
  return _Module(name, classes, bindings, load_tests)


def _module_name(top: Path, path: Path) -> str:
  rel = path.relative_to(top)
  parts = list(rel.parts)
  if parts and parts[-1] == "__init__.py":
    parts = parts[:-1]
  elif parts:
    parts[-1] = parts[-1][: -len(".py")]
  return ".".join(parts)


def test_ids(root: Path, start: str, top: str, pattern: str) -> TestScan | None:
  """The ids `python -m unittest discover -s START -t TOP -p PATTERN` loads, without importing.

  Mirrors `TestLoader.discover`: files under `root/start` in sorted order whose name is a
  module name matching `pattern`, directories entered only when they hold `__init__.py`
  (whose own module is loaded too), and every TestCase class a module binds, an imported
  one included under its defining module's name. None when start is not a directory, or
  is below top and not a package (unittest refuses both).
  """
  start_dir = Path(os.path.abspath(root / start))
  top_dir = Path(os.path.abspath(root / top))
  if not start_dir.is_dir():
    return None
  if start_dir != top_dir and not (start_dir / "__init__.py").is_file():
    return None
  scanner = _Scanner(top_dir)
  scan = TestScan()
  if start_dir != top_dir:
    if not _load(scanner, scan, start_dir / "__init__.py"):
      return scan
  _walk(scanner, scan, start_dir, pattern)
  return scan


def _walk(scanner: _Scanner, scan: TestScan, directory: Path, pattern: str) -> None:
  for name in sorted(os.listdir(directory)):
    path = directory / name
    if path.is_file():
      if _MODULE_FILE.match(name) and fnmatch(name, pattern):
        _load(scanner, scan, path)
    elif path.is_dir() and (path / "__init__.py").is_file():
      if _load(scanner, scan, path / "__init__.py"):
        _walk(scanner, scan, path, pattern)


def _load(scanner: _Scanner, scan: TestScan, path: Path) -> bool:
  """Add one module's tests; False when its `load_tests` stops the walk below a package."""
  name = _module_name(scanner.top, path)
  module = scanner.module(name, path)
  if module is None:
    scan.uncertain.append(name)
    return True
  if module.load_tests:
    scan.uncertain.append(name)
    return False
  for ref in module.bindings.values():  # `loadTestsFromModule` reads every bound name
    if ref[0] != "class":
      continue
    found = scanner.lookup((ref[1], ref[2]))
    if found is None:
      continue
    owner, cls = found
    kind = scanner.kind(owner, cls)
    methods = scanner.test_methods(owner, cls)
    if kind == "unknown":
      if methods:
        scan.uncertain.append(f"{cls.module}.{cls.name}")
      continue
    if kind != "testcase":
      continue
    if scanner.assigned(owner, cls):
      scan.uncertain.append(f"{cls.module}.{cls.name}")
      continue
    scan.ids.extend(f"{cls.module}.{cls.name}.{method}" for method in methods)
  return True
