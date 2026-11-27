"""Hardened nested Cage lifecycle for headed fenced browsers.

The trusted operator process opens its outer Wayland socket and gives Cage only
that connected file descriptor. Cage creates one private nested socket; the
browser receives the nested socket path, never the outer display name, desktop
runtime directory, DBus, PipeWire or portal environment.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping


CAGE_SHA256 = "297bfeb512cab7f6a98da8e06d1a728ae1879908d9fdc5c3ef25a8394080062c"
CAGE_SIZE = 82_744
DEFAULT_BINARY = "/usr/libexec/hutch/hutch-cage"
_DISPLAY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
_LOCALE_KEYS = ("LANG", "LC_ALL", "LC_CTYPE", "XCURSOR_THEME", "XCURSOR_SIZE")
_DESKTOP_KEYS = {
    "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "KDE_FULL_SESSION", "PIPEWIRE_REMOTE",
    "SSH_AUTH_SOCK", "WAYLAND_SOCKET", "XAUTHORITY", "XDG_ACTIVATION_TOKEN",
    "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE",
}
_OUTER_ATTESTATION_KEYS = {
    "peer_pid", "peer_start", "peer_uid", "peer_gid", "peer_path",
    "session_id", "session_leader", "compositor_unit",
    "compositor_executable", "compositor_argv", "compositor_executable_sha256",
}
_OUTER_COMPOSITOR_ARGV = ("/usr/bin/kwin_wayland_wrapper", "--xwayland")


class CageError(RuntimeError):
    """The nested compositor failed validation, startup or cleanup."""


@dataclass(frozen=True)
class CageAttestation:
    pid: int
    pid_start: int
    socket_path: str
    socket_inode: int
    socket_uid: int
    socket_mode: int
    binary_sha256: str
    width: int
    height: int

    def to_dict(self) -> dict:
        return asdict(self)


def find_binary() -> str | None:
    """Return the explicit/local hardened Cage binary, if installed."""
    candidates = (os.environ.get("HUTCH_CAGE"), DEFAULT_BINARY,
                  "/usr/local/libexec/hutch-cage", shutil.which("hutch-cage"))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pid_start(pid: int) -> int:
    raw = Path(f"/proc/{pid}/stat").read_text()
    fields = raw[raw.rfind(")") + 2:].split()
    return int(fields[19])


def _pid_matches(pid: int, start: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    fields = raw[raw.rfind(")") + 2:].split()
    return fields[0] != "Z" and int(fields[19]) == start


def _group_identities(pgid: int) -> dict[int, int]:
    identities = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = entry.joinpath("stat").read_text()
            fields = raw[raw.rfind(")") + 2:].split()
            if int(fields[2]) == pgid:
                identities[int(entry.name)] = int(fields[19])
        except (FileNotFoundError, PermissionError, ValueError):
            continue
    return identities


def _descendant_identities(root: int) -> dict[int, int]:
    rows: dict[int, tuple[int, int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = entry.joinpath("stat").read_text()
            fields = raw[raw.rfind(")") + 2:].split()
            rows[int(entry.name)] = (int(fields[1]), int(fields[19]))
        except (FileNotFoundError, PermissionError, ValueError, IndexError):
            continue
    found, frontier = {int(root)}, {int(root)}
    while frontier:
        children = {pid for pid, (parent, _start) in rows.items()
                    if parent in frontier} - found
        found |= children
        frontier = children
    return {pid: rows[pid][1] for pid in found if pid in rows}


def _validate_directory(path: Path, *, owner: int, label: str) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
        raise CageError(f"{label} is not a real directory")
    if info.st_uid != owner or stat.S_IMODE(info.st_mode) & 0o022:
        raise CageError(f"{label} has unsafe ownership or permissions")


def _validate_binary(path: Path, *, owner_uid: int | None, digest: str,
                     expected_size: int | None = CAGE_SIZE) -> None:
    if not path.is_absolute():
        raise CageError("Cage binary path must be absolute")
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise CageError("Cage binary must be a regular non-symlink")
    if owner_uid is not None and info.st_uid != owner_uid:
        raise CageError("Cage binary owner is not trusted")
    if stat.S_IMODE(info.st_mode) & 0o022 or not info.st_mode & stat.S_IXUSR:
        raise CageError("Cage binary permissions are unsafe")
    if (expected_size is not None and info.st_size != expected_size) \
            or _sha256(path) != digest:
        raise CageError("Cage binary does not match the reviewed artifact")


def _preconnected_outer(fd: int, *, owner_uid: int | None,
                        attestation: Mapping[str, object] | None) -> socket.socket:
    """Duplicate an authority-attested connection to the active compositor.

    Socket type and uid alone are insufficient: an operator-uid process can pass
    an anonymous socketpair or a connection to its own listener.  The root
    authority therefore binds the descriptor to the active logind session and
    compositor unit, and this lower-privilege handoff rechecks every kernel fact
    that remains observable after the uid transition.
    """
    descriptor = int(fd)
    if descriptor < 3:
        raise CageError("preconnected outer Wayland descriptor is invalid")
    try:
        info = os.fstat(descriptor)
    except OSError as exc:
        raise CageError("preconnected outer Wayland descriptor is unavailable") from exc
    if not stat.S_ISSOCK(info.st_mode) or (
            owner_uid is not None and info.st_uid != int(owner_uid)):
        raise CageError("preconnected outer Wayland socket identity is unsafe")
    duplicate = os.dup(descriptor)
    connected = None
    try:
        if not isinstance(attestation, Mapping) \
                or set(attestation) != _OUTER_ATTESTATION_KEYS:
            raise CageError("outer Wayland authority attestation is required")
        connected = socket.socket(fileno=duplicate)
        if connected.family != socket.AF_UNIX \
                or connected.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
            raise CageError("preconnected outer Wayland socket has the wrong type")
        peer_path = connected.getpeername()
        if not isinstance(peer_path, str) or not peer_path.startswith("/"):
            raise CageError("outer Wayland peer path is not filesystem-bound")
        if not hasattr(socket, "SO_PEERCRED"):
            raise CageError("outer Wayland peer credentials are unavailable")
        credentials = connected.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        peer_pid, peer_uid, peer_gid = struct.unpack("3i", credentials)
        expected_uid = int(attestation["peer_uid"])
        if owner_uid is not None and expected_uid != int(owner_uid):
            raise CageError("outer Wayland authority owner mismatch")
        if (peer_pid, peer_uid, peer_gid, peer_path) != (
                int(attestation["peer_pid"]), expected_uid,
                int(attestation["peer_gid"]), str(attestation["peer_path"])):
            raise CageError("outer Wayland peer identity is unsafe")
        if peer_pid <= 1 or _pid_start(peer_pid) != int(attestation["peer_start"]):
            raise CageError("outer Wayland peer process identity changed")
        session_id = str(attestation["session_id"])
        unit = str(attestation["compositor_unit"])
        executable = Path(str(attestation["compositor_executable"]))
        compositor_argv = attestation["compositor_argv"]
        executable_digest = str(attestation["compositor_executable_sha256"])
        if not session_id.isdigit() or int(attestation["session_leader"]) <= 1 \
                or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,120}\.service", unit) \
                or compositor_argv != list(_OUTER_COMPOSITOR_ARGV) \
                or executable != Path(_OUTER_COMPOSITOR_ARGV[0]) \
                or not re.fullmatch(r"[0-9a-f]{64}", executable_digest):
            raise CageError("outer Wayland session attestation is malformed")
        _validate_binary(
            executable, owner_uid=0, digest=executable_digest,
            expected_size=None)
        return connected
    except Exception as exc:
        if connected is not None:
            connected.close()
        else:
            os.close(duplicate)
        if isinstance(exc, CageError):
            raise
        raise CageError("preconnected outer Wayland socket is not connected") from exc


def _cage_environment(runtime: Path, outer_fd: int, width: int, height: int,
                      source: Mapping[str, str]) -> dict[str, str]:
    env = {key: source[key] for key in _LOCALE_KEYS if source.get(key)}
    env.update({
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": str(runtime),
        "WAYLAND_SOCKET": str(outer_fd),
        "WLR_BACKENDS": "wayland",
        "WLR_RENDERER": "gles2",
        "HUTCH_NESTED_WIDTH": str(width),
        "HUTCH_NESTED_HEIGHT": str(height),
    })
    return env


def _grant_client(runtime_root: Path, runtime: Path, nested: Path, client_uid: int) -> None:
    os.chmod(runtime, 0o700)
    os.chmod(nested, 0o600)
    if client_uid == os.geteuid():
        # The display socket remains usable with execute-only directory access,
        # while Chrome cannot leave dconf or other runtime siblings behind.
        os.chmod(runtime, 0o500)
        return
    setfacl = shutil.which("setfacl")
    getfacl = shutil.which("getfacl")
    if not setfacl or not getfacl:
        raise CageError("setfacl/getfacl are required for a distinct browser UID")
    commands = (
        [setfacl, "-m", f"u:{client_uid}:--x,m::--x", str(runtime_root)],
        [setfacl, "-b", str(runtime)], [setfacl, "-b", str(nested)],
        [setfacl, "-m", f"u:{client_uid}:--x,m::--x", str(runtime)],
        [setfacl, "-m", f"u:{client_uid}:rw-,m::rw-", str(nested)],
    )
    for command in commands:
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    directory_acl = subprocess.run(
        [getfacl, "-cpn", str(runtime)], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True).stdout.splitlines()
    root_acl = subprocess.run(
        [getfacl, "-cpn", str(runtime_root)], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True).stdout.splitlines()
    socket_acl = subprocess.run(
        [getfacl, "-cpn", str(nested)], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True).stdout.splitlines()
    if f"user:{client_uid}:--x" not in root_acl or "other::---" not in root_acl:
        raise CageError("nested runtime root ACL did not bind the browser UID")
    if f"user:{client_uid}:--x" not in directory_acl or "other::---" not in directory_acl:
        raise CageError("nested runtime ACL did not bind the browser UID")
    if f"user:{client_uid}:rw-" not in socket_acl or "other::---" not in socket_acl:
        raise CageError("nested socket ACL did not bind the browser UID")
    # Keep the named client's traverse bit (the ACL mask is the group mode
    # field) but deny directory writes after Cage has created its socket.
    os.chmod(runtime, 0o510)


class NestedCage:
    """One visible nested compositor and its exact runtime/socket identity."""

    def __init__(self, binary: str, runtime_root: str, *, client_uid: int,
                 width: int = 1920, height: int = 1080,
                 expected_digest: str = CAGE_SHA256, binary_owner_uid: int | None = 0,
                 own_process_group: bool = True):
        self.binary = Path(binary)
        self.runtime_root = Path(runtime_root)
        self.client_uid = int(client_uid)
        self.width, self.height = int(width), int(height)
        self.expected_digest = expected_digest
        self.binary_owner_uid = binary_owner_uid
        self.own_process_group = bool(own_process_group)
        self._proc: subprocess.Popen | None = None
        self._log = None
        self._runtime: Path | None = None
        self._runtime_inode: int | None = None
        self._nested: Path | None = None
        self._pid_start: int | None = None
        self._process_group: int | None = None
        self._group_members: dict[int, int] = {}

    @property
    def ready(self) -> bool:
        return bool(self._proc and self._proc.poll() is None and self._nested)

    @property
    def socket_path(self) -> str:
        if not self.ready:
            raise CageError("nested Cage is not ready")
        return str(self._nested)

    def _outer_socket(self, source: Mapping[str, str]) -> socket.socket:
        runtime_text = source.get("XDG_RUNTIME_DIR", "")
        display = source.get("WAYLAND_DISPLAY", "")
        if not runtime_text or not os.path.isabs(runtime_text) or not _DISPLAY_NAME.fullmatch(display):
            raise CageError("a canonical operator Wayland display is required")
        runtime = Path(runtime_text)
        _validate_directory(runtime, owner=os.geteuid(), label="outer runtime")
        outer_path = runtime / display
        info = outer_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise CageError("outer Wayland socket identity is unsafe")
        connected = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connected.connect(str(outer_path))
        return connected

    def start(self, *, timeout: float = 12.0,
              source_environment: Mapping[str, str] | None = None,
              outer_fd: int | None = None,
              outer_owner_uid: int | None = None,
              outer_attestation: Mapping[str, object] | None = None) -> CageAttestation:
        if self.ready:
            return self.attestation()
        if not (800 <= self.width <= 7680 and 600 <= self.height <= 4320):
            raise CageError("nested output dimensions are out of bounds")
        _validate_binary(self.binary, owner_uid=self.binary_owner_uid,
                         digest=self.expected_digest)
        _validate_directory(self.runtime_root, owner=os.geteuid(), label="nested runtime root")
        source = dict(source_environment or os.environ)
        outer = (self._outer_socket(source) if outer_fd is None else
                 _preconnected_outer(
                     outer_fd, owner_uid=outer_owner_uid,
                     attestation=outer_attestation))
        try:
            runtime = Path(tempfile.mkdtemp(prefix="hutch-cage.", dir=self.runtime_root))
            os.chmod(runtime, 0o700)
            self._runtime = runtime
            self._runtime_inode = runtime.lstat().st_ino
            if len(str(runtime / "wayland-0").encode()) >= 100:
                raise CageError("nested Wayland socket path is too long")
            env = _cage_environment(runtime, outer.fileno(), self.width, self.height, source)
            self._log = tempfile.TemporaryFile(mode="w+t")
            self._proc = subprocess.Popen(
                [str(self.binary), "-x", "--", "/usr/bin/sleep", "infinity"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=self._log, pass_fds=(outer.fileno(),),
                start_new_session=self.own_process_group,
                close_fds=True, text=True)
            self._pid_start = _pid_start(self._proc.pid)
            self._process_group = os.getpgid(self._proc.pid)
        except Exception:
            outer.close()
            self.stop()
            raise
        outer.close()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                break
            sockets = [item for item in self._runtime.glob("wayland-*")
                       if not item.name.endswith(".lock")]
            if len(sockets) == 1 and stat.S_ISSOCK(sockets[0].lstat().st_mode):
                self._nested = sockets[0]
                try:
                    _grant_client(self.runtime_root, self._runtime, self._nested, self.client_uid)
                    self._group_members = (
                        _group_identities(self._proc.pid)
                        if self.own_process_group
                        else _descendant_identities(self._proc.pid))
                    return self.attestation()
                except Exception:
                    self.stop()
                    raise
            time.sleep(0.05)
        detail = self._log_tail()
        self.stop()
        raise CageError(f"nested Cage failed to become ready: {detail}")

    def client_environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        """Point a confined browser environment only at the nested socket."""
        out = {key: value for key, value in environment.items() if key not in _DESKTOP_KEYS}
        nested = Path(self.socket_path)
        out["XDG_RUNTIME_DIR"] = str(nested.parent)
        out["WAYLAND_DISPLAY"] = nested.name
        return out

    def attestation(self) -> CageAttestation:
        if not self.ready or self._pid_start is None:
            raise CageError("nested Cage is not ready")
        info = self._nested.lstat()
        return CageAttestation(
            pid=self._proc.pid, pid_start=self._pid_start,
            socket_path=str(self._nested), socket_inode=info.st_ino,
            socket_uid=info.st_uid, socket_mode=stat.S_IMODE(info.st_mode),
            binary_sha256=self.expected_digest, width=self.width, height=self.height)

    def _log_tail(self) -> str:
        if self._log is None:
            return "no compositor log"
        self._log.flush()
        self._log.seek(0)
        return self._log.read()[-1000:].replace("\n", " | ")

    def _remove_runtime(self) -> None:
        runtime, inode = self._runtime, self._runtime_inode
        if runtime is None or not runtime.exists():
            self._runtime = None
            self._runtime_inode = None
            self._nested = None
            return
        if runtime.parent.resolve() != self.runtime_root.resolve() \
                or runtime.lstat().st_ino != inode or runtime.is_symlink():
            raise CageError("nested runtime identity changed during cleanup")
        allowed = {"wayland-0", "wayland-0.lock"}
        residue = {item.name for item in runtime.iterdir()}
        if not residue.issubset(allowed):
            raise CageError(f"unexpected nested runtime residue: {sorted(residue)}")
        for item in runtime.iterdir():
            item.unlink()
        runtime.rmdir()
        self._runtime = None
        self._runtime_inode = None
        self._nested = None

    def _unlock_runtime(self) -> None:
        runtime, inode = self._runtime, self._runtime_inode
        if runtime is None or not runtime.exists():
            return
        if runtime.parent.resolve() != self.runtime_root.resolve() \
                or runtime.lstat().st_ino != inode or runtime.is_symlink():
            raise CageError("nested runtime identity changed during cleanup")
        # Cage needs directory write permission to unlink its socket at exit.
        # chmod also masks the named browser ACL before compositor teardown.
        os.chmod(runtime, 0o700)

    def stop(self) -> None:
        proc, pid_start = self._proc, self._pid_start
        self._unlock_runtime()
        if proc is not None and proc.poll() is None:
            if _pid_start(proc.pid) != pid_start \
                    or os.getpgid(proc.pid) != self._process_group \
                    or (self.own_process_group and self._process_group != proc.pid):
                raise CageError("nested Cage cleanup failed: process identity changed")
            (os.killpg(proc.pid, signal.SIGTERM) if self.own_process_group
             else os.kill(proc.pid, signal.SIGTERM))
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                (os.killpg(proc.pid, signal.SIGKILL) if self.own_process_group
                 else os.kill(proc.pid, signal.SIGKILL))
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    raise CageError("nested Cage cleanup failed: process survived KILL")
        survivors = {}
        for pid, start in self._group_members.items():
            try:
                if _pid_matches(pid, start):
                    survivors[pid] = start
                    os.kill(pid, signal.SIGTERM)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if survivors:
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and any(
                    _pid_matches(pid, start) for pid, start in survivors.items()):
                time.sleep(0.05)
            for pid, start in survivors.items():
                try:
                    if _pid_matches(pid, start):
                        os.kill(pid, signal.SIGKILL)
                except (FileNotFoundError, ProcessLookupError):
                    continue
            if any(_pid_matches(pid, start) for pid, start in survivors.items()):
                raise CageError("nested Cage cleanup failed: tracked child survived")
        self._remove_runtime()
        if self._log is not None:
            self._log.close()
            self._log = None
        self._proc = None
        self._pid_start = None
        self._process_group = None
        self._group_members = {}

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()
