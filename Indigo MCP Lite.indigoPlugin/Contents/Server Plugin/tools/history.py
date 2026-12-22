"""SQL Logger history tools — read-only time-series over device history.

Ported from home-intelligence per the 2026-07 re-homing decision: SQL
Logger history is general Indigo data, so it belongs on the general
MCP surface. ``query_sql_logger`` keeps HI's exact tool name and wire
contract so existing prompts and docs carry over unchanged;
``list_sql_logger_columns`` is new — it answers "what can I chart for
this device?" which the old surface left to guesswork.

``history_db_provider`` is a zero-arg callable returning the current
HistoryDB (or None when unconfigured) — a provider rather than an
instance so plugin.py can swap the connection when prefs change
without re-registering tools.
"""

import os

from tools.lookup import _require_int_id

_ALLOWED_TIME_RANGES = ("1h", "6h", "24h", "7d", "30d")

_HISTORY_VIEW_URI = "ui://indigo-mcp-lite/history"
_HISTORY_VIEW_MIME = "text/html;profile=mcp-app"

_MAX_COLUMNS = 8

_CHART_DESCRIPTION = (
    "Show the person an interactive history chart (time-range picker, "
    "overlaid columns) for one device. Call this ONLY when the person "
    "asks to see, show, plot or chart history. Make ONE call per chart; "
    "to compare columns of the same device, pass several `columns` in "
    "that one call. Never call it to read or analyse data: use "
    "query_sql_logger for that, which draws nothing. It takes the same "
    "arguments as query_sql_logger and returns the same data, so in a "
    "client that does not render views you still get the data. Its "
    "result is the full data: when the person also asks a question "
    "about it, answer from this result and do not call "
    "query_sql_logger again. Where the chart is shown, do not also "
    "draw your own chart of the same data."
)

_UNCONFIGURED_MSG = (
    "SQL Logger access is not configured. Set the database type and "
    "connection details in the Indigo MCP Lite plugin config first."
)


def register(handler, *, history_db_provider, plugin_folder=None, **_):
    """Register the SQL Logger history tools onto the given MCPHandler."""
    input_schema = _history_input_schema()
    run = lambda **args: _query_sql_logger_handler(args, history_db_provider)  # noqa: E731
    handler.register_tool(
        name="query_sql_logger",
        description=(
            "Query Indigo SQL Logger history for one device and one or "
            "more columns over a time range. Returns time-bucketed points "
            "plus min/max/current (a value from inside the window, or null), "
            "and `before`: the last value LOGGED before the window "
            "({t, v}, or null). SQL Logger only writes on change, so "
            "`before` may be old and cannot tell \"unchanged\" from "
            "\"logging stopped\"; for live state use the Indigo "
            "server's own tools. Text columns return the latest string "
            "value per bucket and null min/max (no arithmetic on text). "
            "To compare columns of the same device, pass several "
            "`columns` in ONE call. "
            "Differs from query_event_log (narrated "
            "events); SQL Logger is a per-device-column time series. "
            "Use find_devices / list_devices for device IDs and "
            "list_sql_logger_columns for valid column names. "
            "Returns data only and draws nothing; to show the person a "
            "chart, use show_history_chart."
        ),
        input_schema=input_schema,
        handler=run,
    )
    handler.register_tool(
        name="show_history_chart",
        description=_CHART_DESCRIPTION,
        input_schema=input_schema,
        handler=run,
        # MCP Apps (SEP-1865): hosts that support it render the view;
        # other clients ignore _meta. The view is on this tool only
        # (ADR-0006): query_sql_logger is data only.
        meta={"ui": {"resourceUri": _HISTORY_VIEW_URI}},
    )
    handler.register_tool(
        name="list_sql_logger_columns",
        description=(
            "List the SQL Logger history columns (name + type) recorded "
            "for one device — the valid `column` values for "
            "query_sql_logger. Errors if the device has no history table."
        ),
        input_schema={
            "type": "object",
            "required": ["device_id"],
            "properties": {"device_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        handler=lambda **args: _list_columns_handler(args, history_db_provider),
    )
    handler.register_resource(
        uri=_HISTORY_VIEW_URI,
        name="SQL Logger history chart",
        description="Interactive history chart (MCP Apps view) for show_history_chart.",
        handler=lambda: _read_history_view(plugin_folder),
        mime_type=_HISTORY_VIEW_MIME,
        meta={"ui": {"prefersBorder": True}},
    )


def _history_input_schema():
    """Shared by query_sql_logger and show_history_chart: same arguments."""
    return {
        "type": "object",
        "required": ["device_id"],
        "properties": {
            "device_id": {
                "type": "integer",
                "description": "Indigo device ID (integer).",
            },
            "column": {
                "type": "string",
                "description": (
                    "SQL Logger column name — e.g. `onOffState`, "
                    "`brightness`, `sensorValue`, `accumEnergyTotal`. "
                    "Case-folded internally; must match a real column "
                    "(see list_sql_logger_columns). Give exactly one "
                    "of `column` or `columns`."
                ),
            },
            "columns": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "maxItems": _MAX_COLUMNS,
                "description": (
                    "1-8 distinct column names of the same device, "
                    "queried together; the result is a `series` list "
                    "with one entry per column. Give exactly one of "
                    "`column` or `columns`."
                ),
            },
            "time_range": {
                "type": "string",
                "enum": list(_ALLOWED_TIME_RANGES),
                "description": (
                    "Pre-defined window + bucket size. `1h` is raw, "
                    "others bucket for readability. Default `24h`."
                ),
                "default": "24h",
            },
        },
        "additionalProperties": False,
    }


def _read_history_view(plugin_folder):
    """Read the bundled view on every call. Raises (never returns "")
    when the folder is unknown or the file is missing/unreadable/empty,
    so resources/read answers with a JSON-RPC error."""
    if not plugin_folder:
        raise RuntimeError("plugin folder unknown; cannot locate history view")
    path = os.path.join(plugin_folder, "Contents", "Server Plugin", "ui", "history.html")
    with open(path, encoding="utf-8") as fh:
        html = fh.read()
    if not html.strip():
        raise RuntimeError(f"history view file is empty: {path}")
    return html


def _require_history_db(history_db_provider):
    history_db = history_db_provider()
    if history_db is None:
        raise ValueError(_UNCONFIGURED_MSG)
    return history_db


def _validated_columns(args):
    """Return (single_column, columns_list); exactly one is not None."""
    column = args.get("column")
    columns = args.get("columns")
    if column is not None and columns is not None:
        raise ValueError("give either `column` or `columns`, not both")
    if column is None and columns is None:
        raise ValueError("give one of `column` (one name) or `columns` (a list of names)")
    if column is not None:
        if not isinstance(column, str) or not column.strip():
            raise ValueError("column must be a non-empty string (SQL Logger column name)")
        return column, None
    if not isinstance(columns, list) or not columns:
        raise ValueError("columns must be a non-empty list of column names")
    if len(columns) > _MAX_COLUMNS:
        raise ValueError(f"columns accepts at most {_MAX_COLUMNS} names, got {len(columns)}")
    seen = set()
    for c in columns:
        if not isinstance(c, str) or not c.strip():
            raise ValueError("every entry in columns must be a non-empty string")
        if c.lower() in seen:
            raise ValueError(f"columns contains {c!r} more than once (case-insensitive)")
        seen.add(c.lower())
    return None, columns


def _query_sql_logger_handler(args, history_db_provider):
    device_id = _require_int_id(args, key="device_id")
    column, columns = _validated_columns(args)
    time_range = args.get("time_range", "24h")
    if time_range not in _ALLOWED_TIME_RANGES:
        raise ValueError(
            f"time_range must be one of {list(_ALLOWED_TIME_RANGES)}, "
            f"got {time_range!r}"
        )
    history_db = _require_history_db(history_db_provider)
    try:
        if columns is None:
            return history_db.query_history(
                device_id=device_id, column=column, time_range=time_range
            )
        series = history_db.query_history_multi(
            device_id=device_id, columns=columns, time_range=time_range
        )
    except ValueError:
        raise  # already a friendly tool-result error (bad column, no table)
    except Exception as exc:
        # DB-level failures (connection, psql) surface as tool-result
        # errors, not protocol -32603 — the agent should adjust inputs
        # or report the config problem, not back off.
        raise ValueError(f"SQL Logger query failed: {exc}")
    if all("error" in entry for entry in series):
        # A failed call, not an empty result.
        raise ValueError(
            "every requested column failed: "
            + "; ".join(f"{e['column']}: {e['error']}" for e in series)
        )
    result = {"device_id": device_id, "time_range": time_range, "series": series}
    failed = [e["column"] for e in series if "error" in e]
    if failed:
        result["failed_columns"] = failed
    return result


def _list_columns_handler(args, history_db_provider):
    device_id = _require_int_id(args, key="device_id")
    history_db = _require_history_db(history_db_provider)
    try:
        columns = history_db.get_columns(device_id)
    except Exception as exc:
        # Connection-level failure — distinct from "no history table".
        raise ValueError(f"SQL Logger query failed: {exc}")
    if not columns:
        raise ValueError(
            f"no SQL Logger history for device {device_id} "
            f"(table device_history_{device_id} missing or unreadable)"
        )
    return {"device_id": device_id, "columns": columns}
