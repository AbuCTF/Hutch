# Hutch against browser-use

Fifteen tasks on local pages: a form, suggestions while typing, a table of 600 rows, three shop pages, shadow DOM, a
cookie wall, a confirm dialog, an upload, a drag board, an endless feed, a new tab, a slow page, an editor, a hover
menu and nested frames from another site. Whether a task worked is read from the server's log, not from the page.

2026-12-22, five runs each in turn, one machine (4 cores, headless Chrome), medians summed over the tasks:

| | right | seconds in the tool | calls | input tokens | seconds with 0.9 s for each further call |
| --- | ---: | ---: | ---: | ---: | ---: |
| Hutch 0.48.0, `HUTCH_TOOLS=lean` | 75/75 | 16.9 | 36 | 46,478 | 35.8 |
| browser-use 1.0.12, ultrafast mode | 75/75 | 14.6 | 42 | 128,990 | 38.9 |

Read it with these limits in mind:

- No model runs. A fixed plan stands in for it, so this says what the tools cost, not how often a model chooses well.
- Both drivers and all pages were written by Hutch's side. The browser-use driver follows that tool's own prompt.
- Input tokens count every call sending all that came before again, without a provider's cache discount. Most of the
  gap is instructions: 719 tokens for Hutch's three tools, 1,938 for browser-use's prompt and tool.
- browser-use is faster on most single steps. It looks at the page after 80 ms of quiet; Hutch waits 100 to 120 ms
  (450 ms where suggestions may come) and checks what lies over a control before it presses.

How to run it is at the top of `run.py`.
