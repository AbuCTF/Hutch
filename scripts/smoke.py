#!/usr/bin/env python3
"""End-to-end smoke test: the real product path on this machine.

Creates a throwaway profile, launches headless Chrome, navigates to a local
page, screenshots it, and checks the PNG is real, then deletes the profile.
Exercises the same code every OS uses, so CI runs it on Linux, macOS and
Windows to prove hutch installs and drives Chrome there.

    python scripts/smoke.py

Exit 0 on success, non-zero with a reason otherwise. Needs hutch on PATH and a
stock Google Chrome (``hutch doctor`` lists it); no network.
"""

import pathlib
import shutil
import subprocess
import sys
import tempfile

_PAGE = (
    "<!doctype html><html><head><meta charset=utf-8>"
    "<title>hutch smoke</title></head>"
    "<body style='background:#fff'><h1 id=ok>hutch smoke ok</h1></body></html>"
)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    work = pathlib.Path(tempfile.mkdtemp(prefix="hutch-smoke-"))
    base = work / "profiles"
    page = work / "page.html"
    shot = work / "shot.png"
    page.write_text(_PAGE, encoding="utf-8")

    def hutch(*args, check=True):
        cmd = ["hutch", "--base-dir", str(base), *args]
        print("$", " ".join(cmd), flush=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.stdout:
            print(proc.stdout, end="", flush=True)
        if proc.stderr:
            print(proc.stderr, end="", file=sys.stderr, flush=True)
        if check and proc.returncode != 0:
            raise SystemExit(f"smoke: `hutch {args[0]}` exited {proc.returncode}")
        return proc

    try:
        hutch("doctor", check=False)  # informational; its exit code is not the gate
        hutch("create", "smoke")
        hutch("screenshot", "smoke", str(shot), "--url", page.as_uri())
        if not shot.exists():
            raise SystemExit("smoke: no screenshot written")
        data = shot.read_bytes()
        if data[:8] != _PNG_MAGIC:
            raise SystemExit("smoke: screenshot is not a PNG")
        if len(data) < 1000:
            raise SystemExit(f"smoke: screenshot suspiciously small ({len(data)} bytes)")
        print(f"SMOKE OK: {len(data)} byte PNG", flush=True)
    finally:
        hutch("delete", "smoke", "--yes", check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
