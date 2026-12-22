"""Jobs an agent has done once, kept as steps that run again without a model.

A route is a small text file in the profile: the steps of ``Session.do`` with elements by name instead of by ref, and a
{word} wherever a value goes that differs from time to time. It says where it stopped when the page has changed, so that
an agent can do that one step by hand and put it right.

    # Creates an invoice.
    # hosts: app.example
    open https://app.example/invoices
    click button "New invoice"
    type textbox "Customer" "{customer}"
    click button "Save" => "Invoice saved"

What was typed is never kept: it becomes a {word}, since it may be private."""

import json
import os
import re
import urllib.parse

from . import reader
from .errors import NotFound, UsageError

_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_WORD = re.compile(r"(?<!\{)\{([a-z_][a-z0-9_]*)\}(?!\})")   # {{name}} is a stored secret, which stays as it is
_SECRET = re.compile(r"^\{\{[^{}]+\}\}$")
_GIVEN = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)=(?:"((?:[^"\\]|\\.)*)"|(\S+))')


def _folder(profile_dir):
    return os.path.join(profile_dir, "hutch_routes")


def _path(profile_dir, name):
    if not _NAME.match(str(name)):
        raise UsageError(f"{str(name)[:60]!r} can't be the name of a route: small letters, digits, - and _")
    return os.path.join(_folder(profile_dir), name + ".txt")


def host_of(url):
    return urllib.parse.urlsplit(url or "").netloc.rsplit("@", 1)[-1].lower()


def _is_script(step):
    return step.split(None, 1)[0].lower() == "read"  # there {a} is JavaScript


def needs(steps):
    return list(dict.fromkeys(_WORD.findall("\n".join(s for s in steps if not _is_script(s)))))


def load(profile_dir, name):
    """{name, about, hosts, steps, needs}"""
    try:
        with open(_path(profile_dir, name), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        known = names(profile_dir)
        raise NotFound(f"there is no route {name!r}" + (f"; there is {', '.join(known)}" if known else "")) from None
    about, hosts, steps = parts("\n".join(lines))
    return {"name": name, "about": about, "hosts": hosts or [], "steps": steps, "needs": needs(steps)}


def names(profile_dir):
    try:
        found = os.listdir(_folder(profile_dir))
    except OSError:
        return []
    return sorted(f[:-4] for f in found if f.endswith(".txt") and _NAME.match(f[:-4]))


def store(profile_dir, name, about, hosts, steps):
    from .steps import parse  # which reads routes
    path = _path(profile_dir, name)
    parse("\n".join(steps))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "w", encoding="utf-8") as f:
        f.write(text({"about": about, "hosts": hosts, "steps": steps}))
    os.replace(path + ".new", path)
    return load(profile_dir, name)


def text(route):
    """A route as one text, which is how it is kept and how it travels to another profile or machine."""
    notes = "".join(f"# {' '.join(part.split())}\n" for part in (route["about"], "hosts: " + " ".join(route["hosts"]))
                    if part.strip())
    return notes + "\n".join(route["steps"]) + "\n"


def parts(written):
    """(about, hosts, steps) of a text: hosts is None when it names none."""
    lines = [line.strip() for line in str(written).splitlines() if line.strip()]
    notes = [line[1:].strip() for line in lines if line.startswith("#")]
    hosts = next((n[len("hosts:"):].split() for n in notes if n.startswith("hosts:")), None)
    return " ".join(n for n in notes if not n.startswith("hosts:")), hosts, [line for line in lines if not line.startswith("#")]


def delete(profile_dir, name):
    load(profile_dir, name)
    os.remove(_path(profile_dir, name))


def usage(route):
    """The line that runs it."""
    return " ".join([f"route {route['name']}"] + [f'{word}="…"' for word in route["needs"]])


def filled(route, given):
    """The route's steps with the values in their places. A value stays one text, or one part of an address."""
    missing = [word for word in route["needs"] if word not in given]
    extra = [word for word in given if word not in route["needs"]]
    if missing or extra:
        raise UsageError(f"the route {route['name']} " + (f"needs {', '.join(missing)}" if missing else
                         f"takes {', '.join(route['needs']) or 'no values'}, not {', '.join(extra)}") + f": {usage(route)}")
    if any("{{" in str(value) for value in given.values()):
        raise UsageError("a value can't name a stored secret; write {{name}} in the route's own step")

    def fill(step):
        if _is_script(step):
            return step
        out, at = [], 0
        for text in re.finditer(r'"(?:[^"\\]|\\.)*"', step):
            out += [_WORD.sub(lambda m: urllib.parse.quote(str(given[m[1]]), safe=""), step[at:text.start()]),
                    _WORD.sub(lambda m: json.dumps(str(given[m[1]]), ensure_ascii=False)[1:-1], text[0])]
            at = text.end()
        return "".join(out) + _WORD.sub(lambda m: urllib.parse.quote(str(given[m[1]]), safe=""), step[at:])

    return [fill(step) for step in route["steps"]]


def call(line):
    """What ``route NAME from=3 word="value"`` asks for: (name, first step, values)."""
    name, _, rest = line.split(None, 1)[1].strip().partition(" ") if len(line.split(None, 1)) > 1 else ("", "", "")
    given, at = {}, 0
    rest = rest.strip()
    while at < len(rest):
        m = _GIVEN.match(rest, at)
        if not m:
            raise UsageError(f'a route takes its values as word="value", not {rest[at:].strip()[:40]!r}')
        given[m[1].lower()] = json.loads(f'"{m[2]}"', strict=False) if m[2] is not None else m[3]
        at = m.end()
    first = given.pop("from", "1")
    if not str(first).isdigit() or int(first) < 1:
        raise UsageError("from= takes the number of the step to go on with")
    return name, int(first), given


def compose(done):
    """The steps that were carried out, as a route's: (steps, hosts). ``done`` are Run's notes about them."""
    steps, words, hosts = [], {}, []   # words: {word: what was typed}
    for note in done:
        step = note["step"]
        if step.verb == "read":
            steps.append(step.line)
            continue
        for host in map(host_of, (note["url"], note["after"])):
            if host and host not in hosts:
                hosts.append(host)
        line = [step.verb]
        if step.target is not None:
            line.append(_portable(step.target, note, step))
        if step.to is not None:
            line += ["to", _portable(step.to, note, step)]
        known = dict(words)
        if step.verb == "type":
            secret = _SECRET.match(step.args[0])
            line.append(_quote(step.args[0]) if secret else _word(line[-1], step.args[0], words))
            line += ["enter"] if step.args[1] else []
        elif step.verb == "replace":
            line += [_word("old", step.args[0], words), _word("new", step.args[1], words)]
        elif step.verb == "dialog":
            line += ["accept" if step.args[0] else "dismiss"] + ([_word("answer", step.args[1], words)] if step.args[1] else [])
        elif step.verb == "press":
            line.append(step.args[0] if step.args[0].strip() and '"' not in step.args[0] else _quote(step.args[0]))
        elif step.verb == "scroll":
            sign, screens, until = step.args
            line += (["up"] if sign < 0 else []) + (["until", _quote(until)] if until else [f"{screens:g}"])
        elif step.verb == "wait":
            text, seconds, gone = step.args
            line += (["gone"] if gone else []) + [_quote(text), f"{seconds:g}"]
        else:
            line += [_quote(a) if step.verb in ("select", "upload") else str(a) for a in step.args]
        expect = step.expect or (_outcome(note, words) if note is done[-1] and step.verb not in ("news", "dialog") else None)
        if expect:
            line += ["=>", _quote(expect)]
        steps.append(_general(" ".join(line), known))
    return steps, hosts


def _quote(text):
    return json.dumps(text, ensure_ascii=False)


def _portable(target, note, step):
    """An element by name, as it can be found again on another day."""
    if target.ref is None:
        return str(target)
    for snapshot in note["pages"]:
        found = reader.named(snapshot, target.ref) if snapshot else None
        if found:
            role, name, beside = found
            return f"{role} {_quote(name)}" + (f" in {_quote(beside)}" if beside else "")
    if target.name:
        return _quote(target.name)
    raise UsageError(f"the step {step.verb} {target} used an element without a name of its own, so it can't be found again; "
                     "give the steps yourself and name something next to it")


def _word(field, value, words):
    """A {word} for what was typed, made from the name of the field it went into."""
    named = re.search(r'"((?:[^"\\]|\\.)*)"', field)
    base = "_".join(re.findall(r"[a-z0-9]+", (named[1] if named else field).lower())[:3]) or "text"
    if base == "from" or base[0].isdigit():
        base = "_" + base
    word, n = base, 2
    while word in words and words[word] != value:
        word, n = f"{base}_{n}", n + 1
    words[word] = value
    return _quote("{" + word + "}")


def _general(line, words):
    """What was typed earlier and shows up again, such as in the name of a search result, becomes the same {word}."""
    def fill(text):
        for word, value in words.items():
            value = _quote(value)[1:-1]
            if len(value) > 2:
                text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", lambda _: "{" + word + "}", text)
        return text
    return re.sub(r'"(?:[^"\\]|\\.)*"', lambda m: fill(m[0]), line)


def _outcome(note, words):
    """A heading or message that came with the last step, to know by it next time that the job is done."""
    before, after = note.get("outcome") or (None, None)
    if not after:
        return None
    seen = {line.text.strip() for line in reader.lines(before)} if before else set()
    for line in reader.lines(after):
        text = line.text.strip()
        if line.role in ("heading", "status", "alert") and text not in seen:
            text = text.removeprefix("## ").removeprefix(f"{line.role}: ")
            if 2 < len(text) <= 80 and not re.search(r"\d", text) and not any(v and v in text for v in words.values()):
                return text
    return None
