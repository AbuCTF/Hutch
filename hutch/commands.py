"""Every session command in one place, read from Session itself; the daemon, client, MCP and CLI
dispatch through it so a new Session method is reachable everywhere without more wiring."""

import base64
import dataclasses
import difflib
import enum
import inspect

from .errors import NotFound, UsageError
from .session import Session

ALIASES = {"type": "type_text"}

_HIDDEN = {
    "launch", "close", "detach", "spawn_options", "cdp_endpoint", "target_id",
    "intercept", "on_close", "on_pause",
    # these take a function, which only a Python caller has
    "answer_dialogs", "brisk", "deny_hosts", "held", "hold_loads", "hold_writes", "redact", "watch",
}
# arguments that take a function
_CALLABLES = {"before", "resolver", "on_clipboard_shortcut"}

GROUPS = {
    "pages": "do view find goto history go_back go_forward reload pages new_page switch_page close_page close_other_tabs use_tab "
             "release_tab bring_to_front page_state content set_content status",
    "saved routes": "save_route routes change_route delete_route",
    "acting": "click dblclick right_click tap hover focus fill type type_text press check uncheck set_checked select_option "
              "set_input_files file_request set_files dismiss_file_chooser scroll drag drag_and_drop dispatch_event "
              "locator_click locator_fill expect_popup "
              "expect_download download_events",
    "mouse and keyboard": "mouse_click mouse_dblclick mouse_down mouse_move mouse_up mouse_wheel keyboard_down "
                          "keyboard_insert_text keyboard_press keyboard_type keyboard_up",
    "reading": "aria_snapshot annotated_screenshot screenshot pdf observe query inner_text text_content inner_html "
               "input_value get_attribute is_checked is_editable is_enabled is_hidden is_visible missing_refs snapshot diff is_native",
    "waiting": "observations wait_for wait_for_function wait_for_load_state wait_for_request wait_for_response",
    "frames": "frames frame_click frame_content frame_evaluate frame_fill frame_rect",
    "requests": "request mock_response modify_request route_from_har clear_intercepts set_extra_headers websocket_log hosts",
    "cookies and storage": "cookies set_cookie set_cookies delete_cookies storage set_storage save_state",
    "scripts and devtools": "evaluate add_script add_style cdp_send cdp_close devtools start_tracing stop_tracing "
                            "capture_failure explore",
    "dialogs": "arm_dialog handle_dialog",
    "sign-ins": "set_auth auth_check find_probe add_virtual_authenticator remove_virtual_authenticator export_credentials "
                "import_credentials warm",
    "people and challenges": "await_human handoff_state pause resume clear_challenge read_challenge blocking_challenge "
                             "apply_token arm_solver",
    "limits": "block_private_networks set_allow scope_blocks set_noise set_tag",
}

# for methods whose docstring would only repeat their name; selector is a ref such as e12, or CSS
NOTES = {
    "add_script": "Put a script on the page, from a url or as text.",
    "add_style": "Put a style sheet on the page, from a url or as text.",
    "cdp_send": "Send Chrome a raw DevTools command for the active tab, such as Page.getLayoutMetrics.",
    "clear_intercepts": "Undo every mock_response, modify_request and block.",
    "cookies": "The cookies, or those that urls would get.",
    "delete_cookies": "Delete every cookie of the profile.",
    "diff": "New requests, errors, navigations and cookie changes since the last diff, or since a seq.",
    "dispatch_event": "Fire a DOM event on an element, with event_init as its properties.",
    "expect_download": "Click something and wait for the file it downloads.",
    "expect_popup": "Click something and wait for the tab it opens.",
    "get_attribute": "One attribute of an element.",
    "goto": "Open an address; wait_until is load, domcontentloaded, networkidle or commit.",
    "locator_click": "Click the one element with this text, or role and name, or label.",
    "locator_fill": "Fill the one field with this label, placeholder, or role and name.",
    "mock_response": "Answer requests that match a URL pattern with this response instead of the server's.",
    "modify_request": "Change the headers, body or method of requests that match a URL pattern.",
    "observe": "The older numbered list of elements; view and aria_snapshot are shorter.",
    "page_state": "URL, title, accessibility snapshot and changes. Start with dom_cursor='' and use dom_patch=true for range edits or dom_patch=sparse to also allow row edits.",
    "query": "The elements that match, with tag, text and whether they show.",
    "route_from_har": "Answer requests from a HAR file.",
    "save_state": "Write cookies and storage to storage_state.json in the profile.",
    "scroll": "Scroll by amount pixels, or a selector into view.",
    "set_content": "Replace the page with this HTML.",
    "set_cookie": "Add one cookie: name, value, and url or domain and path; expires, httpOnly, secure and sameSite if needed.",
    "set_extra_headers": "Send these headers with every request of the session.",
    "set_input_files": "Put files, given by absolute path, into a file field.",
    "set_storage": "Set one key of localStorage, or of sessionStorage.",
    "snapshot": "Everything at once: page text, cookies, requests, and on request a picture and storage.",
    "start_tracing": "Record a Playwright trace; stop_tracing writes it to a file.",
    "storage": "localStorage and sessionStorage of the page.",
    "wait_for": "Wait for an element to be visible, hidden, attached or detached, or for the address to match url.",
    "wait_for_function": "Wait until a JavaScript expression is true.",
}


def _doc(name, whole=False):
    text = inspect.getdoc(getattr(Session, _method(name))) or NOTES.get(name) or ""
    return text if whole else text.split("\n\n")[0].replace("\n", " ")


def _method(name):
    name = ALIASES.get(name, name)
    if name.startswith("_") or name in _HIDDEN:
        return None
    attr = inspect.getattr_static(Session, name, None)
    if attr is None or isinstance(attr, (property, staticmethod, classmethod)) or not callable(attr):
        return None
    return name


def exists(name):
    return _method(name) is not None


def names():
    found = [n for n in dir(Session) if _method(n)]
    return sorted(found + [a for a in ALIASES if _method(a)])


def _unknown(name):
    near = difflib.get_close_matches(str(name), names(), 4)
    return NotFound(f"unknown command '{name}'" + (f"; there is {', '.join(near)}" if near else ""))


def groups():
    """{area: [name]} for every command there is; one that no area names is under "more"."""
    known, out = names(), {}
    for area, listed in GROUPS.items():
        out[area] = [n for n in listed.split() if n in known]
    rest = sorted(set(known) - {n for listed in out.values() for n in listed})
    return {**out, "more": rest} if rest else out


def help_text(words=""):
    """What an agent reads: the names by area, or with ``words`` how to call the commands they fit."""
    words = " ".join(str(words or "").lower().split())
    areas = groups()
    if not words:
        return ("Commands by area. help NAME, help AREA or help WORD says how to call them; args go by name.\n"
                + "\n".join(f"{area}: {' '.join(listed)}" for area, listed in areas.items()))
    if _method(words):
        row = describe(words)[0]
        doc = _doc(words, whole=True)
        like = dict.fromkeys([n for n in names() if words in n and n != words] + [n for n in areas.get(words, ()) if n != words])
        return "\n".join(filter(None, [row["signature"], doc, f"see also: {' '.join(like)}" if like else ""]))
    rows = {r["name"]: r for r in describe()}
    found = areas.get(words) or [n for n, r in rows.items() if words in n or words in r["doc"].lower()]
    if not found:
        raise _unknown(words)
    return "\n".join(f"{rows[n]['signature']}  {rows[n]['doc']}".rstrip() for n in found)


def check_tab_selector(name, args, tab):
    """Check before --tab takes a lease or changes the session's focus."""
    if (tab is not None and name in ("switch_page", "close_page", "release_tab")
            and ("target_id" in args or "stream_id" in args)):
        raise UsageError("omit --tab when using a selector from pages(identify=True)")


def parameters(name):
    target = _method(name)
    if not target:
        raise _unknown(name)
    return [p for p in inspect.signature(getattr(Session, target)).parameters if p != "self" and p not in _CALLABLES]


def describe(name=None):
    """[{name, signature, doc}] for one command or all of them."""
    out = []
    for n in [name] if name else names():
        target = _method(n)
        if not target:
            raise _unknown(n)
        fn = getattr(Session, target)
        sig = inspect.signature(fn)
        kept = [p for p in list(sig.parameters.values())[1:] if p.name not in _CALLABLES]
        sig = str(sig.replace(parameters=kept))
        out.append({"name": n, "signature": f"{n}{sig}", "doc": _doc(n)})
    return out


def plain(value):
    """A JSON-safe copy of a command result."""
    if isinstance(value, (bytes, bytearray)):
        return {"base64": base64.b64encode(bytes(value)).decode()}
    if isinstance(value, enum.Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return plain(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    return value


async def call(session, name, args=None, positional=()):
    target = _method(name)
    if not target:
        raise _unknown(name)
    if _CALLABLES & set(args or {}):
        raise UsageError(f"{', '.join(_CALLABLES & set(args))} takes a function, so it works from Python only")
    method = getattr(session, target)
    try:
        inspect.signature(method).bind(*positional, **(args or {}))
    except TypeError as exc:
        raise UsageError(f"{describe(name)[0]['signature']}: {exc}") from None
    result = method(*positional, **(args or {}))
    if inspect.isawaitable(result):
        result = await result
    redact = getattr(session, "redact", None)
    return redact(plain(result)) if redact else plain(result)
