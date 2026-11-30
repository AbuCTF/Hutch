#!/usr/bin/env python3
"""Regenerate CHANGELOG.md from the release commits.

Each release is a commit whose subject is its version (``v1.2.3``) and whose
body is its bullets, so the changelog is just those, newest first.

    python scripts/changelog.py > CHANGELOG.md
"""

import re
import subprocess
import sys

_VERSION = re.compile(r"^v\d+\.\d+\.\d+$")
_HEADER = (
    "# Changelog\n\n"
    "All notable changes per release. The subject of each release commit is its version\n"
    "and the body is its bullets; this file collects them newest-first.\n"
)


def main():
    out = subprocess.run(["git", "log", "--format=%s%x00%b%x1e"],
                         capture_output=True, text=True, check=True).stdout
    chunks = [c for c in out.split("\x1e") if c.strip()]
    print(_HEADER)
    for chunk in chunks:
        subject, _, body = chunk.strip("\n").partition("\x00")
        if not _VERSION.match(subject.strip()):
            continue
        print(f"## {subject.strip()}\n")
        body = body.strip("\n")
        print(body if body else "- (no notes)")
        print()


if __name__ == "__main__":
    sys.exit(main())
