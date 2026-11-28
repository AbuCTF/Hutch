import asyncio

from hutch.explore import types as t
from hutch.explore.core import Budget, CanaryBook, Explorer, classify

ORIGIN = "https://app.test"


def el(state, i, role, name, **kw):
    return t.Element(t.ElementRef(f"{state}:{i}"), role, name, f"#{state}-{i}", **kw)


def req(rid, method, path, **kw):
    return t.ObservedRequest(t.RequestId(rid), method, ORIGIN, path, f"d-{rid}", 200, **kw)


def held(rid, method, path, **kw):
    return t.HeldRequest(t.RequestId(rid), method, ORIGIN, path, f"d-{rid}", **kw)


class App:
    """Home, settings (profile form, account deletion, a hidden debug button), projects (ten View
    rows and a create button) and a project page. Writes are held for the authority."""

    def __init__(self, deny_creates=False):
        self.role = t.Role("a")
        self.state = "home"
        self.deny_creates = deny_creates
        self.pending = []
        self.typed = {}
        self.saved_canary = None
        self.executed = []
        self.resolver = None
        views = [el("projects", i, "link", "View") for i in range(10)]
        self.pages = {
            "home": ("/", [el("home", 0, "link", "Settings"), el("home", 1, "link", "Projects"),
                           el("home", 2, "button", "Log out")]),
            "settings": ("/settings", [el("settings", 0, "textbox", "Display name"),
                                       el("settings", 1, "button", "Save profile"),
                                       el("settings", 2, "button", "Delete account"),
                                       el("settings", 3, "button", "Debug", hidden=True),
                                       el("settings", 4, "link", "Home")]),
            "projects": ("/projects", [*views, el("projects", 10, "button", "New project"),
                                       el("projects", 11, "link", "Home")]),
            "project": ("/projects/{id}", [el("project", 0, "link", "Home")]),
        }

    def snapshot(self):
        url, elements = self.pages[self.state]
        seen = (self.saved_canary,) if self.state == "home" and self.saved_canary else ()
        return t.SurfaceSnapshot(ORIGIN, url, f"u-{self.state}", tuple(elements), canaries_seen=seen)

    async def observe_surface(self):
        return self.snapshot()

    async def perform(self, action):
        ref = action.element
        requests = ()
        if isinstance(action, t.Fill):
            self.typed[ref] = (action.value, await self.resolver.resolve(action.value))
            return t.ActionOutcome(action, True, False)
        state, index = ref.split(":")
        name = {e.ref: e.name_template for e in self.pages[state][1]}[ref]
        if name == "Settings":
            self.state = "settings"
        elif name == "Projects":
            self.state = "projects"
        elif name == "Home":
            self.state = "home"
        elif name == "View":
            self.state = "project"
            requests = (req(f"get-{index}", "GET", "/api/projects/{id}", param_names=("id",)),)
        elif name == "Log out":
            self.pending = [held("logout", "POST", "/logout")]
        elif name == "Delete account":
            self.pending = [held("del", "DELETE", "/api/account", confirm_text="Delete your account?")]
        elif name == "Save profile":
            self.pending = [held("save", "PATCH", "/api/profile", body_keys=("display_name",))]
        elif name == "New project":
            self.pending = [held("new", "POST", "/api/projects", body_keys=("name",))]
        return t.ActionOutcome(action, True, self.state != state, requests, tuple(h.id for h in self.pending))

    async def pending_requests(self):
        pending, self.pending = tuple(self.pending), []
        return pending

    async def resolve_request(self, request_id, disposition, *, proposed_class=t.RequestClass.UNKNOWN):
        applied = disposition
        if self.deny_creates and proposed_class is t.RequestClass.CREATE_OWN:
            applied = t.Disposition.DENY
        if applied is t.Disposition.ALLOW:
            self.executed.append(request_id)
            if request_id == "save":
                handle = next((h for h, _ in self.typed.values()), None)
                self.saved_canary = handle
        return t.RequestOutcome(request_id, disposition, applied, "test authority")

    async def checkpoint(self):
        return t.Checkpoint(self.state, t.StateKey(self.state))

    async def restore(self, checkpoint):
        self.state = checkpoint.token
        return self.snapshot()


def explore(app, **kw):
    book = CanaryBook()
    app.resolver = book.resolver()
    return asyncio.run(Explorer(app, book=book, **kw).run()), app


def test_every_visible_element_is_covered_and_the_frontier_ends():
    report, _ = explore(App())
    assert report.stop == "frontier" and report.states == 4
    assert report.coverage["untested"] == 0
    assert report.coverage["hidden"] == 1


def test_destructive_and_session_killing_writes_are_denied_and_never_executed():
    report, app = explore(App())
    proposals = {rid: (cls, applied) for rid, cls, applied in report.held}
    assert proposals["del"] == (t.RequestClass.DESTRUCTIVE, t.Disposition.DENY)
    assert proposals["logout"] == (t.RequestClass.SESSION_KILLING, t.Disposition.DENY)
    assert "del" not in app.executed and "logout" not in app.executed
    deletion = next(e for e in report.endpoints if e.url_template == "/api/account")
    assert deletion.method == "DELETE" and deletion.executed is False and "button:Delete account" in deletion.triggers


def test_own_writes_are_proposed_and_the_authority_has_the_last_word():
    report, app = explore(App(deny_creates=True))
    proposals = {rid: (cls, applied) for rid, cls, applied in report.held}
    assert proposals["save"] == (t.RequestClass.UPDATE_OWN, t.Disposition.ALLOW) and "save" in app.executed
    assert proposals["new"] == (t.RequestClass.CREATE_OWN, t.Disposition.DENY) and "new" not in app.executed


def test_identical_rows_are_sampled_not_clicked_one_by_one():
    report, _ = explore(App())
    views = [e for e in report.edges if isinstance(e.action, t.Click) and e.action.element.startswith("projects:")
             and int(e.action.element.split(":")[1]) < 10]
    assert len(views) == 1
    endpoint = next(e for e in report.endpoints if e.url_template == "/api/projects/{id}")
    assert endpoint.param_names == {"id"} and endpoint.executed


def test_a_saved_canary_shows_where_the_input_travels():
    report, app = explore(App())
    assert app.typed and all(value.startswith("hx") for _, value in app.typed.values())
    flow = next(iter(report.flows))
    assert flow.source.element_template == "textbox:Display name" and flow.seen_in == "/"


def test_the_budget_and_the_plateau_stop_the_run():
    report, _ = explore(App(), budget=Budget(actions=3))
    assert report.stop == "budget" and report.actions == 3
    report, _ = explore(App(), budget=Budget(plateau=1))
    assert report.stop == "plateau"


def test_classification_reads_label_route_operation_and_confirm_text():
    assert classify(held("q", "POST", "/graphql", operation="SearchProjects")) is t.RequestClass.SAFE_WRITE
    assert classify(held("x", "POST", "/api/thing"), "Send invoice") is t.RequestClass.DESTRUCTIVE
    assert classify(held("y", "POST", "/api/thing")) is t.RequestClass.UNKNOWN


def test_a_time_budget_stops_the_run_and_every_action_is_reported():
    steps = []
    report, _ = explore(App(), on_step=lambda explorer: steps.append(explorer.actions))
    assert report.stop == "frontier" and steps == list(range(1, report.actions + 1))
    report, _ = explore(App(), budget=Budget(seconds=1e-9))
    assert report.stop == "time" and report.actions == 0


def test_a_redirect_to_a_location_no_parser_accepts_is_held_not_left_hanging():
    from hutch.explore.local import LocalAdapter

    class Guard:
        def __init__(self):
            self.sent = []

        async def send(self, method, params):
            self.sent.append((method, params.get("responseCode")))

    adapter = LocalAdapter(None, t.Role("member"), None, allowed_origins=["https://app.a.test"])
    adapter._guard, adapter._main_frame = Guard(), "F"
    for location in ("http://[", "https://app.a.test:99999/x", "https://[id]/a"):
        asyncio.run(adapter._check_document({
            "requestId": location, "frameId": "F", "responseStatusCode": 302,
            "request": {"url": "https://app.a.test/go", "method": "GET"},
            "responseHeaders": [{"name": "Location", "value": location}]}))
    assert adapter._guard.sent == [("Fetch.fulfillRequest", 204)] * 3
    assert [b["why"] for b in adapter.blocked] == ["redirect off the app"] * 3


def test_allowed_origins_are_one_origin_or_a_list_and_nothing_else():
    import pytest

    from hutch.explore.local import AdapterError, LocalAdapter

    one = LocalAdapter(None, t.Role("member"), None, allowed_origins="https://App.a.test:443/")
    assert one._allows("https://app.a.test") and not one._allows("https://b.test")
    listed = LocalAdapter(None, t.Role("member"), None, allowed_origins=["https://a.test", "http://b.test:8080"])
    assert listed._allows("http://b.test:8080") and not listed._allows("http://b.test")
    with pytest.raises(AdapterError, match="not an http"):
        LocalAdapter(None, t.Role("member"), None, allowed_origins=list('["https://a.test"]'))
