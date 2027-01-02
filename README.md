# `Hutch`

Hutch is a browser automation toolset built on the real Google Chrome. It launches the Chrome already on
your machine as an ordinary process, attaches over CDP, and drives it for an agent, a script or a person:
persistent profiles, native input, annotated page snapshots, network capture and replay, and a
DevTools-level view of every page.

![An agent's view of a sign-up form: every control labelled by the reference it acts on, the password masked before the shot is taken.](docs/annotated-masked.png)

## What it is

- **Real Chrome, persistent profiles.** Cookies, storage and history stick, so a used profile looks used.
  Run several for several accounts.
- **An agent's hands.** `hutch-mcp` serves the browser as tools; the same session drives from Python and
  the `hutch` CLI.
- **Snapshots an agent can read.** Every actionable element boxed and labelled by the reference it acts on,
  and the page read as an accessibility tree instead of a wall of pixels.
- **Secrets it types but can't read.** A `{{name}}` value is typed into the page and never returned.
  Passwords, one-time codes, masked and credential-named fields come back `[masked]`, and are masked in
  screenshots too. That holds for every spelling a page or a request gives them: URL-encoded, HTML-escaped, or inside
  base64, as in a sign-in header.
- **Challenges.** Clicks a Turnstile or reCAPTCHA checkbox like a person. Waits out walls that need no
  click (Cloudflare "Just a moment", Anubis and POWBlock proof of work) and returns once the site loads.
  For the ones it won't clear (hCaptcha, other vendors) it hands back the sitekey and state for a solver or
  a human.
- **The tester kit.** Explorer, network capture and replay, login and TOTP health, a scoped network guard,
  load-aware pacing. Detail under [Reference](#reference).

## It reads as a real browser

Fresh profile, real GPU, no proxy. The headed browser gets no injected scripts, no fingerprint presets,
and no UA, timezone, locale, GPU or viewport overrides, so a site sees the real Chrome on the real machine.

bot.sannysoft.com reads every check as human, down to the host's own Intel and Mesa WebGL:

![bot.sannysoft.com: WebDriver missing, Chrome present, real Intel/Mesa WebGL, every row green.](docs/sannysoft-pass.png)

CreepJS reports 0% headless and 0% stealth, on the real Intel GPU:

![CreepJS: 0% headless, 0% stealth, GPU Google Inc. (Intel) ANGLE Mesa, confidence high.](docs/creepjs-tile.png)

The reCAPTCHA v3 demo scores 0.9 on a cold profile:

![reCAPTCHA v3 demo: score 0.9.](docs/recaptcha-v3.png)

And the Cloudflare managed challenge clears with no clicks:

![ScrapingCourse Cloudflare challenge: you bypassed the Cloudflare challenge.](docs/cloudflare-pass.png)

## Numbers

Measured runs only. Every cell is a real run on the date and build named. Nothing is projected or
vendor-claimed. N is small and the losses are listed.

**This build.** Hutch 0.38, Chrome 158, fresh residential profile, 2026-11-30. Reproduce with
`hutch selftest --json out.json`.

- `hutch selftest` 10 of 10. CreepJS 0% / 0%, Sannysoft clean, BrowserScan Normal, rebrowser all green,
  deviceandbrowserinfo "human".
- `navigator.webdriver` false. UA and GPU are the host's. JA4 and the HTTP/2 settings hash equal an
  untouched Chrome 158 (`t13d1517h2_8daaf6152771_cb7bf5808d99`).
- reCAPTCHA v3 scored 0.9 cold. A real hCaptcha widget passed with no image grid on a clean profile.
  Turnstile, non-interactive and managed, passed with 0 to 1 click.

**Drivers compared.** One run per cell (N=1), Chrome 156, Hutch 0.32.3, residential IP, no proxy,
2026-11-21. Raw data `bench/stealth-bench-camoufox.json`; reproduce `python bench/stealth_bench.py`.

| Page | Hutch (Patchright) | plain Playwright | Camoufox |
|---|---|---|---|
| CreepJS | pass, 0% / 0% | pass | pass |
| reCAPTCHA v2 (checkbox) | pass, 6.1 s, 1 click | pass, 7.1 s | pass, 25.3 s, 2 clicks |
| Cloudflare Turnstile | pass, 3.7 s, 1 click | pass, 4.4 s | pass, 6.3 s |
| Cloudflare managed | pass, 19.0 s, 0 clicks | pass, 36.7 s | fail, stuck 38 s+ |
| `Runtime.enable` leak | no leak | leaks | n/a (Firefox) |

**Where it does not win.**

- Hardest Cloudflare gates: standalone nodriver clears what the Patchright path does not. A third-party
  sweep of 31 Cloudflare sites (N=3, one IP, one OS) scored nodriver 28, Patchright 25, Camoufox 25, plain
  Playwright 24. A managed page nodriver answered in about 9 to 36 s returned 403 to the Patchright path on
  the same IP (2026-11-08, Chrome 156). nodriver is AGPL; Hutch keeps Patchright and routes the rest to a
  person or a solver.
- hCaptcha solver *services*: when an hCaptcha does raise an image grid (likelier cold than warm), the paid
  solver services return `ERROR_CAPTCHA_UNSOLVABLE`. That is a limit of the solver market, not the browser.
  Hutch surfaces the sitekey and state for a vision solver, and a warm profile usually skips the grid.
- Above roughly load 20 on 4 cores, challenge pages time out. Run on a quiet box.

The driver table (Chrome 156, Hutch 0.32.3) and the current-build numbers (Chrome 158, Hutch 0.38) are
different dates and machines. They are not merged.

## Quickstart

One command installs Hutch, and it needs nothing beforehand: not Python, not administrator rights.

```bash
curl -fsSL https://hutch.abu.rocks | sh
```

On Windows, in PowerShell:

```powershell
irm https://hutch.abu.rocks/ps1 | iex
```

It says what goes where, then asks before each thing it changes outside `~/.hutch`: installing Chrome if there is
none, your PATH, and the settings of the agents it finds (Claude Code, Codex, Cursor, VS Code, Claude Desktop,
Gemini CLI, Copilot CLI, OpenCode). `hutch setup` asks the same questions again at any time.

```bash
hutch open work https://example.com   # a window with a profile of its own, which stays signed in
hutch connect                         # add Hutch to your agents, and start the server once to see that it answers
hutch doctor                          # check everything; each problem comes with the command that fixes it
```

Then give your agent a task: "Use hutch to open news.ycombinator.com and give me the top three titles." It works in a
tab of its own. Your tabs and sign-ins stay untouched.

**Updating and going back.** `hutch update` installs the new version beside the current one and tries it first, so a
failed update changes nothing. `hutch update --back` returns to the version before. `hutch update 0.47.20` takes that
release, and so does the installer: `curl -fsSL https://hutch.abu.rocks | HUTCH_REF=v0.47.20 sh`, or in PowerShell
`$env:HUTCH_REF='v0.47.20'; irm https://hutch.abu.rocks/ps1 | iex`.

The public shell and PowerShell URLs follow the current installer on `master`. Both installers use
the latest GitHub Release by default. Starting in 0.65.3 a numbered `HUTCH_REF` requires a matching
release wheel and checksum. If the release metadata is missing or inconsistent, check the version
and connection before retrying. Branch names still select source archives. Clear `HUTCH_REF` in
PowerShell with `Remove-Item Env:HUTCH_REF` to return to the default. See
[offline release verification](docs/release-verification.md) for the limits of version pinning.

On Linux and macOS, a second installer that detects a running installation exits with code 1.
Wait for the first installer to finish. Its log stays in `$HUTCH_HOME/logs/install.log`
(default `~/.hutch/logs/install.log`). The installer removes its temporary release metadata on exit,
including when it cannot fetch a release or you decline the installation.

**Removing.** `hutch uninstall` takes Hutch out of your agents, your PATH and `~/.hutch`. Profiles, sign-ins and
secrets stay, unless you add `--profiles`.

**Without questions.** `HUTCH_YES=1` answers yes to all of them; with no terminal the installer changes nothing outside
its own folders. The top of [install.sh](install.sh) lists the other settings. As a plain Python package:
`uv tool install "hutch[all] @ git+https://github.com/AbuCTF/Hutch"`.

**Cloud sessions.** `hutch connect --project .` adds Hutch to a repository's own settings and writes a short guide for
agents, so a session that starts from that repository can install Hutch by itself and use it from the shell.

From Python:

```python
from hutch import Pool

async with Pool() as pool:
    session = await pool.create("work")          # headed, persistent profile in ~/.hutch/profiles/work
    await session.goto("https://example.com")
    await session.click("text=More information")
    print(await session.snapshot())              # accessibility tree, the way an agent reads a page
```

### Embedding Hutch

See the [embedded JSON contract](docs/embedded.md) and [platform matrix and WSL migration](docs/platforms.md) before choosing a runtime.

For the core Python package, choose the Playwright driver explicitly. The default driver requires
the optional `patchright` extra. Check the runtime inside the environment that will run the browser:

```python
from hutch import Pool, doctor

async def read_local_page(executable, profile_root, page_url):
    status = doctor.embedded_status(browser=executable)
    if status["state"] == "blocked":
        raise RuntimeError(status["code"])
    async with Pool(base_dir=profile_root) as pool:
        session = await pool.create("preview", browser=executable, driver="playwright",
                                    private=True, headless=True)
        await session.goto(page_url)
        return await session.snapshot()
```

Use a trusted absolute executable path and a fresh, application-owned profile root per session.
Pool discovers existing profiles in that root. Closing the pool stops owned browsers and leaves
profile data on disk. Remove disposable roots only after shutdown.

For a burst of jobs, start one pool in a fresh root and give each job a
unique session name. Jobs share driver startup, while each new private
session gets its own browser and profile. Close each session when its job
ends. Bound the batch size as the pool keeps closed sessions by name.
Reopening a name reuses its profile. See [pool lifecycle](docs/events.md#pool-lifecycle).

To measure this locally, run `python -m pytest -q -s bench/pool_burst.py`
with the development dependencies, Chrome and both drivers installed.
The loopback benchmark runs ten jobs in pairs with separate pools, then
ten with a shared pool. Each job checks that the form starts empty and
that only its own record appears after reload. Total seconds include pool
startup and shutdown. Pair timings exclude the shared pool's outer setup
and teardown. Compare totals on the same host and account for cache warming.

`doctor.embedded_status(browser=...)` returns a JSON-compatible dictionary. Schema 1 has
`schema`, `version` (Hutch), `python`, `driver` (`playwright`), `driverVersion` (nullable), `state` and
`code`. A blocked check reports `DRIVER_MISSING`, `BROWSER_MISSING` (including unresolved selectors)
or `BROWSER_NOT_EXECUTABLE`. Otherwise state is `unprobed` and code is null. This checks package
metadata and the selected file without starting a process or inspecting agent settings or profiles.
Use a local page and verify its contents to establish readiness. The schema describes this response
only. It makes no compatibility claim about CDP or other protocols.

For one download at a time, use `await session.expect_download("a", save_path=destination)`.
It observes the first terminal download in the session after the initial cursor, including downloads
from other tabs. The timeout covers the event wait after the click. For observation, save
`cursor = session.events.last` before the action, then use
`await session.events.wait(cursor, {"download"}, timeout=5)`. This returns retained matches in sequence
order or an empty list on timeout. Canceling a wait releases it. Advance by the last returned `seq`.
The session retains 500 events across all types. Download states include `started`, `completed` and
`canceled`. URL, filename, tab, byte count and final path can be absent. Delivery can include duplicates.
Verify the saved file before using it.

For bounded, metadata-only replay with loss and shutdown signals, see [Session observations](docs/events.md).

## Reference

**How a browser starts.**

```
chrome --user-data-dir=<profile> --no-first-run --no-default-browser-check
       --password-store=basic --use-mock-keychain --remote-debugging-port=<free port>
       [--restore-last-session] [--class=<name>] --start-maximized
```

That is the whole command line. The debugging port is a free, non-zero port on 127.0.0.1. Hutch launches
Chrome itself and skips Patchright's `--disable-blink-features=AutomationControlled` and `--no-sandbox`,
which trip Chrome's "unsupported flag" bar. Patchright stays the driver because it does not leak
`Runtime.enable`. `--restore-last-session` keeps cookies so a profile stays signed in; the tabs it would
reopen are deleted first unless the profile was made with `restore=True`. On a visible browser Hutch did
not start, an agent works in a tab of its own, never the person's.

**Agent tools (MCP).** `hutch-mcp` serves `hutch_sessions`, `hutch_navigate`, `hutch_do`, `hutch_interact`,
`hutch_observe`, `hutch_page_state`, `hutch_content`, `hutch_screenshot`, `hutch_evaluate`, `hutch_network`,
`hutch_request`, `hutch_devtools`, `hutch_explore`, `hutch_events`, `hutch_cookies`, `hutch_pages`,
`hutch_handoff`, `hutch_auth` and `hutch_call`. Everything an agent reads is taken from what Chrome already
knows, so the page cannot tell it is watched. Network capture carries bodies, timing, TLS and the cookies
each response set (names, not values); the repeater resends any captured request from the tab's own origin;
DevTools exports HAR and names the API paths and source maps the page's scripts reference.

**Repeated page reads.** Use `await session.page_state(dom_cursor="")` to start
[conditional reads](docs/events.md#conditional-page-reads). Pass the returned cursor
to omit an identical accessibility tree on the next read. CLI and MCP consumers
can opt in through the generic `page_state` command.

**Many steps in one call.** `hutch_do` takes steps written one a line, runs them in order and answers with what
changed on the page. A target is a ref, a ref with its name (checked before anything is pressed) or a name alone:

```
type "Full name" "Mira Vogt"
select "Country" "Switzerland"
click "Create account" => "Welcome"
```

`=> "text"` waits until that text shows. A step waits up to 5 s for the element it names, never guesses between two
of one name, and says what covers a control. The first line that cannot be done ends the run. Pages come back as the
text a person would read, with a ref on what can be used; a long list loses its middle, `find "words"` searches it and
`look 40-200` prints it. `replace "Letter" "old words" "new words"` changes one part of a text and leaves its format
and the page's undo alone; it does nothing unless the words are there exactly once. `press Enter` is a key, `press
"Enter"` an element of that name. From Python it is `await session.do(steps)`, from a shell `hutch call <name> do '<steps>'`.

In `click e12 "Send"`, the name checks the ref. If the ref disappears, Hutch stops even
when exactly one other button has that name. Use `look` or `find` and verify the new
target before acting. Use `click "Send"` for a deliberate name-only lookup.

For a shorter model reply, set `max_chars` on `hutch_do`, run `hutch do work 'look' --max-chars 512`
or use [batch_text in Python](docs/embedded.md#agent-feedback). The minimum is 256 characters.
Leave the option out for the usual output. The CLI rejects combining it with `--json`.
For `check` and `uncheck`, a failed state read stops the step. If the page already set the
requested state while waiting for approval, Hutch leaves the control alone.

A batch runs sequentially. `done` counts step handlers that returned, including a step that triggered a
subsequent policy stop. A positive `limit` in seconds gives the steps one shared budget. Hutch checks it before
starting each line. Approval pauses, cleanup and final observation can extend elapsed time. Cancellation stops
later lines and propagates to the caller. A timed-out click may already have submitted a form. Check the resulting
state before retrying any unfinished action. Hutch does not replay the batch or undo earlier effects.

If a tab unexpectedly closes or changes between steps, the batch stops before the next action.
Select the intended tab and read it again. Explicit tab commands and followed popups can change tabs.

Use `await session.do(steps, report=True)` or `hutch call work do 'click "Save"' report=true` to add
a [per-step report](docs/events.md#action-boundaries) with status, target IDs and observation cursors.
Python callers can [pause at copy and cut shortcuts](docs/events.md#copy-and-cut-shortcuts)
to capture an application-owned value before another step runs.

`click "Delete" in "INV-12"` picks the one of many that shares a row, a card or a section with those words.
In a list that reuses rows, try `scroll region "Entries" until "INV-12"`
and then `click "Save" in "INV-12"`. The search checks overlapping views
of the panel. Use a visible record identifier for the click.
Use the complete identifier if it contains digits. `INV-12` won't match
`INV-120`. Text and headings inside a row, list item or article stay within it.
With `before=callback`, Hutch checks that the selector still identifies the
same control and nearby text after review. If the row changed, read the
current list and request a new decision.

`news` shows only what is new on a page since the last `news`, also when that was yesterday or another program. `read
[...document.links].map(a => a.href)` answers with what the JavaScript gives, and Chrome's own engine stops it at the
first thing that could change the page, its storage or a server.

**A job done once runs again without a model.** `save_route new-invoice` keeps the steps an agent has just carried out,
with elements by name instead of by ref and a `{word}` in place of everything it typed:

```
open https://app.example/invoices
click link "New invoice"
type textbox "Customer" "{customer}"
click button "Save" => "Invoice saved"
```

`route new-invoice customer="Nord"` is then one more step, for an agent or from a shell. When the page has changed it
stops, says which step failed and what is there now, and the agent does that one step, goes on with `from=3` and puts
the route right with `change_route`. A route never leaves the sites it was made on, asks `before` like any other step,
and is a small text file in the profile: `routes new-invoice` gives it as `text`, and `save_route` takes that text in
another profile or on another machine, with its sites. An agent hears of a site's routes when it opens that site.

A program that drives Hutch can be asked before each step: `session.do(steps, before=callback)` awaits
`callback(step, element)` right before the step acts, with the element's role, name, link, frame and the button a form
would be sent with, and stops when the answer is not True, or when the page changed in the meantime.
If the batch is cancelled during approval, Hutch cancels the pending callback and waits for its cleanup
before propagating cancellation. A late approval cannot authorize the cancelled action. Callbacks should
release resources promptly in `finally` and propagate cancellation. A callback that never returns can
delay cancellation indefinitely.
`session.answer_dialogs(callback)` does the same for a site's own dialogs.

`session.hold_loads(callback)` asks before any page loads, in every tab and whoever started it: a link, a form, each hop
of a redirect, a new tab, a download, an address the person typed. Chrome waits with the request until the callback
answers. Only `True` lets it go; a refused load leaves the page as it is and the agent reads the reason. Chrome's
"Preload pages" is off meanwhile, because a site could otherwise have pages fetched ahead without a question.

`session.hold_writes(callback)` asks before anything a page sends leaves the browser: forms, what scripts, frames and
workers send, and what a page sends as it closes. The callback gets the address, the method, the fields by name (a
file by its name and size, a password as "…"), the tab and frame it comes from, and the step of the agent that was
running. So a person can be asked "POST /order item=lamp, pieces=3?" and not only whether a button may be pressed.
Only `True` sends; `False` drops quietly, anything else ends the agent's run with the reason. `let=["beacon",
"*.sentry.io"]` names what goes without a question. It does not see messages over a WebSocket, or a GET that changes
something.

**A person can watch and take over.** `view = await session.watch(on_frame, on_page, width=1280, height=800, scale=2)`
hands a program the tab as pictures while it changes, sharp on fine screens, and follows the session from tab to tab, also
while a page load waits for an answer. `view.send(event)` passes on the person's mouse, keys, pasted text and back or
forward, `on_page` tells address, title and an opened list. A page that rests costs nothing, a slow viewer never sees
old pictures, and `bars=False` shows pages without scrollbars, as a phone does.

**Who can drive the browser.** Hutch's browser listens on a control port of this computer, so that the command line,
an agent and a person's window can share it. That port has no password: any program here, also one of another user, can
find it, read the profile's sign-ins and act in it. `Pool.create(name, private=True)` leaves the port out. Then only the
program that started the browser can drive it, and the browser ends with that program; `Pool.get(name, launch=True,
private=True)` does so for a profile that had a port before. `hutch open` still opens such a profile for a person,
without a way in for agents. Pages can tell: `navigator.webdriver` is true. It keeps out programs that look for a way in,
not one that may debug your other programs or read your files: on Linux any program of the same user can read the cookie
file of a profile, private or not.

`HUTCH_TOOLS=lean` in the server's environment offers only `hutch_do`, `hutch_screenshot` and `hutch_call`, which
reach everything the full list does for about a tenth of its tokens: `hutch connect --few-tools`. Single tools can be
added by name, as in `HUTCH_TOOLS=lean,network,request`. With less than the full list the agent need not name a session:
the first call opens one called `agent` (`HUTCH_SESSION` changes that). `bench/web` measures it against browser-use.

For MCP retries, supply a unique nonblank string as `call_id` and reuse it only with the same tool
and arguments. All tool selections, including `lean`, advertise it. Omit the field entirely if
you do not need a retry ID. An empty or invalid ID stops the call before dispatch.
One server retains up to 32 IDs. A retry joins pending work or replays a retained result.
If all slots are pending, a new ID gets a busy error before dispatch. Wait for a slot.
Completed results can be evicted and restarting the server clears all IDs. Verify the
application's receipt before repeating a write whose outcome is unknown.

Several agents can work at the same time. In one session each has a tab of its own and the sign-ins are shared; with a
session name of its own an agent gets a browser and a profile of its own. Where there is no screen, as in a cloud
container, the browser runs without a window and the first answer says so. What a page can have written stands between
`<untrusted_web_content>` tags; Hutch's own words stand outside.

**After an action.** Hutch returns once the page has had 400 ms with no DOM change and no network event,
counted from the end of the action, and no request younger than 1.5 s is still open. A slow answer or a
debounced search lands in the state you get back, and a long poll does not hold it. A click that changed
nothing returns after 150 ms. `HUTCH_SETTLE=full` restores the older, fixed wait. `hutch_interact` takes
`steps`, up to 8 actions in one call: it checks every ref first and stops at the first error, URL change,
new tab, dialog or challenge. A state or observe output over 30k characters loses lines from its middle,
not its end, so a dialog or banner appended last still shows.

**Page text is marked as untrusted.** The page state after an action, observe output, `hutch_content` text,
the annotated-screenshot legend and step results come back inside `<untrusted_web_content>` tags. The page
can't close the tags early, because any copy of the tag in its text is escaped. Hutch's own notes, hints
and errors sit outside the tags, and the server's instructions tell the agent to read what's inside as data,
never as instructions. This is a defence against prompt injection from hostile pages. JSON tools (network,
evaluate, events, page_state) are unchanged.

**Explorer.** `hutch_explore` maps the app on the active tab like a tester: every control clicked, every
field filled with a marker, every write held and classified before it may leave. `writes="none"` (default)
refuses them all; `writes="own"` lets your own creates and updates through but still blocks deletes,
sign-outs and password or email changes. Links off-origin are answered 204 and listed under `external`.

**CLI.**

```
hutch open <profile> [url]       open a browser, on a new profile if the name is new
hutch login <profile> [url]      sign in yourself, in a window without automation
hutch list, close, copy, delete  your profiles
hutch export, import             move a profile to another computer, sign-ins included
hutch do <profile> '<steps>'     several steps, then what changed
hutch call <profile> <cmd> ...   any session command (hutch call help); --tab N|agent picks the tab
hutch connect, disconnect        agents
hutch setup, doctor, update      this computer
```

`hutch help all` lists every command, `hutch help <command>` explains one. Results go to stdout and everything else to
stderr. `--json` prints JSON where a command has data to give, `--quiet` leaves only results and errors, `--yes` answers
the questions. The exit code is 0 when it worked, 1 when it failed and 2 for a command written wrong. The earlier
names (`browse`, `ps`, `stop`, `clone`, `destroy`, `mcp install`) still work.

## License

MIT, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Redistributors should also retain the notices of the exact dependencies they ship, including transitive dependencies and the Playwright driver.

Hutch makes a browser behave like a browser. It does not defeat paywalls, rate limits or access controls.
Use it on sites and accounts you are allowed to use; staying within a site's terms and the law is on you.
