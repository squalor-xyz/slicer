"""`unittest_scan` counts what `python -m unittest discover -k` selects without importing.

`check` compares a Check line's stated test count with this scan (s524), so the scan
must agree with the real loader; the fixture suite proves it against a subprocess.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

import support  # noqa: F401  (puts src/ on sys.path)

from slicer import unittest_scan

FIXTURE = {
  "suite/test_alpha.py": (
    "import unittest\n"
    "\n"
    "\n"
    "class AlphaTests(unittest.TestCase):\n"
    "  def test_LastLine_one(self):\n"
    "    pass\n"
    "\n"
    "  def test_other(self):\n"
    "    pass\n"
    "\n"
    "  def helper(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class BaseTests(unittest.TestCase):\n"
    "  def test_base_LastLine(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class SubTests(BaseTests):\n"
    "  def test_sub(self):\n"
    "    pass\n"
  ),
  "suite/test_beta.py": (
    "import unittest\n"
    "\n"
    "import test_alpha\n"
    "from pkg import shared\n"
    "from test_alpha import AlphaTests\n"
    "\n"
    "\n"
    "class FromSibling(test_alpha.BaseTests):\n"
    "  def test_beta_LastLine(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class ViaPackage(shared.SharedMixin, unittest.TestCase):\n"
    "  pass\n"
  ),
  "suite/test_gamma.py": (
    "import unittest\n"
    "from unittest import TestCase as TC\n"
    "\n"
    "from helper import HelperTests\n"
    "\n"
    "\n"
    "class CheckMixin(object):\n"
    "  def test_mixin_LastLine(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class GammaTests(CheckMixin, unittest.TestCase):\n"
    "  def test_gamma(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class AsyncTests(unittest.IsolatedAsyncioTestCase):\n"
    "  async def test_async_LastLine(self):\n"
    "    pass\n"
    "\n"
    "\n"
    "class AliasTests(TC):\n"
    "  def test_alias(self):\n"
    "    pass\n"
  ),
  "suite/helper.py": (
    "import unittest\n"
    "\n"
    "\n"
    "class HelperTests(unittest.TestCase):\n"
    "  def test_helper_LastLine(self):\n"
    "    pass\n"
  ),
  "suite/pkg/__init__.py": "",
  "suite/pkg/shared.py": (
    "class SharedMixin:\n"
    "  def test_shared_LastLine(self):\n"
    "    pass\n"
  ),
  "suite/pkg/test_delta.py": (
    "from test_alpha import BaseTests\n"
    "\n"
    "from .shared import SharedMixin\n"
    "\n"
    "\n"
    "class DeltaTests(SharedMixin, BaseTests):\n"
    "  def test_delta(self):\n"
    "    pass\n"
  ),
  "suite/nopkg/test_epsilon.py": (
    "import unittest\n"
    "\n"
    "\n"
    "class EpsilonTests(unittest.TestCase):\n"
    "  def test_epsilon_LastLine(self):\n"
    "    pass\n"
  ),
}

RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


def _write(root: Path, files: dict[str, str | bytes]) -> None:
  for rel, text in files.items():
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
      path.write_bytes(text)
    else:
      path.write_text(text, encoding="utf-8")


class UnittestScanTests(unittest.TestCase):
  def setUp(self) -> None:
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

  def _real_count(self, *args: str) -> int:
    done = subprocess.run(
      [sys.executable, "-I", "-m", "unittest", "discover", *args],
      cwd=str(self.root), capture_output=True, text=True, check=False,
    )
    found = RAN.search(done.stderr)
    self.assertIsNotNone(found, done.stderr)
    return int(found.group(1))

  def test_UnittestScan_FixtureSuite_AgreesWithRealLoader(self) -> None:
    _write(self.root, FIXTURE)
    scan = unittest_scan.test_ids(self.root, "suite", "suite", "test*.py")
    self.assertIsNotNone(scan)
    self.assertEqual(scan.uncertain, [])
    patterns = ["LastLine", "*LastLine*", "test_alpha.*", "*BaseTests*", "*.test_sub", "pkg.*", "*"]
    for value in patterns:
      with self.subTest(pattern=value):
        selected = unittest_scan.select_pattern(value)
        mine = sum(1 for full in scan.ids if fnmatchcase(full, selected))
        real = self._real_count("-s", "suite", "-t", "suite", "-k", value)
        self.assertEqual(mine, real)
    # The scan saw every kind of test in the fixture, not only the plain ones.
    self.assertIn("test_alpha.AlphaTests.test_LastLine_one", scan.ids)
    self.assertEqual(scan.ids.count("test_alpha.AlphaTests.test_other"), 2)
    self.assertIn("test_beta.FromSibling.test_base_LastLine", scan.ids)
    self.assertIn("test_gamma.GammaTests.test_mixin_LastLine", scan.ids)
    self.assertIn("helper.HelperTests.test_helper_LastLine", scan.ids)
    self.assertIn("pkg.test_delta.DeltaTests.test_base_LastLine", scan.ids)
    self.assertIn("pkg.test_delta.DeltaTests.test_shared_LastLine", scan.ids)
    self.assertIn("test_beta.ViaPackage.test_shared_LastLine", scan.ids)
    self.assertIn("test_gamma.AliasTests.test_alias", scan.ids)
    self.assertIn("test_gamma.AsyncTests.test_async_LastLine", scan.ids)
    self.assertNotIn("test_gamma.CheckMixin.test_mixin_LastLine", scan.ids)
    self.assertFalse([full for full in scan.ids if "Epsilon" in full])

  def test_UnittestScan_SelectPattern_WrapsOnlyWithoutStar(self) -> None:
    self.assertEqual(unittest_scan.select_pattern("LastLine"), "*LastLine*")
    self.assertEqual(unittest_scan.select_pattern("*LastLine*"), "*LastLine*")
    self.assertEqual(unittest_scan.select_pattern("test_a.*"), "test_a.*")

  def test_UnittestScan_PatternOption_OnlyMatchingFilesRead(self) -> None:
    case = "import unittest\n\n\nclass {0}(unittest.TestCase):\n  def test_{0}(self):\n    pass\n"
    _write(self.root, {
      "suite/check_a.py": case.format("A"),
      "suite/check_c.py": case.format("C"),
      "suite/test_b.py": "def broken(:\n",
    })
    scan = unittest_scan.test_ids(self.root, "suite", "suite", "check_*.py")
    self.assertEqual(scan.ids, ["check_a.A.test_A", "check_c.C.test_C"])
    self.assertEqual(scan.uncertain, [])
    default = unittest_scan.test_ids(self.root, "suite", "suite", "test*.py")
    self.assertEqual(default.ids, [])
    self.assertEqual(default.uncertain, ["test_b"])

  def test_UnittestScan_LoadTestsOrSyntaxError_Uncertain(self) -> None:
    _write(self.root, {
      "suite/test_broken.py": "class Broken(:\n",
      "suite/test_latin.py": b"# \xff\nimport unittest\n",
      "suite/test_load.py": (
        "import unittest\n"
        "\n"
        "\n"
        "def load_tests(loader, tests, pattern):\n"
        "  return tests\n"
      ),
      "suite/test_unknown.py": (
        "from elsewhere import Base\n"
        "\n"
        "\n"
        "class Unknown(Base):\n"
        "  def test_a(self):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Rows(list):\n"
        "  def helper(self):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Plain(Base):\n"
        "  def helper(self):\n"
        "    pass\n"
        "\n"
        "\n"
        "import unittest\n"
        "\n"
        "\n"
        "class Made(unittest.TestCase):\n"
        "  test_made = staticmethod(print)\n"
      ),
    })
    scan = unittest_scan.test_ids(self.root, "suite", "suite", "test*.py")
    self.assertEqual(scan.uncertain, [
      "test_broken", "test_latin", "test_load", "test_unknown.Unknown", "test_unknown.Made",
    ])
    self.assertEqual(scan.ids, [])

  def test_UnittestScan_StartNotADirectoryOrNotImportable_None(self) -> None:
    _write(self.root, {"suite/test_a.py": "", "suite/sub/test_b.py": ""})
    self.assertIsNone(unittest_scan.test_ids(self.root, "nowhere", "nowhere", "test*.py"))
    self.assertIsNone(unittest_scan.test_ids(self.root, "suite/test_a.py", "suite", "test*.py"))
    # unittest refuses a start below the top that is not a package.
    self.assertIsNone(unittest_scan.test_ids(self.root, "suite/sub", "suite", "test*.py"))
    self.assertIsNotNone(unittest_scan.test_ids(self.root, "suite/sub", "suite/sub", "test*.py"))


if __name__ == "__main__":
  unittest.main()
