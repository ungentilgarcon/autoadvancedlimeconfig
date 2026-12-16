#!/usr/bin/env python3
"""Launch a project tool with a private WSL copy of the equipment passwords."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        raise SystemExit("A Python script is required")
    environment = os.environ.copy()
    password_file = Path(__file__).resolve().parent / ".pass"
    with tempfile.TemporaryDirectory(prefix="libremesh-auth-") as directory:
        if "PICOT_PASS_FILE" not in environment and password_file.is_file():
            private_copy = Path(directory) / "passwords"
            shutil.copyfile(password_file, private_copy)
            private_copy.chmod(0o600)
            environment["PICOT_PASS_FILE"] = str(private_copy)
        return subprocess.call([sys.executable, *sys.argv[1:]], env=environment)


if __name__ == "__main__":
    raise SystemExit(main())
