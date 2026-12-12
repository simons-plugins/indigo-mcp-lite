"""Static checks on the bundled page runtime (``ui/lite-pages.js``).

The runtime is inlined into every saved page and hashed into its CSP, so its
bytes are a security surface. These read the file as text, in the style of
``test_history_view.py``, and pin the contracts it shares with the Python side
(marks, ranges, commands, the endpoint path, the log marker) against literal
lists, never against the constants being tested.
"""

import plistlib
import re
from pathlib import Path

import pytest

import page_validator
from tools import history

BUNDLE = Path(__file__).parent.parent / "Indigo MCP Lite.indigoPlugin"
RUNTIME = BUNDLE / "Contents" / "Server Plugin" / "ui" / "lite-pages.js"


@pytest.fixture(scope="module")
def raw():
    return RUNTIME.read_bytes()


@pytest.fixture(scope="module")
def js(raw):
    return raw.decode("utf-8")


@pytest.mark.parametrize("needle", ["</script", "<!--", "innerHTML", "outerHTML", "insertAdjacentHTML",
                                    "document.write", "eval(", "new Function", "import("])
def test_runtime_does_not_contain(js, needle):
    assert needle.lower() not in js.lower(), f"{needle!r} must not appear in the inlined runtime"


def test_runtime_names_no_host_but_the_svg_namespace(js):
    urls = re.findall(r"https?://[^\s\"'`)>]*", js)
    assert [u for u in urls if u != "http://www.w3.org/2000/svg"] == []


def test_runtime_has_no_carriage_returns_and_no_bom(raw):
    assert b"\r" not in raw, "CR in the file would change the CSP hash between platforms"
    assert not raw.startswith(b"\xef\xbb\xbf"), "a BOM changes the hashed bytes"


def test_runtime_is_valid_utf8_and_not_empty(raw):
    assert raw.strip()
    raw.decode("utf-8")


def _object_keys(js, name):
    match = re.search(r"\b" + name + r"\s*=\s*\{(.*?)\}\s*;", js, re.S)
    assert match, f"{name} not found in the runtime"
    return re.findall(r"""(?:^|[,{\s])["']?([A-Za-z0-9_]+)["']?\s*:""", match.group(1))


def test_mcp_path_is_the_plugins_own_endpoint(js):
    with (BUNDLE / "Contents" / "Info.plist").open("rb") as handle:
        bundle_id = plistlib.load(handle)["CFBundleIdentifier"]
    match = re.search(r"\bMCP_PATH\s*=\s*[\"']([^\"']+)[\"']", js)
    assert match, "MCP_PATH not found"
    assert match.group(1) == f"/message/{bundle_id}/mcp"


def test_range_seconds_keys_match_the_validator_and_query_sql_logger(js):
    keys = _object_keys(js, "RANGE_SECONDS")
    assert sorted(keys) == sorted(["1h", "6h", "24h", "7d", "30d"])
    assert sorted(keys) == sorted(page_validator.RANGES)
    assert sorted(keys) == sorted(history._ALLOWED_TIME_RANGES)


def test_commands_keys_match_the_validator_actions(js):
    keys = _object_keys(js, "COMMANDS")
    assert sorted(keys) == sorted(["on", "off", "toggle"])
    assert sorted(keys) == sorted(page_validator.ACTIONS)


def test_data_indigo_names_are_the_known_marks_plus_the_runtime_outputs(js):
    names = set(re.findall(r"data-indigo-[a-z]+", js))
    expected = {"data-indigo-state", "data-indigo-variable", "data-indigo-chart", "data-indigo-action",
                "data-indigo-value", "data-indigo-error", "data-indigo-warning", "data-indigo-sent",
                "data-indigo-format"}
    assert set(page_validator.KNOWN_MARKS) == {"data-indigo-state", "data-indigo-variable",
                                               "data-indigo-chart", "data-indigo-action"}
    assert names == expected


def test_max_columns_agrees_with_the_history_tool():
    assert page_validator.MAX_COLUMNS == history._MAX_COLUMNS == 8


def test_runtime_marks_its_calls_so_the_server_logs_them_at_debug(js):
    assert "lite-page" in js
