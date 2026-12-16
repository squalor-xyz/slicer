"""What pip users get is built outside any backend, so nothing else checks it.

A wrong tag, mode or RECORD hash shows up only as a failed install on somebody
else's machine, after a version number that can never be uploaded again.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"


def load(name: str, path: Path):
  spec = importlib.util.spec_from_file_location(name, path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


build_wheels = load("build_wheels", PACKAGING / "build_wheels.py")
wrapper = load("slicer_wrapper_main", PACKAGING / "wrapper" / "slicer" / "__main__.py")

TAGS = {
  "linux_amd64": "manylinux_2_17_x86_64.manylinux2014_x86_64",
  "linux_arm64": "manylinux_2_17_aarch64.manylinux2014_aarch64",
  "darwin_amd64": "macosx_10_12_x86_64",
  "darwin_arm64": "macosx_11_0_arm64",
  "windows_amd64": "win_amd64",
}


class WheelTests(unittest.TestCase):
  def setUp(self) -> None:
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.archives = Path(tmp.name) / "archives"
    self.dist = Path(tmp.name) / "dist"
    self.archives.mkdir()
    sums = []
    for target in TAGS:
      windows = target == "windows_amd64"
      files = {"slicer.exe" if windows else "slicer": f"binary {target}".encode(),
               "LICENSE": b"license", "THIRD_PARTY_NOTICES.md": b"notices"}
      path = self.archives / f"slicer_{target}{'.zip' if windows else '.tar.gz'}"
      if windows:
        with zipfile.ZipFile(path, "w") as archive:
          for name, data in files.items():
            archive.writestr(name, data)
      else:
        with tarfile.open(path, "w:gz") as archive:
          for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
      sums.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
    (self.archives / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")

  def test_wheel_layout(self) -> None:
    build_wheels.build("1.2.3", self.archives, self.dist)
    for target, tag in TAGS.items():
      with self.subTest(target=target), \
           zipfile.ZipFile(self.dist / f"squalor_slicer-1.2.3-py3-none-{tag}.whl") as wheel:
        info = "squalor_slicer-1.2.3.dist-info"
        metadata = wheel.read(f"{info}/WHEEL").decode()
        self.assertIn("Root-Is-Purelib: false\n", metadata)
        self.assertEqual([line for line in metadata.splitlines() if line.startswith("Tag: ")],
                         [f"Tag: py3-none-{part}" for part in tag.split(".")])
        self.assertIn("\nVersion: 1.2.3\n", wheel.read(f"{info}/METADATA").decode())
        self.assertIn("slicer = slicer.__main__:main", wheel.read(f"{info}/entry_points.txt").decode())
        self.assertEqual(wheel.read("slicer/__init__.py"), b'__version__ = "1.2.3"\n')
        binary = "slicer/bin/slicer" + (".exe" if target == "windows_amd64" else "")
        self.assertEqual(wheel.read(binary), f"binary {target}".encode())
        self.assertEqual(wheel.getinfo(binary).external_attr >> 16 & 0o777, 0o755)
        record = f"{info}/RECORD"
        rows = {row[0]: row[1:] for row in csv.reader(io.StringIO(wheel.read(record).decode()))}
        self.assertEqual(sorted(rows), sorted(wheel.namelist()))
        self.assertEqual(rows.pop(record), ["", ""])
        for name, (digest, size) in rows.items():
          data = wheel.read(name)
          want = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
          self.assertEqual([digest, size], [f"sha256={want}", str(len(data))], name)

  def test_tags(self) -> None:
    names = [path.name for path in build_wheels.build("1.2.3", self.archives, self.dist)]
    self.assertEqual(names, [f"squalor_slicer-1.2.3-py3-none-{tag}.whl" for tag in TAGS.values()])

  def test_checksum_mismatch(self) -> None:
    # The last target, so wheels for the good ones would already exist if it wrote early.
    with (self.archives / "slicer_windows_amd64.zip").open("ab") as archive:
      archive.write(b"x")
    with self.assertRaisesRegex(build_wheels.BuildError, "checksum mismatch for slicer_windows_amd64.zip"):
      build_wheels.build("1.2.3", self.archives, self.dist)
    self.assertFalse(self.dist.exists())


class PassthroughTests(unittest.TestCase):
  def test_passthrough(self) -> None:
    args = ["show", "S1", "--json", "--", "a b"]
    package = PACKAGING / "wrapper" / "slicer" / "bin"
    with patch.object(sys, "argv", ["slicer", *args]):
      with patch.object(wrapper.os, "execv") as execv:
        wrapper.main()
      execv.assert_called_once_with(str(package / "slicer"), [str(package / "slicer"), *args])
      fake_os = SimpleNamespace(name="nt")
      with patch.object(wrapper, "os", fake_os), \
           patch.object(wrapper.subprocess, "run", return_value=SimpleNamespace(returncode=3)) as run, \
           self.assertRaises(SystemExit) as exit_:
        wrapper.main()
    self.assertEqual(exit_.exception.code, 3)
    run.assert_called_once_with([str(package / "slicer.exe"), *args])


if __name__ == "__main__":
  unittest.main()
