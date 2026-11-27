import hashlib
import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from hutch import cage as cage_module
from hutch.cage import (
    CAGE_SHA256,
    CageError,
    NestedCage,
    _cage_environment,
    _grant_client,
    _preconnected_outer,
    _validate_binary,
)


ROOT = Path(__file__).parents[1]


def outer_attestation(sock, path):
    pid, uid, gid = __import__("struct").unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    raw = Path(f"/proc/{pid}/stat").read_text()
    start = int(raw[raw.rfind(")") + 2:].split()[19])
    # The root authority, not this lower-privilege recheck, binds peer_pid to
    # the executable.  Use a root-owned fixture binary for the attested digest.
    executable = Path("/usr/bin/python3").resolve()
    return {
        "peer_pid": pid, "peer_start": start, "peer_uid": uid,
        "peer_gid": gid, "peer_path": str(path), "session_id": "2",
        "session_leader": pid, "compositor_unit": "test-compositor.service",
        "compositor_executable": str(executable),
        "compositor_argv": [str(executable), "-c", "trusted"],
        "compositor_executable_sha256": hashlib.sha256(
            executable.read_bytes()).hexdigest(),
    }


def test_vendor_manifest_pins_patch_and_artifact():
    vendor = ROOT / "vendor" / "cage"
    manifest = json.loads((vendor / "manifest.json").read_text())
    patch = vendor / "hutch-hardening.patch"
    assert manifest["upstream_commit"] == "e6aa30e92b0a64e03b232edbc25c99fb2b86c6ff"
    assert hashlib.sha256(patch.read_bytes()).hexdigest() == manifest["patch_sha256"]
    assert manifest["artifact"] == {
        "linux_x86_64_sha256": CAGE_SHA256, "size": 82744}
    text = patch.read_text()
    for interface in ("export_dmabuf", "screencopy", "virtual_keyboard", "virtual_pointer"):
        assert f"-\tif (!wlr_{interface}" in text or f"-\tstruct wlr_{interface}" in text
    assert "have_xwayland = false" in text
    assert "wlr_output_state_set_custom_mode(&state, width, height, 0)" in text


def test_cage_environment_is_an_allowlist(tmp_path):
    env = _cage_environment(tmp_path, 17, 1920, 1080, {
        "LANG": "en_US.UTF-8", "DBUS_SESSION_BUS_ADDRESS": "secret",
        "PIPEWIRE_REMOTE": "desktop", "WAYLAND_DISPLAY": "wayland-1",
        "HOME": "/home/operator", "PATH": "/untrusted",
    })
    assert env == {
        "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": str(tmp_path), "WAYLAND_SOCKET": "17",
        "WLR_BACKENDS": "wayland", "WLR_RENDERER": "gles2",
        "HUTCH_NESTED_WIDTH": "1920", "HUTCH_NESTED_HEIGHT": "1080",
    }


def test_binary_validation_binds_hash_size_owner_and_mode(tmp_path):
    artifact = tmp_path / "cage"
    artifact.write_bytes(b"x" * 82744)
    artifact.chmod(0o755)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    _validate_binary(artifact, owner_uid=os.geteuid(), digest=digest)
    artifact.chmod(0o775)
    with pytest.raises(CageError, match="permissions"):
        _validate_binary(artifact, owner_uid=os.geteuid(), digest=digest)
    artifact.chmod(0o755)
    with pytest.raises(CageError, match="reviewed artifact"):
        _validate_binary(artifact, owner_uid=os.geteuid(), digest="0" * 64)


@pytest.mark.skipif(not Path("/usr/bin/setfacl").exists(), reason="ACL tools unavailable")
def test_nested_socket_acl_names_only_the_browser_uid(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    nested = runtime / "wayland-0"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(nested))
    try:
        uid = 957 if os.geteuid() != 957 else 956
        _grant_client(tmp_path, runtime, nested, uid)
        root_acl = subprocess.run(
            ["getfacl", "-cpn", str(tmp_path)], check=True,
            stdout=subprocess.PIPE, text=True).stdout
        directory_acl = subprocess.run(
            ["getfacl", "-cpn", str(runtime)], check=True,
            stdout=subprocess.PIPE, text=True).stdout
        socket_acl = subprocess.run(
            ["getfacl", "-cpn", str(nested)], check=True,
            stdout=subprocess.PIPE, text=True).stdout
        assert f"user:{uid}:--x" in root_acl and "other::---" in root_acl
        assert f"user:{uid}:--x" in directory_acl and "other::---" in directory_acl
        assert f"user:{uid}:rw-" in socket_acl and "other::---" in socket_acl
        assert runtime.stat().st_mode & 0o777 == 0o510
        with pytest.raises(PermissionError):
            (runtime / "dconf").mkdir()
    finally:
        listener.close()


def test_same_uid_client_cannot_create_runtime_siblings(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    nested = runtime / "wayland-0"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(nested))
    try:
        _grant_client(tmp_path, runtime, nested, os.geteuid())
        assert runtime.stat().st_mode & 0o777 == 0o500
        with pytest.raises(PermissionError):
            (runtime / "dconf").mkdir()
    finally:
        runtime.chmod(0o700)
        listener.close()


def test_browser_environment_receives_only_private_nested_runtime(tmp_path):
    cage = NestedCage("/cage", str(tmp_path), client_uid=957)
    nested = tmp_path / "session" / "wayland-0"
    cage._nested = nested
    cage._proc = type("Process", (), {"poll": lambda self: None})()
    result = cage.client_environment({
        "HOME": "/confined", "XDG_RUNTIME_DIR": "/confined/run",
        "WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":1",
        "DBUS_SESSION_BUS_ADDRESS": "desktop", "PIPEWIRE_REMOTE": "desktop",
        "XAUTHORITY": "/operator/xauth", "LANG": "en_US.UTF-8",
    })
    assert result == {
        "HOME": "/confined", "XDG_RUNTIME_DIR": str(nested.parent),
        "LANG": "en_US.UTF-8", "WAYLAND_DISPLAY": nested.name,
    }


def test_cage_can_share_its_supervisor_process_group():
    standalone = NestedCage("/cage", "/runtime", client_uid=957)
    fenced = NestedCage(
        "/cage", "/runtime", client_uid=957, own_process_group=False)
    assert standalone.own_process_group is True
    assert fenced.own_process_group is False


def test_preconnected_outer_fd_is_duplicated_connected_and_identity_bound(
        monkeypatch, tmp_path):
    path = tmp_path / "outer-wayland"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))
    peer, _address = listener.accept()
    try:
        attestation = outer_attestation(client, path)
        expected_argv = tuple(attestation["compositor_argv"])
        monkeypatch.setattr(cage_module, "_OUTER_COMPOSITOR_ARGV", expected_argv)
        inherited = _preconnected_outer(
            client.fileno(), owner_uid=os.geteuid(), attestation=attestation)
        try:
            assert inherited.fileno() != client.fileno()
            assert inherited.family == socket.AF_UNIX
            assert inherited.getpeername() == str(path)
        finally:
            inherited.close()
        assert client.fileno() >= 0
        with pytest.raises(CageError, match="owner|identity"):
            _preconnected_outer(
                client.fileno(), owner_uid=os.geteuid() + 1,
                attestation=attestation)
        with pytest.raises(CageError, match="attestation"):
            _preconnected_outer(
                client.fileno(), owner_uid=os.geteuid(), attestation=None)
        with pytest.raises(CageError, match="malformed"):
            _preconnected_outer(
                client.fileno(), owner_uid=os.geteuid(),
                attestation={**attestation, "compositor_argv": [
                    *expected_argv, "--injected"]})
    finally:
        peer.close()
        client.close()
        listener.close()


def test_preconnected_outer_rejects_unconnected_and_non_socket_descriptors(tmp_path):
    unconnected = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    regular = (tmp_path / "regular")
    regular.write_text("not a socket")
    descriptor = os.open(regular, os.O_RDONLY)
    try:
        with pytest.raises(CageError, match="not connected"):
            # getpeername is the kernel-backed proof that SCM_RIGHTS did not
            # carry an unconnected AF_UNIX socket.
            _preconnected_outer(
                unconnected.fileno(), owner_uid=os.geteuid(),
                attestation={key: None for key in (
                    "peer_pid", "peer_start", "peer_uid", "peer_gid", "peer_path",
                    "session_id", "session_leader", "compositor_unit",
                    "compositor_executable", "compositor_argv",
                    "compositor_executable_sha256")})
        with pytest.raises(CageError, match="identity"):
            _preconnected_outer(
                descriptor, owner_uid=os.geteuid(), attestation=None)
    finally:
        os.close(descriptor)
        unconnected.close()
