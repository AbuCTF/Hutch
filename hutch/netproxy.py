"""Local forward proxy that enforces the private-network block where connections are made.

A session with ``block_private`` sends all of its browser traffic through this proxy, loopback
included. For each tunnel or request the proxy resolves the host once, refuses unless every
address is public (the rules in ``netguard.is_public_ip``), and races only the addresses it
checked. That closes what request routing alone leaves open:

- DNS rebinding: Chromium never resolves the name itself, so an answer that changes between the
  check and the connection cannot redirect it;
- requests a service worker makes on its own, which Playwright does not route;
- WebSockets under the patchright driver, which has no WebSocket routing.

An operator can also give it a deny check (``Session.deny_hosts``): hosts that must never be
contacted at all, such as sites a research tool must stay away from. Those are refused
here too, before any lookup, for every request the browser makes.

HTTPS and WebSockets arrive as CONNECT tunnels; the proxy never sees inside them. Plain HTTP
requests are forwarded one per connection. The proxy listens on loopback only and talks only to
the browser that was started with it.
"""

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import logging
import time
import urllib.parse

from .netguard import _system_resolve, is_public_ip

_log = logging.getLogger(__name__)
_HOP_BY_HOP = {"proxy-connection", "proxy-authorization", "keep-alive", "connection"}
_MAX_HEAD = 64 * 1024
_HAPPY_EYEBALLS_DELAY = 0.25
_FAMILY_MEMORY_TTL = 600.0
_AUTHORITY_MEMORY_TTL = 30.0
_MAX_AUDIT_EVENTS = 5_000


class _Refused(Exception):
    pass


class _Denied(_Refused):
    pass


def _split_host_port(authority, default_port):
    """'host:port', '[v6]:port' or 'host' to (host, port)."""
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif authority.count(":") == 1:
        host, port = authority.split(":")
    else:
        host, port = authority, ""
    return host, int(port) if port else default_port


def _canonical_host(host):
    value = str(host).rstrip(".").lower()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    if address.version == 6 and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


def _happy_order(addresses, preferred_version=None):
    """Interleave address families, optionally leading with the last winner."""
    by_version = {4: [], 6: []}
    for address in addresses:
        by_version[ipaddress.ip_address(address).version].append(address)
    if not addresses:
        return []
    first = ipaddress.ip_address(addresses[0]).version
    if preferred_version in (4, 6) and by_version[preferred_version]:
        first = preferred_version
    lead, other = by_version[first], by_version[6 if first == 4 else 4]
    ordered = []
    for index in range(max(len(lead), len(other))):
        ordered.extend(lead[index:index + 1])
        ordered.extend(other[index:index + 1])
    return ordered


class PrivateNetworkProxy:
    def __init__(self, *, resolver=None, allow_ip=None, allow_endpoint=None,
                 host="127.0.0.1", connect_timeout=15,
                 username=None, password=None, fenced=False):
        if fenced and allow_endpoint is None:
            raise ValueError("fenced proxy requires exact endpoint authority")
        self._resolve = resolver or _system_resolve
        self._allow_ip = allow_ip or is_public_ip
        self._allow_endpoint = allow_endpoint
        self._fenced = bool(fenced)
        self._connect_timeout = connect_timeout
        if (username is None) != (password is None):
            raise ValueError("proxy username and password must be supplied together")
        self._username = str(username) if username is not None else None
        self._password = str(password) if password is not None else None
        self.host = host
        self.port = None
        self.blocked = []  # refused host:port, newest last, at most 100
        self.authority_audit = []  # signed request decisions, bounded and secret-free
        self.connection_audit = []  # vetted address races, bounded and secret-free
        self.deny = None  # optional callable(host) -> True for hosts the operator never wants contacted
        self._server = None
        self._tasks = set()
        self._active = True
        self._preferred_family = {}  # (canonical host, port) -> (IP version, expiry)
        self._pending_authority = {}
        self._connection_sequence = 0

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"

    @property
    def active(self):
        return self._active

    async def start(self, port=0, *, held=False):
        self._active = not held
        self._server = await asyncio.start_server(self._handle, self.host, port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    def activate(self):
        """Open a deliberately held listener after browser gates are installed."""
        if self._server is None:
            raise RuntimeError("proxy is not listening")
        self._active = True

    async def stop(self):
        if self._server:
            self._server.close()
            for task in list(self._tasks):
                task.cancel()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def vet(self, host, port):
        """Return every vetted address in Happy-Eyeballs order.

        All answers pass the private-network check before any connection starts,
        preserving the all-or-nothing DNS-rebinding invariant.
        """
        host = _canonical_host(host)
        if self._allow_endpoint is not None and not self._allow_endpoint(host, int(port)):
            raise _Denied(host)
        if self.deny is not None and host and self.deny(host):
            raise _Denied(host)
        if not host or host == "localhost" or host.endswith(".localhost"):
            raise _Refused(host)
        try:
            addresses = [str(ipaddress.ip_address(host))]
        except ValueError:
            addresses = await self._resolve(host, port)
        try:
            addresses = list(dict.fromkeys(
                _canonical_host(str(address).split("%", 1)[0])
                for address in addresses))
        except ValueError:
            raise _Refused(host) from None
        if not addresses or not all(self._allow_ip(address) for address in addresses):
            raise _Refused(host)
        key = (host, int(port))
        preferred = self._preferred_family.get(key)
        if preferred is not None and preferred[1] <= time.monotonic():
            self._preferred_family.pop(key, None)
            preferred = None
        return tuple(_happy_order(addresses, preferred[0] if preferred else None))

    def note_authority(self, correlation_id, url):
        """Bind a verified browser decision to the exact future proxy endpoint."""
        correlation = str(correlation_id)
        parsed = urllib.parse.urlsplit(str(url))
        if len(correlation) > 256 or not correlation or parsed.scheme not in ("http", "https") \
                or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("invalid authority audit binding")
        host = _canonical_host(parsed.hostname)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        key = (host, port)
        now = time.monotonic()
        self._pending_authority.setdefault(key, []).append((now, correlation))
        self.authority_audit.append({
            "correlation_id": correlation, "host": host, "port": port,
        })
        del self.authority_audit[:-_MAX_AUDIT_EVENTS]

    def _take_authority(self, host, port):
        key = (_canonical_host(host), int(port))
        cutoff = time.monotonic() - _AUTHORITY_MEMORY_TTL
        pending = self._pending_authority.pop(key, ())
        return tuple(correlation for noted_at, correlation in pending
                     if noted_at >= cutoff)

    def _remember_family(self, host, port, version):
        now = time.monotonic()
        for key, (_family, expiry) in tuple(self._preferred_family.items()):
            if expiry <= now:
                self._preferred_family.pop(key, None)
        key = (_canonical_host(host), int(port))
        self._preferred_family[key] = (int(version), now + _FAMILY_MEMORY_TTL)
        while len(self._preferred_family) > 256:
            self._preferred_family.pop(next(iter(self._preferred_family)))

    def _note(self, target):
        self.blocked.append(target)
        del self.blocked[:-100]

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        upstream = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            if len(head) > _MAX_HEAD:
                return
            request_line, _, rest = head.decode("latin-1").partition("\r\n")
            method, target, version = request_line.split(" ", 2)
            if not self._authorized(rest):
                await self._proxy_auth_required(writer)
                return
            if not self._active:
                self._note("held:pre-activation")
                await self._reply(
                    writer, 503, "Service Unavailable", "connection proxy is held closed")
                return
            if method.upper() == "CONNECT":
                host, port = _split_host_port(target, 443)
                addresses = await self._connect_vetted(writer, host, port)
                if addresses is None:
                    return
                upstream = await self._open(addresses, port, host)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await self._pipe(reader, writer, *upstream)
            else:
                await self._forward_http(reader, writer, method, target, version, rest)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug("proxy: %s: %s", type(exc).__name__, exc)
        finally:
            self._tasks.discard(task)
            for w in (writer, upstream[1] if upstream else None):
                if w is not None:
                    with contextlib.suppress(Exception):
                        w.close()

    def _authorized(self, raw_headers):
        if self._username is None:
            return True
        supplied = ""
        for line in raw_headers.split("\r\n"):
            name, separator, value = line.partition(":")
            if separator and name.strip().lower() == "proxy-authorization":
                supplied = value.strip()
                break
        expected = base64.b64encode(
            f"{self._username}:{self._password}".encode()).decode()
        return hmac.compare_digest(supplied, f"Basic {expected}")

    async def _proxy_auth_required(self, writer):
        body = b"proxy authentication required"
        writer.write(
            b'HTTP/1.1 407 Proxy Authentication Required\r\n'
            b'Proxy-Authenticate: Basic realm="hutch-fenced"\r\n'
            b'Content-Type: text/plain\r\nContent-Length: ' + str(len(body)).encode() +
            b"\r\nConnection: close\r\n\r\n" + body)
        with contextlib.suppress(Exception):
            await writer.drain()

    async def _connect_vetted(self, writer, host, port):
        try:
            return await self.vet(host, port)
        except _Denied:
            self._note(f"{host}:{port}")
            await self._reply(writer, 403, "Forbidden", "blocked: denied host")
        except _Refused:
            self._note(f"{host}:{port}")
            await self._reply(writer, 403, "Forbidden", "blocked: private network")
        except OSError:
            await self._reply(writer, 502, "Bad Gateway", "could not resolve host")
        return None

    async def _open(self, addresses, port, host):
        """Race vetted addresses 250 ms apart and close every losing socket."""
        queue = list(addresses)
        pending = set()
        task_addresses = {}
        errors = []
        self._connection_sequence += 1
        audit = {
            "connection_id": self._connection_sequence,
            "host": _canonical_host(host), "port": int(port),
            "authority_correlations": self._take_authority(host, port),
            "vetted_addresses": tuple(addresses), "attempts": [],
            "winner": None, "complete": False,
        }
        self.connection_audit.append(audit)
        del self.connection_audit[:-_MAX_AUDIT_EVENTS]
        try:
            while queue or pending:
                if queue:
                    address = queue.pop(0)

                    async def connect(candidate=address):
                        inner = asyncio.create_task(
                            asyncio.open_connection(candidate, port))
                        try:
                            return await asyncio.wait_for(
                                asyncio.shield(inner), self._connect_timeout)
                        except (asyncio.CancelledError, asyncio.TimeoutError):
                            inner.cancel()
                            late = (await asyncio.gather(
                                inner, return_exceptions=True))[0]
                            if isinstance(late, tuple) and len(late) == 2:
                                late_writer = late[1]
                                late_writer.close()
                                if hasattr(late_writer, "wait_closed"):
                                    with contextlib.suppress(Exception):
                                        await late_writer.wait_closed()
                            raise

                    task = asyncio.create_task(connect(), name=address)
                    pending.add(task)
                    task_addresses[task] = address
                    audit["attempts"].append({"address": address, "outcome": "started"})
                done, pending = await asyncio.wait(
                    pending,
                    timeout=_HAPPY_EYEBALLS_DELAY if queue else None,
                    return_when=asyncio.FIRST_COMPLETED)
                winners = [task for task in done
                           if not task.cancelled() and task.exception() is None]
                for task in done:
                    if task.cancelled() or task in winners:
                        continue
                    error = task.exception()
                    errors.append(error)
                    outcome = "timeout" if isinstance(error, asyncio.TimeoutError) \
                        else f"error:{type(error).__name__}"
                    audit["attempts"].append({
                        "address": task_addresses[task], "outcome": outcome})
                if winners:
                    winner = winners[0]
                    for extra in winners[1:]:
                        extra_writer = extra.result()[1]
                        extra_writer.close()
                        if hasattr(extra_writer, "wait_closed"):
                            with contextlib.suppress(Exception):
                                await extra_writer.wait_closed()
                        audit["attempts"].append({
                            "address": task_addresses[extra],
                            "outcome": "connected_loser_closed"})
                    canonical = _canonical_host(host)
                    self._remember_family(
                        canonical, port,
                        ipaddress.ip_address(task_addresses[winner]).version)
                    audit["winner"] = task_addresses[winner]
                    audit["attempts"].append({
                        "address": task_addresses[winner], "outcome": "winner"})
                    return winner.result()
        finally:
            for task in pending:
                task.cancel()
            late_results = await asyncio.gather(*pending, return_exceptions=True)
            for task, late in zip(pending, late_results):
                if isinstance(late, tuple) and len(late) == 2:
                    late_writer = late[1]
                    late_writer.close()
                    if hasattr(late_writer, "wait_closed"):
                        with contextlib.suppress(Exception):
                            await late_writer.wait_closed()
                    audit["attempts"].append({
                        "address": task_addresses[task],
                        "outcome": "late_socket_closed"})
                else:
                    audit["attempts"].append({
                        "address": task_addresses[task], "outcome": "cancelled"})
            audit["complete"] = True
        if errors:
            raise errors[-1]
        raise OSError("no vetted address connected")

    async def _forward_http(self, reader, writer, method, target, version, rest):
        if not target.lower().startswith("http://"):
            await self._reply(writer, 400, "Bad Request", "absolute http:// URL expected")
            return
        authority, _, path = target[len("http://"):].partition("/")
        host, port = _split_host_port(authority.rpartition("@")[2], 80)
        addresses = await self._connect_vetted(writer, host, port)
        if addresses is None:
            return
        headers = [line for line in rest.split("\r\n") if line]
        upgrade = any(line.lower().startswith("upgrade:") for line in headers)
        kept = [line for line in headers if line.split(":", 1)[0].strip().lower() not in _HOP_BY_HOP]
        # one request per connection: the next one may be for another host, and must be vetted
        kept.append("Connection: upgrade" if upgrade else "Connection: close")
        upstream = await self._open(addresses, port, host)
        try:
            head = f"{method} /{path} {version}\r\n" + "\r\n".join(kept) + "\r\n\r\n"
            upstream[1].write(head.encode("latin-1"))
            await upstream[1].drain()
            await self._pipe(reader, writer, *upstream)
        finally:
            with contextlib.suppress(Exception):
                upstream[1].close()

    async def _reply(self, writer, status, reason, body):
        data = body.encode()
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\n"
                     f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        with contextlib.suppress(Exception):
            await writer.drain()

    async def _pipe(self, client_reader, client_writer, up_reader, up_writer):
        async def copy(src, dst):
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    if dst.can_write_eof():
                        dst.write_eof()

        await asyncio.gather(copy(client_reader, up_writer), copy(up_reader, client_writer))
