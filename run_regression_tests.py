"""Run the standalone safety checks and the repository's unittest modules."""

import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    safety = root / "test_safety.py"
    modules = sorted(path.stem for path in root.glob("test_*.py") if path != safety)
    # The safety script initializes its own environment at import time.
    safety_status = subprocess.run([sys.executable, str(safety)], cwd=root, check=False).returncode
    suite_status = subprocess.run([sys.executable, "-m", "unittest", *modules], cwd=root, check=False).returncode
    return int(bool(safety_status or suite_status))


if __name__ == "__main__":
    sys.exit(main())
