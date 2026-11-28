# Hutch

Real Google Chrome, driven. Hutch starts the Chrome you already have as an ordinary process on a profile of
its own, attaches to it, and gives an agent, a script or a person the same browser: persistent profiles,
native input, and a DevTools-level view of every page.

Nothing is faked. There are no injected stealth scripts, no fingerprint presets, no user-agent, timezone or
viewport overrides, and no warning-bar flags. A site sees the real browser on the real machine, so there is
nothing for it to catch out.

## Install

Requires Python 3.10+ and Google Chrome (Linux, macOS or Windows).

```bash
uv tool install "hutch[mcp] @ git+https://github.com/AbuCTF/Hutch"
hutch doctor
```

## How a browser starts

```
chrome --user-data-dir=<profile> --no-first-run --no-default-browser-check
       --password-store=basic --use-mock-keychain --remote-debugging-port=<free port>
       [--restore-last-session] [--class=<name>] --start-maximized
```

That is the whole command line. Two details matter:

- The debugging port is a free, non-zero port on 127.0.0.1. Chrome reports `navigator.webdriver = true`
  when it is started with port 0 or `--enable-automation`, and false with a real port.
- Hutch launches Chrome itself and attaches with Patchright over CDP. Patchright's own launcher adds
  `--disable-blink-features=AutomationControlled` and `--no-sandbox`, which put Chrome's "unsupported
  command-line flag" bar on screen, so Hutch never uses it. Patchright stays as the driver because it
  does not leak `Runtime.enable`.

`--restore-last-session` keeps session cookies, so a profile stays signed in across launches. The tabs it would
reopen are deleted first unless the profile was created with `restore=True`, so a relaunch never loads a page on
its own.

On a visible browser Hutch did not start (an attached one, or a window left open for a person), an agent works in
a tab of its own and never in the person's tabs. The next run reuses that tab when no other agent holds it, so tabs
do not pile up across runs, and only the tabs the agent drives are watched (network, log, websockets), since every
watched tab costs work on each request. `hutch tabs <name>` lists a browser's tabs and the agent holding each, and
`--close N ...` closes them. `hutch call <name> --tab agent <cmd>` (or `--tab N`) drives the tab an agent such as the
MCP server holds.

Each profile refuses extensions the operating system pushes into every Chrome (KDE's Plasma integration,
vendor add-ons), so no outside script runs in its pages. Stopping a pool closes the browsers it started,
with their whole process group; pass `keep_windows=True` to leave headed windows open for a person.

Checked on Chrome 158, Linux: rebrowser bot-detector all green, browserscan Normal, deviceandbrowserinfo
"human", incolumitas OK, CreepJS 0% headless and 0% stealth, TLS and HTTP/2 fingerprints identical to an
untouched Chrome.

## Use

```python
from hutch import Pool

async with Pool() as pool:
    session = await pool.create("work")          # headed, persistent profile in ~/.hutch/profiles/work
    page = await session.new_page()
    await session.goto("https://example.com")
    await session.click("text=More information")
    print(await session.snapshot())              # accessibility tree, the way an agent reads a page
```

Profiles keep cookies, storage and history between runs, so a profile that has been used looks like one.
Run several for several accounts.

## Layers

| Layer | Modules |
|---|---|
| Launch and profiles | `browser.py`, `driver.py`, `pool.py` |
| Session and pages | `session.py` |
| Hands | `session.py` actions, `human.py`, `secrets.py` (values agents type as `{{name}}` and never see) |
| Eyes | `snapshot.py`, `context.py` (network and console), `events.py`, `artifacts.py` |
| Challenges | `challenge.py`, `handoff.py` (hand the window to a person and wait) |
| Explorer | `explore/` (map an app, hold and classify every write) |
| Surfaces | `mcp.py`, `cli.py`, `commands.py`, `doctor.py` |
| Guard (opt-in) | `netproxy.py`, `netguard.py` (keep a browser off private networks) |

## For agents

`hutch-mcp` serves the tools: `hutch_sessions`, `hutch_navigate`, `hutch_interact`, `hutch_observe`,
`hutch_page_state`, `hutch_content`, `hutch_screenshot`, `hutch_evaluate`, `hutch_network`, `hutch_request`,
`hutch_devtools`, `hutch_explore`, `hutch_events`, `hutch_cookies`, `hutch_pages`, `hutch_handoff`, `hutch_auth` and
`hutch_call`.

Everything below is read from what Chrome already knows, so the page cannot tell it is being watched.

- Network (`hutch_network`): every request with type, status, headers, captured text bodies, transfer
  size, timing phases (dns, connect, tls, wait, download), server address, TLS details, redirect source,
  frame, service-worker origin and the cookies each response set (names and attributes, never values).
  Its `log` list is the browser's own console: failed loads, CSP and security violations, deprecations.
- Repeater (`hutch_request`): resend a captured request (by `seq`) or a new one, with method, url, headers and
  body edited, from the session's tab on that origin, so it carries real Chrome's TLS, the tab's cookies and
  the app's CORS context. Headers a page may not set are left to the browser and listed; the response comes
  back with status, headers and body. The browser never follows a redirect itself: Hutch follows one only
  while it stays on the request's host (or one you list), and returns any other unfollowed with its location.
- Elements (`hutch_devtools panel=elements`): one element's attributes, box, computed styles and HTML.
- Sources (`panel=sources`): the scripts a page loaded and the captured text of any of them.
- Routes (`panel=routes`): the API paths, same-site URLs, GraphQL operations and source maps named in the
  page's scripts, each path marked with whether the app has requested it yet, unrequested first. With
  `maps=true` it reads the source maps on the page's host (and any `hosts` you add) the way DevTools does,
  lists the original files and searches their code too.
- Application (`panel=application`): cookies, local and session storage, IndexedDB, CacheStorage, service
  workers.
- Performance (`panel=performance`): navigation and paint timings, resource totals by type.
- WebSockets (`panel=websockets`): sockets and their frames.
- HAR (`panel=har`): every captured request as a HAR 1.2 file.
- JavaScript: `hutch_evaluate` runs in an isolated world the page cannot see, or in the page itself.
- Big pages: the page state an action returns stops at 30,000 characters; `hutch_content` and `hutch_evaluate` take
  `path` to write a whole page or result to a file. `networkidle` waits at most 10 s after load, since a page that
  holds a connection open (a listen channel, a chat widget) never goes quiet, and says so.
- Challenges (`hutch_call clear_challenge`): passes a Turnstile or reCAPTCHA checkbox the way a person does and
  reports `clear`, `passed` or `grid-required`; another vendor's challenge on screen (hCaptcha, Arkose,
  DataDome, HUMAN press-and-hold, GeeTest, AWS WAF and more) comes back `unsupported` with its name, and
  every vendor the page shows signs of (Akamai, Kasada and Imperva sensors included) is listed.
- Page `console.*` calls need `Runtime.enable`, which pages can detect, so they are only captured with
  `driver=playwright`, on pages you own.

Secrets stay out of what an agent reads. Values typed as `{{name}}` come back as `{{name}}`, and the value of any
password, one-time-code, CSS-masked or credential-named field on the page comes back as `[masked]`. A field with no
label of its own counts when the text a person would read as its label names a secret (API Key, Client secret), and
so does a key-shaped value, in a field or shown as text, under a label naming a key or secret or beside a rotate,
regenerate or reveal button. So does any value held under a credential-named key (`apiKey`, `token`, `secret`,
`password`, `Authorization`, `Cookie` and the like) in a JSON or form body or a header list. Once seen, a value stays masked everywhere for the session: in
every snapshot, network body, DevTools panel, HAR file and command result.

### Explorer

`hutch_explore` (or `session.explore()`) maps the app on the active tab like a tester: every control clicked (including
divs and rows that only have a click listener or a pointer cursor, which the accessibility tree misses), every
field filled with a unique marker, every write held in the browser and classified before it may leave.
`writes="none"` (default) refuses them all, so the app is mapped without being changed; `writes="own"` lets creates
and updates of your own data through and still refuses deletes, sign-outs and password or email changes. It reports
states, endpoints and whether each ran, held writes with their class, external links, and where a marker typed in
one place showed up again. The tab never leaves the app: links and redirects to another origin, and links that
open a new tab, are answered with 204 No Content and listed under `external`.

## CLI

```
hutch browse <name> [url]    open a persistent browser
hutch call <name> <cmd> ...  run any session command (hutch call help); --tab N|agent picks the tab
hutch ps / stop / clone / profile export|import / tabs / attach / doctor / gc
```

## License

MIT, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Dependencies are Apache-2.0 or MIT.

Hutch makes a browser behave like a browser. It does not defeat paywalls, rate limits or access controls.
Use it on sites and accounts you are allowed to use; staying within a site's terms and the law is on you.
