---
parent: Decisions
nav_order: 6
title: "ADR-0006: A view goes on its own tool, never on a tool the model calls to read data"
status: "accepted"
date: 2026-12-22
decision-makers: solo (Simon)
consulted: none
informed: none
supersedes: ADR-0004
superseded_by: none
---
# ADR-0006: A view goes on its own tool, never on a tool the model calls to read data

## Context and Problem Statement

ADR-0004 let a lite tool carry an MCP Apps view, and put the SQL Logger
history chart on `query_sql_logger`. It assumed the person usually wants
a chart.

In use, that was wrong. The model reads history far more often than the
person asks for a chart. It calls `query_sql_logger` once per device or
per column while it works something out. A host that supports MCP Apps
draws the view under every one of those calls, so the person gets many
charts nobody asked for. Neither the model nor the tool can decline the
view on a single call.

Where should a view be attached so that it appears only when the person
wants it?

## Decision Drivers

* The host decides to draw a view from the tool's `_meta`, not from the
  call. A per-call opt-out does not exist.
* The model must be able to read history without any side effect on the
  person's screen.
* Everything else in ADR-0004 still holds and should not be reopened.
* Lite is stdlib-only, and `mcp_handler.py` is a copy shared with Home
  Intelligence, so changes there stay small.

## Considered Options

1. **Two tools.** One reads data and draws nothing. One carries the view
   and is called only when the person asks to see a chart.
2. Keep one tool and tell the model, in its description, to call it
   sparingly.
3. Add an argument such as `show_chart` to the one tool.
4. Remove the view.

## Decision Outcome

Chosen option: **1**.

* `query_sql_logger` is data only. It has no `_meta` and no view text.
* `show_history_chart` takes the same arguments and returns the same JSON
  as `query_sql_logger`. It carries
  `_meta.ui.resourceUri = ui://indigo-mcp-lite/history`.
* The description of `show_history_chart` tells the model to call it only
  when the person asks to see, show, plot or chart history, to make one
  call per chart, to pass several `columns` in that one call to compare
  them, never to call it to read or analyse data, and not to draw its own
  chart of the same data.
* The view's own re-queries (range picker, column toggles) go to
  `query_sql_logger`, so they never depend on a tool that draws a view.
* A view is never attached to a tool the model calls to read data. Any
  later view goes on its own tool in the same way.

Rules carried forward from ADR-0004, unchanged:

* A view is one self-contained HTML document under `Server Plugin/ui/`,
  served by `resources/read` with mimeType `text/html;profile=mcp-app`.
  No CDN, no external script, font or image, no `fetch` or WebSocket. It
  declares no CSP domains and talks only to its host over `postMessage`.
  A test pins this.
* A view reads the same JSON the model reads (`content[0].text`). Lite
  does not return `structuredContent` or view-only data, so the text
  result stays complete on every client.
* A view calls only lite's own registered tools. It gets no tool the
  model cannot also call, so it cannot become a route around ADR-0003.
* Failure is visible in both places. A missing or empty view file is a
  JSON-RPC error from `resources/read`, never an empty page. A view shows
  a per-series error, an empty range and a failed lookup as different
  states.
* `_meta` is sent to every client. The spec permits that, and clients
  without MCP Apps ignore it.

Rejected: option 2 leaves the decision to the model on every call and
still draws a chart whenever it forgets. Option 3 puts a model-facing
switch on a tool the host has already decided to draw, so the host draws
anyway. Option 4 throws away a chart people do want when they ask for it.

### Accepted losses

* The view's drawing code has no automated tests. pytest covers the
  server side. The view was checked by hand in a fake host and in the
  Claude iOS app.
* Hosts cache the tool list. The new tool and the removed `_meta` do not
  reach a connected client until its connectors are refreshed. Until then
  that client may still draw a chart under `query_sql_logger`.
* The model can still call `show_history_chart` when it was not asked to.
  The description discourages that. Nothing enforces it.
* In a client that does not render views, `show_history_chart` returns
  the same data as `query_sql_logger` and shows nothing. That is correct,
  but the tool is then redundant there.
* The description sentence that ADR-0004 appended only for clients that
  advertised MCP Apps (`ui_description`) is no longer used by any tool.
  The handler mechanism stays in place because it sits in a file copied
  from another repo.

### Consequences

* Good: reading history never draws anything. A chart appears only after
  the person asks for one.
* Good: one `_meta` rule is now simple to state and to test. Only the
  chart tool has it.
* Neutral: the tool list has one more tool.
* Bad: two tools share one input schema and one handler, so a change to
  one must keep the other identical.

### Confirmation

* `tests/test_history_view.py` checks that `query_sql_logger` has no
  `_meta` for any client, that `show_history_chart` has it, that the two
  return identical results including error results, and that the view
  calls only registered lite tools none of which carries a view. It still
  checks, as under ADR-0004, that the `tools/call` result has no
  `structuredContent`, that the view is self-contained, and that a
  missing or empty view file is an error.

## More Information

* Supersedes [ADR-0004](0004-mcp-apps-views-on-lite-tools.md) as a whole.
* MCP Apps spec: https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx
* Carried forward from ADR-0004: a view suits something every lite user
  should get built in. A persistent dashboard is better made as a Claude
  artifact that queries lite through the connector.
* Carried forward from ADR-0004, still not decided: views that act (for
  example a Lamplighter zone panel with lock and release buttons). The
  rules above allow one, on its own tool, because those tools are lite's
  own. A view that needs device control on Indigo 2026.1+ would have to
  revisit ADR-0003 first.
