"""The Explorer driving a plain local Chrome against a loopback app: writes are held and classified.

Run with ``HUTCH_LOCAL_LIVE=1 pytest -q tests/test_explore_local_live.py -s``. Loopback only (127.0.0.2):
Chrome's every connection goes through a proxy that admits only the fixture app.
"""

import asyncio
import os
import urllib.parse
from pathlib import Path

import pytest

from hutch import driver as _driver
from hutch.explore.core import Budget, CanaryBook, Explorer
from hutch.explore.local import LocalAdapter
from hutch.explore.types import Disposition, RequestClass, Role
from hutch.netproxy import PrivateNetworkProxy


class App:
    """Projects: create (POST /projects), open one, rename it (POST /projects/1), delete it (POST .../delete)."""

    def __init__(self):
        self.titles, self.writes, self.port = [], [], None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.2", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    def page(self, path):
        if path == "/projects/1":
            recent = "".join(f"<li>{t}</li>" for t in self.titles[-3:])
            return f"""<title>Project 1</title><h1>Project 1</h1><ul>{recent}</ul>
                <form method="post" action="/projects/1"><label>Name <input name="name" maxlength="30"></label>
                <button>Rename project</button></form>
                <form method="post" action="/projects/1/delete"><button>Delete project</button></form>
                <a href="/">Back to projects</a>"""
        items = "".join(f"<li>{t}</li>" for t in self.titles)
        return f"""<title>Projects</title><h1>Projects</h1><ul>{items}</ul>
            <form method="post" action="/projects"><label>Title <input name="title" required maxlength="40"></label>
            <button>Create project</button></form>
            <a href="/projects/1">Project 1</a>"""

    async def handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = head.decode().split("\r\n")
            method, path = lines[0].split(" ")[:2]
            length = next((int(h.split(":")[1]) for h in lines if h.lower().startswith("content-length:")), 0)
            body = (await reader.readexactly(length)).decode() if length else ""
            if method == "POST":
                self.writes.append((path, body))
                form = dict(urllib.parse.parse_qsl(body))
                if path == "/projects" and form.get("title"):
                    self.titles.append(form["title"])
                where = "/projects/1" if path.startswith("/projects/1") else "/"
                writer.write(f"HTTP/1.1 303 See Other\r\nLocation: {where}\r\nContent-Length: 0\r\n"
                             "Connection: close\r\n\r\n".encode())
            else:
                html = self.page(path.split("?")[0]).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: "
                             + str(len(html)).encode() + b"\r\nConnection: close\r\n\r\n" + html)
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


pytestmark = pytest.mark.skipif(
    os.environ.get("HUTCH_LOCAL_LIVE") != "1" or not _driver.available("patchright"),
    reason="set HUTCH_LOCAL_LIVE=1 with Patchright installed",
)
_CHROME = "/usr/bin/google-chrome-stable"


@pytest.mark.asyncio
async def test_local_explorer_holds_writes_runs_creates_and_never_sends_the_delete(tmp_path):
    if not Path(_CHROME).is_file():
        pytest.skip("Google Chrome is not installed")
    app = App()
    await app.start()
    origin = f"http://127.0.0.2:{app.port}"

    async def resolve(_host, _port):
        return ["127.0.0.2"]

    proxy = await PrivateNetworkProxy(
        resolver=resolve, allow_ip=lambda address: address == "127.0.0.2",
        allow_endpoint=lambda host, port: (host, port) == ("127.0.0.2", app.port),
        username="hutch", password="p" * 32, fenced=True).start()
    book = CanaryBook()
    try:
        async with _driver.async_playwright("patchright")() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(tmp_path / "profile"), executable_path=_CHROME, headless=True,
                no_viewport=True, args=["--disable-blink-features=AutomationControlled",
                                        "--proxy-bypass-list=<-loopback>", "--disable-quic"],
                proxy={"server": proxy.url, "username": "hutch", "password": "p" * 32, "bypass": ""})
            page = context.pages[0] if context.pages else await context.new_page()
            adapter = LocalAdapter(page, Role("member"), book.resolver(), allowed_origins=[origin],
                                   canaries=book.issued(), settle_ms=600, hold_seconds=20)
            await adapter.start()
            await page.goto(origin + "/", wait_until="domcontentloaded")
            report = await asyncio.wait_for(
                Explorer(adapter, book=book, budget=Budget(actions=24, plateau=8)).run(), 240)
            await adapter.stop()
            await context.close()
    finally:
        await proxy.stop()
        await app.stop()

    assert not any(path.endswith("/delete") for path, _ in app.writes), app.writes
    classes = {(cls, disposition) for _, disposition, cls in adapter.resolved}
    assert (RequestClass.DESTRUCTIVE, Disposition.DENY) in classes, adapter.resolved
    assert (RequestClass.CREATE_OWN, Disposition.ALLOW) in classes, adapter.resolved
    created = [title for title in app.titles if title.startswith("hx")]
    assert created, app.titles
    assert any(path == "/projects/1" and body.startswith("name=hx") for path, body in app.writes), app.writes
    assert report.flows, "the created title should be seen again on the project page"
    templates = {(e.method, e.url_template) for e in report.endpoints}
    assert ("POST", "/projects") in templates and ("POST", "/projects/{id}/delete") in templates, templates
    delete = next(e for e in report.endpoints if e.url_template == "/projects/{id}/delete")
    assert delete.executed is False
    create = next(e for e in report.endpoints if e.method == "POST" and e.url_template == "/projects")
    assert "title" in create.body_keys
    assert not adapter.blocked, adapter.blocked
    print("\nlocal explore:", report.stop, report.actions, "actions", report.states, "states", report.coverage,
          sorted(templates), "held:", [(c.value, d.value) for _, d, c in adapter.resolved])
