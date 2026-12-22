"""MCP Apps history view: _meta wiring (show_history_chart only, ADR-0006), resource serving, and wire stability.

Pins that only ``show_history_chart`` advertises the view, that
``tools/call`` output is unchanged, and that the HTML resource is
self-contained and fails loudly (-32603) rather than serving nothing.
"""

import json
import re
import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from history_db import HistoryDB
from mcp_handler import MCPHandler
from tool_registry import register_all

URI = "ui://indigo-mcp-lite/history"
MIME = "text/html;profile=mcp-app"
BUNDLE = Path(__file__).parent.parent / "Indigo MCP Lite.indigoPlugin"


def _rpc(handler, method, params=None):
    response = handler.handle_request(
        http_method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
    )
    assert response["status"] == 200, response
    return json.loads(response["content"])


def _handler(mock_indigo, plugin_folder=str(BUNDLE), history_db=None):
    handler = MCPHandler(server_name="test", server_version="0")
    register_all(handler, indigo_module=mock_indigo,
                 history_db_provider=(lambda: history_db) if history_db else None,
                 plugin_folder=plugin_folder)
    return handler


@pytest.fixture
def sqlite_db(tmp_path):
    path = str(tmp_path / "h.sqlite")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE device_history_42 (id INTEGER PRIMARY KEY, ts TIMESTAMP, brightness INTEGER)")
    import datetime
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO device_history_42 VALUES (1, ?, 50)", (ts,))
    conn.commit()
    conn.close()
    return path


def test_tools_list_meta_only_on_show_history_chart(mock_indigo):
    tools = _rpc(_handler(mock_indigo), "tools/list")["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert by_name["show_history_chart"]["_meta"] == {"ui": {"resourceUri": URI}}
    assert "_meta" not in by_name["query_sql_logger"]
    others = [n for n, t in by_name.items() if n != "show_history_chart" and "_meta" in t]
    assert others == []


@pytest.mark.parametrize("caps", [{}, {"extensions": {
    "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}])
def test_query_sql_logger_has_no_meta_or_extra_text_for_any_client(mock_indigo, caps):
    handler = _handler(mock_indigo)
    plain = _tools_by_name(handler)["query_sql_logger"]
    tools = _tools_by_name(handler, _initialize(handler, caps))
    assert "_meta" not in tools["query_sql_logger"]
    assert tools["query_sql_logger"]["description"] == plain["description"]
    assert "chart" not in plain["description"].lower() or "draws nothing" in plain["description"]
    # show_history_chart carries the view for every client, with one plain description.
    assert tools["show_history_chart"]["_meta"] == {"ui": {"resourceUri": URI}}
    assert tools["show_history_chart"]["description"] == \
        _tools_by_name(handler)["show_history_chart"]["description"]


def test_show_history_chart_description_tells_the_model_when_to_call(mock_indigo):
    desc = _tools_by_name(_handler(mock_indigo))["show_history_chart"]["description"]
    for phrase in ("ONLY when the person asks", "ONE call per chart", "`columns`",
                   "query_sql_logger", "draws nothing", "same data",
                   "do not also draw your own chart"):
        assert phrase in desc, phrase


def test_both_tools_share_one_input_schema(mock_indigo):
    by = _tools_by_name(_handler(mock_indigo))
    assert by["show_history_chart"]["inputSchema"] == by["query_sql_logger"]["inputSchema"]


def _call(handler, name, arguments):
    result = _rpc(handler, "tools/call", {"name": name, "arguments": arguments})["result"]
    payload = json.loads(result["content"][0]["text"])
    if payload.get("tool") == name:
        payload["tool"] = "X"
    return bool(result.get("isError")), payload


@pytest.mark.parametrize("arguments", [
    {"device_id": 42, "column": "brightness", "time_range": "1h"},
    {"device_id": 42, "columns": ["brightness", "nope"], "time_range": "1h"},
    {"device_id": 42, "column": "nope"},
    {"device_id": 42, "column": "brightness", "bogus": 1},
    {"device_id": 42},
    {"device_id": 42, "column": "brightness", "time_range": "9y"},
])
def test_both_tools_return_identical_results(mock_indigo, sqlite_db, arguments):
    db = HistoryDB(db_type="sqlite", logger=MagicMock(), sqlite_path=sqlite_db)
    handler = _handler(mock_indigo, history_db=db)
    assert _call(handler, "query_sql_logger", arguments) == _call(handler, "show_history_chart", arguments)


def test_both_tools_fail_the_same_way_when_unconfigured(mock_indigo):
    handler = _handler(mock_indigo)
    args = {"device_id": 42, "column": "brightness"}
    q = _call(handler, "query_sql_logger", args)
    assert q == _call(handler, "show_history_chart", args)
    assert q[0] is True and "not configured" in q[1]["error"]


def test_view_calls_only_registered_lite_tools_and_none_carries_a_view(mock_indigo):
    html = (BUNDLE / "Contents" / "Server Plugin" / "ui" / "history.html").read_text(encoding="utf-8")
    called = set(re.findall(r'name:\s*"([a-z_]+)"\s*,\s*arguments', html))
    assert called == {"query_sql_logger", "list_sql_logger_columns"}
    by = _tools_by_name(_handler(mock_indigo))
    for name in called:
        assert name in by
        assert "_meta" not in by[name]


def test_tools_call_result_keys_unchanged(mock_indigo, sqlite_db):
    db = HistoryDB(db_type="sqlite", logger=MagicMock(), sqlite_path=sqlite_db)
    result = _rpc(_handler(mock_indigo, history_db=db), "tools/call", {
        "name": "query_sql_logger",
        "arguments": {"device_id": 42, "column": "brightness", "time_range": "1h"},
    })["result"]
    assert set(result) == {"content"}
    payload = json.loads(result["content"][0]["text"])
    assert payload["points"][0]["v"] == 50.0


def test_resources_read_serves_view(mock_indigo):
    item = _rpc(_handler(mock_indigo), "resources/read", {"uri": URI})["result"]["contents"][0]
    assert item["mimeType"] == MIME
    assert item["text"].startswith("<!DOCTYPE html>")
    assert item["_meta"] == {"ui": {"prefersBorder": True}}
    listed = _rpc(_handler(mock_indigo), "resources/list")["result"]["resources"]
    assert URI in {r["uri"] for r in listed}


def test_view_html_is_self_contained():
    html = (BUNDLE / "Contents" / "Server Plugin" / "ui" / "history.html").read_text(encoding="utf-8")
    urls = re.findall(r"https?://[^\s\"'<>)]+", html)
    assert [u for u in urls if u != "http://www.w3.org/2000/svg"] == []
    assert not re.search(r"\b(fetch|WebSocket|XMLHttpRequest)\s*\(|\bnew WebSocket", html)
    assert "<script src" not in html and "<link " not in html


def test_missing_html_file_is_jsonrpc_error(mock_indigo, tmp_path):
    body = _rpc(_handler(mock_indigo, plugin_folder=str(tmp_path)), "resources/read", {"uri": URI})
    assert "result" not in body
    assert body["error"]["code"] == -32603


def test_empty_html_file_is_jsonrpc_error(mock_indigo, tmp_path):
    ui = tmp_path / "Contents" / "Server Plugin" / "ui"
    ui.mkdir(parents=True)
    (ui / "history.html").write_text("")
    body = _rpc(_handler(mock_indigo, plugin_folder=str(tmp_path)), "resources/read", {"uri": URI})
    assert body["error"]["code"] == -32603


def test_unknown_plugin_folder_is_jsonrpc_error(mock_indigo):
    body = _rpc(_handler(mock_indigo, plugin_folder=None), "resources/read", {"uri": URI})
    assert body["error"]["code"] == -32603


def test_resource_without_meta_has_no_meta_key():
    handler = MCPHandler(server_name="test", server_version="0")
    handler.register_resource("x://plain", "plain", "d", lambda: "hi")
    item = _rpc(handler, "resources/read", {"uri": "x://plain"})["result"]["contents"][0]
    assert "_meta" not in item


# ----- MCP Apps capability gating of the description suffix ----------------
# No lite tool uses ui_description any more (ADR-0006), but the handler
# mechanism is kept; these pin it on a throwaway tool.

UI_SENTENCE = "extra for ui clients"
UI_CAPS = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [MIME]}}}


def _initialize(handler, capabilities):
    response = handler.handle_request(
        http_method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-11-25",
                                    "capabilities": capabilities,
                                    "clientInfo": {"name": "t", "version": "1"}}}),
    )
    assert response["status"] == 200
    return response["headers"]["Mcp-Session-Id"]


def _tools_by_name(handler, session_id=None):
    headers = {"Content-Type": "application/json"}
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
    response = handler.handle_request(
        http_method="POST", headers=headers,
        body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    return {t["name"]: t for t in json.loads(response["content"])["result"]["tools"]}


def _dummy_handler():
    handler = MCPHandler(server_name="test", server_version="0")
    handler.register_tool(name="d", description="plain", input_schema={"type": "object"},
                          handler=lambda: 1, ui_description=UI_SENTENCE)
    return handler


def test_no_lite_tool_uses_ui_description(mock_indigo):
    handler = _handler(mock_indigo)
    assert [n for n, i in handler._tools.items() if "ui_description" in i] == []


@pytest.mark.parametrize("session_kind", ["ui", "no_ui", "unknown", "no_header"])
def test_description_suffix_gating(session_kind):
    handler = _dummy_handler()
    sid = {"ui": lambda: _initialize(handler, UI_CAPS),
           "no_ui": lambda: _initialize(handler, {}),
           "unknown": lambda: "not-a-session",
           "no_header": lambda: None}[session_kind]()
    desc = _tools_by_name(handler, sid)["d"]["description"]
    assert desc == ("plain " + UI_SENTENCE if session_kind == "ui" else "plain")


@pytest.mark.parametrize("caps", [
    {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}},
    {"extensions": {"io.modelcontextprotocol/ui": {}}},
    {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": MIME}}},
    {"extensions": ["io.modelcontextprotocol/ui"]},
    {"extensions": {}},
    "garbage",
])
def test_malformed_or_wrong_capability_means_no_suffix(caps):
    handler = _dummy_handler()
    sid = _initialize(handler, caps)
    assert _tools_by_name(handler, sid)["d"]["description"] == "plain"


def test_initialize_log_line_reports_ui():
    logger = MagicMock()
    handler = MCPHandler(server_name="t", server_version="0", logger=logger)
    _initialize(handler, UI_CAPS)
    _initialize(handler, {})
    lines = [c.args[0] for c in logger.info.call_args_list if "initialized" in c.args[0]]
    assert "ui=yes" in lines[0] and "ui=no" in lines[1]


def test_gated_registrar_forwards_ui_description():
    from tool_registry import _GatedRegistrar
    handler = MCPHandler()
    reg = _GatedRegistrar(handler, excluded=set())
    reg.register_tool(name="x", description="d", input_schema={"type": "object"},
                      handler=lambda: 1, ui_description="extra")
    assert handler._tools["x"]["ui_description"] == "extra"


@pytest.fixture
def contract_db(tmp_path):
    """int + bool + text columns; one row before the 24h window, one inside."""
    import datetime
    path = str(tmp_path / "c.sqlite")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE device_history_42 (id INTEGER PRIMARY KEY, ts TIMESTAMP, "
                 "brightness INTEGER, flag BOOLEAN, state TEXT)")
    now = time.time()

    def ts(offset):
        return datetime.datetime.fromtimestamp(now - offset, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    conn.execute("INSERT INTO device_history_42 VALUES (1, ?, 10, 1, 'idle')", (ts(3 * 86400),))
    conn.execute("INSERT INTO device_history_42 VALUES (2, ?, 50, 0, 'run')", (ts(600),))
    conn.commit()
    conn.close()
    return path


def test_view_wire_contract_through_tools_call(mock_indigo, contract_db):
    """Pins what history.html reads: key sets, type strings, epoch SECONDS."""
    db = HistoryDB(db_type="sqlite", logger=MagicMock(), sqlite_path=contract_db)
    result = _rpc(_handler(mock_indigo, history_db=db), "tools/call", {
        "name": "query_sql_logger",
        "arguments": {"device_id": 42, "columns": ["brightness", "flag", "state", "nope"],
                      "time_range": "24h"},
    })["result"]
    payload = json.loads(result["content"][0]["text"])
    assert set(payload) == {"device_id", "time_range", "series", "failed_columns"}
    assert payload["failed_columns"] == ["nope"]
    by = {e["column"]: e for e in payload["series"]}
    assert list(by) == ["brightness", "flag", "state", "nope"]

    assert set(by["nope"]) == {"column", "error"}
    now = time.time()
    for name in ("brightness", "flag", "state"):
        e = by[name]
        assert set(e) == {"column", "points", "min", "max", "current", "type", "before"}
        assert e["points"] and e["before"]
        for p in [*e["points"], e["before"]]:
            assert set(p) == {"t", "v"}
            assert isinstance(p["t"], int) and not isinstance(p["t"], bool)
            # epoch seconds (ms would be ~1.7e12), within a month of now
            assert abs(p["t"] - now) < 31 * 86400
    assert by["flag"]["type"] == "bool"
    assert by["state"]["type"] == "text"
    assert by["brightness"]["type"] == "int"
