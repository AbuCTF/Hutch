"""Offline release preflight. The manifest digest must come from an independent trusted pin."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys


def _regular(path, limit):
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("MISSING_ARTIFACT") from None
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("UNEXPECTED_ARTIFACT")
    if not 0 < info.st_size <= limit:
        raise ValueError("UNEXPECTED_SIZE")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) != info.st_size:
        raise ValueError("INCOMPLETE")
    return data


def verify(folder: Path, version: str, pin: str, platform: str) -> dict:
    """Check one local installer and the universal wheel. Do not execute either."""
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
        raise ValueError("VERSION_REQUIRED")
    if platform not in ("windows", "linux", "macos"):
        raise ValueError("UNSUPPORTED_PLATFORM")
    if not re.fullmatch("[a-f0-9]{64}", pin):
        raise ValueError("PIN_REQUIRED")
    wheel = f"hutch-{version}-py3-none-any.whl"
    installer = "install.ps1" if platform == "windows" else "install.sh"
    expected = {wheel, f"hutch-{version}.tar.gz", "install.ps1", "install.sh"}
    manifest = _regular(folder / "SHA256SUMS", 65536)
    if hashlib.sha256(manifest).hexdigest() != pin:
        raise ValueError("UNTRUSTED_MANIFEST")
    checks = {}
    for line in manifest.splitlines(keepends=True):
        match = re.fullmatch(rb"([0-9a-f]{64})  ([a-zA-Z0-9_.-]+)\n", line)
        if not match:
            raise ValueError("INVALID_MANIFEST")
        name = match[2].decode("ascii")
        if name not in expected or name in checks:
            raise ValueError("UNEXPECTED_ARTIFACT")
        checks[name] = match[1].decode("ascii")
    if checks.keys() != expected:
        raise ValueError("INCOMPLETE")
    sizes = {}
    for name, limit in ((installer, 1 << 20), (wheel, 32 << 20)):
        data = _regular(folder / name, limit)
        if hashlib.sha256(data).hexdigest() != checks[name]:
            raise ValueError("HASH_MISMATCH")
        sizes[name] = len(data)
    return {"schema": 1, "state": "verified", "version": version, "installer": installer,
            "wheel": wheel, "bytes": sizes, "manifestSha256": pin}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--platform", required=True)
    args = parser.parse_args()
    try:
        result = verify(args.folder, args.version, args.manifest_sha256, args.platform)
    except (ValueError, OSError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch("[A-Z_]+", str(exc)) else "READ_FAILED"
        print(json.dumps({"schema": 1, "state": "blocked", "code": code}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
