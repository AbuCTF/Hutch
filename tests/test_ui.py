import io
import sys

import pytest

from hutch import ui


class _Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    ui.configure()
    yield
    ui.configure()


def test_colour_only_on_a_terminal_and_never_with_no_color(monkeypatch):
    assert ui.paint("x", "red", stream=io.StringIO()) == "x"
    assert ui.paint("x", "red", stream=_Terminal()) == "\x1b[31mx\x1b[0m"
    monkeypatch.setenv("NO_COLOR", "1")
    assert ui.paint("x", "red", stream=_Terminal()) == "x"


def test_advice_has_its_own_line_on_a_terminal_and_stays_on_the_line_in_a_pipe():
    ui.configure(colour=False)
    assert ui.fail_text("it broke", "do this", stream=_Terminal()) == "hutch: it broke\n       do this"
    assert ui.fail_text("it broke", "do this", stream=io.StringIO()) == "hutch: it broke (do this)"


def test_a_table_never_cuts_anything_in_a_pipe(capsys):
    ui.table(("NAME", "ADDRESS"), [("a" * 60, "https://example.com/" + "b" * 200)], shrink=0)
    header, row = capsys.readouterr().out.splitlines()
    assert header.startswith("NAME") and "a" * 60 in row and "b" * 200 in row


def test_a_table_gives_way_in_the_named_column_on_a_narrow_terminal(monkeypatch):
    screen = _Terminal()
    monkeypatch.setattr(sys, "stdout", screen)
    monkeypatch.setattr(ui, "width", lambda: 40)
    ui.configure(colour=False)
    ui.table(("NAME", "STATE"), [("n" * 80, "closed")], shrink=0)
    lines = screen.getvalue().splitlines()
    assert all(len(line) <= 40 for line in lines) and lines[1].endswith("…  closed")


def test_nobody_is_asked_without_a_terminal(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked"))
    monkeypatch.setattr(ui, "can_ask", lambda: False)
    assert ui.ask("Go on?") is False
    assert ui.ask("Go on?", unattended=True) is True
    ui.configure(yes=True)
    assert ui.ask("Go on?") is True


@pytest.mark.parametrize("typed, default, answer", [("", True, True), ("", False, False), ("n", True, False),
                                                    ("Yes", False, True)])
def test_answers(monkeypatch, typed, default, answer):
    monkeypatch.setattr(ui, "can_ask", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: typed)
    assert ui.ask("Go on?", default=default) is answer


def test_quiet_keeps_results_and_drops_the_rest(capsys):
    ui.configure(is_quiet=True)
    ui.say("done")
    ui.note("working")
    ui.out("result")
    seen = capsys.readouterr()
    assert seen.out == "result\n" and seen.err == ""


def test_progress_in_a_pipe_leaves_one_line(capsys):
    with ui.progress("Working") as step:
        step.done = "Worked"
    with pytest.raises(ValueError), ui.progress("Working"):
        raise ValueError
    lines = capsys.readouterr().err.splitlines()
    assert [line.split()[-1] for line in lines] == ["Worked", "Working"] and "\r" not in "".join(lines)


def test_sizes_and_times():
    assert [ui.size(n) for n in (0, 1, 900, 2048, 5 * 1024 ** 2, 3 * 1024 ** 3)] == [
        "0 bytes", "1 byte", "900 bytes", "2 KB", "5 MB", "3.0 GB"]
    assert [ui.ago(s) for s in (5, 60, 7200, 90000)] == ["just now", "1 minute ago", "2 hours ago", "1 day ago"]
    assert ui.listing(["a", "b", "c"]) == "a, b and c" and ui.listing([]) == ""


def test_long_lines_break_between_words_and_commands_stay_whole(monkeypatch):
    monkeypatch.setattr(ui, "is_terminal", lambda stream=None: True)
    monkeypatch.setattr(ui, "width", lambda: 40)
    text = ("Your profiles are still here. Installing Hutch again finds them.\n"
            "  ! Found one agent, a second agent and a third agent.\n"
            "  hutch open work https://example.com/a/long/address")
    assert ui.fold(text).split("\n") == [
        "Your profiles are still here. Installing", "Hutch again finds them.",
        "  ! Found one agent, a second agent and", "    a third agent.",
        "  hutch open work https://example.com/a/long/address"]
    monkeypatch.setattr(ui, "is_terminal", lambda stream=None: False)
    assert ui.fold(text) == text
