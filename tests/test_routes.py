"""Saved routes: a job done once with do() runs again without a model, and says where it stopped when the page changed."""

import http.server
import threading
import urllib.parse

import pytest
import pytest_asyncio

from hutch import commands, reader, routes, steps
from hutch.errors import NotFound, UsageError
from hutch.pool import Pool

_LIST = """<title>Invoices</title><h1>Invoices</h1><a href=/new>{new}</a> <label>Search <input type=search id=q></label>
    <table>{rows}</table><p role=status id=said></p>
    <script>document.addEventListener('click', e => {{ const b = e.target.closest('button'); if (!b) return;
        said.textContent = 'Invoice ' + b.closest('tr').cells[0].textContent + ' was sent'; }})</script>"""
_NEW = """<title>New</title><h1>New invoice</h1><form action=/made><label>Customer <input name=customer></label>
    <label>Amount <input name=amount></label><label>Currency <select name=currency><option>EUR<option>INR</select></label>
    <button>Save</button></form>"""


@pytest.fixture
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path, _, query = self.path.partition("?")
            rows = "".join(f"<tr><td>{n}<td>Nord<td><button>Send</button>" for n in ("INV-1", "INV-12", "INV-3"))
            body = {"/": _LIST.format(new=server.word, rows=rows), "/new": _NEW, "/made": "<title>Made</title><h1>Invoice saved</h1><p>" + query}.get(path)
            if path == "/made":
                server.made.append(dict(urllib.parse.parse_qsl(query)))
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "").encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.made, server.word = [], "New invoice"
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest_asyncio.fixture
async def session(tmp_path):
    async with Pool(base_dir=str(tmp_path)) as pool:
        yield await pool.create("r", headless=True)


def _ref(page, words):
    line = next(l for l in page.splitlines() if words in l)
    return next(w for w in line.split() if steps._REF.match(w))


@pytest.mark.asyncio
async def test_a_job_done_with_refs_runs_again_with_other_values(session, site):
    r = await session.do(f"open {site.url}")
    assert r["routes"] == []
    r = await session.do(f"click {_ref(r['page'], 'New invoice')}")
    customer, amount, currency, save = (_ref(r["page"], f'"{w}"') for w in ("Customer", "Amount", "Currency", "Save"))
    r = await session.do(f'type {customer} "Nord \\"AG\\""\ntype {amount} "120"\nselect {currency} "INR"\nlook\nclick {save}')
    assert r["ok"], r["error"]
    route = await session.save_route("new-invoice", "Creates an invoice.")
    assert route["steps"] == [
        f"open {site.url}", 'click link "New invoice"', 'type textbox "Customer" "{customer}"', 'type textbox "Amount" "{amount}"',
        'select combobox "Currency" "INR"', 'click button "Save" => "Invoice saved"']
    assert route["run"] == 'route new-invoice customer="…" amount="…"' and route["hosts"] == [site.url[7:]]
    assert "Nord" not in str(route) and "120" not in str(route)

    r = await session.do('route new-invoice customer="Süd \\"&\\"\\nGmbH" amount=7')
    assert r["ok"] and (r["done"], r["steps"]) == (6, 6), r["error"]
    assert site.made == [{"customer": 'Nord "AG"', "amount": "120", "currency": "INR"},
                         {"customer": 'Süd "&" GmbH', "amount": "7", "currency": "INR"}]
    for bad, why in (("route new-invoice", "needs customer, amount"), ('route new-invoice customer="a" amount="1" date="x"', "not date"),
                     ('route new-invoice customer="{{pw}}" amount="1"', "stored secret"), ("route old", "there is new-invoice"), ('route new-invoice "a"', 'word="value"')):
        with pytest.raises(Exception, match=why) as told:
            await session.do(bad)
        assert "Nothing was done" in str(told.value)


@pytest.mark.asyncio
async def test_one_of_many_is_named_by_what_is_next_to_it(session, site):
    r = await session.do(f"open {site.url}")
    r = await session.do(f"click {_ref(r['page'], 'INV-12')}")
    assert "Invoice INV-12 was sent" in r["page"]
    route = await session.save_route("send")
    assert route["steps"][1] == 'click button "Send" in "INV-12"'  # what a message says with a number in it is not kept
    session.change_route("send", 2, 'click "Send" in "{invoice}" => "{invoice} was sent"')
    r = await session.do("route send invoice=INV-3")
    assert r["ok"], r["error"]
    r = await session.do("route send invoice=INV-99")
    assert not r["ok"] and "INV-99" in r["error"] and "step 2 of the route send" in r["error"]
    r = await session.do('click "Send" in "Nord"')
    assert not r["ok"] and "3 elements match" in r["error"]


@pytest.mark.asyncio
async def test_a_changed_page_is_told_and_the_route_put_right(session, site):
    await session.save_route("new", "Makes one", steps=f"""open {site.url}
        click "New invoice"
        type "Customer" "{{who}}"
        click "Save" => "Invoice saved" """)
    site.word = "Create"
    r = await session.do('route new who="Mira"')
    assert not r["ok"] and r["done"] == 1 and "step 2 of the route new" in r["error"] and not site.made
    assert r["routes"] == ['Do step 2 of the route in another way, go on with route new from=3 who="…" and put it right with '
                           'change_route {"name": "new", "step": 2, "to": "…"}']
    r = await session.do('click "Create"\nroute new from=3 who="Mira"')
    assert r["ok"] and site.made[0]["customer"] == "Mira"
    session.change_route("new", 2, 'click "Create"')
    assert (await session.do('route new who="Abel"'))["ok"] and len(site.made) == 2
    assert session.routes()[0] == {"run": 'route new who="…"', "about": "Makes one", "hosts": [site.url[7:]], "steps": 4}
    session.delete_route("new")
    assert session.routes() == []


@pytest.mark.asyncio
async def test_a_route_stays_on_the_sites_it_knows_and_asks_like_any_step(session, site):
    await session.save_route("new", steps=f'open {site.url}\nclick "New invoice"\nclick "Save"')
    asked = []

    async def before(step, element):
        asked.append((step["verb"], element and element["name"]))
        return step["line"] != 'click "Save"' or "not that"

    r = await session.do("route new", before=before)
    assert asked == [("open", None), ("click", "New invoice"), ("click", "Save")] and "not that" in r["error"] and not site.made
    other = site.url.replace("127.0.0.1", "localhost")
    r = await session.do(f"open {other}\nroute new from=2")
    assert not r["ok"] and r["done"] == 1 and "was never on localhost" in r["error"]


@pytest.mark.asyncio
async def test_a_route_travels_to_another_profile_as_text(session, site, tmp_path):
    await session.do(f'open {site.url}\nclick "New invoice"\ntype "Customer" "Mira"\nclick "Save" => "Invoice saved"')
    made = await session.save_route("new-invoice", "Creates an invoice.")
    text = session.routes("new-invoice")["text"]
    assert text.splitlines()[:2] == ["# Creates an invoice.", f"# hosts: {site.url[7:]}"] and "Mira" not in text
    async with Pool(base_dir=str(tmp_path / "elsewhere")) as pool:
        other = await pool.create("fresh", headless=True)
        assert other.routes() == []
        kept = await other.save_route("new-invoice", steps=text)
        assert {k: kept[k] for k in ("about", "hosts", "steps", "run")} == {k: made[k] for k in ("about", "hosts", "steps", "run")}
        assert other.routes("new-invoice")["text"] == text
        site.made.clear()
        assert (await other.do('route new-invoice customer="Abel"'))["ok"] and site.made[0]["customer"] == "Abel"
        # it keeps to the sites it was made on, also when it is taken in while another page is open
        await other.do(f"open {site.url.replace('127.0.0.1', 'localhost')}")
        await other.save_route("again", steps=text)
        assert other.routes("again")["hosts"] == [site.url[7:]]
        with pytest.raises(UsageError):
            await other.save_route("bad", steps="# hosts: a.example\nclick e12")


@pytest.mark.asyncio
async def test_an_agent_hears_of_a_sites_routes_once(session, site):
    await session.save_route("new", "Makes one", steps=f'open {site.url}\nclick "New invoice"')
    assert (await session.do(f"open {site.url}"))["routes"] == ["saved for this site: route new  Makes one"]
    assert (await session.do(f"open {site.url}/new"))["routes"] == []


@pytest.mark.asyncio
async def test_what_can_not_be_kept(session, site):
    with pytest.raises(UsageError, match="nothing was done"):
        await session.save_route("x")
    with pytest.raises(UsageError, match="is a ref"):
        await session.save_route("x", steps="click e12")
    for name in ("../x", "", "A b", "x" * 60):
        with pytest.raises(UsageError):
            await session.save_route(name, steps='click "a"')
    with pytest.raises(NotFound):
        session.delete_route("x")
    assert {"save_route", "routes", "change_route", "delete_route"} <= set(commands.names())


def test_values_never_add_a_step_or_leave_their_place():
    route = {"name": "r", "needs": ["id", "text"], "steps": ["open https://a.example/{id}?x=1", 'type "T" "{text}" enter']}
    filled = routes.filled(route, {"id": "a/b c\nclick", "text": 'x" enter\nclick "Delete'})
    assert filled == ["open https://a.example/a%2Fb%20c%0Aclick?x=1", 'type "T" "x\\" enter\\nclick \\"Delete" enter']


_PAGE = """- heading "Billing" [level=2] [ref=e20]
- textbox "Name" [ref=e21]
- button "Save" [ref=e22]
- heading "Shipping" [level=2] [ref=e23]
- textbox "Name" [ref=e24]
- button "Save" [ref=e25]
- list [ref=e30]:
  - listitem [ref=e31]:
    - generic [ref=e32]: Card one
    - button "Buy" [ref=e33]
  - listitem [ref=e34]:
    - generic [ref=e35]: Card one more
    - button "Buy" [ref=e36]
- button [ref=e40]"""


@pytest.mark.parametrize("ref,means", [("e25", ("button", "Save", "Shipping")), ("e21", ("textbox", "Name", "Billing")),
                                       ("e33", ("button", "Buy", "Card one")), ("e36", ("button", "Buy", "Card one more")),
                                       ("e40", None), ("e99", None)])
def test_a_name_that_means_one_element(ref, means):
    assert reader.named(_PAGE, ref) == means
    if means:
        page = reader.lines(_PAGE)
        assert [n.ref for n in reader.beside(_PAGE, page, reader.match(page, means[1], means[0]), means[2])] == [ref]


@pytest.mark.asyncio
async def test_a_route_can_bring_back_data(session, site):
    await session.do(f"open {site.url}\nread [...document.querySelectorAll('tr')].map(({{cells}}) => cells[0].innerText)\nnews")
    route = await session.save_route("list")
    assert route["steps"][1].startswith("read [...") and route["steps"][2] == "news" and route["needs"] == []
    r = await session.do("route list")
    assert r["said"][0] == '["INV-1","INV-12","INV-3"]' and "nothing new since" in r["said"][1]
