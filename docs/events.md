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
* A poll returns immediately by default. A finite nonnegative `timeout` in
  seconds waits until a match, loss, stream end or deadline. A quiet timeout
  returns empty items. Cancellation propagates and releases the waiter.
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
| Browser download events or driver fallback | download, started then completed or canceled where reported. Pair by download_id. Progress is ignored. Disconnect may preclude a terminal row. |
| Driver page signals | popup after the commit wait attempt, dialog on handling, filechooser on interception, crash only if reported |
| Request and policy hooks | host on first contact, navigation_blocked, refusal events, hold_lost |
| Session workflows | auth, challenge, explore, warm, handoff, handoff_end. Rich details remain in legacy rows. |
| Context and network hooks | Requests, responses, failures and WebSocket frames have separate capture APIs. No global sequence or completion guarantee across those logs. |
| Permissions, workers, replacement, redirects, navigation failure | No dedicated stream signal. Recheck the active target and page state. Cancellation of a reader produces no browser event. |

## Design references

Consulted 2026-12-29. [CDP Target, tip of tree](https://chromedevtools.github.io/devtools-protocol/tot/Target/)
distinguishes targets, attached sessions and crashes. [CDP Page, tip of tree](https://chromedevtools.github.io/devtools-protocol/tot/Page/)
separates document commits from same-document changes. [Puppeteer BrowserEvent](https://pptr.dev/api/puppeteer.browserevent)
distinguishes target lifecycle from connection loss. [Playwright Python events](https://playwright.dev/python/docs/events)
and [Browser](https://playwright.dev/python/docs/api/class-browser) inform pre-action
registration and disconnect handling (local driver 1.66.1). [Python 3.14 futures](https://docs.python.org/3.14/library/asyncio-future.html)
inform single resolution. [Tokio broadcast](https://docs.rs/tokio/latest/tokio/sync/broadcast/index.html)
informs explicit lag reporting and bounded replay. Links without a fixed version
refer to the rolling documentation on the consultation date.
