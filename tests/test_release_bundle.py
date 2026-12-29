import hashlib

import pytest

from scripts.verify_release import verify


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def bundle(tmp_path):
    names = ("hutch-1.2.3-py3-none-any.whl", "hutch-1.2.3.tar.gz", "install.sh", "install.ps1")
    manifest = tmp_path / "SHA256SUMS"
    for name in names:
        (tmp_path / name).write_bytes(name.encode())
    manifest.write_bytes("".join(f"{digest(n.encode())}  {n}\n" for n in names).encode())
    return tmp_path, digest(manifest.read_bytes())


@pytest.mark.parametrize("platform", ["windows", "linux", "macos"])
def test_offline_bundle(bundle, platform):
    path, pin = bundle
    result = verify(path, "1.2.3", pin, platform)
    assert result["state"] == "verified"
    assert result["installer"] == ("install.ps1" if platform == "windows" else "install.sh")


@pytest.mark.parametrize("fault", ["short", "wrong", "unknown", "duplicate", "partial", "pin",
                                   "version", "branch", "missing", "html", "large"])
def test_reject_untrusted_or_partial_release(bundle, fault):
    path, pin = bundle
    sums = path / "SHA256SUMS"
    version = "1.2.3"
    if fault in ("short", "wrong"):
        (path / "install.sh").write_bytes(b"" if fault == "short" else b"wrong")
    elif fault in ("version", "branch"):
        version = "2.0.0" if fault == "version" else "master"
    elif fault == "missing":
        (path / "hutch-1.2.3-py3-none-any.whl").unlink()
    elif fault == "pin":
        pin = "a" * 64
    else:
        data = sums.read_bytes()
        data = {"unknown": data + b"0" * 64 + b"  unrelated\n", "partial": data[:-1],
                "duplicate": data + data, "html": b"<html>", "large": b"x" * 65537}[fault]
        sums.write_bytes(data)
        pin = digest(data)
    with pytest.raises(ValueError):
        verify(path, version, pin, "linux")
