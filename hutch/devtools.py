"""DevTools panels for agents, read from what Chrome already knows.

Nothing here touches the page's JavaScript world: network data comes from the requests Hutch already
watches, and every read of the page runs in Patchright's isolated world, which the page cannot see.
"""

import base64
import contextlib
import datetime
import json
import os
import re
from dataclasses import asdict
from urllib.parse import parse_qsl, urljoin, urlsplit

PANELS = ("elements", "sources", "routes", "application", "performance", "websockets", "har")
STYLE = ("display", "visibility", "opacity", "position", "z-index", "pointer-events", "color",
         "background-color", "font-size")
HTML_MAX = 4096
SOURCE_MAX = 200_000

_INSPECT = """(el, props) => {
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el), html = el.outerHTML;
    return {tag: el.tagName.toLowerCase(),
            attributes: Object.fromEntries(Array.from(el.attributes).map(a => [a.name, a.value])),
            box: {x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height)},
            style: Object.fromEntries(props.map(p => [p, cs.getPropertyValue(p)])),
            html: html.slice(0, HTML_MAX), html_length: html.length,
            text: (el.innerText || '').trim().slice(0, 300)};
}""".replace("HTML_MAX", str(HTML_MAX))

_INLINE = """() => Array.from(document.scripts).filter(s => !s.src).map(s => (s.textContent || '').length)"""
_INLINE_TEXT = """() => Array.from(document.scripts).filter(s => !s.src).map(s => s.textContent || '')"""

_LITERAL = re.compile(r"""(["'`])((?:https?:)?/[^"'`\s<>]{1,300}?)\1""")
_STATIC = re.compile(r"\.(?:m?js|css|png|jpe?g|gif|svg|ico|webp|avif|woff2?|ttf|otf|eot|map|mp[34]|webm|wasm)(?:[?#]|$)",
                     re.IGNORECASE)
_GQL_TEXT = re.compile(r"\b(query|mutation|subscription)\s+([A-Za-z_]\w*)\s*[({]")
_GQL_AST = re.compile(r'"?operation"?\s*:\s*"(query|mutation|subscription)"\s*,\s*"?name"?\s*:\s*\{\s*"?kind"?\s*:'
                      r'\s*"Name"\s*,\s*"?value"?\s*:\s*"(\w+)"')
_SOURCE_MAP = re.compile(r"[#@]\s*sourceMappingURL=([^\s'\"*]+)")
SCRIPTS_MAX = 80
MAPS_MAX = 20
MAP_MAX = 30_000_000
_FETCH_TEXT = """async ([url, max]) => {
    try {
        const r = await fetch(url, {credentials: 'include', redirect: 'manual'});
        if (r.type === 'opaqueredirect') return {error: 'the map redirects elsewhere; not followed'};
        if (!r.ok) return {status: r.status};
        const text = await r.text();
        return {status: r.status, text: text.length > max ? null : text, size: text.length};
    } catch (e) { return {error: String(e)}; }
}"""

_APPLICATION = """async () => {
    const out = {};
    const dump = store => { const o = {}; for (let i = 0; i < store.length; i++) { const k = store.key(i); o[k] = store.getItem(k); } return o; };
    try { out.localStorage = dump(localStorage); } catch (e) { out.localStorage = {error: String(e)}; }
    try { out.sessionStorage = dump(sessionStorage); } catch (e) { out.sessionStorage = {error: String(e)}; }
    try { out.indexedDB = (await indexedDB.databases()).map(d => ({name: d.name, version: d.version})); }
    catch (e) { out.indexedDB = {error: String(e)}; }
    try { out.cacheStorage = await caches.keys(); } catch (e) { out.cacheStorage = {error: String(e)}; }
    try {
        out.serviceWorkers = (await navigator.serviceWorker.getRegistrations()).map(r =>
            ({scope: r.scope, script: (r.active || r.waiting || r.installing || {}).scriptURL || null}));
    } catch (e) { out.serviceWorkers = {error: String(e)}; }
    return out;
}"""

_PERFORMANCE = """async () => {
    const nav = performance.getEntriesByType('navigation')[0];
    const keys = ['type', 'nextHopProtocol', 'domainLookupStart', 'domainLookupEnd', 'connectStart',
                  'secureConnectionStart', 'connectEnd', 'requestStart', 'responseStart', 'responseEnd',
                  'domInteractive', 'domContentLoadedEventEnd', 'loadEventEnd', 'transferSize', 'encodedBodySize',
                  'decodedBodySize'];
    const navigation = nav ? Object.fromEntries(keys.map(k => [k, typeof nav[k] === 'number' ? Math.round(nav[k]) : nav[k]])) : null;
    const paint = Object.fromEntries(performance.getEntriesByType('paint').map(p => [p.name, Math.round(p.startTime)]));
    const lcp = await new Promise(done => {
        try {
            const seen = [];
            const ob = new PerformanceObserver(list => seen.push(...list.getEntries()));
            ob.observe({type: 'largest-contentful-paint', buffered: true});
            setTimeout(() => { ob.disconnect(); done(seen.length ? Math.round(seen[seen.length - 1].startTime) : null); }, 50);
        } catch (e) { done(null); }
    });
    if (lcp !== null) paint['largest-contentful-paint'] = lcp;
    const resources = {};
    for (const r of performance.getEntriesByType('resource')) {
        const t = resources[r.initiatorType] = resources[r.initiatorType] || {count: 0, transfer: 0, decoded: 0, slowest: 0};
        t.count++; t.transfer += r.transferSize || 0; t.decoded += r.decodedBodySize || 0;
        t.slowest = Math.max(t.slowest, Math.round(r.duration));
    }
    return {navigation, paint, resources};
}"""


async def elements(page, selector):
    """One element as the Elements panel shows it: tag, attributes, box, key computed styles, its HTML."""
    found = page.locator(selector)
    count = await found.count()
    if not count:
        return {"selector": selector, "error": "no element matches"}
    return {**await found.first.evaluate(_INSPECT, list(STYLE), timeout=10000), "matches": count}


async def _cached_scripts(page, url=None):
    """Scripts in the frames' resource trees, the list DevTools shows for files loaded before it opened.

    Without url, (url, size) for each; with url, that script's text from the browser's cache, or None.
    """
    cdp = await page.context.new_cdp_session(page)
    try:
        await cdp.send("Page.enable")
        stack, scripts = [(await cdp.send("Page.getResourceTree"))["frameTree"]], []
        while stack:
            node = stack.pop()
            stack.extend(node.get("childFrames") or [])
            scripts += [(node["frame"]["id"], r) for r in node.get("resources") or [] if r.get("type") == "Script"]
        if url is None:
            return [(r["url"], r.get("contentSize")) for _, r in scripts]
        frame = next((f for f, r in scripts if r["url"] == url), None)
        if frame is None:
            return None
        body = await cdp.send("Page.getResourceContent", {"frameId": frame, "url": url})
        if body.get("base64Encoded"):
            return base64.b64decode(body["content"]).decode("utf-8", "replace")
        return body["content"]
    finally:
        with contextlib.suppress(Exception):
            await cdp.detach()


async def sources(page, context, *, url=None, limit=SOURCE_MAX):
    """Scripts the page loaded, or the text of one: from the captured response, else from the browser cache."""
    entries = context.network.all() if context else []
    if url:
        hit = next((e for e in reversed(entries) if e.url == url and e.response_body is not None), None)
        if hit is None:
            hit = next((e for e in reversed(entries) if e.url == url), None)
            text = await _cached_scripts(page, url)
            if text is not None:
                return {"url": url, "captured": False, "cached": True, "status": hit.status if hit else None,
                        "size": len(text), "text": text[:limit], "truncated": len(text) > limit}
            reason = "not captured and not in the page's resource tree"
            return {"url": url, "captured": False, "status": hit.status if hit else None, "error": reason}
        body = hit.response_body
        return {"url": url, "captured": True, "status": hit.status, "size": hit.size,
                "text": body[:limit], "truncated": len(body) > limit}
    latest = {}
    for e in entries:
        if e.resource_type != "script":
            continue
        kept = latest.get(e.url)
        if kept and (kept["captured"] or kept["status"]) and not (e.response_body is not None or e.status):
            continue
        latest[e.url] = {"url": e.url, "status": e.status, "size": e.size,
                         "captured": e.response_body is not None, "frame": e.frame}
    for script, size in await _cached_scripts(page):
        latest.setdefault(script, {"url": script, "status": None, "size": size, "captured": False, "cached": True,
                                   "frame": None})
    inline = await page.evaluate(_INLINE)
    return {"external": list(latest.values()), "inline": {"count": len(inline), "bytes": sum(inline)}}


def _site(host):
    return ".".join(host.split(".")[-2:])


def _join(base, ref):
    """urljoin, or None for a reference no URL parser accepts (a bundle's "http://[" + host + "]")."""
    try:
        return urljoin(base, ref)
    except ValueError:
        return None


def _template(path):
    return re.sub(r"\$\{[^}]*\}", "{}", path.split("?", 1)[0].split("#", 1)[0])


def _requested(template, paths):
    if template.endswith("/") and template != "/":
        return any(p.startswith(template) for p in paths)
    pattern = re.compile("^" + re.escape(template).replace(r"\{\}", "[^/]+") + "/?$")
    return any(pattern.match(p) for p in paths)


async def _read_map(page, ref, script_text):
    """A source map's JSON, from a data: URI in the script or fetched through the page like DevTools does."""
    if ref == "inline":
        match = re.search(r"sourceMappingURL=data:[^,]*?(;base64)?,([^\s'\"*]+)", script_text or "")
        if not match:
            return None, "no inline map"
        raw = match.group(2)
        text = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace") if match.group(1) else raw
    else:
        got = await page.evaluate(_FETCH_TEXT, [ref, MAP_MAX])
        if not got.get("text"):
            return None, got.get("error") or (f"status {got['status']}" if got.get("status", 200) != 200
                                               else f"larger than {MAP_MAX} bytes")
        text = got["text"]
    try:
        data = json.loads(text)
    except ValueError:
        return None, "not JSON"
    return (data, None) if isinstance(data, dict) else (None, "not a source map")


async def routes(page, context, *, limit=500, maps=False, hosts=()):
    """Endpoints the page's scripts name, whether or not the app has called them yet.

    Path and URL literals, GraphQL operations and source maps, read from captured script text, the browser
    cache and inline scripts. Each route is marked with whether the browser has requested it; unrequested ones
    come first. With ``maps``, source maps on the page's host (or one in ``hosts``) are read too, the way
    DevTools fetches them, and the original sources they carry are searched the same way.
    """
    host = urlsplit(page.url).hostname or ""
    entries = context.network.all() if context else []
    texts = {e.url: e.response_body for e in entries if e.resource_type == "script" and e.response_body is not None}
    for url, _ in (await _cached_scripts(page))[:SCRIPTS_MAX]:
        if url not in texts and len(texts) < SCRIPTS_MAX and (text := await _cached_scripts(page, url)) is not None:
            texts[url] = text
    for i, text in enumerate(await page.evaluate(_INLINE_TEXT)):
        texts[f"{page.url}#inline-{i + 1}"] = text
    found_maps = {}
    for e in entries:
        headers = e.response_headers or {}
        if e.resource_type == "script" and (header := headers.get("sourcemap") or headers.get("x-sourcemap")) \
                and (ref := _join(e.url, header)):
            found_maps[e.url, ref] = None
    for script, text in texts.items():
        for match in _SOURCE_MAP.finditer(text):
            target = match.group(1)
            if ref := "inline" if target.startswith("data:") else _join(script, target):
                found_maps[script, ref] = None
    sourcemaps = [{"script": script, "map": ref} for script, ref in found_maps]
    scripts, files, map_errors = len(texts), set(), {}
    if maps:
        allowed = {host, *hosts}
        readable = [m for m in sourcemaps if m["map"] == "inline" or urlsplit(m["map"]).hostname in allowed]
        for m in readable[:MAPS_MAX]:
            key = m["map"] if m["map"] != "inline" else f"{m['script']} (inline)"
            data, error = await _read_map(page, m["map"], texts.get(m["script"]))
            if error:
                map_errors[key] = error
                continue
            sources, contents = data.get("sources") or [], data.get("sourcesContent") or []
            for i, name in enumerate(sources):
                if not isinstance(name, str) or "node_modules" in name:
                    continue
                files.add(name)
                if i < len(contents) and isinstance(contents[i], str):
                    texts[f"{key}!{name}"] = contents[i]
    found, urls, others, gql = {}, set(), set(), {"query": set(), "mutation": set(), "subscription": set()}
    for script, text in texts.items():
        for kind, name in (*_GQL_TEXT.findall(text), *_GQL_AST.findall(text)):
            gql[kind].add(name)
        for _, literal in _LITERAL.findall(text):
            if _STATIC.search(literal) or "\\" in literal or not re.search(r"[A-Za-z]", literal):
                continue
            if literal.startswith(("http", "//")):
                try:
                    parts = urlsplit(literal if literal.startswith("http") else "https:" + literal)
                except ValueError:
                    continue
                if not parts.hostname or "." not in parts.hostname:
                    continue
                if _site(parts.hostname) != _site(host):
                    others.add(parts.hostname)
                    continue
                urls.add(f"{parts.scheme}://{parts.netloc}{_template(parts.path) or '/'}")
                literal = parts.path
            if literal and literal != "/":
                found.setdefault(_template(literal), set()).add(script)
    paths = {urlsplit(e.url).path for e in entries if _site(urlsplit(e.url).hostname or "") == _site(host)}
    listed = sorted(({"path": path, "requested": _requested(path, paths), "in": sorted(where)[:3]}
                     for path, where in found.items()), key=lambda r: (r["requested"], r["path"]))
    out = {"scripts": scripts, "routes": listed[:limit], "total": len(listed), "urls": sorted(urls)[:limit],
           "hosts": sorted(others), "graphql": {k: sorted(v) for k, v in gql.items() if v},
           "sourcemaps": sourcemaps[:limit]}
    if maps:
        out["original_files"] = sorted(files)[:limit]
        out["map_errors"] = map_errors
    return out


async def application(page, browser_context):
    """Storage the page's origin holds: cookies, local and session storage, IndexedDB, caches, service workers."""
    data = await page.evaluate(_APPLICATION)
    parts = urlsplit(page.url)
    origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else None
    cookies = await browser_context.cookies(page.url) if origin else []
    return {"origin": origin, "cookies": cookies, **data}


async def performance(page):
    """Navigation and paint timings, and resource totals by type, from the page's performance timeline."""
    return await page.evaluate(_PERFORMANCE)


def websockets(context, limit=200):
    """Each WebSocket the page opened, with its most recent frames."""
    if not context:
        return {"sockets": []}
    frames = context.frames.all()
    sockets = []
    for sock in context.websockets.all():
        mine = [asdict(f) for f in frames if f.socket == sock.seq][-limit:]
        sockets.append({**asdict(sock), "frames": mine})
    return {"sockets": sockets}


def _pairs(headers):
    return [{"name": k, "value": v} for k, v in (headers or {}).items()]


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def har_entry(e):
    phases = e.phases or {}

    def ms(key, missing=-1):
        value = phases.get(key)
        return value if value is not None else missing

    total = phases.get("total")
    request = {"method": e.method, "url": e.url, "httpVersion": "", "cookies": [],
               "headers": _pairs(e.request_headers), "headersSize": -1,
               "queryString": [{"name": k, "value": v} for k, v in parse_qsl(urlsplit(e.url).query, keep_blank_values=True)],
               "bodySize": len(e.request_body or "")}
    if e.request_body:
        request["postData"] = {"mimeType": (e.request_headers or {}).get("content-type", ""), "text": e.request_body}
    headers = e.response_headers or {}
    content = {"size": e.size, "mimeType": headers.get("content-type", "")}
    if e.response_body is not None:
        content["text"] = e.response_body
    entry = {
        "startedDateTime": _iso(e.timestamp),
        "time": total if total is not None else round(e.timing, 1),
        "request": request,
        "response": {"status": e.status or 0, "statusText": "", "httpVersion": "", "cookies": [],
                     "headers": _pairs(headers), "content": content, "redirectURL": headers.get("location", ""),
                     "headersSize": -1, "bodySize": e.size},
        "cache": {},
        "timings": {"blocked": -1, "dns": ms("dns"), "connect": ms("connect"), "ssl": ms("tls"), "send": 0,
                    "wait": ms("wait", 0), "receive": ms("download", 0)},
        "_resourceType": e.resource_type,
    }
    if e.server:
        entry["serverIPAddress"] = e.server.rsplit(":", 1)[0].strip("[]")
    return entry


def har(entries, version="unknown"):
    """A HAR 1.2 log of captured requests, timings from Chrome's own phases."""
    return {"log": {"version": "1.2", "creator": {"name": "hutch", "version": version},
                    "entries": [har_entry(e) for e in entries]}}


def write_har(data, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=1)
    return path
