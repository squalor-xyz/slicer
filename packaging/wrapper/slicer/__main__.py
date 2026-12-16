"""Hand the command line to the bundled slicer-go binary.

slicer is written in Go; this package exists so that `pip install squalor-slicer`
still installs a `slicer` command. It parses nothing, so it can never disagree with
the binary about an option.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> None:
  windows = os.name == "nt"
  binary = str(Path(__file__).resolve().parent / "bin" / ("slicer.exe" if windows else "slicer"))
  command = [binary, *sys.argv[1:]]
  if windows:
    # execv on Windows starts a second process and returns to the shell at once.
    sys.exit(subprocess.run(command).returncode)
  os.execv(binary, command)


if __name__ == "__main__":
  main()
