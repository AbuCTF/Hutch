# Changelog

All notable changes per release. The subject of each release commit is its version
and the body is its bullets; this file collects them newest-first.

## v0.65.3

Changes since the published v0.58.7 release

- Added offline embedded discovery, platform diagnostics and explicit history selection by tab or target.
- Added bounded session observations with cursor replay, loss counts and terminal signals, plus correlated download events.
- Added opt-in step reports. Batches stop on expired budgets and unexpected tab changes. Cancellation waits for approval cleanup.
- Improved shutdown, relay cleanup and concurrent installer logging.
- Shell and PowerShell installers now require a matching wheel and checksum for numbered releases. Older tags without those assets cannot be installed by version with these scripts.
- Added offline bundle verification and a Windows validation kit. See the platform matrix for remaining validation gaps.

## v0.38.4

- cli: `hutch mcp install --client claude|codex|cursor|vscode|claude-desktop` wires the mcp server into a client, an idempotent merge that leaves other servers alone
- install: hands-off install.sh + install.ps1 (install hutch[all], find or offer chrome, run doctor, wire detected clients, uninstall one-liner); default extras mcp -> all so the patchright driver works on first run
- ci: github actions (ci, nightly, release) and scripts/smoke.py, create -> launch -> screenshot -> destroy on linux, macos and windows

## v0.38.3

- session: auth_check no longer reads a 302 to an authenticated page (one that merely carries 'auth', like ?authuser=0) as signed out; a redirect counts as logged out only on a real sign-in/out bounce, with 'auth' as an endpoint (/auth/, /oauth2/, /authorize), never a bare substring
- tests

## v0.38.2

- session: is_native() verifies bare host Chrome with no fingerprint spoofing (webdriver false, userAgent/platform/userAgentData agree on one OS, userAgent Chrome major matches userAgentData's), and returns the live gpu renderer, timezone and languages
- selftest: basics also reads the webgl renderer and userAgentData; its pass now requires a native verdict, and --json carries the full strings the console row truncated
- tests

## v0.38.1

- session: frame_rect(selector, name/url) returns an element's rectangle in page-viewport coords across a frame boundary, including a cross-origin OOPIF, to click a point inside it with mouse_click
- challenge: wording for the surfaced hcaptcha params matches the measured result -- the agent vision solver is the primary path, third-party solver services measure unreliable on hcaptcha
- tests

## v0.38.0

- session: refuse a request url/header/body or evaluate expression carrying the "[masked]" redaction marker
- session: mask password and secret fields before every screenshot, annotated screenshot and snapshot; opt out with mask_secrets=false
- session: adopt a live but untracked tab so a detached handle is not read as zero pages, nor a duplicate tab spawned
- session: observe, page_state and evaluate error "page detached" instead of returning empty; evaluate is time-boxed
- session: load (1-min, per-core) in status; clear_challenge max_load waits for the box to quiet before a challenge
- challenge: clear_challenge surfaces an hcaptcha's url, sitekey, rqdata and invisibility for an external or vision solver
- doctor: reports the machine load and warns when it is high
- cli: hutch screenshot masks secret fields, --reveal-secrets opts out
- tests

## v0.37.20

- session: networkidle waits for load, then at most 10 s for quiet, and notes a page that holds a connection open
- session: inner_text, inner_html, text_content and get_attribute learn and mask secrets like every other read
- session: explore takes one origin or a list; a json list given as a string is read as a list
- explore: allowed origins are normalised and anything that is not an http(s) origin is refused
- secrets: the password in a url's user:password@ is masked and remembered
- mcp: page state after an action stops at 30000 chars; hutch_content and hutch_evaluate take path
- cli: call --tab N|agent drives that tab, including the one an mcp server holds; tabs shows who holds each
- cli: browse says which display a headed window opened on
- selftest: removes its profile when done
- tests: each test's temp files and the run's are removed; pytest keeps tmp_path only for failures

## v0.37.19

- session: mask a field by the label a person reads; key-shaped values under a key label or beside rotate, regenerate or reveal
- session: redact the text given to unnamed buttons and links
- devtools: routes skips literals and map references no url parser accepts
- explore: a redirect to an unparseable location is held, not left paused
- tests

## v0.37.18

- session: on a browser it attached to, watch only the tabs it drives; every tab cost driver calls per request and a busy browser starved the loop
- session: goto on a shared browser reuses a tab an agent opened there and no live agent holds, instead of opening a new one each run
- session: close_page() closes the tab the session drives, never a person's tab it only looked at
- session: resolve each tab's target id once; warn when an attach meets many tabs
- cli: hutch tabs <name> --close N ... closes tabs over plain devtools, no attach
- tests: shared-browser reuse, watch scope, lease respect and tabs --close

## v0.37.17

- session: the repeater never lets the browser follow a redirect; every fetch is manual and hutch follows a hop only while it stays on the request's scheme and host (or one in hosts), switching to get on 303 and on 301/302 after a write; a redirect anywhere else comes back unfollowed with its status, absolute location and a note, and followed hops are listed under redirects
- devtools: a source map fetch never follows a redirect either, so a same-host map that points at a cdn is reported in map_errors and not fetched
- explore: the report adds unrequested_routes and graphql, the api paths and operations the page's scripts name that the app never called
- mcp: hutch_request takes hosts; descriptions say what is and is not followed
- tests: live loopback with a second host that records every hit: a same-host redirect is followed, a cross-host one is not, a 303 after a post becomes a get, a map redirecting off-host is never fetched; the explored widget page reports its never-called route

## v0.37.16

- challenge: detect() names every challenge vendor a page shows signs of, read over devtools without scripting it: frames, script urls, elements and cookie names, from the 2026-11-27 catalog with only signals that name the vendor (hcaptcha, arkose, datadome, human, aws waf, geetest, mtcaptcha, yandex, captchafox, procaptcha, tencent, amazon, vk, friendly, altcha, cap, akamai, kasada, imperva)
- challenge: clear() returns "unsupported" with the vendor in kind when an interactive one's frame or element is on screen, instead of "clear", and touches nothing; clear and unsupported carry vendors when there are any
- mcp: hutch_network takes types (keep only fetch, xhr, document, ...) and brief (one line per request: seq, method, url, status, type, size, ms), so an agent can scan a busy log cheaply and read one entry in full by seq
- tests: detection on a fake surface (hcaptcha visible, akamai and kasada present, no script run), unsupported vs clear, live loopback pages with an hcaptcha box, a px-captcha hold and a plain form, and the network types filter

## v0.37.15

- session: request(), a repeater; resends a captured request by seq or a new one, method, url, headers (merged by name) and body edited, from the session's tab on that origin through an isolated-world fetch, so it carries real chrome's tls, the tab's cookies and the app's cors context; headers a page may not set are left to the browser and listed under dropped, and the result carries status, headers, body, ms and the seq of its own captured entry, whose status and location fill in an unfollowed redirect
- mcp: hutch_request
- explore: a native select gets its next option instead of typed text, so its change handler fires
- tests: a captured post resent with an edited header and body carries the tab's cookie and not a forged one, an unfollowed redirect returns 302 and its location, credentials omit sends no cookie; the explored widget page has a select whose change is seen

## v0.37.14

- browser: forget_tabs empties every Sessions* folder; chrome's encrypted-session trial keeps a second copy in Sessions_Encrypted/ and restores from it, so a relaunch was reopening the last tabs again
- explore: clicks the controls the accessibility tree misses, elements with their own click listener and the outermost element of a pointer-cursor region (where frameworks delegate handlers), read from one DOMSnapshot; a region that wraps a real control or sits inside one is skipped, and these fill the form first like a button
- devtools: routes panel, the api paths, same-site urls, graphql operations and source maps named in captured, cached and inline scripts, each path marked requested or not, unrequested first, plus the third-party hosts they mention
- devtools: routes maps=true reads source maps on the page's host (and listed hosts) through the page like devtools does, lists the original files and searches their code
- mcp: hutch_devtools gains panel=routes, maps and hosts
- tests: forget_tabs folders, routes and source maps on fakes, a live page where a div listener and a delegated pointer row are explored and a served source map yields a hidden route

## v0.37.13

- browser: a relaunch never reopens the last session's tabs unless the profile was created with restore=True; --restore-last-session stays on because it is what keeps session cookies, and the saved tabs are deleted first (forget_tabs)
- secrets: values under credential-named keys (apikey, token, secret, password, authorization, cookie, session id) in json and form bodies, header and cookie lists are masked too, and once seen stay masked for the rest of the session
- authz: replays go out from each identity's own tab (an isolated-world fetch: real chrome, its cookies, the app's cors context), nobody from the owner's tab without credentials, so a bot gate no longer turns a bypass into "enforced"; the http client stays the fallback and the login probes' path
- explore: seconds budget (default 300, stop "time"), an "explore" event per action with running counts, and last_explore kept on the session and set to "interrupted" on cancel
- tests: relaunch keeps cookies but no old tab, har and network masking of a json apiKey, browser replay through a bot gate, time budget and interrupted-run partial report

## v0.37.12

- authz: scan replays only requests to the given hosts, by default the host of the owner's active tab, so an app's analytics, widget and third-party api calls are never replayed under other identities (before, a scan with no host replayed every captured host)
- mcp: hutch_authz takes hosts for scan
- tests: a third-party call captured during the owner's session is not replayed by a default scan

## v0.37.11

- secrets: the value of any password, one-time-code, css-masked or credential-named field is read in an isolated world before each snapshot and comes back as [masked] in aria and interactive snapshots, page_state, snapshot (network bodies included), content, devtools panels, har, evaluate, hutch call and mcp output; stored secrets still come back as {{name}}
- explore: the tab never leaves the app: main-frame redirects are checked at the cdp response stage before chrome follows them, and off-app links, off-app redirects and links that open a new tab are answered with 204 no content and listed under external
- explore: a goto back to a checkpoint that commits slowly is not a failure, and an error mid-run ends it with a partial report instead of losing it
- devtools: sources falls back to the frames' resource trees, so scripts loaded before hutch attached are listed and their text read from the browser cache
- tests: live masking test across eight output surfaces, live containment test for same-origin redirectors in-tab and in new tabs, unit tests for nested and encoded redaction and cached sources

## v0.37.10

- warm: default sites are general ones with no bug bounty program we test (github dropped: its program hosts are on bbp's deny list), and every visit is recorded as a "warm" event so warming is never unlogged traffic

## v0.37.9

- explore: session.explore() and the hutch_explore mcp tool map the app on the active tab (every control, unique markers in every field, every write held and classified) and report states, endpoints and whether each ran, held writes, external links and marker flows
- explore: writes="none" (default) refuses every write so an app is mapped without being changed; writes="own" lets own creates and updates through and still refuses deletes, sign-outs and credential changes
- explore: the origins list is the app's edge, not a filter: pages, scripts and images load from anywhere, links leaving it are not followed and writes to other origins are not sent
- tests: session-level live test proves writes=none sends nothing and writes=own creates but never deletes

## v0.37.8

- selftest: moved into the package as `hutch selftest [--json PATH] [--echo URL]`
- warm: session.warm() browses a few everyday sites like a person (open, read, scroll) in a tab of its own, so a profile carries the cookies, history and cache an aged browser has; reachable as `hutch call <name> warm` and through hutch_call

## v0.37.7

- challenge: the solver path catches the driver's own errors and RuntimeError instead of every exception (lint back to its pre-solver count)

## v0.37.6

- challenge: clear() and session.clear_challenge() take a solver; when a widget cannot be cleared in the browser (an image grid, or it never settles) its sitekey and variant are read from the widget frame and markup, the solver's token is put in the response fields and the widget's data-callback is called, status "solved"
- challenge: HUTCH_SOLVER names a command that reads one challenge as json on stdin and prints {"token": ...}, so the cli and mcp can use an outside solver without hutch knowing which
- verified end to end: 2captcha's recaptcha v2 demo through a gated solver bridge, server answered success

## v0.37.5

- devtools: hutch_devtools tool and Session.devtools with elements (attributes, box, computed styles, html), sources (scripts loaded and their captured text), application (cookies, local/session storage, indexeddb, cachestorage, service workers), performance (navigation, paint, lcp, resource totals by type), websockets and har panels, all read in patchright's isolated world or from captured traffic; rebrowser stays all green with every panel used
- network: each answer records server ip:port, tls protocol/issuer/subject/expiry, redirect source, frame for subframe requests, service-worker origin and set-cookie names with attributes (never values); scripts capture up to 8 mb
- websockets: sockets and their frames (direction, size, first 2 kb of text) are kept per context
- elements: a selector that matches nothing answers at once instead of waiting
- tests: unit tests for har, cookie shaping, enrichment, websocket frames and sources; a loopback live test drives every panel; the stray-browser reaper only kills browsers its own run started or that lost their starter, so concurrent test runs no longer kill each other's chrome
- readme: the agent section lists hutch_devtools and every panel

## v0.37.4

- network: every finished request carries chrome's own timing split into phases (dns, connect, tls, wait, download, total, in ms) and the bytes that crossed the wire, whichever of response and requestfinished arrives first
- log: the browser's own log (cdp log domain: failed loads, csp and security violations, deprecations, interventions) is captured per page without touching page javascript; rebrowser's runtimeEnableLeak stays green
- mcp: hutch_network returns the phases and a 'log' list, and its description says what each field means and that page console.* calls are not captured under patchright

## v0.37.3

- bench: selftest.py runs a fresh headed profile through rebrowser, deviceandbrowserinfo, browserscan, creepjs, sannysoft, recaptcha v3, both turnstile modes and the scrapingcourse cloudflare challenge, plus a tls echo; first run 10/10 (recaptcha 0.9, managed turnstile 1 click, cloudflare 0 clicks)

## v0.37.2

- snapshot: an interactive snapshot gives icon-and-text buttons and links the visible text their accessibility name missed (onidel's "google", "github" and "sign up with email" came out unnamed); icon-only controls keep their "near" hint
- tabs: choosing the tab to drive prefers real web pages over about:blank and browser-internal tabs, both for the tab in front at join and for the newest-tab fallback

## v0.37.1

- cli: --block-private and --humanize are on/off flags with --no-block-private and --no-humanize, so a profile created with the private-network guard can be switched back to a plain browser; before, recreating without the flag silently kept it

## v0.37.0

- launch: chrome is started as an ordinary process on its own profile and attached with patchright over cdp; the command line is user-data-dir, no-first-run, no-default-browser-check, password-store=basic, use-mock-keychain, remote-debugging-port, restore-last-session, class and start-maximized, nothing else
- launch: the debugging port is a free non-zero port, since port 0 or --enable-automation makes navigator.webdriver true; patchright's own launcher is never used because it adds --disable-blink-features=AutomationControlled and --no-sandbox, which show chrome's unsupported-flag bar
- profiles: extensions the system pushes into every chrome (kde plasma integration injected page-script.js into every page, including cloudflare's challenge frames) are marked uninstalled in each profile
- lifecycle: pool.stop closes the browsers it started and kills each browser's whole process group; keep_windows=True leaves headed windows for a person
- removed: the fenced engine, cage, display/xvfb, xinput, stealth injection, fingerprint presets, coherence, timezone/ua/client-hint/viewport/geolocation emulation, the in-page badge, camoufox and raw cdp drivers, the daemon, live view, warm/registry, health and the recorder
- ignore_https_errors uses Security.setIgnoreCertificateErrors instead of a warning-bar flag
- explore: the qa explorer (state graph, canaries, held and classified writes) on plain chrome
- tests: a shared fixture kills any chrome left on a test profile, adapted from the cdp test reaper in 6276dc9
- checked on chrome 158: rebrowser all green, browserscan normal, deviceandbrowserinfo human, creepjs 0% headless/stealth, recaptcha v3 0.9, turnstile managed passed with one click, cloudflare challenge passed with none
- readme: rewritten for the bare design

## v0.36.2

- (no notes)

## v0.35.0

- cage: pin reproducible Wayland-only artifact and remove privileged globals
- display: pass a preconnected outer fd and bind the private socket to one uid
- lifecycle: contain runtime writes and reap the exact process group without residue
- tests: cover artifact, environment, acl and cleanup invariants

## v0.34.0

- engine: add capability-gated bounded visible text observation
- protocol: validate per-session capability ceilings
- tests: prove text redaction bounds and runtime-domain avoidance

## v0.33.3

- proxy: authorize exact host and port before resolution
- security: canonicalize literal endpoints in fenced mode
- tests: reject ipv4 and ipv6 wrong-port borrowing

## v0.33.2

- proxy: require optional per-session authentication before resolution
- engine: keep fenced proxy credentials out of chrome arguments
- tests: prove unauthenticated local clients cannot borrow active proxy egress
- docs: describe the authenticated connection-proxy boundary

## v0.33.1

- engine: match hashed policy generations from external authorities
- engine: terminalize and log asynchronous request-gate failures
- tests: cover handler crashes and failed terminal browser close

## v0.33.0

- engine: add a policy-blind fenced chrome spi with signed request decisions
- engine: require pipe control, a connection proxy, and a confined environment
- tests: freeze the v1 manifest and prove fail-closed request gating
- docs: document the experimental fenced authority boundary

## v0.32.13

- warm: plan() builds a deterministic, per-profile warming itinerary over benign non-target sites
- warm: organic vs snapshot tiers (deep human dwell + scroll vs fast cookie seeding), one tier per profile
- warm: exclude_hosts guarantees warming traffic never touches a program target

## v0.32.12

- cli: registry advance sweeps the pool (or one program) through the warm lifecycle policy
- cli: registry ls gains a warmth column; show reports the profile's warmth score

## v0.32.11

- registry: record_use auto-advances a profile through the warm policy after each session
- registry: advance / advance_all apply warm.next_state, persisting only the profiles that move
- registry: a burned profile cools then retires on use; assigned profiles are left for release to move

## v0.32.10

- warm: lifecycle policy module — next_state advances fresh/warming/aging/ready on age + session banks
- warm: challenge-rate health gate cools then retires a doubted profile, with a minimum sample guard
- warm: is_ready claim gate and warmth_score for ranking the most-trusted ready profile first

## v0.32.9

- coherence: pre-launch self-gate refuses a persona whose layers contradict
- coherence: hard error on UA-os vs navigator.platform and UA-major vs sec-ch-ua mismatch
- coherence: warn on region-locale vs timezone and proxy-region drift; en-* never flagged
- coherence: HUTCH_COHERENCE=enforce|warn|off escape hatch
- session: run the gate at persona apply, warn-log soft issues, raise on hard ones

## v0.32.8

- fingerprint: pin persona UA + sec_ch_ua to the installed chrome major at generate time, retiring the stale chrome-137 preset pin (reuses session._match_engine)
- tests: repin to installed chrome, sec_ch_ua follows ua, preset literal stands when no chrome

## v0.32.7

- registry: hutch registry ls|show|import cli (which warmed identity serves which program)

## v0.32.6

- registry: tolerate non-dict tags and non-dict meta on import, skip odd shapes
- tests: odd-meta-shape import case

## v0.32.5

- registry: per-program warm-profile registry (hutch/registry.py, sqlite ~/.hutch/registry.sqlite) — claim/assign/release/retire/record_use/import over the existing profile dirs, no on-disk format change
- registry: claim() returns the same trusted identity for (program, role) each time; max one live profile per role; proxy-null legacy profiles quarantined on import (coherence/IP-pin rule)
- tests: registry crud, claim-returns-same, role conflict, import quarantine (12 cases)

## v0.32.4

- stealth: inject WebGL UNMASKED vendor/renderer per-persona, coherent with platform (mac->Apple/Metal, linux->Intel/Mesa, win->NVIDIA/D3D11) instead of a hardcoded windows GPU for every persona
- stealth: move the WebGL override out of the static evasion script into the per-fingerprint dynamic script

## v0.32.3

- version: hutch.__version__ and hutch --version read the checkout's pyproject.toml, so an editable install no longer reports the version it was installed at (0.30.0); an installed copy still uses its package metadata
- tests: the reported version is the one in pyproject.toml

## v0.32.2

- browser: the default launch carries no --disable-blink-features=AutomationControlled and no --test-type; with a port of its own navigator.webdriver is already false, and the flag was a fingerprinted switch that also painted an unsupported-flag bar taking 56px of the viewport (headless too)
- session: the playwright launcher drops --enable-automation from playwright's defaults; it alone keeps the AutomationControlled feature off (and --test-type headed) because playwright's own launch leaves webdriver on, noted where it is set
- tests: no launch path carries an automation tell, the cdp driver's default launch checked on the live process headless and headed (webdriver false, no infobar)
- readme: why the port is not 0, and what is left on the playwright-launched path

## v0.32.1

- browser: the debugging port is a free port of its own instead of --remote-debugging-port=0; chromium switches navigator.webdriver on for exactly port 0 (measured true on 0, false on any other port, headless and headed)
- browser: chrome writes DevToolsActivePort only for port 0, so publish_endpoint writes it for the port hutch chose and status, read_endpoint and other processes read it unchanged
- session: the playwright-launched path takes a free port too and publishes its endpoint, so cdp_endpoint and view still work
- tests: build_args never uses port 0, publish_endpoint round trip

## v0.32.0

- driver: cdp is a first-class driver beside playwright and patchright; hutch.cdpsession.CdpSession launches chrome natively and drives it through hutch.cdp alone, no automation library, never Runtime.enable, no init scripts, routes or emulation overrides
- driver: CdpPage is the slice of the playwright page api that session, the daemon and the mcp server read (goto with load waits, evaluate, content, screenshot, css-selector click/fill/type/press, mouse, keyboard, dialogs, popups, cookies, tabs, observe, humanize, clear_challenge); anything else raises Unsupported naming the call
- driver: headless cdp sessions still get the client-hint override that --user-agent blanks, read from a browser page instead of a routed tab
- driver: selectable as --driver cdp, Pool.create(driver="cdp"), "driver": "cdp" over mcp and the daemon; sticks to the profile
- driver: camoufox is an experimental driver on a patched firefox, same page api, community-recipe clear_challenge, no devtools protocol; hutch[camoufox] extra
- goto: nav_timeout per session (default 60s, --nav-timeout, create(nav_timeout=)) and goto(timeout=, retries=1): a load that times out is tried once more before the timeout is raised
- challenge: clear_challenge no longer says clear for a page that never loaded; a document still loading, a chrome error page or a failed navigation is load-failed, a widget on a slow page is still timeout
- leak: hutch.leak probes whether a driver switches on Runtime.enable (error name getter read twice on chrome 156, stack getter on older builds); hutch leakcheck shows playwright leaks, patchright and cdp do not; the classic stack trap no longer fires on chrome 156
- tests: cdp driver end to end, stalled and unreachable pages on every driver, leak probe with Runtime.enable switched on by hand as the control, camoufox skipped when not installed
- readme: cdp driver and its limits, nav_timeout, leakcheck, camoufox, load-failed; the five creepjs like-headless flags are the linux desktop baseline, hasKnownBgColor (ActiveText red) moves with no chrome flag

## v0.31.1

- repo: removed research notes, the stale architecture diagram and the site-specific login sample; examples/ now has hello.py, clear_challenge.py and a generic two-step login recipe
- repo: docstrings, help text and tests no longer name particular sites, programs or accounts; tests use example.com
- readme: rewritten for a first read: what hutch is, install (uv tool install and the script), hello world in cli and python, clear_challenge usage, xvfb prerequisite per distro
- install: uses an installed google chrome and fetches playwright's chromium only as a fallback; mentions xvfb for the virtual display
- doctor: a missing bundled chromium is informational when chrome is installed
- packaging: NOTICE, CONTRIBUTING, license-files, project urls and keywords; setuptools>=77 for the spdx license field
- git: .pytest_cache and uv.lock ignored

## v0.31.0

- browser: chrome is the default browser, the installed Google Chrome, never playwright's bundled chromium, chrome for testing or a headless-shell build; HUTCH_CHROME overrides the path, --browser chromium still asks for the bundled one
- browser: hutch never launches a browser on the everyday chrome, brave or edge profile (main_profile guard in spawn); hutch attach is the way to borrow that browser
- browser: headed chrome keeps navigator.webdriver false with --test-type beside the automation flag, so no unsupported-flag bar takes 56px of the viewport
- display: --display real|virtual|auto; virtual runs the headed browser on a private xvfb screen of 1920x1080 with a 32px top bar published as _NET_WORKAREA, no window manager to tile or resize it, host gpu webgl through the render node (swiftshader without one); auto picks it only where there is no desktop
- display: display numbers come from :90 up and are checked against x lock files and sockets, xvfb -displayfd is never used because it starts at :0 and can replace a running server's socket; -terminate ends the screen with its browser
- display: window is placed under the bar and sized to the work area, reporting screen 1920x1080, window 1920x1048, page 1920x961; creepjs like-headless 38% to 31%, sannysoft 31 of 31
- challenge: session.clear_challenge clicks a cloudflare turnstile or recaptcha v2 checkbox like a person on any driver; waits out "verifying", one click per appearance, grid-required when an image grid opens, hitl and no click for a session tagged forbids_bypass
- challenge: a cloudflare interstitial is never scripted while it is up, only read through devtools dom; polling its token field made it distrust the visit (0 of 16 before, 8 of 8 after)
- xinput: on a virtual screen the pointer and keys go through the x server's xtest extension, so clicks arrive with real screen coordinates instead of synthetic ones; plain xlib through ctypes
- cdp: thin devtools client over one websocket, never sends Runtime.enable or Console.enable; challenge.RawSurface runs clear_challenge on it
- netguard: a failed lookup is no longer cached as a verdict for 300s; it is retried 3 times, shared by concurrent requests for the same name and remembered 2s, private-address verdicts keep the full ttl
- teardown: closing a session no longer leaves resource warnings from detached browser and xvfb handles
- doctor: reports chrome as the default and whether xvfb is installed
- tests: display, xinput, cdp, challenge and netguard retry cases; default browser and main profile guard
- readme: virtual display, real chrome default, clear_challenge and the 2026-11-20 measurements

## v0.30.1

- status: hutch status, the daemon and mcp show a handoff another process is waiting on (state paused, pause_reason, waiting), read from the request in the profile
- status: hutch status says active for a browser running in another process instead of hibernated
- handoff: requests carry the waiter's pid; one left by a killed waiter is cleared instead of reported forever

## v0.30.0

- handoff: session.await_human(reason, until=, timeout=, poll=) pauses, saves a screenshot, emits a handoff event and waits for a person; returns resumed, cleared, timeout or closed with the session active again
- handoff: until="challenge" notices when no challenge page or unanswered turnstile, recaptcha or hcaptcha widget is left; also {"gone"}, {"visible"}, {"url"} or a callable. nothing is ever answered by hutch
- cli: hutch resume NAME lets a waiting session in any process carry on; hutch ps lists sessions waiting for a person
- daemon: await_human rpc; handoff reports what a session waits on; paused sessions are never reaped as idle
- mcp: hutch_handoff (await, status, resume); handoff events in tool results
- cli: hutch profile export/import carries a profile with its logins as an owner-only .tar.gz; import accepts only plain files under the archive root
- readme: hand it to a person

## v0.29.1

- status: hutch status and Session.status() show driver, block_private and humanize, which the daemon and mcp already reported

## v0.29.0

- deny: session.deny_hosts(check) refuses hosts that must never be contacted; checked by the request guard and, with the private-network block, by the proxy every connection goes through, so service workers and websockets are covered
- netproxy: denied hosts are refused before any lookup, with "blocked: denied host" so callers can tell a denial from a private address
- netguard: a resolver that fails in any way now counts as unresolvable, not a crash in its thread
- tests: deny decisions in the proxy and in a live session's guard and proxy
- readme: deny hosts

## v0.28.0

- human: opt-in humanize per session; curved mouse paths timed by fitts's law with a minimum-jerk profile, tremor, and an overshoot and correction on long moves
- human: clicks land near the centre, after a short settle, with a 55-130 ms hold; typing uses log-normal key gaps with pauses between words; scrolling goes in 100 px wheel notches
- human: click, fill, type, mouse move, mouse click and scroll use it when on; the flag sticks to the profile; --humanize on the cli, humanize on the daemon, client and mcp
- tz: under wsl on utc, browsers get the zone windows reports (tzutil, mapped to iana), since a utc browser on a home ip is a signal; TZ and persona zones still win
- tz: playwright-launcher sessions without a persona no longer default to new york time
- netguard: dns lookups run in daemon threads with a five-second deadline; a hung lookup (seen with wsl's dns tunnel) used to hold an executor worker forever and stop the program from exiting
- tests: path shape and timing, typing rhythm, trusted events in a real page, the windows zone mapping, and a hung lookup
- readme: human input, and the time zone finding behind it

## v0.27.0

- driver: per-session choice of playwright or patchright; patchright never sends runtime.enable or console.enable and evaluates in an isolated world
- driver: the choice sticks to the profile; --driver on the cli, driver on the daemon, client and mcp create
- driver: evaluate still reaches page globals under patchright, because hutch asks for the main world where callers expect it
- headless: --screen-info gives a real screen with a taskbar and a window that fits it, instead of 800x600 behind a larger window
- headless: --blink-settings gives a mouse pointer and hover, instead of any-pointer: none
- headless: pages get back the full client hints the user-agent switch blanks (full version list, architecture, bitness), read once per browser version and cached in the profile
- netproxy: block_private sessions run all traffic through a local proxy that resolves once, refuses internal addresses and connects only to the address it checked
- netproxy: closes dns rebinding, service-worker requests, page.route bypasses and websockets under patchright; loopback goes through it too
- netguard: the routing guard stays as the first line; under patchright it skips websocket routing and requires the proxy
- tests: proxy refusals, pinning and header handling; patchright fetch and websocket blocks; headless screen, pointer and client hints under both drivers
- readme: stealth driver, headless realism, and detector results measured on 2026-11-11

## v0.26.0

- intercept: rules live on the browser context, so popups and new tabs follow them from their first request (they used to escape until an async page.route landed)
- intercept: the private-network guard always runs first and falls back to the rules for allowed requests
- intercept: rules are re-installed on a fresh context after relaunch or reattach
- personas: new_page waits for the client-hint override, so a tab's first request no longer says "Linux" under a windows persona
- personas: native sessions send the persona's sec-ch-ua, -mobile and -platform as context headers, so popups agree from their first request
- tests: popup regressions for intercepts and persona hints; guard and rule ordering
- readme: client-hint behaviour and its plain-http trade-off

## v0.25.0

- netguard: opt-in private-network block; every request and websocket to loopback, lan, link-local, metadata and other internal addresses is refused
- netguard: checks ipv4-mapped, nat64, 6to4 and teredo forms; hostnames resolved and cached for five minutes
- session: block_private flag, installed on the browser context so every tab is covered, and re-installed after a relaunch
- session: the flag is saved with the profile, so a guarded profile stays guarded from the cli, daemon and mcp
- cli, daemon, mcp: --block-private on create and browse
- tests: address rules, guard decisions, and real-browser checks for navigation, fetch, websocket, new tabs and relaunch

## v0.24.0

- secrets: import from a json credentials file, values never shown
- replay: wait for an element, wait for the url to leave a path or match a glob
- examples: yeswehack two-step login with a totp page

## v0.23.0

- noise: one normalizer for headers, body and query keys and token patterns, live-target defaults
- authz: similarity on normalized answers, per-session set_noise and per-call rules
- differ: endpoints, headers and bodies compared after normalizing; size disparity on raw sizes
- mcp: hutch_authz takes noise rules

## v0.22.0

- browser: strict proxy by default, loopback through the proxy, chromium background calls off
- browser: an unreachable proxy stops the launch instead of falling back to direct
- session: require_proxy; a browser running without the session's proxy is not attached to
- session: hosts() and host events; replays report the hosts they touched
- authz: 200 answers that are login pages or session-expired bodies count as enforced
- tests: leak probe in an empty network namespace, no dns and no direct connections

## v0.21.0

- session: find_probe picks a login probe from captured traffic, 200 with the session and refused without
- session: set_auth keeps the login recording when only the probe changes
- cli: hutch auth --find

## v0.20.0

- authz: replay a request as other accounts and logged out, bypassed / enforced / public / check
- authz: scan captured traffic, caido history as a source, safe methods unless unsafe
- secrets: totp secrets type the current code; recorded codes replay as placeholders
- session: login probes, auth_check and keep_alive; hutch auth shows every identity
- mcp: hutch_authz

## v0.19.0

- session: tab leases across processes, held tabs skipped, switch_page refuses them, release_tab
- session: agent badge on held tabs in visible browsers, hidden from snapshots and screenshots
- mcp: hutch_pages shows holders and releases tabs

## v0.18.0

- windows: token-checked loopback tcp daemon, job objects, lockfile detection, process and memory via win32
- browser: version from file metadata on windows instead of launching it
- browser: browsers that keep running after close are ended once their session is saved
- cli, server: ctrl+c handling where add_signal_handler is missing

## v0.17.0

- context: response bodies within a byte budget, bounded pending requests and console text
- session: websocket connections capped
- artifacts: newest N kept per kind and session
- browser: chromium disk cache capped per profile
- gc: hutch gc removes old artifacts and downloads, stale state and caches of stopped profiles

## v0.16.0

- secrets: vault with domain binding, {{name}} typed at action time, redacted from mcp and daemon output
- recorder: real dom events from human or agent, robust selectors, passwords scrubbed
- cli: secret, record, replay, export; call keywords only for real parameters
- session: joining clients act on the tab in front

## v0.15.0

- commands: one registry read from Session; daemon, client, MCP and CLI dispatch through it
- server: 33 pass-through wrappers removed, unknown methods fall back to the registry
- client: any command via attribute fallback, commands() lists them
- mcp: hutch_call runs any command, help lists signatures
- cli: hutch call <name> <cmd> with key=value and key:=json; errors print one line

## v0.14.0

- snapshot: diffs between looks, interactive-only view, element boxes with iframe offsets
- session: actions return only what changed; annotated_screenshot labels elements with refs
- mcp: observe filter and diff, screenshot annotate, compact action results
- daemon, client: snapshot options and annotated screenshots

## v0.13.0

- events: per-session log of dialogs, downloads, file choosers, popups and crashes
- session: dialogs on human tabs left open, agent tabs answered by plan, policy or default
- session: downloads reported over cdp, headless ones saved in the profile; expect_download works natively
- mcp: hutch_events tool, upload action, new events appended to every result
- daemon, client: events, arm_dialog, set_files
- live: shows and answers dialogs

## v0.12.0

- live: hutch view streams a browser to a local page with mouse, keyboard, paste, copy, tabs and url bar
- mcp, daemon, client: view returns a live view url on the agent's tab
- pool: agents start a stopped profile headless
- browser: open_url opens the windows browser from wsl; cdp_call drops the deprecated ws timeout

## v0.11.2

- cli: terse messages without brackets or hints
- doctor: aligned status columns
- install: plain progress lines

## v0.11.1

- install: curl -fsSL hutch.abu.rocks | sh, into ~/.hutch/venv with ~/.local/bin links
- readme: one-line install

## v0.11.0

- browser: hutch launches chromium itself (detached, --remote-debugging-port=0) and attaches over CDP; CLI, daemon, MCP and the human window share one browser per profile
- browser: real identity by default — webdriver=false, no HeadlessChrome UA, no spoofing unless a persona preset is given
- browser: graceful Browser.close + --restore-last-session; headless <-> headed keeps tabs, session cookies, sessionStorage
- browser: wait for session restore to settle before attaching; reap zombies; blank first tab instead of the new-tab page
- session: owned vs attached — close() only stops browsers it started, detach() leaves them; headed windows outlive agents, owned headless die with their owner
- session: agents attached to a visible browser work in their own tab and keep focus off tabs the human opens
- session: aria_snapshot(mode="ai") replaces the removed page.accessibility; refs (e12, f1e3) accepted as selectors everywhere
- session: persist sec_ch_ua, pin persona UA/client-hints to the engine version, re-enable site isolation, full chromium for headless persistent launches
- stealth: per-session deterministic canvas noise on a copy; window size faked only headless
- cli: browse, login (no automation hooks, for Google sign-in), headed, headless, tabs, ps (memory), stop, clone, attach, doctor
- server: never idle-close headed/attached browsers; --exit-when-idle; attach/detach/set_headless/aria_snapshot RPCs
- mcp: attach/detach/headed/headless actions, ref snapshot observe, running state in session info
- context: skip chrome-internal schemes in network capture
- setup: chromium --no-shell, fail on install-deps errors, run doctor; HUTCH_BASE_DIR; version from metadata

## v0.10.5

- session: pin sec-ch-ua client-hints via CDP Network.setUserAgentOverride (kill the HeadlessChrome leak); keep the cdp session attached so the override persists
- session: userAgentMetadata (brands/platform/acceptLanguage) now matches the spoofed UA
- fingerprint: carry sec_ch_ua into Fingerprint; use the preset's locale for seeded fingerprints (was a US-Windows UA with a random it-IT locale)

## v0.10.4

- pin mcp>=1.0,<2 (2.x dropped the low-level Server.list_tools decorator)
- fix stdio startup: stdio_server() + server.run() (run_async no longer exists)
- main(): stderr logging, mcp version guard, startup error handling

## v0.10.3

- session: resync headed viewports after reloads and redirects
- stealth: prevent duplicate platform overrides and allow safe descriptor replacement
- tests: cover navigation resync and platform descriptor ownership

## v0.10.2

- session: synchronize Hyprland viewport after navigation settles
- session: wait for stable compositor geometry before resizing
- tests: cover transient layouts and post-navigation sync ordering

## v0.10.1

- session: wait for stable Hyprland tile geometry before viewport sync
- tests: cover transient compositor layout during window mapping

## v0.10.0

- session: synchronize headed viewport with Hyprland tile geometry
- session: use per-session browser window classes
- session: account for fractional monitor scaling and browser chrome
- tests: cover scaled tiled viewport calculation

## v0.9.0

- client: support RPC responses up to 16 MiB
- server: support large RPC requests and responses
- session: defer headed window geometry to Hyprland
- tests: cover large RPC payloads and compositor-aware launch args

## v0.8.0

- session: assign dedicated class to headed browser windows
- session: preserve cross-desktop start-maximized behavior
- tests: cover headed browser launch geometry arguments

## v0.7.2

- server: fix Playwright modify_headers callback contract
- server: remove fragile default argument from block handlers
- mcp: fix modify_headers callback contract
- tests: verify injected headers reach route continuation

## v0.7.1

- session: fix fingerprint propagation during stealth launch
- tests: cover stealth-enabled session launch regression

## v0.7.0

- session: fix pages()/switch_page index mismatch
- session: close_page removes page from _pages
- session: track browser-opened pages (popups, target=_blank)
- session: propagate intercept rules to new pages
- session: serialize full fingerprint on hibernate/resume
- session: crash recovery with _retry_on_disconnect + _recover_page
- session: connection watchdog (30s health ping)
- session: websocket tracking
- server: fix _rpc_alerts crash on all-session listing
- server: fix uptime returning epoch instead of delta
- client: fix set_headers key collision with session name
- client: remove duplicate mouse_wheel/keyboard definitions
- client: handle ConnectionRefusedError on stale socket
- cli: cmd_auth/cmd_drive respect max_sessions
- cli: presets command skips playwright startup
- cli: caido validates subcommand before connecting
- caido: fix aiohttp session leak on connect failure
- caido: fix is_in_scope denylist blocking all scopes
- context: fix _pending leak for failed requests
- context: clear stale page ids on session close
- context: capture response bodies for diff_responses
- pool: fix stop() crash on partial start
- pool: fix session leak on launch failure
- pool: fix toctou race on max_sessions
- pool: skip corrupted profiles instead of crashing
- pool: fix caido port parsing
- differ: fix url_pattern crash on non-dict entries
- differ: fix body comparison skipping empty bodies
- artifacts: millisecond timestamps prevent overwrites
- artifacts: list_artifacts no longer creates directories
- fingerprint: fix seed=0 non-deterministic output
- fingerprint: update presets to chrome 137
- stealth: built-in evasion bundle (no dependency needed)
- mcp: new mcp server with 15 semantic tools
- pyproject: add mcp entry point + optional dep

## v0.6.4

- caido: fix selectProject payload (currentProject.project, not project)

## v0.6.3

- remove milestone2 spec

## v0.6.2

- caido: auto login-as-guest when no token available
- caido: retry on mid-session auth expiry (AUTHORIZATION error)
- readme: trim unimplemented examples

## v0.6.1

- caido: fix token file parsing (accessToken camelCase from oauth flow)
- caido: fix httpql filter — use HTTPQLInput{code} graphql variable instead of string interpolation
- caido: client-side scope matching (is_in_scope) with glob allowlist/denylist

## v0.6.0

- caido: python graphql client (CaidoClient) for direct caido api access
- caido: project management (list/create/select/delete/ensure with 2-project limit handling)
- caido: scope management (create/update/delete/ensure/is_in_scope)
- caido: request history queries with httpql filtering and pagination
- caido: findings crud (create with dedup, list, delete)
- caido: replay session and collection management
- caido: environment, filter preset, workflow, sitemap apis
- cli: --caido flag on create/drive/auth (auto-proxy + tls bypass)
- cli: hutch caido subcommands (status/projects/scopes/history/findings/scope-check)
- pool: setup_caido() for programmatic caido integration
- pool: caido_create_session() convenience method
- deps: aiohttp added for graphql transport
- tests: 32 caido tests against mock graphql server
- research: caido sdk and mcp server research reports

## v0.5.0

- session: 62 new playwright methods (hover, dblclick, drag_and_drop, right_click, scroll, check/uncheck, set_input_files, tap, dispatch_event)
- session: content extraction (content, inner_text, inner_html, text_content, get_attribute, input_value)
- session: element state queries (is_visible, is_checked, is_enabled, is_hidden, is_editable)
- session: navigation (go_back, go_forward, reload)
- session: frame/iframe support (frames, frame_evaluate, frame_click, frame_fill, frame_content)
- session: locator api (query, locator_click, locator_fill — get_by_role, get_by_text, get_by_label, get_by_placeholder)
- session: advanced waits (wait_for_function, wait_for_load_state, wait_for_response, wait_for_request)
- session: multi-page (pages, switch_page, close_page, expect_popup)
- session: downloads (expect_download with save_path)
- session: dialog handling (handle_dialog accept/dismiss)
- session: page manipulation (set_content, set_viewport_size, emulate_media, bring_to_front, add_script, add_style, add_init_script)
- session: context-level (set_offline, set_geolocation, grant_permissions, clear_permissions)
- session: tracing (start_tracing, stop_tracing)
- session: pdf generation
- session: response mocking (mock_response via route.fulfill, route_from_har)
- session: request modification (modify_request with headers/post_data/method)
- session: raw mouse/keyboard apis (mouse_click, mouse_move, mouse_down, mouse_up, mouse_wheel, mouse_dblclick, keyboard_press, keyboard_type, keyboard_down, keyboard_up, keyboard_insert_text)
- session: viewport auto-scaling for headed mode (viewport=None + --start-maximized)
- session: accept_downloads enabled by default
- session: _setup_page for consistent page hook wiring (context + dialog + downloads)
- server: 55 new rpc handlers for all new session methods
- client: 55 new sessionhandle methods matching server rpcs
- tests: test_advanced.py — 44 tests covering all new capabilities (229 total pass)

## v0.4.5

- cli: clean error for unknown commands (no argparse noise)
- cli: ctrl+c in drive exits cleanly (no traceback)
- cli: remove separator line from list output
- cli: catch KeyboardInterrupt at top level

## v0.4.4

- cli: version reads from __init__.__version__ (no more drift)
- cli: remove --headed from open (browser closes on cli exit, use drive instead)
- session: from_profile_dir sets state to hibernated (not falsely active)
- session: launch sets state to active

## v0.4.3

- cli: remove broken --keep flag from drive (pool closes on cli exit)

## v0.4.2

- cli: remove ls/ss aliases — list and screenshot are the only names

## v0.4.1

- cli: drive command — opens headed browser for interactive use, saves state on exit
- cli: open --headed flag to relaunch existing session in headed mode
- cli: screenshot accepts positional output path (hutch ss name file.png)

## v0.4.0

- differ: response diffing engine — status/header/body comparison across sessions
- differ: auto-flags authz bypass (200 vs 403), size disparity, authz language asymmetry
- differ: noise header filtering, url pattern filtering, unified diff generation
- pool: diff_responses method for cross-session response comparison
- server: diff_responses rpc
- client: diff_responses on HutchClient

## v0.3.2

- readme: rewrite with full api surface, daemon usage, idor testing example
- cli: version bump to 0.3.1

## v0.3.1

- pool: parallel action execution — parallel/parallel_goto/compare across sessions
- pool: compare navigates multiple sessions to same url and diffs network responses
- server: parallel_goto and compare rpcs
- client: parallel_goto and compare on HutchClient

## v0.3.0

- session: first-class action methods — goto/click/fill/type_text/press/select_option/evaluate/wait_for
- session: click waits for networkidle after action by default
- session: cookie api — cookies/set_cookie/set_cookies/delete_cookies
- session: storage api — storage/set_storage (localStorage + sessionStorage)
- session: screenshot method on session
- session: request interception — intercept/set_extra_headers/clear_intercepts
- server: rpc for type/press/select_option/wait_for/cookies/storage/block_urls/modify_headers
- server: goto/click/fill rpcs now use session methods with smart waits
- client: full action/cookie/storage/intercept surface on SessionHandle

## v0.2.1

- session: observe() enumerates all interactive dom elements with indices, selectors, form context
- session: page_state() returns url/title/a11y-tree after every action (goto/click/fill)
- session: hitl handoff — pause/resume/on_pause, auto-pause on captcha/auth, _require_active guard
- session: SessionState enum (active/paused/hibernated)
- server: pause/resume/handoff rpcs, auto-pause wired to health alerts, state in session info
- client: pause/resume/handoff on SessionHandle
- fix: observe() formAction uses getAttribute('action') for data: url compat

## v0.2.0

cli
- clean error messages (no tracebacks)
- session name validation (alphanumeric + hyphens/underscores/dots)
- tag validation (requires key=value)
- --version flag
- screenshot output changed to -o/--output flag
- close nonexistent now errors
- subcommand usage strings fixed (hutch auth not hutch [OPTIONS]... auth)
- OPTIONS → options in usage string
- serve command for persistent daemon

context engine
- network/console/error/navigation capture via playwright hooks
- ring buffer with capped eviction and filtered queries (pattern, method, status, level, since)
- cursor-based diff snapshots (only what changed since last check)
- event subscriptions (push-based callbacks)

session
- snapshot() returns structured page state (url, title, dom, cookies, network, console, errors, storage)
- diff() returns only new entries since last snapshot
- context hooks auto-wired on launch and new_page
- last_activity tracking for idle management

daemon (server.py)
- unix socket daemon keeps Pool alive across agent invocations
- JSON-RPC protocol: create/session/list/close/destroy/goto/click/fill/evaluate/snapshot/diff/screenshot/network/console/errors/export_har/note/notes/alerts/status/ping
- idle timeout with auto-hibernate
- health monitor wired per-session
- PID file management

client (client.py)
- async python client with SessionHandle
- connect() for agent integration
- full API coverage matching server

artifacts
- persistent per-session evidence directory (~/.hutch/artifacts/<session>/)
- HAR export, screenshots, snapshots, agent notes
- purge and listing

health monitoring
- auth expiry detection (consecutive 401/403 threshold)
- rate limit detection (429 threshold)
- captcha wall detection (recaptcha, hcaptcha, cloudflare challenge, turnstile patterns)
- page crash and disconnect alerts
- alert acknowledgement and summary

tests
- 71 tests (unit + browser integration + daemon integration)
- context capture, ring buffer, queries, snapshots, diffs
- artifacts CRUD, notes, purge
- health monitors, captcha detection, alert lifecycle
- full daemon round-trip: create → navigate → snapshot → diff → screenshot → har → notes → destroy

setup
- setup.sh install script (python + playwright + chromium)
- dev dependencies in pyproject.toml

## v0.1.5

- cli: proper help text on all commands and arguments
- cli: screenshot --url flag to navigate before capture
- cli: presets command shows formatted table

## v0.1.4

- fix: spoof navigator.platform via add_init_script (was leaking real OS)
- fix: vary locale/timezone per-program seed to reduce fingerprint collisions
- fix: pyproject.toml build-backend (setuptools.build_meta)

## v0.1.3

- docs: replace hand-crafted svg with plantuml architecture diagram
- docs: add architecture.puml source (mars theme, zero-style)
- docs: remove architecture.svg
- readme: stoic heading style (### over ##), drop title

## v0.1.2

- docs: architecture diagram in zero style

## v0.1.1

- all: strip comments and docstrings
- docs: architecture diagram (svg + png)
- docs: readme rewrite, stoic style
- pyproject: clean description

## v0.1.0

- core: session manager with persistent playwright contexts, per-session proxy, fingerprint profiles
- core: pool orchestrator with concurrency limits, session discovery on restart
- fingerprint: coherent preset profiles (win/mac/linux), deterministic generation from program name
- stealth: optional playwright-stealth integration, webrtc ip leak protection
- cli: create/list/auth/screenshot/close/destroy commands

