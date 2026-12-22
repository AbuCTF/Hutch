"""How the command line talks: one place for colour, tables, progress, questions and errors.

Results go to stdout, everything about the work goes to stderr. Colour, spinners and questions appear only on
a terminal; a pipe gets plain text it can parse, and never a question it cannot answer.
"""

import contextlib
import itertools
import json
import os
import re
import shutil
import sys
import threading
import time

quiet = False
assume_yes = False
_colour = None  # None: decide per stream

_CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}


class Fail(Exception):
    """A failure the person can act on: what went wrong, and what to do about it."""

    def __init__(self, message, hint=None, code=1):
        super().__init__(message)
        self.message, self.hint, self.code = message, hint, code


def configure(*, colour=None, is_quiet=False, yes=False):
    global quiet, assume_yes, _colour
    quiet, assume_yes, _colour = is_quiet, yes, colour


def prepare_streams():
    """Text from a page can hold any character, so a narrow codepage must not end the command. A Windows pipe
    defaults to the old codepage; the programs reading ours expect UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError, OSError):
            if os.name == "nt" and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
    if os.name == "nt":
        _enable_windows_colour()


def _enable_windows_colour():
    with contextlib.suppress(Exception):
        import ctypes
        kernel = ctypes.windll.kernel32
        for handle in (-11, -12):
            mode = ctypes.c_uint32()
            h = kernel.GetStdHandle(handle)
            if kernel.GetConsoleMode(h, ctypes.byref(mode)):
                kernel.SetConsoleMode(h, mode.value | 4)


def is_terminal(stream=None):
    stream = stream or sys.stdout
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _coloured(stream):
    if _colour is not None:
        return _colour
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if os.environ.get("FORCE_COLOR", "0") not in ("", "0"):
        return True
    return is_terminal(stream)


def paint(text, *styles, stream=None):
    if not styles or not text or not _coloured(stream or sys.stdout):
        return text
    return f"\x1b[{';'.join(_CODES[s] for s in styles)}m{text}\x1b[0m"


def _can_draw(stream):
    try:
        "✓›…".encode(stream.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


_MARKS = {"ok": ("✓", "ok", "green"), "warn": ("!", "!", "yellow"), "fail": ("✗", "x", "red"),
          "none": ("·", "-", "dim")}
_OLD_CONSOLE = {"✓": "√", "✗": "×"}


def _old_console(stream):
    """The console window of older Windows has a font without a check mark or a spinner's dots."""
    return os.name == "nt" and is_terminal(stream) and not (os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))


def mark(kind, stream=None):
    stream = stream or sys.stdout
    drawn, plain, colour = _MARKS[kind]
    if _old_console(stream):
        drawn = _OLD_CONSOLE.get(drawn, drawn)
    return paint(drawn if _can_draw(stream) else plain, colour, stream=stream)


def width():
    return shutil.get_terminal_size((100, 24)).columns


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_COMMAND = re.compile(r"\s+(hutch|curl|irm|export|sudo|git) ")


def fold(text, stream=None, margin=0):
    """On a terminal, long lines break between words and keep their indent. A line that holds only a command
    stays whole, so that it can be copied."""
    if not is_terminal(stream):
        return text
    room = max(width() - margin, 30)
    return "\n".join(_fold_line(line, room) for line in text.split("\n"))


def _fold_line(line, room):
    if len(_ANSI.sub("", line)) <= room or _COMMAND.match(line):
        return line
    start = re.match(r"\s*", line).group()
    first, _, rest = line[len(start):].partition(" ")
    hang = start + ("  " if len(_ANSI.sub("", first)) == 1 else "")  # under the text, not under its mark
    lines, current = [], start + first
    for word in rest.split(" "):
        if len(_ANSI.sub("", f"{current} {word}")) > room:
            lines.append(current.rstrip())
            current = hang + word
        else:
            current += " " + word
    return "\n".join([*lines, current])


def out(text=""):
    """The result itself; printed even with --quiet."""
    print(text)


def say(text=""):
    """A confirmation a person likes and a script does not need."""
    if not quiet:
        print(fold(text))


def note(text=""):
    """About the work, not its result."""
    if not quiet:
        _flush()
        print(fold(text, sys.stderr), file=sys.stderr, flush=True)


def _flush():
    """In a pipe stdout waits in a buffer, and what was said first would come last."""
    with contextlib.suppress(OSError, ValueError):
        sys.stdout.flush()


def error(failure):
    _flush()
    print(fail_text(failure.message, failure.hint), file=sys.stderr, flush=True)


def data(value):
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def fail_text(message, hint=None, stream=None):
    """On a terminal the advice gets a line of its own. In a pipe it stays on the same line: programs that run
    hutch keep the last line of its errors."""
    stream = stream or sys.stderr
    name = paint("hutch:", "red", stream=stream)
    if not is_terminal(stream):
        return f"{name} {message}" + (f" ({hint})" if hint else "")
    lines = fold(message + (f"\n{hint}" if hint else ""), stream, margin=7)
    return f"{name} " + lines.replace("\n", "\n       ")


def clip(text, limit):
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:max(limit - 1, 0)] + ("…" if _can_draw(sys.stdout) else ".")


def table(headers, rows, *, shrink=None):
    """Columns as wide as their content. On a terminal the column named by `shrink` gives way when the line
    would wrap; in a pipe nothing is ever cut."""
    rows = [[str(c) for c in r] for r in rows]
    sizes = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    if shrink is not None and is_terminal():
        over = sum(sizes) + 2 * (len(sizes) - 1) - width()
        if over > 0:
            sizes[shrink] = max(sizes[shrink] - over, len(headers[shrink]), 8)
    last = len(headers) - 1

    def line(cells):
        return "  ".join(clip(c, sizes[i]).ljust(sizes[i]) if i != last else clip(c, sizes[i])
                         for i, c in enumerate(cells)).rstrip()

    out(paint(line(headers), "dim"))
    for r in rows:
        out(line(r))


def size(count):
    """Bytes as a person reads them."""
    if count < 1024:
        return plural(int(count), "byte")
    count /= 1024
    for unit in ("KB", "MB", "GB"):
        if count < 1024 or unit == "GB":
            return f"{count:.1f} GB" if unit == "GB" else f"{count:.0f} {unit}"
        count /= 1024


def path(text):
    """A path the way people write it."""
    text, user = os.path.normpath(text), os.path.normpath(os.path.expanduser("~"))
    return "~" + text[len(user):] if os.path.normcase(text).startswith(os.path.normcase(user) + os.sep) else text


def ago(seconds):
    if seconds < 60:
        return "just now"
    for step, name in ((60, "minute"), (3600, "hour"), (86400, "day")):
        following = {60: 3600, 3600: 86400, 86400: float("inf")}[step]
        if seconds < following:
            n = int(seconds // step)
            return f"{n} {name}{'s' if n != 1 else ''} ago"


def plural(n, one, many=None):
    return f"{n} {one if n == 1 else many or one + 's'}"


def listing(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}" if names else ""


def can_ask():
    return is_terminal(sys.stdin) and is_terminal(sys.stderr)


def ask(question, *, default=True, unattended=False):
    """A yes or no question. --yes answers yes. Without a terminal nobody can answer, so it returns
    `unattended` at once."""
    if assume_yes:
        return True
    if not can_ask():
        return unattended
    choice = "[Y/n]" if default else "[y/N]"
    while True:
        print(fold(f"{question} {paint(choice, 'dim', stream=sys.stderr)} ", sys.stderr), end="", file=sys.stderr, flush=True)
        try:
            answer = input().strip().lower()
        except EOFError:
            note()
            return False
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


class progress:
    """`with progress("Installing Hutch") as step:` shows a spinner on a terminal and leaves one finished line.
    Set step.done to change what the finished line says."""

    def __init__(self, label, done=None):
        self.label, self.done, self._stop = label, done, threading.Event()
        self._thread = None

    def __enter__(self):
        self.start = time.monotonic()
        if not quiet and is_terminal(sys.stderr) and _can_draw(sys.stderr) and os.environ.get("TERM") != "dumb":
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()
        return self

    def _spin(self):
        for frame in itertools.cycle("-\\|/" if _old_console(sys.stderr) else "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"):
            seconds = int(time.monotonic() - self.start)
            tail = f" {seconds} s" if seconds >= 3 else ""
            sys.stderr.write(f"\r\x1b[2K  {paint(frame, 'cyan', stream=sys.stderr)} {self.label}"
                             f"{paint(tail, 'dim', stream=sys.stderr)}")
            sys.stderr.flush()
            if self._stop.wait(0.08):
                return

    def __exit__(self, kind, _exc, _tb):
        self._stop.set()
        if self._thread:
            self._thread.join()
            sys.stderr.write("\r\x1b[2K")
        if kind is None:
            note(f"  {mark('ok', sys.stderr)} {self.done or self.label}")
        elif not issubclass(kind, (KeyboardInterrupt, SystemExit)):
            note(f"  {mark('fail', sys.stderr)} {self.label}")
        return False


def nearest(word, known):
    import difflib
    found = difflib.get_close_matches(word, list(known), n=1, cutoff=0.6)
    return found[0] if found else None
