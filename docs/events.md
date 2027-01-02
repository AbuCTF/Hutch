# Session observations

Use one cursor per consumer and live Session connection. Read before an action to
establish a boundary. A later event can come from any tab or another actor.

```python
start = await session.observations()
# Perform an action here.
batch = await session.observations(after=start.cursor, stream_id=start.stream_id,
                                   types=["download", "dialog"], timeout=5)
if batch.missed:
    refresh_application_state()
for item in batch.items:
    consume(item)
if batch.terminal:
    stop_reading()
```

Python returns frozen `ObservationBatch` and `Observation` records with a tuple
of items. The session command `observations` uses the same fields with a JSON
array. Try `hutch call work observations after=0 timeout=0`. Replay requires the
same running session, for example through a persistent daemon. Independent CLI
invocations that launch new sessions cannot share a cursor.

* `after=0` starts at the beginning of this stream. Pass both the returned
  `stream_id` and `cursor` as `stream_id` and `after` on subsequent reads.
  A different stream ID or invalid cursor raises ValueError. Relaunch starts a
  fresh stream. There is no disk replay or cross-process continuity.
* `cursor` advances over **all** observations including filtered rows.
  `types` is a collection of exact names, empty or omitted for all.
  `missed` counts evictions since the cursor before filtering. The newest
  500 observations survive. On loss, reconcile current state before acting.
  Keep independent cursors for independent filters.
  Reuse the returned cursor even after an empty poll. A caught-up reader
  skips the retained history, and an incremental read examines only new rows.
* A poll returns immediately by default. A finite nonnegative `timeout` in
  seconds waits until a match, loss, stream end or deadline. A quiet timeout
  returns empty items. Cancellation propagates and releases the waiter.
  A filtered wait stays asleep through unrelated events. Those events still
  advance the cursor and can cause loss. For example, a download reader
  must check `missed` even if the batch contains no downloads.
* `terminal` is null while open. The first of `closed`, `detached`,
  `disconnected` or `context_lost` freezes the stream and wakes readers.
  A requested close ends observation immediately. Await close separately for
  cleanup. Disconnection alone cannot establish a crash cause.
* Each item has increasing `seq`, local Unix seconds `observed_at`, nullable
  source Unix seconds `event_time` (currently unknown), `type`, and optional
  `target_id`, `tab`, `state`, `download_id`. Order by seq. Tab numbers can
  change. Replaying a cursor can repeat items. Deduplicate deliveries by
  (stream_id, seq). Duplicate source notifications can have distinct sequences.
  No URLs, file paths, dialog text or request payloads are projected.
* Legacy `events.since` and `events.wait` keep their own 500 rich rows with
  shared sequence numbering. Wait returns retained matches or an empty list
  at timeout or stream end. Legacy sequence numbers can skip metadata events.

## Event inventory

| Source | Consumer boundary |
| --- | --- |
| Page discovery and close | target_opened once the page target ID resolves (includes existing pages), target_closed on observed close. A page that vanishes before identification may produce only a close with unknown identity. |
| Watched page | navigation with state navigated on main frame navigation and loaded on load. Neither promises application readiness. A same-document change may have no load. |
| Watched subframes | frame_attached, frame_navigated, frame_detached. target_id identifies the containing page. These rows cannot identify an individual frame. |
| Watched sockets | websocket with state opened or closed. No socket ID, payload or URL. Multiple concurrent sockets on one target cannot be paired by these rows. |
| Browser download events or driver fallback | download, started then completed or canceled where reported. Pair by download_id. Progress is ignored. Disconnect may preclude a terminal row. |
| Driver page signals | popup after the commit wait attempt, dialog on handling, filechooser on interception, crash only if reported |
| Request and policy hooks | host on first contact, navigation_blocked, refusal events, hold_lost |
| Session workflows | auth, challenge, explore, warm, handoff, handoff_end. Rich details remain in legacy rows. |
| Context and network hooks | Requests, responses, failures and WebSocket frames have separate capture APIs. No global sequence or completion guarantee across those logs. |
| Permissions, workers, replacement, redirects, navigation failure | No dedicated stream signal. Recheck the active target and page state. Cancellation of a reader produces no browser event. |

Hutch watches all pages it owns and the tabs it drives when attached.
Metadata for targets, frames, navigation and sockets consumes only replay
capacity. Legacy guards keep their own retention. Identity lookup is asynchronous.
A signal can precede target_opened. An unresolved target stays null in previously
returned rows. After a tab closes, discard its references. If a tab index is
reused, verify the new target ID explicitly. Stream termination can precede page
and socket teardown, so consumers must also drop references on stream end.

`await session.pages()` reports indices for the open tabs at the end of the
read. If tabs close, change order, navigate or get replaced while Hutch reads
their titles, it raises `NotReady`. Refresh the list and verify the intended target
before acting. A returned index can still change after the call. Hutch drops
closed tabs and their snapshots even when the page closes itself or the
caller closes it directly through the driver.

Use `pages(identify=True)` when an index crosses a call or review boundary.
It adds a `tab_target` object per row. Pass its three fields together to
`switch_page`, `release_tab` or `close_page` on this connection. A different
target or stream raises `NotReady` before the action starts. An incomplete
pair of IDs raises `UsageError`. A null target ID means Hutch cannot offer
a confirmed selection for this row. Never drop the IDs to retry.
See [guarded tab actions](embedded.md#guarded-tab-actions).

`switch_page(index)`, `close_page(index)` and `release_tab(index)` take
a current zero-based integer or an ASCII decimal string from the CLI.
Booleans, fractions and negative indices cannot select a tab. An invalid
type or format raises `UsageError`, an out-of-range index raises `NotReady`.
`release_tab()` returns `{"released": false}` when this session has no
local claim on the selected tab. Releasing a deliberate shared selection
leaves the other agent's lease intact.

Switching and closing stop during a manual pause or disconnect.
`await session.close_page()` closes the selected agent tab. An explicit
index still requires a confirmed target and an exclusive local claim.
Even a named shared selection cannot close another agent's tab.
An unconfirmed claim raises `NotReady`. A successful close can return
`None` if there is no remaining agent view or the connection or focus
changed. After any interruption check `pages()` before acting again.
A close may already have reached Chrome.

`await session.close_other_tabs()` skips personal, busy and unidentified
tabs. If the selected tab changes between closes it stops with
`NotReady` and earlier closes still count. Inspect the remaining tabs
before resuming. A failed close alone never releases a live tab.

An indexed switch reserves the tab, asks Chrome to activate it once and
waits up to `nav_timeout` milliseconds for activation. Hutch updates its
selection and order only after it can still confirm the target, document,
ownership and connection. A second switch during activation raises
`NotReady`. If activation fails or the call is cancelled during that wait,
Hutch releases its temporary reservation. An existing claim survives a
failed switch while the tab and connection remain live.

Chrome can still bring a tab to the front after cancellation. Once
activation succeeds, failure or cancellation while reading the new view
leaves the selection in place. Check `pages()` and `await session.target_id()`
before continuing. Never infer selection from which window is visible.

`await session.new_page()` waits for Chrome to create the tab and for
Hutch to identify its target within the session's `nav_timeout` budget
(milliseconds). A timeout, a lost connection during selection, a closed
tab, an unconfirmed identity or a conflicting lease can raise `NotReady`.
Cancelling the caller leaves a shared target lookup available to other
readers. A new tab may already exist even when the call is interrupted.
Check `pages()` and verify the intended target before opening another.
Hutch keeps the previous agent tab selected when it can, even if that
selection had been implicit. On disconnect it drops live tab identities,
snapshots and its own leases even if no page-close notification arrived.

`await session.use_tab(target_id)` takes a nonempty string. Use the
ID from the same live connection. Selecting a target by name deliberately
allows sharing even a tab held by another agent. Coordinate those writers
in the application. For an index, use `switch_page(index)` instead.
Selection and `history(target_id=...)` can proceed as soon as that target
is known. Cancelling either call leaves shared identity lookups intact.
If focus, tab identity or connection changes during selection, refresh
the tab list after `NotReady`. Cancellation before selection leaves focus
alone. Within a ten-second budget `use_tab` also gives an attached tab
time to reach DOMContentLoaded. This last wait is best effort. Check
for the control or application state you need before taking action.

An immutable `filechooser` observation records interception only. Match
its sequence and the stream with [a reviewed file request](embedded.md#reviewing-a-file-request)
before answering or dismissing it by ID. The
original mutable event row in `session.events` can later show `status`
as `expired`, `dismissed`, `answering`, `answered` or `uncertain`. Successful answers
also keep the legacy `answered=True` flag. A reply updates its original
row even if another chooser has since opened. These updates add no
observation and do not confirm a server received a file.

The capture log in `session.context` has a separate cursor. Its `clear()`
method drops retained records, pending request and timing pairs, body
accounting and the network activity timestamp. It preserves the cursor and
subscriptions. A response already being processed at that boundary cannot
repopulate the log or reach a new observer after a late body read. Clearing
does not cancel a browser request, recall an earlier notification or erase
copies a caller already holds.

At stream end Hutch retires its capture listeners and forgets pending
exchanges. A queued page, socket or browser log notification from the old
connection cannot appear as a new observation after reconnect. Socket
close ends frame delivery for that socket. Unexpected disconnect can leave
completed records available for diagnosis. Record `session.context.cursor`
at reconnect and query from there, or call `clear()` to discard the history.
The cursor is separate from the cursor in `session.observations()`.

`session.context.subscribe(callback)`, `session.on_pause(callback)` and
`session.on_close(callback)` return a synchronous release function. Call it
in `finally`. Calling it twice is safe. Registering the same callback twice
creates two independent registrations. Hutch uses registration order and
takes the list at dispatch start. A callback can register or release a
listener for the next event without skipping a neighbor in this dispatch.
`on_close` reports unexpected browser loss. Use the observation stream
for deliberate shutdown as well.

## Waiting for a document

`await session.wait_for_load_state("domcontentloaded")` checks the
current document. An already loaded page can satisfy this call
immediately. To wait for a destination use
`await session.wait_for(url="**/receipt", timeout=15000)`. This checks
the driver's URL pattern and waits for load on the selected tab.
Neither wait starts a navigation. Check a job-specific condition on
the destination before proceeding.

Timeouts use milliseconds and default to 30,000. Zero disables the
timer. A timeout raises the driver's `TimeoutError`. A lost or replaced
tab raises `NotReady`. Reselect the target and check the document
before deciding whether to wait again. A new navigation can supersede
a pending load notification. If the document or its frame tree changes
during the final read, request fresh state.

Cancellation removes the waiter's subscriptions. Allow a short cleanup
interval for the driver's own listeners to retire. In particular,
`networkidle` has no public page event. Hutch uses the driver's native
wait in intervals of at most 200 ms. An idle network cannot confirm a
save or that an application finished rendering.

`await session.wait_for("#receipt")` and
`await session.wait_for_function("() => document.title === 'Saved'")`
return page state. Use a read-only predicate since the driver can
evaluate it repeatedly. The condition runs on one tab. These waits no
longer retry on a replacement after a disconnect. Hutch releases any
result handle before reading the view. A tab switch, a manual pause or
a new document during delivery can raise `NotReady`. The condition's
timeout does not include the final page read or handle cleanup. Cancel
the enclosing call to abandon that read as well.

## Network capture memory

`HUTCH_CAPTURE_MB` sets the default budget for retained request and
response text in MiB (64 by default). Set it before importing Hutch.
In Python, `Context(body_budget=...)` takes bytes. `context.body_bytes`
counts the UTF-8 size of the retained text, including both sides of
each exchange. It excludes headers, metadata, pending requests, driver
objects and Python allocation overhead.

The oldest body pairs are discarded first. If a pair cannot fit by
itself, Hutch keeps its metadata and drops that pair. A zero budget
keeps metadata only. A zero network capacity retains no entries.
Body fields on an entry can become `None` on eviction, even before
its final timing arrives. An explicit response observer can still
request the body. Treat captured data as private and keep application
receipts separately.

The opt-in response hook has a separate bounded queue. When it fills,
Hutch counts each dropped response and skips any body read needed only
by the hook. Normal capture still follows its own budget. Capacity is
checked again after an asynchronous read. The worker reports overflow
once, after a delivery attempt, so the producer never waits for the
warning to be written. A forced exit can precede that warning. Delivery
is best effort. Do not use the hook to confirm writes.

## Waiting for one network event

`wait_for_request(url_glob, timeout=30000)` and
`wait_for_response(url_glob, timeout=30000, body=0)` observe the first
matching event on the tab selected when the wait starts. Start the
wait before triggering the request. These methods have no replay.
A redirect can produce several request and response pairs. A URL
pattern alone cannot distinguish concurrent saves to the same URL.
Confirm a write using a receipt tied to the job.

The timeout is in milliseconds. Zero disables the timer. Before a
match, timeout raises the selected driver's `TimeoutError`. Tab close,
reported crash or disconnect raises `NotReady` without starting a
new wait on a replacement. Cancellation removes the waiter's own
listeners and does not stop the browser's request.

A response includes `url`, `status` and `headers`. For a body prefix set
`body` to a positive byte count or `True` for 8,192 bytes. The same
deadline covers headers, transfer and body retrieval. A completed
read adds redacted `body` and `body_truncated`. The prefix limits the
returned data. The driver can still read the entire response. A failed
or interrupted transfer after headers returns the observed metadata
and `body_error`. Earlier builds could wait indefinitely for the body.
URLs, headers and request `post_data` can be sensitive. Keep them out
of agent logs.

For independent high-volume jobs, consider using a fresh tab after a
completed job and closing the old tab you own. Drivers can retain
network objects for the lifetime of a tab, even after navigation or
clearing Hutch's capture log. Keep the original tab if the job has
unsaved work, pending requests, transfers or uncertain effects.

## Design references

Consulted 2026-12-30. Playwright Python 1.66.1
[request lifecycle](https://playwright.dev/python/docs/api/class-request)
distinguishes headers from transfer completion and redirects.
[Page requests](https://playwright.dev/python/docs/api/class-page#page-requests)
describes differences in retention between listeners and the recent list.
[Frame load state](https://playwright.dev/python/docs/api/class-frame#frame-wait-for-load-state)
and [URL waits](https://playwright.dev/python/docs/api/class-frame#frame-wait-for-url)
inform cached readiness and URL matching.

Consulted 2026-12-29. [CDP Target, tip of tree](https://chromedevtools.github.io/devtools-protocol/tot/Target/)
distinguishes targets, attached sessions and crashes. [CDP Page, tip of tree](https://chromedevtools.github.io/devtools-protocol/tot/Page/)
separates document commits from same-document changes. [Puppeteer BrowserEvent](https://pptr.dev/api/puppeteer.browserevent)
distinguishes target lifecycle from connection loss. [Playwright Python events](https://playwright.dev/python/docs/events)
and [Browser](https://playwright.dev/python/docs/api/class-browser) inform pre-action
registration and disconnect handling (local driver 1.66.1). The [Page](https://playwright.dev/python/docs/api/class-page)
and [WebSocket](https://playwright.dev/python/docs/api/class-websocket) event
contracts inform the separate frame, load and socket notifications. [Python 3.14 futures](https://docs.python.org/3.14/library/asyncio-future.html)
inform single resolution. [Tokio broadcast](https://docs.rs/tokio/latest/tokio/sync/broadcast/index.html)
informs explicit lag reporting and bounded replay. Links without a fixed version
refer to the rolling documentation on the consultation date.

## Manual review

`await session.await_human("Review totals", screenshot=False, stay_paused=True)`
lets a person review the current page. Disable screenshots when the host already
shows the browser. The operator can call `session.resume()`. Wait for the handoff
to return before driving the session again. Resuming signals that control is
available. It does not approve a transaction or confirm a submission.

One `Session` accepts one handoff at a time, including preparation and reporting.
A competing handoff or `do` raises `hutch.errors.NotReady` before it starts.
An existing batch can request a review by directly awaiting `await_human` in
its `before` callback. A separate task cannot take over the batch. Make the
approval decision independently and return `True` only if it still applies.
If a timeout leaves the session paused, the batch stops with its existing
step report and omits the final page, title and URL. A later pause belongs to
its own reviewer. Closing or replacing the connection ends an active review
with `closed`. A disconnect during preparation raises before publishing a request.

The wait starts after preparation. `timeout` and `poll` accept finite,
nonnegative seconds. A zero timeout checks for explicit resume or connection
loss without starting a condition. A slow `until` callback cannot override
the deadline, a manual resume or browser loss. Only one check runs at once.
Use an async condition that yields and honors cancellation. Screenshot capture,
initial and final observations and cleanup can extend elapsed time.

Cancellation propagates after the pending check finishes cleanup. With
`stay_paused=True`, a timeout or cancellation during the wait leaves an
unreleased pause in place. The default resumes it. A later cancellation
during final reporting cannot undo a resume. On an open stream,
`handoff_end` carries `resumed`, `cleared`, `timeout` or `cancelled` in
the observation's `state` and the legacy row's `outcome`. Use the terminal
stream signal on shutdown. No new row can follow it.

The wait uses [Python 3.10 waiting primitives](https://docs.python.org/3.10/library/asyncio-task.html#waiting-primitives)
and follows [Python 3.14 task cancellation](https://docs.python.org/3.14/library/asyncio-task.html#task-cancellation)
(reviewed 2026-12-30). The session drains its own tasks before releasing ownership.

This is per Python session object. Serialize direct calls and access from other
processes in the host. Avoid putting private data in a reason or sharing raw
handoff events, which can contain local paths and page addresses.

## Action boundaries

`Session.do(steps, report=True)` adds a JSON-compatible `report` list. The default
omits it. Use `hutch call work do 'click "Save"' report=true` or pass the boolean
option through the generic `do` session command. The dedicated MCP `hutch_do`
text format is unchanged.

Each row contains the zero-based `index` in the expanded steps, `verb`, `status`,
`reason`, `start` and `end`. Rows omit the step text, file names, typed text
and approval details. Other fields of the legacy result can contain page content.

| Status | Reason | How to proceed |
| --- | --- | --- |
| completed | null | The handler returned and post-step checks passed. Verify a business outcome separately. |
| stopped | dialog_dismissed, hold_lost, browser_closed, load_refused or write_refused | The handler returned and counts toward done. Honor the stop. Resolve the policy or session state before proceeding. |
| uncertain | step_error, timeout, clipboard_callback, target_changed or browser_closed | The handler raised. Inspect state before deciding what to do. Even a failed expectation can follow a successful submission. |
| not_started | deadline, target_closed or target_changed | This line did not run. Check the target and earlier effects before resuming. |
| not_started | element_changed | A control changed after an edit. Use `look` to identify the intended control again. Keep earlier completed edits. |

Hutch remembers the active page before preflight. It checks page identity
between lines, after preparation and when an element lookup returns. If the previous tab closes unexpectedly or another tab takes
focus before dispatch, the line is `not_started`. If identity changes during
lookup, the handler has already started, so the report says `uncertain`.
Hutch discards the lookup result, even if both pages have the same address and
matching controls. Select the intended tab explicitly, get a fresh view, then
decide which actions remain. These checks also apply with reporting disabled.

Treat element refs as opaque and local to the observed page. Patchright
keeps an existing document name when another caller joins the page. It
proposes a free name locally and sends just that candidate to the browser.
The public ref format is unchanged. A ref is not a durable selector after
reload, a switch of targets or a restart. Take a fresh view. In particular,
[Playwright locators](https://playwright.dev/python/docs/locators) can
resolve a replacement element after a re-render (reviewed 2026-12-30,
local Playwright 1.66.1). Use a name with a ref to check the intended control.

The same button can keep its ref and name while its form destination or
the record behind it changes. Before a sensitive write, check the record
and revision independently. Where possible, have the application reject
stale revisions at submission and reconcile the receipt before retrying.

A field lookup timeout means the driver did not resolve the field in time.
It does not establish that the field was removed. Check the current view
before continuing. Action lookups allow more time for a busy renderer than
quick presence probes. This does not extend a caller's batch deadline or
retry a submission.

`Session.missing_refs(selectors)` checks each distinct ref once per call,
on the selected tab. It ignores other selectors and returns unresolved refs
in input order, including repeats. A [locator count](https://playwright.dev/python/docs/api/class-locator#locator-count)
checks for a unique match without creating an element handle. An empty
count still gets the short 300 ms attachment check. If the renderer cannot
answer the count within 1.5 seconds of active time, Hutch raises `NotReady`.
Check the tab and read it again. Preflight does not cache approval for
later actions. The next lookup checks the ref again.

For a `tab N` or `tab close` line, the `before(step, element)` callback
receives `step["tab_target"]` with `index`, `target_id` and `stream_id`.
`step["tab"]` still identifies the starting tab by index. Check the
destination against the connection and target you meant to select or
close. Approval is local to that line. Hutch binds the tab when the line
starts, checks it before asking and checks it again before dispatch.
Losing the tab, changing its position, navigating or replacing its
document during review stops the line as `not_started` with
`target_changed` or `target_closed`. Review a fresh list before trying
again. An interruption after dispatch can still leave the effect uncertain.

An explicit `tab N`, `tab close` or `open` can establish a new tab for later
steps. A tab step leaves reading the view to the next action or the final
result. Direct calls to `switch_page` and `close_page` still request the view.
A popup Hutch follows can take focus between lines under the existing
popup policy. This includes the time-based policy for links without an opener.
If that popup arrives during preparation, a `wait` can follow it. A click
prepared for the old target stops. For an intentional popup flow, wait for
expected content on the new page and verify its identity before submitting.
These checks cannot establish the origin of a popup or detect every document
replacement within the same tab. A page can still close after input dispatch.

For a direct click, the [popup signal](https://playwright.dev/python/docs/api/class-page#page-event-popup)
can arrive while Hutch is reading the result. If Hutch follows a new popup
from the clicked tab during that read, it discards the opener's incomplete
view and reads the child once. It never repeats the click. An unrelated tab
switch or another switch during the fresh read still stops the observation.
An independent `page_state()` read stays on its original tab. If the popup
itself is required, subscribe before clicking. A later popup can arrive
after the action report.

`await session.expect_popup("#receipt")` subscribes before clicking once.
Use `click_action=False` to observe without clicking. The next popup from
that opener supplies `url`, `title` and its zero-based `page_index` at
the end of the read. Concurrent observers of the same opener can see the
same popup. An unrelated tab appearing later does not change the choice.
The [popup event](https://playwright.dev/python/docs/pages#handling-popups)
can arrive before the document has finished loading. The title may be
empty. Wait for the content you need before acting on it.

Hutch uses its existing popup listener. It drops each pending wait on
completion, cancellation or timeout. An observed opener close, crash or
session end stops the wait. A lost popup or URL change during the title
read raises `NotReady`. The wait and title read share the session navigation
deadline. On timeout inspect open tabs before continuing. A click can
have taken effect even if no popup was returned.

Typing, replacing text, selecting an option and changing a checkbox can
run input handlers. Before the next targeted action in that batch, Hutch
refreshes the tree when it has a pre-edit view. For a custom menu the
comparison starts before the menu opens. Across consecutive edits Hutch
compares against the views before the first and most recent edits. It
does not keep a history of every intermediate state.
If a control unique in either view now has a different ref, role or name, is
missing, or has become ambiguous, the action stops. A newly revealed control
can still be selected by name. Neither `wait "Ready" 1` nor an expectation
such as `=> "Ready"` approves a changed control. If the edit navigates,
review the destination and start a new batch. This check cannot detect
changes confined to application code, such as a new click handler behind
an identical button.

For a virtualized list, prefer `click "Save" in "R-12"` when the identifier
is visible. Nearby text and headings inside a row, list item or article
stay within that record. A heading can select controls below it until
the next heading. If the button is absent, Hutch waits for a match
within the step's budget.
An empty or whitespace-only `in` label fails during parsing, before any
input. Labels containing decimal digits require word boundaries, so
`R-12` cannot select `R-120`. Update routes that used numeric prefixes to
use the full visible identifier. Ordinary names still allow partial matches.

With `before=callback`, Hutch checks a name-based selector
against the fresh tree after approval. The match must still be unique
and have the original ref. For an `in` qualifier, Hutch also compares
the actual matching label, including the rest of a partially matched
label. This comparison also applies across edits in a batch. Reordering
the row alone is fine. Reusing its button for a new record stops the
action when the matching label changes. The comparison adds no page
text to the callback or step report.

For a list that only renders a few records at a time, try
`scroll region "Entries" until "R-12"`. Add `up` after `scroll` to go
backwards. Without a target, the pointer starts at the viewport centre.
Hutch checks the page text between overlapping wheel movements. It measures
scrollable panels under the pointer, including open shadow roots and
same-origin frames. A search stops on loss of progress or after a 40 s
search budget, subject to the batch deadline. A change to the page or
the selected panel during the search stops the batch with
`uncertain` and `target_changed`. Read the page again before continuing.

The text check, like `wait`, matches a substring anywhere on the page.
Use the full record identifier on the subsequent action. Custom wheel
handlers, closed shadow roots, cross-origin frames and delayed rendering
can still skip items. An unsuccessful search cannot establish that a
record is absent.

Hutch leaves the scroll position alone when the button's centre is already
reachable. If a named `click` has to scroll the button into view or wait
for an overlay to clear, it checks the control again before clicking.
This applies to a name, a ref with an expected name and an `in` qualifier,
even without a review callback. If the control changed, inspect the new
list. The report is `uncertain` because scrolling itself can run page code.
This check cannot prevent changes triggered by the pointer event itself.

For a hidden form input, prefer to address the visible control directly.
Hutch can use a visible HTML label bound to that input. It also recognizes
the single adjacent checkbox, switch or radio that some widgets pair with
an `aria-hidden` form input. The toggle needs a compatible role, checked
state, form owner and any explicit ARIA naming on the input. An unrelated
button or a node named by `aria-labelledby` alone cannot receive the click.
If a hidden target's click point is covered, hits a different control or
cannot be confirmed in its frame, `Session.click` raises `NotReady` and
a batch stops. Use `look` and name the visible control. Reconcile the
outcome before retrying a write.

On a failed approval recheck, inspect the current record and request a
fresh decision. The report remains conservative (`uncertain`, `step_error`).
A bare ref cannot express record identity. For consequential writes,
validate the record and revision in the application too.

With `before=callback`, Hutch checks the native submit button and effective
form action, method, encoding, target and validation setting around the
approval. This includes the default submitter for Enter and button-specific
overrides. The callback still receives `form_button`. The comparison adds
no form destination or other fields to the callback or action report.
For `type … enter` and targeted Enter or Space, Hutch checks again after
typing or focusing, in the final focus lookup. If those settings changed,
it withholds the key. The line can be `uncertain` because typing may already
have run input handlers. Check the current field and server state before
continuing. Never replay the whole line automatically.

For a key without a named target such as `press Enter`, the approval applies
to the element that has focus, through frames and open shadow roots. Hutch
checks the original elements again before dispatch. Matching text, role
and form settings on a replacement do not transfer approval. The callback
still receives `None` when the document itself has focus. Moving into a
field from there during approval also stops the key. Look again and ask
for a fresh decision. A withheld shortcut emits no clipboard callback.

This checks native settings at specific points. Scripts can still change
the page after a check or send a request independently. Use `hold_writes`
for request approval. See the [HTML form submission rules](https://html.spec.whatwg.org/multipage/form-control-infrastructure.html#form-submission-algorithm)
and [implicit submission](https://html.spec.whatwg.org/multipage/form-control-infrastructure.html#implicit-submission)
(reviewed 2026-12-30).

If navigation overlaps a batch snapshot, Hutch discards the mixed result
and tries the tree read once more. A second interruption stops a lookup.
Only the observation is retried.

When a switch, navigation, newer snapshot or driver error interrupts the
final view, Hutch keeps the action outcome, leaves `page`, `title` and
`url` empty and adds a note. With `report=True` the result also has
`view_status="unavailable"`. A successful click can therefore return
`ok=True` with no view. Verify the selected tab and use `look`. Do not
replay the click. Any earlier `said` items describe their own steps.
An unavailable view does not advance the snapshot cache. The absence of
`view_status` does not promise a full tree. For example, `find` can return
only the matching lines.

The first stop ends the report. Later steps were never dispatched. A preflight
exception, cancellation or lost response can leave the caller with no report.
Cancellation propagates after the active step finishes unwinding. Repeated
cancellation does not free the batch for another caller during that cleanup.
Keep callback cleanup bounded. Cancelling cannot recall input already
delivered to a browser.
Never automatically replay a batch on disconnect.

While looking for a control or waiting for text, Hutch observes changes
in the current document. Each temporary observer ends on a mutation or
its own page timer. On timeout or cancellation the driver also requests
cleanup of that specific wait, allowing up to 250 ms for the request.
A frozen or disconnected renderer may only release it when the page
resumes or the document goes away.

Each boundary contains `stream_id`, `cursor` and the nullable `target_id` of
the tab Hutch would show at that point. Observation does not claim a tab lease.
A changed target can reflect an intentional tab switch, a popup or loss of the
previous tab. Recheck identity before acting on old references.

To inspect a step's interval, require matching stream IDs, read observations
after the start cursor and keep rows through the end cursor. Reconcile gaps
before making decisions. Events in that interval can come from other actors.
Late delivery can fall outside it. Use the download ID for transfer identity.
The report provides timing boundaries without attributing causality.

### Resuming a queue

For a long workflow, keep a checkpoint per record in the consuming
application. Save its stable business ID and intended outcome before
submitting. After a timeout, lost reply or cancellation, open the
application's queue or receipt view in a fresh session. Check the ID and
saved values against that checkpoint. Advance past a confirmed write. If
the result is ambiguous, stop for reconciliation. Neither a changed URL
nor the number of completed steps proves that the server saved a record.

### Recovering after a worker exits

The [SQLite example](../examples/receipt.py) belongs to the host. It uses
the standard library with SQLite 3.24 or newer. Provision a journal once
with `initialize(path)` in a protected local directory for one application
and account. On every attempt, including after a process restart, pass the
same stable operation ID and immutable revision of the intended values.
Only use this pattern with an application that can verify a specific write.

```python
from examples.receipt import submit_once

async def submit():
    await session.do('click "Save"', before=approve, report=True)

outcome = await submit_once(path, operation_id, revision, submit, lookup_receipt)
```

The example commits a reservation before calling `submit` and holds no
database lock across the browser call. A later attempt with the same ID
and revision only calls `lookup_receipt(operation_id)`. That host callback
must check the authoritative saved values and return the exact
`(operation_id, revision)` pair on a match. Return `None` for missing or
ambiguous evidence. A visible page message alone is insufficient.

* `confirmed` permits advancing to the next operation.
* `review` means pause. A worker could have exited before the click or
  after the server accepted it. A declined approval also leaves a reservation.
* `conflict` means an existing ID has a different intent. Neither callback runs.

Errors and cancellation propagate. Preserve the ID and journal. Never
replace a missing journal or invent a new operation ID to retry. Backups
can roll back reservations, and independent journals cannot coordinate.
Prefer server-enforced idempotency when available. This example limits
dispatch by cooperating workers and cannot guarantee exactly-once effects.

### Local recovery workloads

The loopback fixture in `tests/test_long_task.py` exercises both drivers,
including a POST followed by a redirect. Its server counts every submission,
even duplicates. One run misses a confirmation and another cancels after
the server has recorded a write but before it returns a response. Both
restart the browser and resume through the queue. The application owns
this recovery logic. Hutch never guesses whether a write is safe to repeat.

For an endurance run, use `python -m pytest -qs tests/bench_long_task.py`
in a disposable environment with both drivers and Chrome available.
Each driver processes 150 local jobs. Typing reveals a required checkbox,
then the worker confirms the review, selects a team and saves. The server
checks the full sequence of IDs and values without deduplicating writes.
At job 75 (zero-based) the client cancels while the server holds the reply,
restarts the browser and verifies the next record in the queue.

The 149 completed seven-step batches and one recovery navigation give
1,044 confirmed steps. No steps are credited for the interrupted batch.
JSON progress and summaries include only counts, driver names and timing
or resource measurements. The normal-job latency distribution excludes
the interrupted job. File descriptor deltas are null without procfs.
This tests a scripted local workflow, with no model or external site.

For a longer mixed workload, run each driver separately in the same
disposable environment. Select the short pilot first.

```sh
python -m pytest -qs tests/bench_workday.py -k pilot
python -m pytest -qs tests/bench_workday.py -k 'long and playwright'
python -m pytest -qs tests/bench_workday.py -k 'long and patchright'
```

Each long run processes 1,251 records. It searches a changing list, opens
an editor, enters Unicode text, selects a team, checks a required field,
previews, submits and returns to the queue. Editors rotate between ordinary
HTML, nested frames, open shadow DOM and a simulated host review. Record 625
(zero-based) interrupts a nested submission after the server records it.
The client reconciles the saved values and restarts with the next record.

The 1,250 uninterrupted batches contribute 10,000 input steps and 2,500
waits. One recovery navigation brings the total to 12,501 confirmed steps.
The server ledger must match all 1,251 records in order after every job.
The pilot uses nine records with the interruption at index five.
The run checks event waiters, child exit signals and leftover asyncio tasks.
It prints JSON samples every 25 jobs and a final summary with median and
95th percentile normal-job time, recovery time and encoded reply sizes.
`model_bytes` measures `batch_text(result, max_chars=1024)` in UTF-8.
On Linux, RSS and file descriptors refer to the Python runner only.
Allow hours on a busy host. A local scripted workload cannot establish
reliability on other sites or with a model in the loop.

### Losing a browser during a write

On Linux with procfs and Python's pidfd APIs, the opt-in disruption
workload adds an abrupt browser exit during a second submission. Use a
disposable test environment. The command launches its own private headless
Chrome under pytest's temporary root. It checks the profile location and
direct parent and signals only that live child through its process handle.

```sh
python -m pytest -qs tests/bench_workday.py -k probe
python -m pytest -qs tests/bench_workday.py -k 'endurance and playwright'
python -m pytest -qs tests/bench_workday.py -k 'endurance and patchright'
```

The 14-record probe cancels at index 5 and loses the browser at index 10.
The 1,252-record endurance run does so at indices 625 and 938. Both faults
occur after the server appends a write and before it returns the receipt.
On browser loss the pending read must terminate as `disconnected`. The
submit step must report `uncertain` with reason `browser_closed`.
The client checks the full ledger before opening the queue in a fresh stream.
It never replays a submit. If your application cannot reconcile an uncertain
write, pause for review.

Each endurance run requires exactly 1,252 ordered, correct writes, 10,000
confirmed inputs, 2,500 waits, two recovery navigations and three verified
browser exits. Neither interrupted batch contributes any input credits.
`interrupted_job_s` and `crashed_job_s` include the entire affected job
through recovery. Reply sizes cover completed batches and recovery opens.
The ledger counts every write, including duplicates. A skipped disruption
test leaves abrupt browser recovery unverified.

### Independent sections on an interruptible runner

Use `test_section` on the same Linux setup when a runner may disappear.
For example, start each section in a fresh pytest process and capture
its exit status and output together.

```sh
python -m pytest -qs 'tests/bench_workday.py::test_section[playwright-0]'
python -m pytest -qs 'tests/bench_workday.py::test_section[patchright-0]'
```

Replace `0` with each index through `9`. A section owns 127 consecutive
synthetic record IDs starting at 127 times its index. Each section
requires a cancellation, a browser loss, three verified child exits,
1,000 confirmed inputs, 250 waits and two recovery navigations.
The final JSON sample identifies the range by `first_id` and `last_id`.

Keep the same revision, browser, driver version and environment. Count each
range once, only after pytest reports a pass and exits successfully. Keep
the evidence for failed, skipped or interrupted attempts separately.
A missing final result requires a new, isolated run of that section.
Never resume by repeating a write against a live application.

Ten disjoint passes per driver cover 10,000 inputs and 1,270 ordered
writes across independent ledgers. Report them separately from the
single endurance run, which exercises much longer browser and process
lifetimes. Do not pool partial runs or average section percentiles.

## Copy and cut shortcuts

A trusted Python caller can wait for its own clipboard adapter between keys.

```python
async def capture(index, operation):
    await adapter.capture_fresh_value(index, operation)

result = await session.do(
    "press ControlOrMeta+a\npress ControlOrMeta+x\npress Tab",
    on_clipboard_shortcut=capture,
    report=True,
)
```

The caller supplies `adapter`. Arm it before the batch, associate updates with this
session and reject stale or missing values. The callback receives the zero-based
expanded step index and `"copy"` or `"cut"`. Hutch calls it once when keyboard
dispatch returns successfully, before settling the page or starting another step.
Use exactly one of `Control`, `Meta`, `ControlOrMeta` with `c` or `KeyC` for copy,
`x` or `KeyX` for cut. Other chords and paste have no hook.

Hutch discards the return value and awaits awaitables within the run budget.
Keep synchronous callbacks short. An exception stops the run with a sanitized
`uncertain` result and reason `clipboard_callback` while connected. Caller
cancellation propagates. The key may already have taken effect. Check before retrying.

Even without a callback, Python and generic JSON step reports include
`clipboard_shortcut` on these dispatched lines. A page can intercept the key
or delay a write. This field records dispatch only. Hutch never reads clipboard
contents for this feature or grants clipboard permissions. The function argument
is unavailable through CLI and MCP.

## Page CDP channels

`Session.cdp_send(method, params)` selects the active tab at call time. Calls
on one tab share a channel. After a tab switch the next command detaches the
old channel and attaches to the selected tab. Re-enable any CDP domains you
need there. Call `await session.cdp_close()` to drop the cached channel explicitly.
Detachment has a one-second timeout. Closing an already cleared channel is safe.

If the selected target or connection changes during attachment, Hutch refuses
dispatch. Select the intended tab again and inspect its state. A change after
dispatch can interrupt a pending command. Hutch never replays it on another tab.

For renderer loss, register an observation cursor before the action. A `crash`
observation identifies the affected tab when known. Browser connectivity can
survive that failure. A pending command can also outlive the renderer. Bound
your waits, cancel and drain outstanding calls, and verify readiness on a fresh
page before continuing. Silence alone cannot establish whether the renderer died.

The `read` action and `evaluate(..., read_only=True)` ask Chrome to reject
JavaScript if it cannot rule out side effects. A refusal gives no answer.
Keep it separate from an actual `null` result. Even an ordinary lookup can
be refused. For example, on Linux with one local form, a missing element
lookup was refused by Chrome 158.0.8127.88 and returned `null` on Chrome for
Testing 159.0.8154.112. Use `look` or `find` to inspect the page. Hutch
never retries a refused expression with the guard disabled.

## Conditional page reads

Use `page_state(dom_cursor="")` to request a full accessibility snapshot with
an opaque cursor. Pass that cursor on the next read of the same session and tab.
Omit the option to retain the existing response and display format.

```python
first = await session.page_state(dom_cursor="")
cursor = first.get("dom_cursor")
if cursor and first.get("dom") is not None:
    current = await session.page_state(dom_cursor=cursor)
    if current.get("dom_reused") and current.get("dom_cursor") == cursor:
        current["dom"] = first["dom"]
```

* Cache only a complete tree and its matching cursor. Treat page data as
  untrusted. Discard the pair when leaving the tab or session.
* Only `dom_reused: true` with a matching cursor permits reuse. In that case
  `dom` is null and the remaining fields describe the current read. A missing
  or null tree without a reuse signal is unavailable. Request a fresh tree.
* Hutch checks the whole redacted snapshot, including refs and focus. The
  `changes` summary may omit focus changes. Hutch still reads the browser on
  every call. This option reduces repeated response bytes.
* One cursor per tab can be current. Another observation, a batch, navigation
  or reconnect can invalidate it. An unknown or expired string requests a full
  response. Select the intended tab and request a fresh tree after navigation
  settles. A cursor grants no authority to act.
* `page_state` refuses a target switch during the read. Observed navigation
  (including a same-URL reload) or frame attachment/removal invalidates a
  conditional read. Without a cursor, Hutch retries the observation once
  on the same tab. It raises `RuntimeError` if the page changes again.
  A late read superseded by a newer snapshot raises instead of overwriting
  the newer cache entry. Serialize updates in the host. These checks do not
  freeze script-driven changes within a document.
* `await session.aria_snapshot()` also checks the tab, connection, URL
  and frame changes before returning, including while restoring refs after
  a selector read or looking up interactive labels. An interrupted or
  superseded read can raise `NotReady` (a `RuntimeError`). Check the target
  and request a new tree. A cancelled label lookup leaves the last delivered
  snapshot and its cursor intact. Only `diff=True` computes a change summary.

`hutch call work page_state dom_cursor=` prints JSON. Pass the returned token
with `dom_cursor=d…` on the next call. Independent CLI processes without a
shared live session should expect full responses.

For MCP, use `hutch_call` with `command="page_state"` and
`args={"dom_cursor": ""}`. The JSON stays inside the untrusted content envelope.

### Optional line edits

The `changes` summary aligns unchanged list ends before looking for
edits. When identical status labels repeat, changing one row should
show the old and new status, without reporting unchanged rows as moves.
The summary still ignores focus and box changes. It is a reading aid.
Use the full tree or a validated patch to reconstruct state.

The readable page returned by `do` uses the same alignment for scattered
updates. Equal-length views can fall back to comparing rows in place if
tracking a moved label would describe more edits. The `+`, `-` and `~`
prefixes describe the observed lines. They cannot prove which business
record changed or whether a write committed.

Run `python -m bench.page_reader` to measure these readable summaries on
synthetic lists with repeated statuses, distinct labels and a moved status.
It reports how many of three updates survive shortening, UTF-8 summary
bytes, process CPU time and peak traced allocations for one extra
iteration. The measurements exclude parsing, the browser and the
batch's final choice between a change summary and a full view.

Run `python -m bench.dom_diff` to measure summary bytes and process CPU
time on synthetic repeated lists and links. The range and sparse results
measure patch selection CPU time and compact JSON bytes for the tree
and edit fields alone. They omit driver time. The
fast path handles independent replacements. Reordered lines can still
require [Python's sequence alignment](https://docs.python.org/3.14/library/difflib.html#difflib.SequenceMatcher),
which has a quadratic worst case (reviewed 2026-12-30).

For a long tree with a small change, pass `dom_patch=True` **and** a
`dom_cursor`. With a valid base, Hutch can return one lossless edit when
it is smaller than the full tree in compact UTF-8 JSON. This saves response
bytes. Hutch still takes a fresh accessibility snapshot. The default remains
a full tree on change. Check for `dom_patch` in the command signature before
using this option with older versions.

The edit replaces `delete` lines starting at zero-based `start` with the
strings in `insert`. Split only on LF, preserving empty lines, indentation,
carriage returns and Unicode. A patch response has `dom: null`,
`dom_reused: false` and a new cursor. Apply it once to the complete tree
identified by `base_cursor`. Never apply edits to the `changes` summary.

Since v0.69.23, use `dom_patch="sparse"` to also allow scattered
replacements when the line count stays the same. The alternative edit
contains `base_cursor` and `rows`, with 2 to 128 pairs of zero-based line
index and replacement string in strictly increasing order. Hutch uses
this format only when cheaper than both a range edit and a full tree.
These indices identify lines in one cached tree. They are never action
references. Boolean `True` continues to request range edits only.

```python
async def refresh(session, tree, cursor):
    state = await session.page_state(dom_cursor=cursor, dom_patch="sparse")
    edit = state.get("dom_patch")
    if state.get("dom") is not None:
        tree = state["dom"]
    elif tree is not None and cursor and edit and edit["base_cursor"] == cursor:
        lines = tree.split("\n")
        if "rows" in edit:
            last = -1
            for i, text in edit["rows"]:
                if not last < i < len(lines) or "\n" in text:
                    return None, ""
                lines[i] = text
                last = i
        else:
            start, count = edit["start"], edit["delete"]
            if start < 0 or count < 0 or start + count > len(lines):
                return None, ""
            lines[start:start + count] = edit["insert"]
        tree = "\n".join(lines)
    elif not (tree is not None and cursor and state.get("dom_reused") and state.get("dom_cursor") == cursor):
        return None, ""
    return tree, state["dom_cursor"]
```

Start with `tree=None, cursor=""`. On a missing base, unavailable tree or
interrupted reply, discard the pair and request a fresh tree. Serialize
updates to each cache. A reconstructed tree carries the same trust and
reference limits as the original. A patch does not authorize a click.

For CLI use `hutch call work page_state dom_cursor=d… dom_patch=true` with
a persistent session. Substitute `dom_patch=sparse` for both edit formats.
MCP accepts the same fields in `hutch_call` arguments.
Existing MCP size limits still apply to the first tree and later replies.
Responses exceeding the 30,000-character state budget return
`error="state_too_large"` with no usable cursor. Use a scoped observation or
`hutch_do` with `find` for a smaller selection.

## Reading a long page

The default `look` summary budgets 6,000 characters including omitted-line
markers. This limit applies to the page text alone. Headers, other steps
and JSON escaping add to the reply size. Use `look 40-200` to read an
omitted range or `find "Invoice 42"` to search the current page, including
lines missing from the summary. Search is case insensitive and excerpts
keep the original spelling.

Line numbers describe one observation. If the list changes, locate the
record again by its identifier before acting. A change summary counts
omitted changes separately from the line numbers of the whole page.

## Lost action replies

For the opt-in Unix daemon (`HUTCH_DAEMON=1`), a failure to connect
before dispatch can still lead to a logged in-process call. Once the
client attempts a write it never automatically submits that command
again. This also applies to reads because a command can have side
effects the transport cannot infer.

The protocol sends one newline-terminated JSON object in each direction
per connection. The client counts encoded bytes before the newline.

| Client result | Meaning and next step |
|---|---|
| `daemon_request_invalid` or `daemon_request_too_large` | Rejected before dispatch. Use JSON arguments and keep the complete request within 64 KiB. |
| `daemon_outcome_unknown` | The connection failed after a write attempt or no complete valid reply within 8 MiB arrived. Reconcile the page and any external receipt before deciding whether to retry. |
| `daemon_request_timeout` | The daemon did not receive a full request in 10 seconds. It did not start that command. Check the local connection. |
| `daemon_session_closing` | Idle cleanup is in progress. This command did not start. Wait for cleanup, then list tabs again and verify the document before continuing. |
| `daemon_keepalive_invalid` | The keepalive request was rejected. Supply a finite duration in seconds. |
| `daemon_reply_too_large` or `daemon_reply_invalid` | The command handler returned but its result exceeded 8 MiB or could not be encoded. Check the actual effects. A smaller read can help. |
| A complete result | Inspect the command's own status. A delivered batch can still have partially completed. |

The daemon dispatches only complete JSON objects. Request transfer and
reply drain each have a 10-second timeout. These limits do not run while
the command executes. Shutdown stops accepting clients and cancels
pending handlers before the pool stops. An unread reply may be discarded.

Cancelling the client stops its wait. The daemon may already be executing
the command. Never assume that closing a socket undoes a click. Upgrade
the CLI clients as well as the daemon. Older clients can repeat writes
after losing even an otherwise successful response larger than 64 KiB.

Use a private, caller-owned `XDG_RUNTIME_DIR` on Unix. The daemon holds
one lock per profile base directory and sets its socket to mode `0600`
before accepting commands. After an interrupted start, wait for cleanup
to finish and retry startup. A stale socket can be rebound. A different
file or symlink at the socket path blocks startup. Do not delete another
process's runtime files to force a restart. A failed start releases its
own lock after stopping the pool.

An idle session is eligible for cleanup 15 minutes after its last
active call finishes, including an error or cancellation. The daemon
checks every 30 seconds. A keepalive can extend the idle window up to
two hours. A running command, including one waiting for human review,
does not consume that window. Cleanup closes an owned browser or
detaches from an external one. The profile remains. A failed close
keeps that session unavailable until cleanup succeeds on a later sweep.
After reopening, obtain fresh identities and cursors.

A disconnect can occur after a browser has already clicked a button, submitted
a form or changed a field. Hutch's disconnect handler attempts to recover the
page and propagates the failure for these calls without re-running their bodies.

* Keyboard, mouse, touch, drag, scroll, hover and focus actions
* Form selection, checkboxes, file input and dispatched events
* Frame and locator clicks and fills
* Back, forward and reload
* `evaluate` (including read-only mode) and `frame_evaluate`

The same rule already applies to `do`, `click`, `fill` and `type_text`.
Previously callers could see success after an implicit second attempt. Treat
a lost reply as an uncertain outcome. Check the active target, observe the
resulting state and reconcile any external effects before trying again.
Recovery can load a URL. It cannot roll back a page action or guarantee that
the application processed a request exactly once.

Simple reads such as `content` still allow one automatic retry. Navigation
with `goto` has its own retry policy. A normal controlled-input correction
during `fill` remains configurable with `retype=False`.
If the driver reports a disconnect while filling a field or checking a box,
Hutch stops before any further fallback typing, Enter or proxy click. Check
both the field and the submission state before continuing.

## Addressed keys

A key addressed to an element, such as `press "Name" Enter`, checks that the
element still has focus before sending the key. The same check applies to
`type "Name" "Ada" enter` and to Enter after `Session.fill(..., press_enter=True)`.
Fallback typing stops if it cannot focus the field. These checks also apply
without an approval callback.

If a handler redirects focus, the field can already contain the new text.
Inspect the page before continuing. An unqualified `press Enter` still sends
to the current focus. Focus checks cannot prevent page changes during dispatch.

## Consistent context snapshots

`Session.snapshot()` checks the selected tab, URL, frame generation and
connection between reads of the title, accessibility tree and optional
image or storage, and again before committing the result. A detected
change raises `NotReady`. The rejected read leaves the context cursor
and comparison baseline untouched. Select the intended tab, let navigation
settle and request a fresh snapshot. A read starting without a selected
tab also rejects a tab appearing mid-read.

These checks cannot freeze scripts, scrolling or other changes inside
one document. Context events can span tabs. Serialize calls to
`snapshot()` and `diff()` if a single consumer needs their shared cursor.

## Screenshot target

In `Session.annotated_screenshot()`, a nested iframe contributes its
offset once to each descendant's label. The boxes use integer CSS pixels
from the accessibility snapshot. Frame borders, transforms and layout
changes between observation and capture can still shift the labels.
Use a fresh element ref for an action.

Hutch removes the exact overlay it attached, even if the page has its
own element called `__hutch_annotations`. A cancelled capture waits for
cleanup of the overlay and any partially applied field masks. A closed
or unresponsive renderer can prevent cleanup. Check the page before
continuing if capture failed.

Within one session, plain screenshots, annotated screenshots and the
image phase of `snapshot(screenshot=True)` take turns on the same tab.
This keeps one capture from removing another's field masks or drawing
labels in its image. A caller cancelled in the queue takes no picture.
Hutch rechecks the selected tab, URL and observed document generation
after waiting, during annotation preparation and after masking. A change
detected before dispatch raises `NotReady` and leaves the destination
untouched. Select the intended tab and read it again before deciding
whether to request another image.

The queue covers Hutch captures through this session. Coordinate other
processes and direct driver calls separately. In-place DOM edits can
move labels without a navigation event. Once the driver starts capture,
the page can still change and a file may already have been written.
Keep one outstanding request per tab in a streaming client
and discard obsolete requests.

`Session.screenshot()` captures only the selected drivable tab. If no tab is
available it raises the detached-page error. If capture loses its target,
the driver error propagates and Hutch does not retry on a replacement or
another tab. This also applies when a destination path was supplied.
Earlier versions could fall back to a different live tab. Check the target
ID and select the intended page explicitly before requesting a new capture.

## Renderer recovery

The driver's `Target crashed` error can arrive independently of a `crash`
observation. An eligible read such as `content()` can recover once in the
same browser connection. Hutch opens a new tab, checks its lease, loads the
affected agent tab's URL and selects the replacement. It never chooses a
recovery URL from another tab's history. Browser-internal and script URLs
are excluded. This is a new navigation and can cause network requests.

Treat a changed target ID as a fresh document. Request a new observation
and discard old element refs. Unsaved inputs, history, execution contexts
and in-flight transfers may be lost. The original tab can remain present
until explicitly closed. Browser exit still requires a fresh connection.

A tab switch or connection change during recovery stops the retry. Failed
or cancelled restoration attempts close the newly created tab on a
best-effort basis unless another owner has claimed it. Ordinary read
fallbacks can still return an unavailable result. Check the target and
the expected page state before proceeding. See [lost action replies](#lost-action-replies)
for actions with uncertain effects.

The connection watchdog checks the browser-level CDP channel when available
and listens for disconnects. It does not need a list of cookies. A successful
browser check alone says nothing about the health of an individual renderer.

## Pool lifecycle

Give each session **one writer at a time**. An overlapping `Session.do()`
on the same Python object raises `hutch.errors.NotReady` before dispatch,
including during approval callbacks, cancellation cleanup and disconnect
recovery. This applies to read-only batches too, since they share batch
state. No rejected steps are queued. Wait for the owner to finish and
inspect current state before deciding what to run. An approval callback
can read `session.observations()` without starting a nested batch.

Earlier builds allowed two batches to interleave and both report success
while previewing the wrong field value. Callers that intentionally ran
overlapping batches should serialize them or use separate sessions.
This guard does not cover direct input methods, other connections to the
same browser, or gaps between batches.

For independent jobs use separate sessions. If callers must share a
session, use one queue or an application lock per session covering the
entire sequence from reading through acting and verifying the result.
Keep event readers and approval replies able to run while a job waits.
After an interruption, reconcile any uncertain effects before admitting
the next writer. See [lost action replies](#lost-action-replies).

When agents share a local profile, automatic tab selection rechecks
ownership while holding a nonblocking OS lock on that tab's lease record.
Other tabs have independent locks. A live owner's claim wins even if
both agents initially saw the tab as free. A busy or incomplete, nonempty
record cannot grant a new claim. Refresh the open tabs and choose a free
agent tab. Never delete another agent's lease to force a retry.

Use a local filesystem with working file locks and the same updated
Hutch code across the participating processes. Older clients can remove
a newer claim. Leases coordinate cooperative callers on one machine.
They do not prevent direct driver calls, explicit sharing through
`use_tab`, or concurrent input from a person.

Use one owner for the lifetime of a pool and run concurrent jobs within that
lifetime. On one event loop, simultaneous `await pool.start()` calls share
startup and return after profile discovery. The first jobs using the same
additional driver also share its startup. A failed driver start can be
retried. Cancelling a waiter leaves other waiters running. A caller managing
startup manually must call `await pool.stop()` in a `finally` block even if
startup was cancelled. An `async with Pool(...)` owner handles this for you.

Each launching session occupies one of `max_sessions` slots. Use distinct
names. Creating an already reserved name raises `UsageError`. A second
launch of a starting session raises `NotReady`. If a caller cancels while
Chrome is starting, the pool allows the launch to finish and closes the
unclaimed connection. Its name and slot stay reserved through cleanup.
Cancelling creation may leave a profile on disk.

Finish job actions before stopping the pool. Stop rejects new launches with
`NotReady`, drains accepted launches and closes the drivers. Concurrent stop
callers share shutdown and the first caller's `keep_windows` choice. If one
caller is cancelled, await stop again before cleaning up the root. Shutdown
can take as long as the outstanding launches and browser closes. If cleanup
fails, retain the root and check browser ownership before removing anything.
A stopped pool can be started again. Its profiles survive a restart.

For an owned private POSIX browser, after sending the close command Hutch
waits up to 15 seconds for the process collector to confirm exit. If the
collector cannot wait, Hutch falls back to the usual browser status check.
A timeout logs an unconfirmed exit. In particular, a terminal event closes
the observation stream and does not prove process exit. Check
`session.running` after shutdown before disposing of the application-owned
root. An attached browser remains under its original owner's control.
