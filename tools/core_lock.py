#!/usr/bin/env python3
"""The core lock of joystick-notify (src/joystick_notify/core/CONTRACT.md).

core.lock holds the sha256 of each file in src/joystick_notify/core. This
check fails when a core file and the lock are different. A change of the
core needs a work order with the line "Core change: yes". CODEOWNERS gives
the approval of the locked files to amerenda only.

Usage: python3 tools/core_lock.py           exit 0 when the core is equal to the lock
       python3 tools/core_lock.py --write   write core.lock again (only in a core change)
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "src" / "joystick_notify" / "core"
LOCK = ROOT / "core.lock"
NOTE = (
    "sha256 of each file in src/joystick_notify/core. Locked: CONTRACT.md in that folder. "
    "Change it only in a core change: python3 tools/core_lock.py --write"
)
HOW = 'The core is locked (core/CONTRACT.md): a core change needs a work order with "Core change: yes".'


def core_hashes() -> dict[str, str]:
    out = {}
    for path in sorted(CORE.iterdir()):
        if path.name == "__pycache__":
            continue
        if not path.is_file():
            raise ValueError(f"{path.name}: the core folder holds only files")
        out[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def problems() -> list[str]:
    files = core_hashes()
    locked = json.loads(LOCK.read_text())["files"]
    out = []
    for name, digest in files.items():
        if name not in locked:
            out.append(f"{name} is not in core.lock. {HOW}")
        elif locked[name] != digest:
            out.append(f"{name} changed. {HOW}")
    for name in locked:
        if name not in files:
            out.append(f"{name} is in core.lock and not in the core folder. {HOW}")
    return out


def main(argv: list[str]) -> int:
    if "--write" in argv:
        files = core_hashes()
        LOCK.write_text(json.dumps({"note": NOTE, "files": files}, indent=2) + "\n")
        print(f"core.lock written: {len(files)} files")
        return 0
    found = problems()
    for line in found:
        print(line)
    print("core lock: " + ("FAIL" if found else "ok"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
