"""Build the squalor-slicer wheels from a slicer-go release's archives.

pip picks a wheel by platform tag, and no build backend writes one wheel per foreign
platform around a prebuilt binary, so this writes them directly. Every archive is
checked against the release's SHA256SUMS before the first wheel is written, and the
same input always gives the same bytes.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import re
import sys
import tarfile
import zipfile
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "wrapper" / "slicer"
LICENSES = ("LICENSE", "THIRD_PARTY_NOTICES.md")
# slicer-go release target -> wheel platform tag.
PLATFORMS = {
  "linux_amd64": "manylinux_2_17_x86_64.manylinux2014_x86_64",
  "linux_arm64": "manylinux_2_17_aarch64.manylinux2014_aarch64",
  # Go 1.26 binaries need macOS 12; Go 1.27 will need 13.
  "darwin_amd64": "macosx_12_0_x86_64",
  "darwin_arm64": "macosx_12_0_arm64",
  "windows_amd64": "win_amd64",
}
METADATA = """\
Metadata-Version: 2.4
Name: squalor-slicer
Version: {version}
Summary: Roadmap and slice manager for the review -> slice -> implement loop
Author: Squalor LLC
License-Expression: Apache-2.0
License-File: LICENSE
License-File: THIRD_PARTY_NOTICES.md
Project-URL: Homepage, https://github.com/squalor-xyz/slicer
Project-URL: Source, https://github.com/squalor-xyz/slicer
Project-URL: Issues, https://github.com/squalor-xyz/slicer/issues
Classifier: Environment :: Console
Classifier: Programming Language :: Python :: 3
Requires-Python: >=3.11
Description-Content-Type: text/markdown

# slicer

The repository-local roadmap tool. This package installs the `slicer` command: the
[slicer-go](https://github.com/squalor-xyz/slicer-go) {version} binary for your platform.

See the [documentation](https://github.com/squalor-xyz/slicer-go#documentation).
"""


class BuildError(Exception):
  """A release that must not be packaged."""


def archive_name(target: str) -> str:
  return f"slicer_{target}" + (".zip" if target.startswith("windows_") else ".tar.gz")


def read_sums(path: Path) -> dict[str, str]:
  sums = {}
  for line in path.read_text(encoding="utf-8").splitlines():
    digest, _, name = line.partition(" ")
    sums[name.strip().lstrip("*")] = digest
  return sums


def read_archive(name: str, data: bytes, members: tuple[str, ...]) -> dict[str, bytes]:
  try:
    if name.endswith(".zip"):
      with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {member: archive.read(member) for member in members}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
      return {member: archive.extractfile(member).read() for member in members}
  except KeyError as error:
    raise BuildError(f"{name}: {error.args[0]}") from error


def wheel_bytes(version: str, platform: str, exe: str, contents: dict[str, bytes]) -> bytes:
  info = f"squalor_slicer-{version}.dist-info"
  tags = "".join(f"Tag: py3-none-{part}\n" for part in platform.split("."))
  files = {
    "slicer/__init__.py": f'__version__ = "{version}"\n'.encode(),
    "slicer/__main__.py": (WRAPPER / "__main__.py").read_bytes(),
    f"slicer/bin/{exe}": contents[exe],
    f"{info}/METADATA": METADATA.format(version=version).encode(),
    f"{info}/WHEEL": ("Wheel-Version: 1.0\nGenerator: slicer build_wheels\n"
                      f"Root-Is-Purelib: false\n{tags}").encode(),
    f"{info}/entry_points.txt": b"[console_scripts]\nslicer = slicer.__main__:main\n",
    **{f"{info}/licenses/{name}": contents[name] for name in LICENSES},
  }
  record = io.StringIO()
  rows = csv.writer(record, lineterminator="\n")
  for name in sorted(files):
    digest = base64.urlsafe_b64encode(hashlib.sha256(files[name]).digest()).rstrip(b"=").decode()
    rows.writerow([name, f"sha256={digest}", len(files[name])])
  rows.writerow([f"{info}/RECORD", "", ""])

  out = io.BytesIO()
  with zipfile.ZipFile(out, "w") as wheel:
    # RECORD goes last, as the wheel format recommends.
    for name, data in [*sorted(files.items()), (f"{info}/RECORD", record.getvalue().encode())]:
      entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
      entry.create_system = 3  # Unix, so installers honour the mode
      entry.external_attr = (0o100755 if name.startswith("slicer/bin/") else 0o100644) << 16
      entry.compress_type = zipfile.ZIP_DEFLATED
      wheel.writestr(entry, data)
  return out.getvalue()


def build(version: str, archives: Path, dist: Path) -> list[Path]:
  if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
    raise BuildError(f"version {version!r} is not X.Y.Z")
  sums = read_sums(archives / "SHA256SUMS")
  wheels = {}
  for target, platform in PLATFORMS.items():
    name = archive_name(target)
    data = (archives / name).read_bytes()
    if name not in sums:
      raise BuildError(f"SHA256SUMS has no entry for {name}")
    got = hashlib.sha256(data).hexdigest()
    if got != sums[name]:
      raise BuildError(f"checksum mismatch for {name}: got {got}, want {sums[name]}")
    exe = "slicer.exe" if target.startswith("windows_") else "slicer"
    wheels[f"squalor_slicer-{version}-py3-none-{platform}.whl"] = wheel_bytes(
      version, platform, exe, read_archive(name, data, (exe, *LICENSES)))
  dist.mkdir(parents=True, exist_ok=True)
  for name, data in wheels.items():
    (dist / name).write_bytes(data)
  return [dist / name for name in wheels]


def main() -> int:
  parser = argparse.ArgumentParser(description="Build the squalor-slicer wheels from slicer-go release archives.")
  parser.add_argument("--version", required=True, help="X.Y.Z, the slicer-go release")
  parser.add_argument("--archives", required=True, type=Path, help="directory with the archives and SHA256SUMS")
  parser.add_argument("--dist", required=True, type=Path, help="directory to write the wheels to")
  args = parser.parse_args()
  try:
    wheels = build(args.version, args.archives, args.dist)
  except (BuildError, OSError) as error:
    print(f"build_wheels: {error}", file=sys.stderr)
    return 1
  for wheel in wheels:
    print(wheel)
  return 0


if __name__ == "__main__":
  sys.exit(main())
