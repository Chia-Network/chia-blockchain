from __future__ import annotations

import os
import subprocess
import sys

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def main() -> int:
    if os.environ.get("CHIA_ENABLE_TY", "").strip().lower() not in _TRUTHY:
        print("Skipping ty (set CHIA_ENABLE_TY=1 to enable)")
        return 0
    return subprocess.call(["ty", "check", "--exit-zero-on-warning", *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
