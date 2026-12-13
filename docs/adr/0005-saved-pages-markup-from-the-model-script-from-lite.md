---
parent: Decisions
nav_order: 5
title: "ADR-0005: Saved pages: the model writes markup and CSS, lite supplies the only script"
status: "proposed"
date: 2026-12-12
decision-makers: solo (Simon)
consulted: none
informed: none
supersedes: none
superseded_by: none
---
# ADR-0005: Saved pages: the model writes markup and CSS, lite supplies the only script

## Context and Problem Statement

Someone with only the Claude app on a phone should be able to ask for a
dashboard and end up with a page that is stored on the Indigo Mac, listed
in dom.io, and works with no Claude involved afterwards. People with
Claude Code can already build such pages with the indigo plugin's
html-pages skill; Claude artifacts are stored on claude.ai, not on the
server. A connector tool is the only thing a phone-only user's Claude can
reach, so the page has to be saved through lite.

A saved page runs in the user's signed-in Indigo web session, or with the
API key an app hands it. Script in that page can switch anything in the
house. What may a model write into it?

## Decision Drivers

* The user designs the look in conversation: layout, colour, type.
* No code written by a model runs in an Indigo session.
* Lite can check a page before saving it, and say exactly why it refused.
* Stdlib only. One way to do it, no settings.
* Same place and listing convention other plugins' pages use
  (Majordomo ADR-0006).

## Considered Options

* A. The model writes the whole page, script included.
* B. The model writes a spec; lite renders it with a fixed look.
* **C. The model writes markup and CSS and marks where live things go;
  lite ships the only script.**

## Decision Outcome

Chosen option: **C**. A is rejected outright, including as an
off-by-default setting. B is rejected because it fixes the styling.

* **Tools.** `save_page(name, title, html, css?, description?, icon?)`,
  `list_pages`, `get_page(name)`, `delete_page(name)`.
* **Where.** `<Indigo install folder>/Web Assets/static/pages/`, as
  `lite-<name>.html`; `name` is lowercase letters, digits and dashes.
  Lite only ever lists, reads, overwrites or deletes files that carry its
  own marker, so it cannot touch another plugin's page or a hand-made one.
  The `static` folder is served only to signed-in users and API key
  holders; nothing is written to `public`.
* **What the model supplies** is a body fragment and one style block.
  Lite builds the document around it: head, `indigo-page-*` meta tags (so
  dom.io lists it), a Content-Security-Policy meta tag, and lite's
  runtime written inline as the page's one script. The policy allows
  script only by the SHA-256 hash of that exact runtime text, and no
  connection outside the server. Inline, not a separate file: a page
  opened in an app's web view is handed an API key for its own requests
  but cannot attach it to a `<script src>` load.
* **Validation is refusal, never repair.** The fragment is parsed with
  `html.parser` against an allow-list of elements and attributes. Any
  script, event-handler attribute, frame, form target, `javascript:` or
  external URL (in markup or CSS, including `url()` and `@import`), or
  unknown `data-indigo-*` attribute fails the call with the offending
  item named. Every element must be closed, comments are refused, and a
  link may point only at another page in the pages folder or a
  `#fragment`. Device ids and logged columns named in marks are checked to
  exist. Size caps apply, and a page may hold at most 24 charts, 300
  live values and 60 buttons.
* **Marks** (first version, deliberately small):
  * `data-indigo-state="<device id>:<state>"`: the element's text is the
    live value.
  * `data-indigo-variable="<variable id>"`: likewise. Either may add
    `data-indigo-format="number"` to show the bare number without
    Indigo's unit text. `save_page` returns what each value shows now,
    so the model can see where a unit is already included.
  * `data-indigo-chart` with `data-device`, `data-columns`, `data-range`:
    a history chart drawn by the runtime; colours and sizes come from CSS
    custom properties the page may set.
  * `data-indigo-action="on|off|toggle"` with `data-device`: a button.
* **The runtime** (`ui/lite-pages.js`, bundled) is the only script. At
  startup lite rewrites any of its own pages whose embedded runtime
  differs from the bundled one, so a fix reaches pages already saved. It
  writes values with
  `textContent`, never as markup. Live state and commands use Indigo's
  own HTTP API; history uses lite's existing `/mcp` endpoint
  (`query_sql_logger` with `columns`). It shows a failed read as a
  failure, not as a blank or a stale value; a device Indigo reports as
  unreachable or disabled counts as a failure. Identical chart queries
  on a page share one request, at most three run at once, and the
  runtime marks its history calls so lite logs them at debug level.

### Accepted losses

* Only marked elements are live. Totals, counts and "which devices are
  low" lists that the model writes are fixed at save time and go stale.
  The tool description says so. A live aggregate would be a new mark.

* No custom behaviour: nothing data-driven beyond what a mark offers
  (no conditional styling, no bespoke chart types) until the runtime
  gains it.
* Chart appearance is limited to what the runtime exposes.
* A button on a saved page acts through Indigo's HTTP API like any other
  Indigo web page, without the built-in MCP's confirmation step. The
  first version therefore offers on, off and toggle only. A button is
  refused unless the "Allow lock buttons on pages" plugin preference is
  on (off by default, read on every save; issue #93) when its device is
  marked as a lock (`IsLockSubType`, or a Lock, Door Controller or
  Garage Controller subtype) or carries Indigo's `MCPMustConfirm` flag.
  A device whose markers cannot be read is refused whatever the
  preference says.
* The check uses Indigo's own markers only. Lite does not guess from
  names: a lock that a plugin does not mark as one, or a plain relay
  wired to a door strike, gets a button. The same devices are already
  controllable from dom.io with the same access.
* The check runs when a page is saved. Turning the preference off later
  does not remove buttons from pages already saved; the preference's
  help text says so.
* Page CSS can restyle or cover what the runtime shows, so a page can
  present a fixed label over a live value. A page could as easily
  contain fixed text. The failure bar is the exception: it is drawn in a
  closed shadow root that page CSS cannot hide.
* Indigo sends no header that stops another site framing a page, and a
  meta-tag policy cannot. The runtime therefore disables every button
  when the page is shown inside a frame.

### Consequences

* Good: a phone-only user gets a page they styled, stored locally, with
  no model-written code in it.
* Good: every refusal is specific, so the model can fix and resend.
* Bad: lite now writes files into Indigo's web folder; a bug in name
  handling would be a file-write bug. Names never contain a path.
* Bad: the allow-list validator is security-critical and needs
  adversarial tests before first use.

### Confirmation

To be shown before this is Accepted:

* A page under `static/pages` can call lite's `/mcp` endpoint and
  Indigo's API with the key dom.io hands it, and with a signed-in browser
  session. *Shown 2026-12-12 for the key, as a Bearer header and as
  `?api-key=`, against a live server (bare `tools/call`, no initialize;
  401 without a key). The signed-in session is not yet shown.*
* The validator refuses each of: script tag, `onclick`, `javascript:`
  URL, external stylesheet, CSS `url()` to another host, `<iframe>`,
  `<meta http-equiv>`, `<base>`, SVG script, and a name containing `/`
  or `..`.
* A page saved from the Claude iOS app appears in dom.io and updates.
  *Shown 2026-12-12 on a live server: two pages saved from the Claude
  app (88 live values on one; 18 values, a chart and four buttons on the
  other) were listed in dom.io, filled in, drew the chart, toggled a
  light, and reported an unreachable device in the failure bar.*

## More Information

* Builds on ADR-0004 (`columns` on `query_sql_logger`).
* Majordomo ADR-0006: the page folder, the meta tags, the API key
  hand-off.
