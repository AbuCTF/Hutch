# Hutch against browser-use

Fifteen tasks on local pages: a form, suggestions while typing, a table of 600 rows, three shop pages, shadow DOM, a
cookie wall, a confirm dialog, an upload, a drag board, an endless feed, a new tab, a slow page, an editor, a hover
menu and nested frames from another site. Whether a task worked is read from the server's log, not from the page.

2026-12-22, three runs each in turn, one machine (4 cores, headless Chrome), medians summed over the tasks:

| | right | seconds in the tool | calls | input tokens | seconds with 0.9 s for each further call |
| --- | ---: | ---: | ---: | ---: | ---: |
| Hutch 0.58.2, `HUTCH_TOOLS=lean` | 45/45 | 14.4 | 36 | 52,137 | 33.3 |
| browser-use 1.0.12, ultrafast mode | 45/45 | 14.7 | 42 | 129,005 | 39.0 |

Hutch 0.48.0 took 16.9 s on the same tasks.

Read it with these limits in mind:

- No model runs. A fixed plan stands in for it, so this says what the tools cost, not how often a model chooses well.
- Both drivers and all pages were written by Hutch's side. The browser-use driver follows that tool's own prompt.
- Input tokens count every call sending all that came before again, without a provider's cache discount. Most of the
  gap is instructions: 718 tokens for Hutch's three tools, 1,938 for browser-use's prompt and tool.
- browser-use is faster on twelve of the fifteen tasks, by up to 0.9 s; three of those are within 0.03 s. It looks at the page after 80 ms of quiet;
  Hutch waits 100 to 120 ms (450 ms where suggestions may come) and checks what lies over a control before it presses.
  Hutch makes that up on the long table and the nested frames, where it needs fewer calls.

How to run it is at the top of `run.py`.
