import asyncio
import json

from hutch import devtools
from hutch.context import Context, NetworkEntry, _cookie_shape


class _Frame:
    def __init__(self, url, parent=None):
        self.url, self.parent_frame = url, parent


class _Request:
    def __init__(self, url, *, redirected_from=None, frame=None):
        self.url, self.redirected_from = url, redirected_from
        self.frame = frame or _Frame(url)


class _Response:
    from_service_worker = False

    def __init__(self, request, headers):
        self.request, self._headers = request, headers

    async def server_addr(self):
        return {"ipAddress": "93.184.215.14", "port": 443}

    async def security_details(self):
        return {"protocol": "TLS 1.3", "issuer": "DigiCert", "subjectName": "example.com", "validTo": 1800000000}

    async def headers_array(self):
        return self._headers


def test_set_cookie_keeps_name_and_attributes_never_the_value():
    shaped = _cookie_shape("sid=s3cr3t-token; Path=/; HttpOnly; Secure; SameSite=Lax")
    assert shaped == {"name": "sid", "attributes": ["Path=/", "HttpOnly", "Secure", "SameSite=Lax"]}
    assert "s3cr3t" not in json.dumps(shaped)


def test_enrich_records_where_an_answer_came_from():
    top = _Frame("https://example.com/")
    request = _Request("https://example.com/frame", redirected_from=_Request("https://example.com/old"),
                       frame=_Frame("https://example.com/frame", parent=top))
    response = _Response(request, [{"name": "Set-Cookie", "value": "a=1; Path=/"},
                                   {"name": "Content-Type", "value": "text/html"}])
    entry = NetworkEntry(seq=1, method="GET", url=request.url)
    asyncio.run(Context()._enrich(entry, response))
    assert entry.server == "93.184.215.14:443"
    assert entry.tls == {"protocol": "TLS 1.3", "issuer": "DigiCert", "subject": "example.com", "valid_to": 1800000000}
    assert entry.redirected_from == "https://example.com/old"
    assert entry.frame == "https://example.com/frame"
    assert entry.from_service_worker is False
    assert entry.set_cookies == [{"name": "a", "attributes": ["Path=/"]}]


def test_top_frame_requests_carry_no_frame():
    entry = NetworkEntry(seq=1, method="GET", url="http://example.com/")
    asyncio.run(Context()._enrich(entry, _Response(_Request("http://example.com/"), [])))
    assert entry.frame is None and entry.tls is None


class _Socket:
    url = "ws://127.0.0.2/ws"

    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


def test_websocket_frames_are_kept_per_socket():
    context, ws = Context(), _Socket()
    context._on_websocket(ws)
    ws.handlers["framesent"]("hello")
    ws.handlers["framereceived"](b"\x00\x01\x02")
    ws.handlers["framereceived"]("x" * 5000)
    ws.handlers["close"](ws)
    panel = devtools.websockets(context)
    sock = panel["sockets"][0]
    assert sock["url"] == ws.url and sock["sent"] == 1 and sock["received"] == 2 and sock["closed"]
    assert [(f["direction"], f["size"]) for f in sock["frames"]] == [("sent", 5), ("received", 3), ("received", 5000)]
    assert sock["frames"][1]["text"] is None and len(sock["frames"][2]["text"]) == 2048


def test_har_maps_phases_bodies_and_query():
    entry = NetworkEntry(seq=1, method="POST", url="https://example.com/api?q=1&x=",
                         request_headers={"content-type": "application/json"}, request_body='{"a":1}',
                         status=201, response_headers={"content-type": "application/json"},
                         response_body='{"ok":true}', size=11, timestamp=1795000000.0, server="93.184.215.14:443",
                         phases={"dns": 1.0, "connect": 20.0, "tls": 12.0, "wait": 40.0, "download": 3.0, "total": 64.0})
    data = devtools.har([entry], version="0.37.5")
    assert data["log"]["version"] == "1.2" and data["log"]["creator"] == {"name": "hutch", "version": "0.37.5"}
    har = data["log"]["entries"][0]
    assert har["time"] == 64.0 and har["serverIPAddress"] == "93.184.215.14"
    assert har["timings"] == {"blocked": -1, "dns": 1.0, "connect": 20.0, "ssl": 12.0, "send": 0, "wait": 40.0, "receive": 3.0}
    assert har["request"]["queryString"] == [{"name": "q", "value": "1"}, {"name": "x", "value": ""}]
    assert har["request"]["postData"] == {"mimeType": "application/json", "text": '{"a":1}'}
    assert har["response"]["status"] == 201 and har["response"]["content"]["text"] == '{"ok":true}'
    assert har["startedDateTime"].endswith("Z")


def test_har_without_phases_keeps_required_timings_non_negative():
    har = devtools.har_entry(NetworkEntry(seq=1, method="GET", url="http://x/", timing=12.34, timestamp=1.0))
    assert har["time"] == 12.3 and har["timings"]["wait"] == 0 and har["timings"]["receive"] == 0
    assert "serverIPAddress" not in har


_TREE = {"frame": {"id": "F1"}, "resources": [
    {"url": "https://a.test/early.js", "type": "Script", "contentSize": 14},
    {"url": "https://a.test/s.css", "type": "Stylesheet"}], "childFrames": []}


class _CDP:
    async def send(self, method, params=None):
        if method == "Page.getResourceTree":
            return {"frameTree": _TREE}
        if method == "Page.getResourceContent":
            assert params == {"frameId": "F1", "url": "https://a.test/early.js"}
            return {"content": "fetch('/api/x')", "base64Encoded": False}
        return {}

    async def detach(self):
        pass


class _Context:
    async def new_cdp_session(self, _page):
        return _CDP()


class _Page:
    context = _Context()

    async def evaluate(self, _expression, *args, **kw):
        return [10, 20]


def test_sources_lists_scripts_and_returns_captured_text():
    context = Context()
    for seq, (url, body) in enumerate((("https://a.test/app.js", "let a = 1"), ("https://a.test/big.js", None)), 1):
        context.network.append(NetworkEntry(seq=seq, method="GET", url=url, resource_type="script",
                                            status=200, response_body=body, size=9))
    context.network.append(NetworkEntry(seq=3, method="GET", url="https://a.test/app.js", resource_type="script",
                                        status=0))
    listing = asyncio.run(devtools.sources(_Page(), context))
    assert [(s["url"], s["captured"], s.get("cached", False)) for s in listing["external"]] == [
        ("https://a.test/app.js", True, False), ("https://a.test/big.js", False, False),
        ("https://a.test/early.js", False, True)]
    assert listing["inline"] == {"count": 2, "bytes": 30}
    one = asyncio.run(devtools.sources(_Page(), context, url="https://a.test/app.js", limit=5))
    assert one["text"] == "let a" and one["truncated"] is True
    missing = asyncio.run(devtools.sources(_Page(), context, url="https://a.test/big.js"))
    assert missing["captured"] is False and missing["status"] == 200
    early = asyncio.run(devtools.sources(_Page(), context, url="https://a.test/early.js"))
    assert early["cached"] is True and early["text"] == "fetch('/api/x')"


class _RoutesPage(_Page):
    url = "https://app.a.test/home"

    async def evaluate(self, _expression, *args, **kw):
        return ['window.cfg = {api: "https://api.a.test/v2/", sentry: "https://o1.ingest.sentry.io/api/9/"}']


def test_routes_lists_what_scripts_name_and_marks_what_ran():
    bundle = ("fetch('/api/x'); fetch(`/api/users/${id}/orders?page=1`); get('/api/admin/flags');"
              "const logo = '/img/logo.svg'; const re = '/\\\\d+/'; post(\"/internal/\");"
              'gql`mutation DeleteProject($id: ID!) { deleteProject(id: $id) }`;'
              '{"kind":"OperationDefinition","operation":"query","name":{"kind":"Name","value":"Viewer"}}'
              "\n//# sourceMappingURL=app.js.map")
    context = Context()
    context.network.append(NetworkEntry(seq=1, method="GET", url="https://app.a.test/static/app.js",
                                        resource_type="script", status=200, response_body=bundle))
    for seq, url in enumerate(("https://app.a.test/api/users/7/orders", "https://app.a.test/internal/ping"), 2):
        context.network.append(NetworkEntry(seq=seq, method="GET", url=url, resource_type="fetch", status=200))
    found = asyncio.run(devtools.routes(_RoutesPage(), context))
    ran = {r["path"]: r["requested"] for r in found["routes"]}
    assert ran == {"/api/x": False, "/api/users/{}/orders": True, "/api/admin/flags": False,
                   "/internal/": True, "/v2/": False}, ran
    assert [r["path"] for r in found["routes"]][:3] == ["/api/admin/flags", "/api/x", "/v2/"]
    assert found["urls"] == ["https://api.a.test/v2/"] and found["hosts"] == ["o1.ingest.sentry.io"]
    assert found["graphql"] == {"query": ["Viewer"], "mutation": ["DeleteProject"]}
    assert found["sourcemaps"] == [{"script": "https://app.a.test/static/app.js",
                                    "map": "https://app.a.test/static/app.js.map"}]
    assert found["scripts"] == 3


def test_routes_reads_source_maps_on_the_page_host_only():
    import base64 as b64

    inline_map = json.dumps({"sources": ["src/boot.ts"], "sourcesContent": ["fetch('/api/boot/config')"]})
    fetched = []

    class Page(_Page):
        url = "https://app.a.test/home"

        async def evaluate(self, expression, arg=None, **kw):
            if expression == devtools._FETCH_TEXT:
                fetched.append(arg[0])
                return {"status": 200, "text": json.dumps({
                    "sources": ["webpack:///src/admin/Flags.tsx", "webpack:///node_modules/react/index.js"],
                    "sourcesContent": ["api.delete(`/api/admin/flags/${id}`)", "fetch('/api/react')"]})}
            return ["boot()\n//# sourceMappingURL=data:application/json;base64,"
                    + b64.b64encode(inline_map.encode()).decode()]

    context = Context()
    for seq, url in enumerate(("https://app.a.test/static/app.js", "https://cdn.other.test/lib.js"), 1):
        context.network.append(NetworkEntry(seq=seq, method="GET", url=url, resource_type="script", status=200,
                                            response_body="x()\n//# sourceMappingURL=" + url.rsplit("/", 1)[1] + ".map"))
    found = asyncio.run(devtools.routes(Page(), context, maps=True))
    assert fetched == ["https://app.a.test/static/app.js.map"]
    assert found["original_files"] == ["src/boot.ts", "webpack:///src/admin/Flags.tsx"]
    ran = {r["path"]: r for r in found["routes"]}
    assert set(ran) == {"/api/admin/flags/{}", "/api/boot/config", "/api/x"}, ran
    assert ran["/api/admin/flags/{}"]["in"] == ["https://app.a.test/static/app.js.map!webpack:///src/admin/Flags.tsx"]
    assert found["map_errors"] == {}
    plain = asyncio.run(devtools.routes(Page(), context))
    assert "original_files" not in plain and len(fetched) == 1
    assert {m["map"] for m in plain["sourcemaps"]} == {
        "https://app.a.test/static/app.js.map", "https://cdn.other.test/lib.js.map", "inline"}


def test_routes_skips_literals_no_url_parser_accepts():
    bundle = ('const u = "http://[" + host + "]"; const w = "//[locale]/x"; const v = "https://[id]/a";'
              "fetch('/api/ok')\n//# sourceMappingURL=//[bad")
    context = Context()
    context.network.append(NetworkEntry(seq=1, method="GET", url="https://app.a.test/static/app.js",
                                        resource_type="script", status=200, response_body=bundle,
                                        response_headers={"sourcemap": "http://[x"}))
    found = asyncio.run(devtools.routes(_RoutesPage(), context))
    assert "/api/ok" in {r["path"] for r in found["routes"]}
    assert found["sourcemaps"] == []
