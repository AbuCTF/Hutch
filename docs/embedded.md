# Embedded runtime contract 1

## Discovery

Use the exact interpreter managed by the caller. Do not search the machine for another installation.
Handle missing executables or an absent Hutch package as MISSING in the host. Older releases can lack
`embedded_status`. Check for this function explicitly, even if package versions match.

```sh
python -m hutch doctor --embedded --json --protocol 1 --require-version 0.65.3 --browser /opt/google/chrome/chrome
```

```python
from hutch.doctor import EmbeddedStatus, embedded_status

report: EmbeddedStatus = embedded_status(
    browser="/opt/google/chrome/chrome", protocol=1, required_version="0.65.3"
)
```

These forms perform the same offline file and metadata checks. CLI stdout is one JSON object,
including on a blocked check. Exit 0 means unprobed, 1 blocked, 2 invalid arguments.
The ordinary doctor and doctor --quick check broader system configuration. Never use their
human-readable output as this protocol. No shell, browser process, account or default-profile
lookup is needed for embedded discovery.

| Field | Meaning |
|---|---|
| schema | Integer 1. Ignore new fields, reject unknown schemas. |
| version | Installed Hutch version. An optional required_version is an exact SemVer pin including any suffix. No implicit compatible range, prerelease or latest selection. |
| protocol | Integer min and max inclusive, currently both 1. selected is the requested integer or null on mismatch. This describes discovery only, independent of Chrome CDP and package version. |
| python, driver, driverVersion | Interpreter version, playwright and distribution version when found. |
| platform, runtimeLocation, browserLocation | sys.platform, native or wsl execution, and native/wsl/windows/unknown browser side. No raw paths. |
| mode, supportedMode | Only local mode is implemented. A true flag indicates the mode is implemented, with native validation tracked separately in the [platform matrix](platforms.md). |
| prerequisites | Stable identifiers for requirements. The caller owns the profile root. Its contents are never inspected. |
| state, code, blockers | unprobed with null and [] or blocked with the first reason and a one-element list. Correct that condition before repeating discovery. |

| Reason | Action |
|---|---|
| UNSUPPORTED_PLATFORM, UNSUPPORTED_MODE | Choose a local runtime in the matrix. No automatic bridge. |
| VERSION_MISMATCH, PROTOCOL_MISMATCH | Use an approved exact package and a common protocol integer. |
| DRIVER_MISSING, DRIVER_UNREADABLE | Repair the caller's environment from trusted inputs. |
| BROWSER_OTHER_SIDE | Select a Linux browser and Linux paths in WSL. |
| BROWSER_MISSING, BROWSER_NOT_EXECUTABLE, BROWSER_UNREADABLE | Check the browser selection and local permissions. |

No successful preflight establishes executable identity, importability, sandbox viability or readiness.
Confirm the trusted executable separately and run the same browser and driver against a generated
page in a new private session. A successful snapshot and clean shutdown establish a working probe.

For local browser startup, the debugging port deadline uses a monotonic clock.
If startup fails, Hutch closes its launch handles and attempts to stop only
the process it started. Allow up to two additional two-second waits for
termination and forced termination. A timeout does not prove the browser
has exited. Check ownership and state before retrying on the same profile.
A private pipe launch still needs a successful driver connection and probe.

Hutch writes browser and session metadata to separate temporary files in
the profile directory. It flushes and syncs each file before replacing the
previous record. A failed save raises an error. Reopen the saved session
before relying on changes that only existed in memory. Concurrent updates
to the same record do not merge. The last successful replacement wins.

An abrupt exit before replacement can leave a private staging file. Hutch
excludes these files from profile copies and exports. Avoid sweeping the
directory while another writer could be active. These safeguards do not
guarantee durability across power loss or a transaction across both records.

Loading a current session with `Session.from_profile_dir` or `Pool.discover`
leaves its metadata unchanged, including its creation time and unrecognized
fields. Reading a legacy profile with retired driver or display settings can
still write a migration. Creating or explicitly saving a session writes the
settings recognized by this version. Use disposable profiles for probes.

## Proposed management interface

This section is a host design. No installer service, managed endpoint or mutating JSON CLI is shipped.
A host must be able to bootstrap before importing Hutch. Implement a generic manager with the
following operations in an application-controlled root. Never modify another installation or its
profile data.

| Operation | Effect |
|---|---|
| status() | Read the active and previous slots and pending operation ID. Return MISSING if absent. |
| doctor() | Run embedded discovery with the approved pin and protocol, then an opt-in local readiness probe. |
| plan(action, version) | Return a digest binding architecture, version, exact artifact hashes, disk and network bytes, scope and side effects. No changes. |
| begin(id, digest, consent) | Require consent bound to that plan. Duplicate ID and digest returns the same operation. Different digest returns ID_CONFLICT. |
| install / update | Stage a verified slot, probe, drain old sessions and atomically activate. Keep one compatible known-good slot. |
| repair | Rebuild the exact active pin. Do not change the active slot on failure. |
| rollback | Recheck the previous slot and data compatibility before activation. |
| remove | Drain owned sessions and remove owned package files only. Keep profiles and unrelated software. |
| events(id, afterSeq) / cancel(id) | Replay durable progress or request cancellation before activation. |

Use one writer and one durable terminal result per operation. Persist the digest and intent before
acknowledging. Replay events at least once, deduplicate by id and seq. Use phases consent, download,
verify, install, browser_check, activate, ready. Expose completedBytes and nullable totalBytes,
attempt, terminal, stable code and retry action. On restart reconcile the active pointer first,
discard partial downloads, rehash cached files and resume from the last verified phase. Never infer
success from EOF. Cancel before commit preserves the previous slot. After commit report the actual
state. Resume a pending safe open only once after ready. Never replay writes on crash.

## Guarded tab actions

An index describes a position at the moment of the call. To act on a
previously reviewed tab, opt into identities when listing it. Keep the
complete selector across the review. Do not select by title or URL alone.

```python
rows = await session.pages(identify=True)
choice = rows[0]["tab_target"]  # the row the operator chose
if choice["target_id"] is not None:
    state = await session.switch_page(**choice)
```

`tab_target` has `index`, `target_id` and `stream_id`, the same fields
as a tab action in the Python approval callback. The lookup uses the
session's known targets and takes no new lease. A personal, unidentified
or peer-held tab can have a null target ID. A selector proves neither
ownership nor the contents of the page. The same target can navigate
between calls. Check the current document and obtain approval for writes.

Use a fresh list after a switch, close or reconnect. A switch changes
the ordering. Passing a stale selector stops the operation before the
switch, close or release. `await session.close_page(**choice)` and
`session.release_tab(**choice)` accept the same fields. Omit both IDs
only when you mean the current position. Supplying only one ID, explicit
nulls or empty strings raises `UsageError`.

With a persistent Unix daemon, run `hutch call work pages identify=true`
and pass the chosen values as `hutch call work switch_page index=0 target_id=ID stream_id=STREAM`.
Use the same live connection. Independent CLI invocations without a
daemon cannot reuse a stream ID. The separate `hutch tabs` and `--tab`
interface uses different numbering. Combining `--tab` with either ID on
`switch_page`, `close_page` or `release_tab` fails before selecting a tab.
Omit `--tab` and pass the complete selector from `pages`.

With MCP use `hutch_pages` with `action="list"` and `identify=true`.
Pass all three fields at the top level of the `switch`, `release` or
`close` call. The lean tool set exposes the same operations with
`hutch_call` and the selector as `args`. Treat page fields as untrusted
data. Older servers can omit `tab_target`. Require it before offering
guarded selection.

## Navigation history

Use `await session.history()` for the active page, `await session.history(tab_index=0)` for a
zero-based position at call time, or `await session.history(target_id=identity)` for a particular
live page. The CLI forms are `hutch call work history tab_index=0` and
`hutch call work history target_id=ID`. An index can change after switching or closing a tab.
Read the returned target_id once and keep it for subsequent reads in that session. A target ID
is an opaque string, distinct from the numeric navigation entry id and the list position.
Each call reads a single session context without activating another tab. There is no lookup in
another browser or fallback to a replacement tab for a stale target.

The result contains target_id, current_index and entries in browser order. Each entry has id,
url and title. Treat history as private, untrusted data. Do not log it. Use go_back or go_forward
to move. Passing both selectors, an invalid index or an unknown target raises ValueError.
A held, personal, detached or disconnected target can raise NotReady. Refresh pages and reconfirm
the intended identity. A timeout defaults to 10 seconds with up to one additional second for CDP
detach. Cancellation propagates. No automatic navigation or action retry occurs.

## Session observations

Save `cursor = session.events.last` before the action. Then read
`await session.download_events(after=cursor, timeout=5)`. With timeout zero this is an immediate
read. Each result is an immutable `hutch.DownloadEvent`. A CLI or daemon client sharing the same
live session can use `hutch call work download_events after=0 timeout=5` for JSON rows.
One-off CLI processes cannot recover a different process's event log.

| Field | Meaning |
|---|---|
| seq, time | Increasing session sequence and observation time in epoch seconds. Order by seq. |
| source, download_id | cdp or playwright and an opaque source-specific pairing key within the session. |
| state | started, completed or canceled. No intermediate progress guarantee. |
| tab, filename, url | Optional position at start, suggested name and URL. Treat all page inputs as untrusted. |
| received_bytes, path | Optional terminal byte count and local path hint. A path can be inferred from the suggested name. |

Advance after to the last consumed seq. Reading again with the same cursor can repeat records.
The shared log retains at most 500 events. Eviction, disconnect, target loss or a late subscription can
leave only one half of a pair. CDP and driver observations of one file can arrive separately. There is
no cross-source exactly-once guarantee. Do not deduplicate by URL or name. Never open, overwrite or
delete a path solely because an event mentioned it. Use an owned destination, verify it before use and
finish saving before closing. The original session.events and expect_download APIs remain available.
Canceling the wait removes that waiter without canceling a transfer. Timeout returns an empty list.
Neither target closure nor navigation is a terminal transfer notification.

## Reviewing a file request

Serialize chooser flows. There is one pending request per live Session.
Keep local paths and the decision to share a file inside the host. A
page's file type hint can contain arbitrary text. Show it as data only.

```python
target = await session.target_id()
before = await session.observations()
await session.click("#attach")
batch = await session.observations(after=before.cursor, stream_id=before.stream_id,
                                   types=["filechooser"], timeout=3)
request = await session.file_request()
if (not request or batch.missed or batch.terminal or len(batch.items) != 1
        or request.stream_id != batch.stream_id or request.seq != batch.items[0].seq
        or not target or request.target_id != target):
    raise RuntimeError("Check the current tab and file request")

# A host callback returns approved paths or None for dismissal.
paths = await choose_locally(request)
if paths is None:
    receipt = await session.dismiss_file_chooser(request.request_id)
else:
    receipt = await session.set_files(paths, request_id=request.request_id)
```

`file_request()` returns `None` when nothing is pending. A frozen
`hutch.FileRequest` contains `request_id`, `stream_id`, `seq`, the nullable
`target_id` and `tab` at interception, `multiple`, `directory` and the
untrusted `accept` string. The last two come from the associated input.
A stale, detached or disabled input, an unreadable request or a hint over
1,024 UTF-16 code units can raise `NotReady`. A reviewed answer rechecks
the same request, input and file constraints before dispatch. The ID
correlates one live question and conveys no authority to read files.
Reject a directory unless the person deliberately selected that scope.

An answer returns `request_id`, `status="answered"` and `count` of supplied
entries. It does not confirm an upload to the server. Dismissal returns
`request_id` and `status="dismissed"`. It retires the intercepted question,
preserves any prior input selection and sends no synthetic DOM event.
An empty file list deliberately **clears** that selection. An old ID
cannot consume a replacement question. Never automatically replay an
interrupted answer. Recheck both the input and the application's receipt.

Use the Python methods or the same names through `hutch_call`. A full
MCP server also offers `hutch_events` with `action=chooser`, `action=files`
and `action=dismiss_files`. Pass `request_id` on both kinds of answer.
CLI and MCP encode no pending question as JSON `null`. On Unix, separate
CLI calls require the same live daemon session. With `HUTCH_DAEMON=1`
already set and the question opened in that session, for example

```sh
hutch call work file_request
hutch call work dismiss_file_chooser request_id="$REQUEST_ID"
```

Use the returned ID for `REQUEST_ID`. For an approved selection the other
command is `hutch call work set_files request_id="$REQUEST_ID" 'files:=["report.txt"]'`.
Use an absolute path when the daemon's working directory is uncertain.
For private paths prefer the in-process API to shell arguments. Separate
short-lived sessions cannot exchange live requests. On Windows use a
long-lived Python or MCP session.

For compatibility, omitting `request_id` from `set_files(files)` consumes
the latest pending question for the selected tab. Explicit null and
empty IDs are invalid. The legacy Python and CLI result still includes
the supplied files. MCP now returns a count in place of echoing paths.
Replacing the question, changing the tab's frame tree, navigation, a
reported crash, tab closure, pausing or disconnecting expires a pending
request. A batch click on the same tab expires the request just before
dispatch, after any approval. A declined click leaves it pending.
Check the current tab and ask again. An interrupted answer may already
have reached the page.
Check the application before repeating the action.
Hutch releases the intercepted input handle after answering or expiring
its question. Use a single owner for an intercepted chooser. Do not keep
the driver's input handle for use after Hutch retires the question.

For a button that opens a chooser, the `upload` step accepts exactly one
new chooser observation on its own tab within three seconds of the click
returning. A replay gap, a competing question or a changed target stops
the step. A click can already have had an effect. A page can also open a
chooser independently, so prefer addressing a specific file input when
possible. The approval callback still sees the proposed paths. The error
summary omits the upload command's path arguments.

## Connection lifetime

Navigation completion does not imply the last WebSocket frame arrived. websocket_log is a separate
bounded connection snapshot, with per-connection frame order and an optional close timestamp.
There is no total ordering across that snapshot, navigation and the event log. Use an application
acknowledgement and a deadline. Close the session to release live browser subscriptions. Treat
all handles as stale after a disconnect.

## Concurrent shutdown

Concurrent calls to Session.close and Session.detach join the same running teardown. The first
request determines whether an owned browser is closed or left running. Choose one policy per
session. Cancellation stops that caller's wait. Other callers can still await closure while the
event loop is running. Await close before ending the loop or removing a profile. An unresponsive
target gets one second to detach from its command channel before teardown proceeds to the browser.
This limit does not bound every browser operation or prove that a child process exited.

## Agent feedback

Keep a private browser session open in a trusted worker. Give each independent task its own
session or serialize access, including direct calls and tab changes. If a batch is already
active, another `Session.do` on that object raises `NotReady` before dispatch. Recheck the
page and task before running queued work. Concurrent readers can observe intermediate states.

Let the host construct allowed steps, approve effects, manage files and keep the full
[step report and event boundaries](events.md). For a session, validated steps and an
application approval callback, the adapter can produce a separate reply for a model.

```python
from hutch import batch_text

result = await session.do(steps, before=approve, report=True)
reply = batch_text(result, max_chars=1500)
```

`batch_text` defaults to 6,000 Unicode characters and accepts integers of at least 256.
The count includes the progress header and untrusted content tags. The header preserves
the stop status when the report supplies `uncertain` or `not_started`. Text inside the
tags can include page data, errors and notes. Treat it all as untrusted. Apply your own
privacy policy before sending anything to a model. The formatter does no secret redaction.

If `result.get("view_status") == "unavailable"`, preserve the step receipts
and check the selected tab before requesting a fresh view. The header keeps
`view unavailable` even when the body is truncated. A missing final view
alone gives no reason to submit anything again.

A truncated reply is marked in the header and retains the beginning and end. Use a focused
`find` or `look` for missing context. Never act on a clipped reference. Use a screenshot
when layout matters. The limit bounds the rendered text only. Transport encoding, model
tokens, separate MCP notices and the cost of observing the page have different budgets.

For external tool clients, `HUTCH_TOOLS=lean` reduces the advertised MCP schema. It includes
the general `hutch_call` tool, so enforce authorization separately. Use the CLI for manual
inspection or scripts. Neither compact output nor a cached MCP call ID is a durable receipt.
Before submitting, persist the application's operation identifier. After a disconnect,
cancellation or uncertain result, read the authoritative record before resuming.
If the outcome cannot be determined, pause for review.

### MCP client and server lifetime

Use a unique, opaque `call_id` string for each operation that needs a
joinable reply. The full, lean and custom tool lists all expose it.
Keep the ID separate from application receipts and personal data.
Omit the field for ordinary calls. Explicit nulls, empty strings and
whitespace-only IDs are rejected before dispatch. Older servers could
treat an empty ID as an ordinary new call on every attempt.

An MCP request can end before a browser action finishes. Cancelling an
ordinary tool call asks the operation to unwind. When the client supplies
a `call_id`, cancelling that caller stops its wait and leaves the operation
available to join on the same running server. Retry with exactly the same
tool, arguments and ID only while the operation is known to be retained.
The cache has 32 entries. A failed call can be replayed too.

If you host `create_mcp_server()` in Python, await `server.hutch_stop()`
before closing the event loop. Concurrent stops share one shutdown.
Cancelling a shutdown waiter leaves that shutdown in progress. The server
stops taking calls, cancels and drains its tool operations, clears the
replay cache and stops its pool. The pool leaves owned native windows
open for the person, closes owned headless browsers and detaches from
external browsers. An interrupted driver start also gets cleaned up.

Shutdown is terminal for that server object. Create a fresh server to
reconnect. Neither a successful shutdown nor the absence of a cached
result rules out a completed write. Reconcile it in the application.
