---
parent: Decisions
nav_order: 4
title: "ADR-0004: A lite tool may carry an MCP Apps view, as bundled self-contained HTML that only calls lite's own tools"
status: "superseded"
date: 2026-12-12
decision-makers: solo (Simon)
consulted: none
informed: none
supersedes: none
superseded_by: ADR-0006
---
# ADR-0004: A lite tool may carry an MCP Apps view, as bundled self-contained HTML that only calls lite's own tools

## Context and Problem Statement

The MCP Apps extension (SEP-1865, spec `2026-01-26`) lets a tool point at
a `ui://` resource; a supporting host (Claude Desktop, claude.ai, the
Claude mobile apps, VS Code Copilot) renders that HTML in a sandboxed
iframe under the tool result, hands it the tool's input and result, and
proxies the view's own `tools/call` requests back to the same server.

Lite's results are JSON for a model to read. For SQL Logger history the
person usually wants a chart. Should lite serve UI at all, and if so under
what rules?

## Decision Drivers

* Lite is stdlib-only: no framework, no build step, nothing to `pip install`.
* A client that does not render views must lose nothing.
* The host's model also reads the result, so a view must never become the
  only place a fact or a failure is visible.
* Lite's control surface on Indigo 2026.1+ is fixed by ADR-0003.
* `mcp_handler.py` is a copy shared with Home Intelligence; lite-only
  additions must stay small and marked.

## Considered Options

1. **Hand-written MCP Apps support in the existing handler**, views as
   single HTML files in the bundle.
2. Adopt FastMCP and its apps layer (Prefab).
3. Serve nothing; leave charts to the host model's own drawing.
4. A2UI (declarative component JSON the host renders natively).

## Decision Outcome

Chosen option: **1**.

* A tool is registered with optional `meta`; `tools/list` emits it as
  `_meta` only when set. `query_sql_logger` carries
  `_meta.ui.resourceUri = ui://indigo-mcp-lite/history`.
* A view is one self-contained HTML document under `Server Plugin/ui/`,
  served by `resources/read` with mimeType `text/html;profile=mcp-app`.
  No CDN, no external script, font or image, no `fetch` or WebSocket: it
  declares no CSP domains and talks only to its host over `postMessage`.
  A test pins this.
* A view reads the same JSON the model reads (`content[0].text`). Lite
  does not return `structuredContent` or view-only data, so the text
  result stays complete on every client.
* A view calls only lite's own registered tools. It gets no tool the model
  cannot also call, so it cannot become a route around ADR-0003.
* Failure is visible in both places: a missing or empty view file is a
  JSON-RPC error from `resources/read`, never an empty page, and a view
  shows a per-series error, an empty range and a failed lookup as
  different states.
* A tool may add a sentence to its description for clients that render
  views (`ui_description`). It is appended only when the request's
  `Mcp-Session-Id` names a session whose `initialize` advertised
  `capabilities.extensions["io.modelcontextprotocol/ui"]` with the
  `text/html;profile=mcp-app` mimeType. Without that, the plain
  description is served. `_meta` is sent to every client, which the spec
  permits and non-supporting clients ignore.

Rejected: FastMCP (2) brings `fastmcp` and `prefab-ui` as dependencies,
which is what lite exists to avoid. Serving nothing (3) works for a single
chart, since the host model can draw one, but each drawing costs a model
turn, differs run to run, and cannot re-query. A2UI (4) is pre-1.0 and no
host Simon uses renders it.

### Accepted losses

* The view's drawing code has no automated tests. pytest covers the
  server side; the view was checked by hand in a fake host and in the
  Claude iOS app.
* The description hint depends on in-memory sessions. After a plugin
  restart, a client that reuses its old session id gets the plain
  description until it reinitialises, and the host model may then draw a
  duplicate chart.
* Hosts cache the tool list. A changed schema or description does not
  reach a connected client until its connectors are refreshed.

### Consequences

* Good: a history question in a supporting host shows an interactive
  chart with a range picker and column overlay, with no model turn per
  range change.
* Good: every other client sees one extra `_meta` key and nothing else.
* Neutral: `query_sql_logger` gained `columns` (several columns in one
  call) and `before` (the last value logged before the window). Both are
  additive and are useful to a model with no view at all.
* Bad: a second place (HTML/JS) where a result shape is interpreted; a
  change to a result shape must be checked against its view.

### Confirmation

* `tests/test_history_view.py`: `_meta` on `query_sql_logger` only; the
  `tools/call` result has no `structuredContent`; the view is
  self-contained; a missing or empty view file is an error; the
  description hint appears only for a session that advertised the
  extension.
* Live on jarvis 2026-12-12: the Claude iOS app rendered the view, the
  range picker and column chips re-queried through the host, and one
  `columns` call drew two series on one chart.

## More Information

* MCP Apps spec: https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx
* A view suits something every lite user should get built in. A
  persistent dashboard is better made as a Claude artifact that queries
  lite through the connector; that needs no code in this repo.
* Not decided here: views that act (for example a Lamplighter zone panel
  with lock and release buttons). The rule above already allows one,
  because those tools are lite's own; a view needing device control on
  2026.1+ would have to revisit ADR-0003 first.
