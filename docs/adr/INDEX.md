# Architecture Decision Records — indigo-mcp-lite

ADRs follow MADR 4.0.0 (https://adr.github.io/madr/).

| # | Title | Status |
|---|---|---|
| [0001](0001-fts5-not-vector-search.md) | FTS5, not vector search — rely on Claude-side synonym expansion | Accepted |
| [0002](0002-infer-device-references-from-plugin-props.md) | Infer device references from plugin action prop values, reported as a distinct role | Accepted |
| [0003](0003-extension-layer-on-indigo-2026-1.md) | On Indigo 2026.1+, lite registers only its extension tools; the server's built-in MCP is the general surface | Accepted |
| [0004](0004-mcp-apps-views-on-lite-tools.md) | A lite tool may carry an MCP Apps view, as bundled self-contained HTML that only calls lite's own tools | Superseded by 0006 |
| [0005](0005-saved-pages-markup-from-the-model-script-from-lite.md) | Saved pages: the model writes markup and CSS and marks live elements; lite validates by refusal and supplies the only script | Accepted |
| [0006](0006-history-chart-is-its-own-tool.md) | A view is never attached to a tool the model calls to read data; the history chart is its own tool, `show_history_chart` | Accepted |
