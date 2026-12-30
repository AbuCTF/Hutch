"""Host callbacks are independent registrations, even during dispatch."""

import gc
import weakref

import pytest

from hutch import Session


@pytest.fixture(params=["capture", "pause", "disconnect"])
def source(request, tmp_path):
    session = Session("local", str(tmp_path), headless=True)
    if request.param == "capture":
        return session.context.subscribe, lambda: session.context.log_entry({"entry": {"text": "local"}})
    if request.param == "pause":
        def pause():
            session.pause("review")
            session.resume()

        return session.on_pause, pause

    def disconnect():
        session._browser = object()
        session._on_browser_gone()

    return session.on_close, disconnect


def test_release_is_idempotent_and_specific_to_one_registration(source):
    subscribe, emit = source
    seen = []

    def receive(*args):
        seen.append("value")

    first = subscribe(receive)
    subscribe(lambda *_: seen.append("middle"))
    second = subscribe(receive)
    second()
    second()
    emit()
    assert seen == ["value", "middle"]
    first()
    first()


def test_registration_changes_apply_to_the_next_dispatch(source):
    subscribe, emit = source
    seen = []

    def once(*args):
        seen.append("first")
        release()
        subscribe(lambda *_: seen.append("new"))

    release = subscribe(once)
    subscribe(lambda *_: seen.append("last"))
    emit()
    assert seen == ["first", "last"]
    emit()
    assert seen == ["first", "last", "last", "new"]


def test_used_release_handle_does_not_keep_callback_alive(source):
    subscribe, emit = source

    def receive(*args):
        pass

    reference = weakref.ref(receive)
    release = subscribe(receive)
    release()
    del receive
    gc.collect()
    assert reference() is None
    emit()
