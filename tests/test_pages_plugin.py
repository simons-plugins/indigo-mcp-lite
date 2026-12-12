"""Saved pages at the plugin level: how ``plugin.py`` and ``tool_registry``
wire the lock-button preference and the startup refresh.

Built the way ``test_plugin_builtin_mcp_gate.py`` builds the plugin: a fake
``indigo`` module and a stub ``PluginBase``.
"""

import importlib.util
import json
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mcp_handler import MCPHandler
from tool_registry import register_all
from tools.pages import PageStore

BUNDLE = pathlib.Path(__file__).parent.parent / "Indigo MCP Lite.indigoPlugin"
PLUGIN_PY = BUNDLE / "Contents" / "Server Plugin" / "plugin.py"
REAL_RUNTIME = BUNDLE / "Contents" / "Server Plugin" / "ui" / "lite-pages.js"
OLD_RUNTIME = "/* an old runtime */\n"
LOCK_BUTTON = '<button data-indigo-action="toggle" data-device="2">Front door</button>'


class _RelayDevice:
    def __init__(self, dev_id, subtype=""):
        self.id = dev_id
        self.states = {"onOffState": True}
        self.supportsOnState = True
        self.subType = subtype
        self.deviceTypeId = "relay"
        self.ownerProps = {}


class _FakePluginBase:
    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs):
        self.pluginId = plugin_id
        self.pluginPrefs = plugin_prefs
        self.logger = MagicMock(name="logger")
        self.indigo_log_handler = MagicMock(name="indigo_log_handler")


@pytest.fixture
def fake_indigo(monkeypatch, tmp_path):
    fake = MagicMock(name="indigo")
    fake.PluginBase = _FakePluginBase
    fake.server.version = "2026.1.0"
    fake.server.getInstallFolderPath.return_value = str(tmp_path)
    fake.devices = {1: _RelayDevice(1), 2: _RelayDevice(2, subtype="Lock")}
    fake.variables = {}
    (tmp_path / "Web Assets" / "static").mkdir(parents=True)
    monkeypatch.setitem(sys.modules, "indigo", fake)
    return fake


def _make_plugin(prefs, plugin_folder=None):
    spec = importlib.util.spec_from_file_location("_lite_plugin_pages", PLUGIN_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plugin = module.Plugin("com.simons-plugins.indigo-mcp-lite", "Indigo MCP Lite", "2026.18.0", prefs)
    if plugin_folder is not None:
        plugin.pluginFolderPath = str(plugin_folder)
    return plugin


def _tools_call(handler, name, arguments):
    response = handler.handle_request(
        http_method="POST", headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}))
    assert response["status"] == 200, response
    return json.loads(response["content"])["result"]


def _pages_dir(tmp_path):
    return tmp_path / "Web Assets" / "static" / "pages"


# -- B1: the preference reaches the store -------------------------------------------------


def test_register_all_hands_the_lock_pref_callable_to_pages(tmp_path):
    indigo = SimpleNamespace(devices={2: _RelayDevice(2, subtype="Lock")}, variables={},
                             server=SimpleNamespace(getInstallFolderPath=lambda: str(tmp_path)))
    args = {"name": "door", "title": "Door", "html": LOCK_BUTTON}

    absent = MCPHandler(server_name="t", server_version="0")
    register_all(absent, indigo_module=indigo, slim=True)
    with pytest.raises(ValueError, match="allowPageLockButtons"):
        absent._tools["save_page"]["handler"](**args)

    calls = []

    def sentinel():
        calls.append(1)
        return True
    given = MCPHandler(server_name="t", server_version="0")
    register_all(given, indigo_module=indigo, slim=True, allow_lock_buttons=sentinel)
    with pytest.raises(ValueError) as exc:  # no bundled runtime in this call: fails AFTER validation
        given._tools["save_page"]["handler"](**args)
    assert calls == [1]
    assert "allowPageLockButtons" not in str(exc.value) and "lite-pages.js" in str(exc.value)


def test_register_all_hands_the_plugin_folder_to_pages(tmp_path):
    (tmp_path / "Web Assets" / "static").mkdir(parents=True)
    indigo = SimpleNamespace(devices={1: _RelayDevice(1)}, variables={},
                             server=SimpleNamespace(getInstallFolderPath=lambda: str(tmp_path)))
    handler = MCPHandler(server_name="t", server_version="0")
    register_all(handler, indigo_module=indigo, slim=True, plugin_folder=str(BUNDLE))
    result = handler._tools["save_page"]["handler"](name="k", title="K", html="<p>x</p>")
    assert result["address"] == "/static/pages/lite-k.html"
    saved = (_pages_dir(tmp_path) / "lite-k.html").read_bytes()
    inlined = saved.split(b"<script>", 1)[1].rsplit(b"</script>", 1)[0]
    assert inlined == REAL_RUNTIME.read_bytes()

    without = MCPHandler(server_name="t", server_version="0")
    register_all(without, indigo_module=indigo, slim=True)
    with pytest.raises(ValueError, match="lite-pages.js"):
        without._tools["save_page"]["handler"](name="k2", title="K", html="<p>x</p>")


def test_plugin_lock_pref_defaults_off_and_is_read_live(fake_indigo):
    plugin = _make_plugin({"logLevel": "INFO"})
    plugin.startup()
    args = {"name": "door", "title": "Door", "html": LOCK_BUTTON}

    off = _tools_call(plugin.mcp_handler, "save_page", args)
    assert off["isError"] is True
    assert "allowPageLockButtons" in off["content"][0]["text"]

    plugin.pluginPrefs["allowPageLockButtons"] = "true"
    on = _tools_call(plugin.mcp_handler, "save_page", args)
    text = on["content"][0]["text"]
    assert "allowPageLockButtons" not in text and "it is a lock" not in text
    assert "lite-pages.js" in text  # got past validation to the missing runtime

    plugin.pluginPrefs["allowPageLockButtons"] = "false"
    again = _tools_call(plugin.mcp_handler, "save_page", args)
    assert "allowPageLockButtons" in again["content"][0]["text"]


# -- B4: startup refresh ----------------------------------------------------------------------


def _write_old_page(tmp_path, indigo, **over):
    store = PageStore(indigo_module=indigo, history_db_provider=lambda: None, runtime_provider=lambda: OLD_RUNTIME)
    args = {"name": "kitchen", "title": 'A "b" & c', "html": "<p>keep me</p>", "css": ".a{color:red}",
            "description": "the kitchen", "icon": "flame"}
    args.update(over)
    store.save(args)
    return _pages_dir(tmp_path) / "lite-kitchen.html"


def test_startup_refreshes_an_old_runtime_page(fake_indigo, tmp_path):
    path = _write_old_page(tmp_path, fake_indigo)
    assert OLD_RUNTIME in path.read_text()
    plugin = _make_plugin({"logLevel": "INFO"}, plugin_folder=BUNDLE)
    plugin.startup()
    runtime = REAL_RUNTIME.read_bytes().decode("utf-8")
    text = path.read_bytes().decode("utf-8")
    assert text.split("<script>", 1)[1].rsplit("</script>", 1)[0] == runtime
    assert OLD_RUNTIME not in text
    plugin.logger.exception.assert_not_called()
    infos = [c.args[0] for c in plugin.logger.info.call_args_list]
    assert "Saved pages: 1 refreshed, 0 left unchanged (see warnings)" in infos
    page = PageStore(indigo_module=fake_indigo, plugin_folder=str(BUNDLE)).get({"name": "kitchen"})
    assert (page["title"], page["description"], page["html"], page["css"]) == (
        'A "b" & c', "the kitchen", "<p>keep me</p>", ".a{color:red}")


def test_startup_survives_a_refresh_crash(fake_indigo, monkeypatch):
    from tools import pages

    def crash(*_a, **_k):
        raise RuntimeError("refresh exploded")
    monkeypatch.setattr(pages, "refresh_pages", crash)
    plugin = _make_plugin({"logLevel": "INFO"})
    plugin.startup()
    assert plugin.logger.exception.call_count == 1
    assert "Saved-page refresh failed" in plugin.logger.exception.call_args.args[0]
    tools = {t["name"] for t in json.loads(plugin.mcp_handler.handle_request(
        http_method="POST", headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))["content"])
        ["result"]["tools"]}
    assert {"save_page", "list_pages", "get_page", "delete_page"} <= tools
    # the startup summary line still comes after the guarded step
    assert any("/v3/api/mcp" in c.args[0] for c in plugin.logger.info.call_args_list)
