"""Test pages for the browser benchmark, served on 127.0.0.1. Success is read from what the server received, never from
what a tool says about itself. Each run gets a path prefix of its own, so runs never see each other's log."""

import http.server
import json
import threading
import time
import urllib.parse

HEAD = ("<!doctype html><meta charset=utf-8><title>{title}</title><style>body{{font:16px sans-serif;margin:24px}}"
        "table{{border-collapse:collapse}}td,th{{padding:4px 10px;border:1px solid #ccc}}label{{display:block;margin:8px 0}}</style>"
        "<script>const send=(what,data)=>fetch('log/'+what,{{method:'POST',body:JSON.stringify(data||{{}})}})</script>")


def page(title, body):
    return HEAD.format(title=title) + body


SIGNUP = page("Create account", """<h1>Create account</h1><form id=f>
<label>Full name <input name=name required></label><label>Work email <input name=email type=email required></label>
<label>Company <input name=company></label>
<label>Country <select name=country><option value="">Choose</option><option value=de>Germany</option><option value=in>India</option><option value=ch>Switzerland</option></select></label>
<label>Start date <input name=start type=date></label>
<label><input name=terms type=checkbox required> I agree to the terms</label>
<button>Create account</button></form><p id=out></p>
<script>f.onsubmit=async e=>{e.preventDefault();const d=Object.fromEntries(new FormData(f));await send('signup',d);out.textContent='Welcome, '+d.name}</script>""")

SEARCH = page("Flights", """<h1>Find a flight</h1><label>To <input id=q role=combobox aria-expanded=false aria-controls=l autocomplete=off></label>
<ul id=l role=listbox></ul><p id=out></p><script>
let t;q.oninput=()=>{clearTimeout(t);t=setTimeout(async()=>{const r=await(await fetch('api/cities?q='+encodeURIComponent(q.value))).json();
l.innerHTML='';q.setAttribute('aria-expanded',!!r.length);for(const c of r){const o=document.createElement('li');o.setAttribute('role','option');o.textContent=c;
o.onclick=()=>{q.value=c;l.innerHTML='';out.textContent='Going to '+c;send('city',{city:c})};l.append(o)}},300)}</script>""")

ROWS = 600
TABLE = page("Invoices", "<h1>Invoices</h1><table><tr><th>Number<th>Customer<th>Amount<th>Status<th></tr>" + "".join(
    f"<tr><td>INV-{i:04d}<td>Customer {i * 7 % 191}<td>${i * 37 % 9000 + 10}.00<td id=s{i}>Open"
    f"<td><button onclick=\"send('approve',{{n:{i}}});s{i}.textContent='Approved'\">Approve INV-{i:04d}</button></tr>"
    for i in range(1, ROWS + 1)) + "</table>")

SHADOW = page("Preferences", """<h1>Preferences</h1><x-panel></x-panel><script>
customElements.define('x-row',class extends HTMLElement{connectedCallback(){const r=this.attachShadow({mode:'open'});
r.innerHTML='<button>Turn on weekly report</button>';r.firstChild.onclick=e=>{e.target.textContent='Weekly report is on';send('report')}}});
customElements.define('x-panel',class extends HTMLElement{connectedCallback(){this.attachShadow({mode:'open'}).innerHTML='<section><x-row></x-row></section>'}})</script>""")

BANNER = page("Newsletter", """<h1>Newsletter</h1><button onclick="send('subscribe');out.textContent='Subscribed'">Subscribe</button><p id=out></p>
<div id=b style="position:fixed;inset:0;background:#000a"><div role=dialog aria-label="Cookies" style="background:#fff;margin:120px auto;width:320px;padding:20px">
We use cookies. <button onclick="b.remove()">Reject all</button></div></div>""")

CONFIRM = page("Project", """<h1>Project Alpha</h1><button onclick="if(confirm('Delete Project Alpha?')){send('delete');out.textContent='Deleted'}else out.textContent='Kept'">Delete project</button><p id=out></p>""")

UPLOAD = page("Attach a file", """<h1>Attach a file</h1><input type=file id=i name=attachment style="display:none"><button onclick="i.click()">Choose file</button><p id=out></p>
<script>i.onchange=async()=>{const x=await i.files[0].text();send('upload',{name:i.files[0].name,text:x});out.textContent='Attached '+i.files[0].name}</script>""")

BOARD = page("Board", """<h1>Board</h1><style>.col{display:inline-block;vertical-align:top;width:220px;min-height:200px;border:1px solid #999;margin:8px;padding:8px}.card{padding:12px;background:#def;margin:6px;user-select:none}</style>
<div class=col role=group aria-label="To do"><h2>To do</h2><div class=card role=button tabindex=0>Write report</div></div><div class=col role=group aria-label="Done" id=done><h2>Done</h2></div>
<script>let c=null,far=0;document.querySelector('.card').onpointerdown=e=>{c=e.target;far=0};onpointermove=()=>{if(c)far++};
onpointerup=e=>{if(c&&far>2&&document.elementsFromPoint(e.clientX,e.clientY).includes(done)){done.append(c);send('moved')}c=null}</script>""")

FEED = page("Feed", """<h1>Feed</h1><div id=l></div><script>let n=0;const more=async()=>{await new Promise(r=>setTimeout(r,150));for(let i=0;i<20;i++){n++;const d=document.createElement('article');
d.style.height='90px';const k=n;d.innerHTML=`<h3>Post ${k}</h3><button>Like post ${k}</button>`;d.lastChild.onclick=e=>{send('like',{n:k});e.target.textContent='Liked'};l.append(d)}busy=false};
let busy=true;more();onscroll=()=>{if(!busy&&n<200&&innerHeight+scrollY>document.body.scrollHeight-300){busy=true;more()}}</script>""")

POPUP = page("Reports", """<h1>Reports</h1><a href="popup2" target=_blank>Open the annual report</a>""")
POPUP2 = page("Annual report", """<h1>Annual report</h1><button onclick="send('signed');this.textContent='Signed'">Sign report</button>""")

LATE = page("Export", """<h1>Export</h1><button id=s onclick="this.disabled=true;out.textContent='Preparing…';setTimeout(()=>{out.innerHTML='<button id=d>Confirm export</button>';d.onclick=()=>{send('export');out.textContent='Exported'}},2500)">Start export</button><p id=out></p>""")

EDITOR = page("Note", """<h1>Note</h1><div id=e role=textbox aria-label="Note text" aria-multiline=true contenteditable style="border:1px solid #999;min-height:80px;padding:8px"><p>Old text</p></div><button onclick="send('note',{text:e.innerText.trim()});out.textContent='Saved'">Save note</button><p id=out></p>""")

MENU = page("Files", """<h1>Files</h1><style>#m ul{display:none}#m:hover ul{display:block}</style><div id=m style="width:220px"><button>Actions</button><ul role=menu>
<li role=menuitem tabindex=-1 onclick="send('archive');out.textContent='Archived'">Archive folder</li></ul></div><p id=out></p>""")

FRAME = page("Checkout", """<h1>Checkout</h1><iframe title="Payment" src="{other}frame2" width=500 height=220></iframe>""")
FRAME2 = page("Payment", """<label>Voucher code <input id=v></label><button onclick="send('voucher',{code:v.value});out.textContent='Voucher used'">Use voucher</button><p id=out></p>""")

STOCK = [(f"Item {i}", (i * 53) % 97 + 3, (i * 31) % 12) for i in range(1, 61)]


def shop(number):
    rows = "".join(f"<tr><td>{n}<td>${p}<td>{s or 'Sold out'}</tr>" for n, p, s in STOCK[(number - 1) * 20:number * 20])
    after = f'<a href="shop?page={number + 1}">Next page</a>' if number < 3 else ""
    return page(f"Shop, page {number}", f"<h1>Shop</h1><table><tr><th>Name<th>Price<th>In stock</tr>{rows}</table>{after}")


PAGES = {"signup": SIGNUP, "search": SEARCH, "table": TABLE, "shadow": SHADOW, "banner": BANNER, "confirm": CONFIRM,
         "upload": UPLOAD, "board": BOARD, "feed": FEED, "popup": POPUP, "popup2": POPUP2, "late": LATE, "editor": EDITOR,
         "menu": MENU, "frame": FRAME, "frame2": FRAME2}
CITIES = ["Zagreb", "Zaragoza", "Zurich", "Zwolle", "Geneva", "Genoa"]


class Site:
    def __init__(self):
        self.logs = {}
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _answer(self, text, kind="text/html; charset=utf-8", status=200):
                data = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                _, _, name = url.path.lstrip("/").partition("/")
                if name == "api/cities":
                    time.sleep(0.2)
                    found = [c for c in CITIES if query.get("q") and c.lower().startswith(query["q"].lower())]
                    return self._answer(json.dumps(found), "application/json")
                if name == "shop":
                    return self._answer(shop(int(query.get("page", 1))))
                if name not in PAGES:
                    return self._answer("Not found", status=404)
                run = url.path.lstrip("/").partition("/")[0]
                self._answer(PAGES[name].replace("{other}", f"http://localhost:{site.port}/{run}/"))

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                run, _, name = self.path.lstrip("/").partition("/")
                site.logs.setdefault(run, []).append((name.removeprefix("log/"), json.loads(body or b"{}")))
                self._answer("{}", "application/json")

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url(self, run, name):
        return f"http://127.0.0.1:{self.port}/{run}/{name}"

    def log(self, run):
        return self.logs.get(run, [])

    def close(self):
        self._server.shutdown()
        self._server.server_close()
