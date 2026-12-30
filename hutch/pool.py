import asyncio
import logging
import os
import shutil
from urllib.parse import urlparse

from . import browser as _browser
from . import driver as _driver
from .caido import CaidoClient, CaidoConfig
from .differ import diff_responses
from .errors import NotFound, NotReady, UsageError
from .session import ProxyConfig, Session

_log = logging.getLogger(__name__)


def default_base_dir():
    """Where profiles are kept when nobody says."""
    return os.environ.get("HUTCH_BASE_DIR") or os.path.expanduser("~/.hutch/profiles")


class Pool:

    def __init__(self, base_dir=None, max_sessions=5):
        if _browser.is_wsl():
            base_dir = base_dir or os.environ.get("HUTCH_BASE_DIR")
            if not base_dir:
                raise _browser.UnsupportedLocation("WSL requires an explicit Linux base_dir or HUTCH_BASE_DIR")
            _browser.wsl_path(base_dir)
        self.base_dir = base_dir or default_base_dir()
        self.max_sessions = max_sessions
        self._sessions = {}
        self._launching = set()
        self._draining = set()
        self._cleanup_failed = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._starts = {}
        self._stopping = None
        self._playwright = None
        self._drivers = {}  # other drivers (patchright), started when a session first needs one
        self.caido = None

        os.makedirs(self.base_dir, exist_ok=True)

    def _accepting(self):
        if self._stopping and not self._stopping.done():
            raise NotReady("pool is stopping")

    async def start(self):
        """Concurrent callers share one startup and wait until discovery completes."""
        self._accepting()
        await self._ready("playwright")

    async def _start_driver(self, name):
        driver = await _driver.async_playwright(name)().start()
        if name == "playwright":
            try:
                self.discover()
            except BaseException:
                await driver.stop()
                raise
            self._playwright = driver
        else:
            self._drivers[name] = driver
        return driver

    async def _ready(self, name):
        task = self._starts.get(name)
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = self._starts[name] = asyncio.create_task(self._start_driver(name))
        return await asyncio.shield(task)

    async def _driver_for(self, session):
        """The started driver this session attaches with."""
        if not self._playwright:
            raise RuntimeError("pool not started")
        return await self._ready(session.driver)

    async def stop(self, *, keep_windows=False):
        """Drain accepted launches, then shut down once. The first caller chooses keep_windows."""
        if self._stopping and self._stopping.done() and not self._starts and not self.caido:
            return self._stopping.result()
        if not self._stopping or self._stopping.done():
            self._stopping = asyncio.create_task(self._stop(keep_windows))
        await asyncio.shield(self._stopping)

    async def _stop(self, keep_windows):
        await self._idle.wait()
        # A cancelled caller may have left a driver starting in the background.
        await asyncio.gather(*self._starts.values(), return_exceptions=True)
        for s in list(self._sessions.values()):
            if keep_windows and s.is_alive and not s.headless and s.launcher == "native" and s._owned:
                await s.detach()
            else:
                await s.close()
        if self.caido:
            await self.caido.close()
            self.caido = None
        for other in self._drivers.values():
            await other.stop()
        self._drivers = {}
        if self._playwright:
            await self._playwright.stop()
        self._playwright = None
        self._starts.clear()
        if self._cleanup_failed:
            self._cleanup_failed = False
            raise NotReady("an interrupted launch did not close cleanly. Check browser status before removing profiles")

    async def __aenter__(self):
        try:
            await self.start()
        except asyncio.CancelledError:
            # __aexit__ will not run if entry itself was cancelled.
            await self.stop()
            raise
        return self

    async def __aexit__(self, *exc):
        await self.stop()

    def discover(self):
        """Take in the profiles that are on disk and not known yet."""
        if not os.path.isdir(self.base_dir):
            return
        for name in os.listdir(self.base_dir):
            profile_dir = os.path.join(self.base_dir, name)
            if not os.path.isdir(profile_dir):
                continue
            if name in self._sessions or name in self._launching:
                continue
            try:
                session = Session.from_profile_dir(profile_dir)
            except Exception:
                _log.warning("skipping corrupted profile: %s", profile_dir)
                continue
            if session:
                self._sessions[session.name] = session

    async def _launch(self, session):
        self._accepting()
        if session.name in self._launching:
            raise NotReady("session is already starting")
        alive = sum(s.is_alive for n, s in self._sessions.items() if n not in self._launching)
        if alive + len(self._launching) >= self.max_sessions:
            raise NotReady(f"{self.max_sessions} sessions are open already, which is the most; close one first")
        self._idle.clear()
        self._launching.add(session.name)
        try:
            driver = await self._driver_for(session)
            task = asyncio.create_task(session.launch(driver))
        except BaseException:
            self._release(session.name)
            raise
        try:
            await asyncio.shield(task)
        except BaseException as exc:
            # Browser creation can still be running in a worker thread. Hold
            # the slot and driver until the unpublished session is closed.
            cleanup = asyncio.create_task(self._discard(task, session))
            self._draining.add(cleanup)
            cleanup.add_done_callback(self._draining.discard)
            if not isinstance(exc, asyncio.CancelledError):
                await asyncio.shield(cleanup)
            raise
        self._release(session.name)

    async def _discard(self, task, session):
        try:
            await asyncio.gather(task, return_exceptions=True)
            result, = await asyncio.gather(session.close(), return_exceptions=True)
            if isinstance(result, BaseException):
                self._cleanup_failed = True
        finally:
            self._release(session.name)

    def _release(self, name):
        self._launching.remove(name)
        if not self._launching:
            self._idle.set()

    async def create(self, name, *, proxy=None, headless=False, ignore_https_errors=False,
                     launch=True, tags=None, caido=False, browser=None, endpoint=None,
                     strict_proxy=True, require_proxy=False, block_private=False, driver="patchright",
                     humanize=False, nav_timeout=None, restore=False, observe_responses=None,
                     effects="standard", auto_clear=False, chrome_args=None, private=False):
        self._accepting()
        if name in self._sessions or name in self._launching:
            raise UsageError(f"session '{name}' already exists")

        if caido:
            port = caido if isinstance(caido, int) else 8080
            proxy = ProxyConfig(server=f"http://127.0.0.1:{port}")
            ignore_https_errors = True
        elif isinstance(proxy, str):
            proxy = ProxyConfig(server=proxy)

        session = Session(
            name=name,
            profile_dir=os.path.join(self.base_dir, name),
            proxy=proxy,
            headless=headless,
            ignore_https_errors=ignore_https_errors,
            tags=tags,
            browser=browser,
            endpoint=endpoint,
            strict_proxy=strict_proxy,
            require_proxy=require_proxy,
            block_private=block_private,
            driver=driver,
            humanize=humanize,
            nav_timeout=nav_timeout,
            restore=restore,
            observe_responses=observe_responses,
            effects=effects,
            auto_clear=auto_clear,
            chrome_args=chrome_args,
            private=private,
        )

        if launch:
            await self._launch(session)

        self._sessions[name] = session
        return session

    async def get(self, name, *, launch=False, headless=None, private=None):
        """A stopped profile starts in the mode asked for, else the one it was saved with; a running browser keeps its
        mode, so asking for a private one is refused while an open one runs."""
        session = self._sessions.get(name)
        if not session:
            raise NotFound(f"no session named '{name}'")
        if launch:
            self._accepting()
            if name in self._launching:
                raise NotReady("session is already starting")
        if launch and not session.is_alive:
            running = _browser.status(session.profile_dir) if session.launcher == "native" else None
            if session.launcher == "native" and not running:
                session.headless = session.headless if headless is None else headless
                session.private = session.private if private is None else private
            elif private and not (running and running["owner"]):
                raise NotReady(f"the browser of session '{name}' already runs with an open control port; end it first "
                               f"with: hutch stop {name}")
            await self._launch(session)
        return session

    async def launch(self, name):
        return await self.get(name, launch=True)

    async def attach(self, name, target):
        """Register and connect to a browser hutch did not start (chrome|brave|edge|port|url)."""
        if name in self._sessions:
            session = self._sessions[name]
            if session.endpoint != str(target):
                raise UsageError(f"session '{name}' already exists")
            return await self.get(name, launch=True)
        return await self.create(name, endpoint=str(target))

    def clone(self, src, dst):
        self._accepting()
        if src in self._launching or dst in self._launching:
            raise NotReady("session is already starting")
        source = self._sessions.get(src)
        if not source:
            raise NotFound(f"no session named '{src}'")
        if dst in self._sessions:
            raise ValueError(f"session '{dst}' already exists")
        if source.is_alive:
            raise RuntimeError(f"close '{src}' before cloning it")
        dst_dir = os.path.join(self.base_dir, dst)
        _browser.clone_profile(source.profile_dir, dst_dir)
        session = Session.from_profile_dir(dst_dir)
        session.name = dst
        session._save_meta()
        self._sessions[dst] = session
        return session

    async def close(self, name):
        session = self._sessions.get(name)
        if session:
            await session.close()

    async def destroy(self, name):
        if name in self._launching:
            raise NotReady("session is already starting")
        session = self._sessions.pop(name, None)
        if not session:
            raise NotFound(f"no session named '{name}'")
        await session.close()
        if session.launcher != "external" and _browser.status(session.profile_dir):
            await _browser.stop(session.profile_dir)
        if os.path.isdir(session.profile_dir):
            shutil.rmtree(session.profile_dir)

    async def parallel(self, names, action):
        sessions = [await self.get(n, launch=True) for n in names]
        tasks = [asyncio.create_task(action(s)) for s in sessions]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return dict(zip(names, results))

    async def parallel_goto(self, names, url, *, wait_until="load"):
        async def go(s):
            return await s.goto(url, wait_until=wait_until)
        return await self.parallel(names, go)

    async def compare(self, names, url, *, wait_until="load"):
        results = await self.parallel_goto(names, url, wait_until=wait_until)
        comparison = {}
        for name, state in results.items():
            if isinstance(state, Exception):
                comparison[name] = {"error": str(state)}
                continue
            s = self._sessions[name]
            network = []
            if s.context:
                network = [
                    {"url": e.url, "status": e.status, "method": e.method}
                    for e in s.context.network.all()
                    if e.url and url in e.url
                ]
            comparison[name] = {
                "url": state.get("url", ""),
                "title": state.get("title", ""),
                "network": network,
            }
        return comparison

    async def diff_responses(self, name_a, name_b, *,
                              url_pattern=None, ignore_noise=True):
        sa = await self.get(name_a)
        sb = await self.get(name_b)
        if not sa.context or not sb.context:
            raise RuntimeError("both sessions need context capture enabled")
        entries_a = sa.context.network.all()
        entries_b = sb.context.network.all()
        return diff_responses(
            entries_a, entries_b, name_a, name_b,
            url_pattern=url_pattern, ignore_noise=ignore_noise, noise=sa.noise)

    async def authz(self, owner, identities, request, *, anonymous=True, unsafe=False, noise=None):
        """Replay owner's request as each identity and as nobody; see hutch.authz.replay."""
        from . import authz
        return await authz.replay(self, owner, identities, request, anonymous=anonymous, unsafe=unsafe,
                                  noise=noise)

    async def authz_scan(self, owner, identities, **kw):
        from . import authz
        return await authz.scan(self, owner, identities, **kw)

    def list(self, *, alive_only=False, tag=None):
        sessions = list(self._sessions.values())
        if alive_only:
            sessions = [s for s in sessions if s.is_alive]
        if tag:
            k, v = tag
            sessions = [s for s in sessions if s.tags.get(k) == v]
        return sessions

    def status(self):
        return {
            "base_dir": self.base_dir,
            "max_sessions": self.max_sessions,
            "total": len(self._sessions),
            "alive": sum(1 for s in self._sessions.values() if s.is_alive),
            "sessions": [s.status() for s in self._sessions.values()],
        }

    async def setup_caido(self, *, url=None, token=None, project=None,
                          scope_name=None, allowlist=None, denylist=None,
                          port=8080):
        config = CaidoConfig(
            url=url or f"http://127.0.0.1:{port}",
            token=token,
        )
        self.caido = CaidoClient(config)
        await self.caido.connect()
        result = {"connected": True, "proxy": config.url}
        if project:
            p = await self.caido.ensure_project(project)
            result["project"] = p
        if scope_name and allowlist:
            s = await self.caido.ensure_scope(scope_name, allowlist, denylist)
            result["scope"] = s
        return result

    async def caido_create_session(self, name, *, headless=False, tags=None, **kw):
        if not self.caido:
            raise RuntimeError("call setup_caido() first")
        port = urlparse(self.caido.config.url).port or 8080
        return await self.create(name, caido=port, headless=headless, tags=tags, **kw)

    def __contains__(self, name):
        return name in self._sessions

    def __len__(self):
        return len(self._sessions)

    def __repr__(self):
        alive = sum(1 for s in self._sessions.values() if s.is_alive)
        return f"<Pool {alive}/{len(self._sessions)} alive base={self.base_dir}>"
