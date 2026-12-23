#!/usr/bin/env python3
"""Sandbox entrypoint: publish the predicted.gg bind file.

The grader runs this program twice in a network-isolated sandbox and
expects byte-identical output.  It therefore does exactly one thing:
copy PREDICTED.json from beside this file (the repository root, mounted
at /bot in the sandbox) into the output directory.
"""

import os
import shutil
import sys
from pathlib import Path


def find_bind_file() -> Path:
    here = Path(__file__).resolve().parent
    candidates = [here / "PREDICTED.json", Path("/bot/PREDICTED.json")]
    env_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if env_dir:
        candidates.insert(0, Path(env_dir) / "PREDICTED.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("PREDICTED.json not found beside main.py or in /bot")


def output_dir() -> Path:
    configured = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if configured:
        return Path(configured)
    if Path("/output").is_dir() or os.access("/", os.W_OK):
        return Path("/output")
    return Path(__file__).resolve().parent / "output"


def main() -> int:
    source = find_bind_file()
    destination_dir = output_dir()
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / "PREDICTED.json"
    shutil.copyfile(source, destination)
    os.chmod(destination, 0o644)
    return 0


if __name__ == "__main__":
    sys.exit(main())
