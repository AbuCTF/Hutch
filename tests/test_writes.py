"""What pages send waits for a caller's yes, on a real Chrome."""

import asyncio
import base64
import http.server
import json
import threading

import pytest
import pytest_asyncio

from hutch import writes
from hutch.pool import Pool

_PAGE = """<title>Shop</title><button onclick="order()">Order</button> <button onclick="document.title = 'idle'">Idle</button>
<button onclick="if (confirm('Delete it?')) fetch('/item/7', {method: 'DELETE'})">Delete</button> <a href="/two">Two</a>
<form method=post action="/form"><input name=word aria-label=Word><input type=password name=password aria-label=Secret>
<input type=password name=p2 aria-label=Again><button>Send</button></form><iframe src="http://localhost:PORT/frame"></iframe>
<script>
const worker = new Worker('/worker.js'), json = {'content-type': 'application/json'};
const order = () => fetch('/order', {method: 'POST', headers: json, body: JSON.stringify({item: 'lamp', pieces: 3})})
    .then(r => document.title = 'ordered ' + r.status, () => document.title = 'failed');
const ways = {
    fetch: () => fetch('/fetch', {method: 'POST', body: 'a'}),
    xhr: () => { const x = new XMLHttpRequest(); x.open('PUT', '/xhr'); x.send('b=2') },
    beacon: () => navigator.sendBeacon('/beacon', 'c'),
    late: () => fetch('/late', {method: 'POST', body: 'd', keepalive: true}),
    file: () => { const f = new FormData(); f.append('note', 'hi'); f.append('doc', new File(['x'.repeat(2500)], 'a.txt'));
                  return fetch('/file', {method: 'POST', body: f}) },
    elsewhere: () => fetch('http://localhost:PORT/elsewhere', {method: 'POST', mode: 'no-cors', body: 'e'}),
    worker: () => worker.postMessage(1), frame: () => frames[0].postMessage(1, '*'),
    service: () => navigator.serviceWorker.register('/service.js').then(() => navigator.serviceWorker.ready).then(r => r.active.postMessage(1)),
    read: () => fetch('/read'),
};
</script>"""
_PAGES = {
    "/": _PAGE, "/two": "<title>Two</title>", "/form": "<title>Sent</title><h1>Thanks</h1>",
    "/frame": "<script>onmessage = () => fetch('/inframe', {method: 'POST', body: 'f'})</script>",
    "/worker.js": "onmessage = () => fetch('/inworker', {method: 'POST', body: 'w'})",
    "/service.js": "onmessage = () => fetch('/inservice', {method: 'POST', body: 's'})",
}


@pytest.fixture(scope="module")
def site():
    sent = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            if self.command != "GET":
                sent.append(f"{self.command} {self.path}")
            body = _PAGES.get(self.path, "ok").replace("PORT", str(self.server.server_port)).encode()
            self.send_response(200)
            self.send_header("content-type", "text/javascript" if self.path.endswith(".js") else "text/html")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.sent, server.url = sent, f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()


class Asked(list):
    say = True

    async def __call__(self, write):
        self.append(write)
        return self.say(write) if callable(self.say) else self.say

    def paths(self):
        return sorted(f"{w['method']} /{w['url'].split('/', 3)[3]}" for w in self)


@pytest_asyncio.fixture(params=[False, True], ids=["port", "private"])
async def shop(request, tmp_path, site):
    async with Pool(base_dir=str(tmp_path)) as pool:
        session = await pool.create("shop", headless=True, private=request.param)
        await session.goto(site.url + "/")
        site.sent.clear()
        yield session


async def _until(true, seconds=5):
    for _ in range(int(seconds / 0.05)):
        if true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it did not happen in time")


def _each(session, names):
    return session._active_page().evaluate(
        f"Promise.allSettled({json.dumps(names)}.map(n => ways[n]())).then(() => 0)", isolated_context=False)


_WAYS = ["fetch", "xhr", "beacon", "late", "file", "elsewhere", "worker", "frame", "service", "read"]
_SENT = ["POST /beacon", "POST /elsewhere", "POST /fetch", "POST /file", "POST /inframe", "POST /inservice", "POST /inworker",
         "POST /late", "PUT /xhr"]


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", ["before", "after"])
async def test_everything_a_page_sends_is_asked_about_first(shop, site, opened):
    asked = Asked()
    asked.say = lambda write: not write["url"].endswith(("/fetch", "/inworker"))
    await shop.hold_writes(asked)
    if opened == "after":
        await shop.goto(site.url + "/")
    await _each(shop, _WAYS)
    await _until(lambda: len(asked) == len(_SENT))
    await _until(lambda: len(site.sent) == len(_SENT) - 2)
    assert asked.paths() == _SENT and sorted(site.sent) == [s for s in _SENT if s not in ("POST /fetch", "POST /inworker")]
    by = {w["url"].rsplit("/", 1)[1]: w for w in asked}
    assert by["file"]["fields"] == {"note": "hi", "doc": "a.txt (2 kB)"} and by["file"]["type"] == "multipart/form-data"
    assert (by["xhr"]["fields"], by["xhr"]["method"], by["xhr"]["kind"]) == (None, "PUT", "script") and by["xhr"]["body"] == "b=2"
    assert by["beacon"]["kind"] == "beacon" and by["inservice"]["kind"] == "worker" and by["inservice"]["tab"] is None
    assert by["elsewhere"]["other_host"] and not by["fetch"]["other_host"]
    frame = by["inframe"]
    assert frame["tab"] == 0 and frame["agent"] and frame["frame_url"].endswith("/frame") and frame["page"] == site.url + "/"
    assert by["inworker"]["tab"] == 0 and by["fetch"]["frame_url"] == site.url + "/"


@pytest.mark.asyncio
async def test_a_step_waits_for_the_answer_and_shows_what_came_of_it(shop, site):
    order = []

    async def ask(write):
        await asyncio.sleep(1.0)
        order.append((writes.told(write, write["page"]), write["step"], write["agent"]))
        return True
    seen = []

    async def before(step, element):
        seen.append(step["index"])
        return True
    await shop.hold_writes(ask)
    result = await shop.do('look\nclick "Order"', before=before)
    assert result["ok"] and result["title"] == "ordered 200" and site.sent == ["POST /order"]
    assert order == [("POST /order item=lamp, pieces=3", 1, True)] and seen == [1]


@pytest.mark.asyncio
async def test_a_reason_ends_the_run_and_false_only_drops(shop, site):
    asked = Asked()
    asked.say = "the budget is spent"
    await shop.hold_writes(asked)
    result = await shop.do('click "Order"\nclick "Idle"')
    assert result["done"] == 1 and not site.sent
    assert result["error"] == "line 1 would have sent POST /order item=lamp, pieces=3, which was refused: the budget is spent"
    assert result["title"] == "failed"  # the page got a network error and says so itself
    refused = shop.events.since(0, {"write_refused"})
    assert refused[-1]["told"] == "POST /order item=lamp, pieces=3" and refused[-1]["agent"]
    asked.say = False
    assert (await shop.do('click "Order"\nclick "Idle"'))["ok"] and not site.sent
    asked.say = None   # a callback that forgot to answer
    assert "whoever decides about what is sent said no" in (await shop.do('click "Order"'))["error"] and not site.sent


@pytest.mark.asyncio
async def test_a_form_shows_its_fields_without_the_password(shop, site):
    asked = Asked()
    await shop.hold_writes(asked)
    result = await shop.do('type "Word" "lamp"\ntype "Secret" "hunter2hunter2"\ntype "Again" "open-sesame-77"\nclick "Send" => "Thanks"')
    assert result["ok"] and site.sent == ["POST /form"]
    form = asked[0]
    assert form["fields"] == {"word": "lamp", "password": "…", "p2": "[masked]"} and form["kind"] == "form" and form["step"] == 3
    assert "hunter2" not in json.dumps(form) and "sesame" not in json.dumps(form)
    assert writes.told(form, form["page"]) == 'POST /form word=lamp, password="…", p2="[masked]"'
    # a password that a person typed, sent by a script under a name that says nothing
    await shop.do("back")
    await shop._active_page().evaluate("""() => { document.querySelector('[name=p2]').value = 'typed-by-hand-9';
        fetch('/login', {method: 'POST', body: JSON.stringify({user: 'mira', k: 'typed-by-hand-9'})}) }""", isolated_context=False)
    await _until(lambda: len(asked) == 2)
    assert asked[1]["fields"] == {"user": "mira", "k": "[masked]"}
    # typed into such a field and sent with Enter in the same step
    assert (await shop.do('type "Again" "third-secret-55" enter => "Thanks"'))["ok"]
    assert asked[2]["fields"]["p2"] == "[masked]" and "third-secret" not in json.dumps(asked[2])


@pytest.mark.asyncio
async def test_what_is_let_goes_without_a_question(shop, site):
    asked = Asked()
    await shop.hold_writes(asked, let=["beacon", "LOCALHOST"])
    await _each(shop, ["beacon", "elsewhere", "frame", "fetch"])
    await _until(lambda: len(site.sent) == 4)
    assert asked.paths() == ["POST /fetch"]
    await shop.hold_writes(None)
    await _each(shop, ["xhr"])
    await _until(lambda: "PUT /xhr" in site.sent)
    assert asked.paths() == ["POST /fetch"]


@pytest.mark.asyncio
async def test_loads_and_writes_are_both_asked_about_a_form(shop, site):
    loads, asked = [], Asked()

    async def load(about):
        loads.append(about["method"])
        return True
    await shop.hold_loads(load)
    await shop.hold_writes(asked)
    assert (await shop.do('click "Send" => "Thanks"'))["ok"]
    assert loads == ["POST"] and asked.paths() == ["POST /form"] and site.sent == ["POST /form"]
    await shop.hold_loads(None)
    asked.say = "no"
    await shop.do("back")
    assert "which was refused: no" in (await shop.do('click "Send"'))["error"] and site.sent == ["POST /form"]


def test_what_a_request_carries_in_words():
    def of(body, kind="application/json", **more):
        return writes.describe({"headers": {"Content-Type": kind}, "postData": body, "hasPostData": True, **more})
    assert of('{"item": {"id": 7, "tags": ["a", "b"]}, "csrf_token": "abcdefgh12345678"}')["fields"] == {
        "item.id": "7", "item.tags.0": "a", "item.tags.1": "b", "csrf_token": "…"}
    names = "user[password_confirmation]=a&pass=b&passwd=c&compass=north&pin=1&pinned=yes&shipping=x&cardNumber=4&x-api-key=k"
    assert [k for k, v in of(names, "application/x-www-form-urlencoded")["fields"].items() if v != "…"] == ["compass", "pinned", "shipping"]
    assert of("a=1&a=2&card_cvv=123&note=" + "x" * 300, "application/x-www-form-urlencoded; charset=UTF-8") == {
        "fields": {"a": "1", "a.2": "2", "card_cvv": "…", "note": "x" * 200 + "…"}, "body": None, "size": 326,
        "type": "application/x-www-form-urlencoded", "cut": True, "reads": False}
    assert of("plain words", "text/plain")["body"] == "plain words" and of('{"a":1}', "text/plain")["fields"] == {"a": "1"}
    binary = writes.describe({"headers": {}, "hasPostData": True, "postDataEntries": [{"bytes": base64.b64encode(bytes(range(256))).decode()}]})
    assert (binary["fields"], binary["body"], binary["size"]) == (None, None, 256)
    assert writes.describe({"headers": {}, "hasPostData": True})["size"] is None and writes.describe({"headers": {}})["size"] == 0
    read = of('{"query": "query Items($n: Int) { items(first: $n) { id } }", "variables": {"n": 5}}')
    assert read["reads"] and read["fields"] == {"n": "5"}
    assert not of('{"query": "mutation { deleteItem(id: 7) }"}')["reads"]
    assert not of('[{"query": "{ me { id } }"}, {"query": "mutation { leave }"}]')["reads"]
    part = ('--xx\r\nContent-Disposition: form-data; name="note"\r\n\r\nhi there\r\n--xx\r\nContent-Disposition: form-data; '
            'name="doc"; filename="a.pdf"\r\nContent-Type: application/pdf\r\n\r\n' + "%" * 31000 + "\r\n--xx--\r\n")
    assert of(part, "multipart/form-data; boundary=xx")["fields"] == {"note": "hi there", "doc": "a.pdf (31 kB)"}
    assert of("{broken")["body"] == "{broken"


def test_one_line_for_a_person():
    write = {"url": "https://shop.test/cart/add?ref=home", "method": "POST", "fields": {"item": "lamp", "note": "by hand, please"}}
    assert writes.told(write, "https://shop.test/") == 'POST /cart/add?ref=home item=lamp, note="by hand, please"'
    assert writes.told(write, "https://other.test/").startswith("POST shop.test/cart/add")
    assert writes.told({"url": "https://shop.test/x", "method": "DELETE", "fields": None, "body": None}, "https://shop.test/") == "DELETE /x"
    assert writes.told({"url": "https://shop.test/x", "method": "PUT", "fields": None, "body": "a b"}, "https://shop.test/") == 'PUT /x "a b"'
