"""MCP Apps history view: _meta wiring, resource serving, and wire stability.

Pins that only ``query_sql_logger`` advertises the view, that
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


def test_tools_list_meta_only_on_query_sql_logger(mock_indigo):
    tools = _rpc(_handler(mock_indigo), "tools/list")["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert by_name["query_sql_logger"]["_meta"] == {"ui": {"resourceUri": URI}}
    others = [n for n, t in by_name.items() if n != "query_sql_logger" and "_meta" in t]
    assert others == []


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

UI_SENTENCE = "do not draw another chart of the same data"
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


def _plain_descriptions(handler):
    return {n: t["description"] for n, t in _tools_by_name(handler).items()}


@pytest.mark.parametrize("session_kind", ["ui", "no_ui", "unknown", "no_header"])
def test_description_suffix_gating(mock_indigo, session_kind):
    handler = _handler(mock_indigo)
    plain = _plain_descriptions(handler)
    sid = {"ui": lambda: _initialize(handler, UI_CAPS),
           "no_ui": lambda: _initialize(handler, {}),
           "unknown": lambda: "not-a-session",
           "no_header": lambda: None}[session_kind]()
    tools = _tools_by_name(handler, sid)
    desc = tools["query_sql_logger"]["description"]
    if session_kind == "ui":
        assert desc.startswith(plain["query_sql_logger"] + " ")
        assert UI_SENTENCE in desc
        assert "interactive chart with a range picker and column toggles" in desc
    else:
        assert desc == plain["query_sql_logger"]
    # other tools are never altered; _meta is on the tool in every case
    assert {n: t["description"] for n, t in tools.items() if n != "query_sql_logger"} == \
        {n: d for n, d in plain.items() if n != "query_sql_logger"}
    assert tools["query_sql_logger"]["_meta"] == {"ui": {"resourceUri": URI}}


@pytest.mark.parametrize("caps", [
    {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}},
    {"extensions": {"io.modelcontextprotocol/ui": {}}},
    {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": MIME}}},
    {"extensions": ["io.modelcontextprotocol/ui"]},
    {"extensions": {}},
    "garbage",
])
def test_malformed_or_wrong_capability_means_no_suffix(mock_indigo, caps):
    handler = _handler(mock_indigo)
    sid = _initialize(handler, caps)
    assert UI_SENTENCE not in _tools_by_name(handler, sid)["query_sql_logger"]["description"]


def test_initialize_log_line_reports_ui(mock_indigo):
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
