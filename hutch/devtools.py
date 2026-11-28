"""DevTools panels for agents, read from what Chrome already knows.

Nothing here touches the page's JavaScript world: network data comes from the requests Hutch already
watches, and every read of the page runs in Patchright's isolated world, which the page cannot see.
"""

import base64
import contextlib
import datetime
import json
import os
from dataclasses import asdict
from urllib.parse import parse_qsl, urlsplit

PANELS = ("elements", "sources", "application", "performance", "websockets", "har")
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
