"""Page tools: unknown arguments are refused, errors carry a machine-readable
``kind``, and a unit typed after a live value that already shows it is refused
at save time (lite ADR-0005; workspace degradation-path standard).

Changes covered here:

1. the four page tools enforce ``additionalProperties: false``;
2. ``PageError`` carries a ``kind`` that ``mcp_handler`` puts in the error JSON;
3. ``save_page`` refuses ``<span data-indigo-state=...></span>%`` when the
   value already shows ``%``.
"""

import json
import os
import pathlib
import re
from types import SimpleNamespace

import pytest

from mcp_handler import MCPHandler
from tools import pages
from tools.pages import PAGE_ERROR_KINDS, PageError, PageStore

from test_pages import RelayDevice, _boom, _ExplodingStates, ctx, good  # noqa: F401  (ctx is a fixture)

BUNDLE = pathlib.Path(__file__).parent.parent / "Indigo MCP Lite.indigoPlugin"
PAGES_PY = BUNDLE / "Contents" / "Server Plugin" / "tools" / "pages.py"
PAGE_TOOLS = ("save_page", "list_pages", "get_page", "delete_page")


def wired(tmp_path, with_static=True):
    indigo = SimpleNamespace(
        devices={1: RelayDevice(1)}, variables={},
        server=SimpleNamespace(getInstallFolderPath=lambda: str(tmp_path)))
    if with_static:
        (tmp_path / "Web Assets" / "static").mkdir(parents=True)
    handler = MCPHandler(server_name="t", server_version="0")
    pages.register(handler, indigo_module=indigo, plugin_folder=str(BUNDLE))
    return handler, tmp_path / "Web Assets" / "static" / "pages"


def call(handler, name, arguments):
    response = handler.handle_request(
        http_method="POST", headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}))
    assert response["status"] == 200, response
    return json.loads(response["content"])["result"]


def error_of(result):
    assert result["isError"] is True, result
    return json.loads(result["content"][0]["text"])


# -- 1. unknown arguments ---------------------------------------------------------------


@pytest.mark.parametrize("tool,args,unknown", [
    ("save_page", {"name": "k", "title": "K", "html": "<p>x</p>", "style": "p{}"}, "style"),
    ("list_pages", {"folder": "x"}, "folder"),
    ("get_page", {"page": "k"}, "page"),
    ("delete_page", {"name": "k", "force": True}, "force"),
])
def test_unknown_argument_is_a_failed_call_naming_it_and_the_valid_ones(tmp_path, tool, args, unknown):
    handler, _ = wired(tmp_path)
    err = error_of(call(handler, tool, args))
    assert f"unknown argument(s) ['{unknown}']" in err["error"]
    valid = sorted(handler._tools[tool]["inputSchema"]["properties"])
    assert f"valid: {valid}" in err["error"]


def test_save_with_an_unknown_argument_reads_and_writes_nothing(tmp_path, monkeypatch):
    handler, folder = wired(tmp_path)
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    monkeypatch.setattr(PageStore, "_lookup", _boom("mark preview lookup"))
    monkeypatch.setattr(PageStore, "_read_bundled_runtime", _boom("runtime read"))
    monkeypatch.setattr(os, "mkdir", _boom("mkdir"))
    # an invalid page too: the unknown argument must win, validation never runs
    err = error_of(call(handler, "save_page", {"name": "BAD NAME", "title": "", "html": "<script>",
                                               "style": "p{}"}))
    assert "unknown argument(s)" in err["error"] and "NOT saved" not in err["error"]
    assert not folder.exists()


def test_several_unknown_arguments_are_all_named(tmp_path):
    handler, _ = wired(tmp_path)
    err = error_of(call(handler, "get_page", {"name": "k", "page": 1, "zzz": 2}))
    assert "['page', 'zzz']" in err["error"]


def test_known_and_omitted_or_none_optional_arguments_still_work(tmp_path):
    handler, _ = wired(tmp_path)
    result = call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>", "css": None,
                                         "description": None, "icon": None})
    assert result.get("isError") is not True, result
    full = call(handler, "save_page", {"name": "k2", "title": "K", "html": "<p>x</p>", "css": "p{color:red}",
                                       "description": "d", "icon": "house"})
    assert full.get("isError") is not True, full
    assert call(handler, "list_pages", {}).get("isError") is not True
    assert call(handler, "get_page", {"name": "k"}).get("isError") is not True
    assert call(handler, "delete_page", {"name": "k"}).get("isError") is not True


# -- 2. kinds ---------------------------------------------------------------------------


def test_the_kind_set_is_the_documented_one():
    assert PAGE_ERROR_KINDS == ("page_problems", "name_in_use", "not_found", "not_a_lite_page", "unreadable",
                                "storage", "bad_arguments")
    with pytest.raises(RuntimeError):
        PageError("nonsense", "x")


def _save_ok(handler, name="k"):
    assert call(handler, "save_page", {"name": name, "title": "K", "html": "<p>x</p>"}).get("isError") is not True


def test_kind_page_problems(tmp_path):
    handler, folder = wired(tmp_path)
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<script>x</script>"}))
    assert err["kind"] == "page_problems" and err["tool"] == "save_page" and err["success"] is False
    assert err["error"].startswith("The page was NOT saved: 2 problems to fix")
    assert not folder.exists()


def test_kind_page_problems_covers_a_bad_name_on_save(tmp_path):
    handler, _ = wired(tmp_path)
    err = error_of(call(handler, "save_page", {"name": "A/b", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "page_problems" and "is not valid" in err["error"]


def test_kind_name_in_use_for_a_foreign_file(tmp_path):
    handler, folder = wired(tmp_path)
    folder.mkdir()
    (folder / "lite-k.html").write_text("<html>mine</html>")
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "name_in_use"
    assert err["error"] == ("lite-k.html exists but is not a page saved by this plugin; choose another "
                            "name. Nothing was written.")


def test_kind_name_in_use_for_a_link(tmp_path):
    handler, folder = wired(tmp_path)
    folder.mkdir()
    os.symlink(tmp_path / "elsewhere", folder / "lite-k.html")
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "name_in_use" and "(it is a link)" in err["error"]


def test_kind_name_in_use_for_a_lite_page_whose_layout_cannot_be_read(tmp_path):
    handler, folder = wired(tmp_path)
    _save_ok(handler)
    path = folder / "lite-k.html"
    path.write_text(path.read_text().replace("<!--lite:body-->", "<!--x-->"))
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "name_in_use" and "its layout cannot be read back" in err["error"]


def test_kind_not_found_on_get_and_delete(tmp_path):
    handler, _ = wired(tmp_path)
    for tool in ("get_page", "delete_page"):
        err = error_of(call(handler, tool, {"name": "nope"}))
        assert err["kind"] == "not_found"
        assert err["error"] == "no saved page named 'nope' (list_pages shows what exists)"
    (tmp_path / "Web Assets" / "static" / "pages").mkdir()
    err = error_of(call(handler, "get_page", {"name": "nope"}))
    assert err["kind"] == "not_found"


def test_kind_not_a_lite_page_on_get_and_delete(tmp_path):
    handler, folder = wired(tmp_path)
    folder.mkdir()
    (folder / "lite-k.html").write_text("<html>mine</html>")
    err = error_of(call(handler, "get_page", {"name": "k"}))
    assert err["kind"] == "not_a_lite_page"
    assert err["error"] == "lite-k.html is not a page saved by this plugin; it was not read."
    err = error_of(call(handler, "delete_page", {"name": "k"}))
    assert err["kind"] == "not_a_lite_page" and err["error"].endswith("it was not deleted.")


def test_kind_unreadable_for_a_lite_page_whose_layout_cannot_be_read_back(tmp_path):
    handler, folder = wired(tmp_path)
    _save_ok(handler)
    path = folder / "lite-k.html"
    path.write_text(path.read_text().replace("<!--lite:body-->", "<!--x-->"))
    err = error_of(call(handler, "get_page", {"name": "k"}))
    assert err["kind"] == "unreadable" and "its layout cannot be read back" in err["error"]


def test_kind_unreadable_for_a_file_that_cannot_be_read(tmp_path):
    handler, folder = wired(tmp_path)
    folder.mkdir()
    (folder / "lite-k.html").write_bytes(b"\xff\xfe\x00bad")
    err = error_of(call(handler, "get_page", {"name": "k"}))
    assert err["kind"] == "unreadable" and "cannot be read" in err["error"]


def test_kind_unreadable_for_a_folder_that_is_not_a_folder(tmp_path):
    handler, folder = wired(tmp_path)
    folder.write_text("a file where the folder should be")
    err = error_of(call(handler, "list_pages", {}))
    assert err["kind"] == "unreadable" and "exists but is not a folder" in err["error"]


def test_kind_storage_when_the_web_folder_is_missing_on_save(tmp_path):
    handler, _ = wired(tmp_path, with_static=False)
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "storage" and "the Indigo web folder cannot be found" in err["error"]


def test_kind_storage_when_a_delete_fails(tmp_path, monkeypatch):
    handler, _ = wired(tmp_path)
    _save_ok(handler)

    def denied(_path):
        raise PermissionError("denied")
    monkeypatch.setattr(os, "remove", denied)
    err = error_of(call(handler, "delete_page", {"name": "k"}))
    assert err["kind"] == "storage" and "could not be deleted" in err["error"]


def test_kind_storage_when_the_folder_cannot_be_created(tmp_path, monkeypatch):
    handler, _ = wired(tmp_path)

    def denied(_path, *_a, **_k):
        raise PermissionError("denied")
    monkeypatch.setattr(os, "mkdir", denied)
    err = error_of(call(handler, "save_page", {"name": "k", "title": "K", "html": "<p>x</p>"}))
    assert err["kind"] == "storage" and "cannot be created" in err["error"]


def test_kind_bad_arguments_for_unknown_and_missing_name(tmp_path):
    handler, _ = wired(tmp_path)
    err = error_of(call(handler, "get_page", {"page": "k"}))
    assert err["kind"] == "bad_arguments"
    err = error_of(call(handler, "delete_page", {}))
    assert err["kind"] == "bad_arguments" and err["error"].startswith("name is required")
    err = error_of(call(handler, "get_page", {"name": "Bad/Name"}))
    assert err["kind"] == "bad_arguments" and "is not valid" in err["error"]
    err = error_of(call(handler, "get_page", {"name": 5}))
    assert err["kind"] == "bad_arguments"


def test_a_non_page_tool_error_has_no_kind_key(tmp_path):
    handler, _ = wired(tmp_path)

    def plain(**_a):
        raise ValueError("plain failure")
    handler.register_tool(name="other", description="d", input_schema={"type": "object"}, handler=plain)
    err = error_of(call(handler, "other", {}))
    assert err == {"error": "plain failure", "tool": "other", "success": False}


@pytest.mark.parametrize("bad_kind", [5, None, ["x"], {"a": 1}, b"x"])
def test_a_non_string_kind_attribute_does_not_leak(tmp_path, bad_kind):
    handler, _ = wired(tmp_path)

    def odd(**_a):
        exc = ValueError("odd")
        exc.kind = bad_kind
        raise exc
    handler.register_tool(name="odd", description="d", input_schema={"type": "object"}, handler=odd)
    assert "kind" not in error_of(call(handler, "odd", {}))


def test_a_string_kind_on_any_exception_is_passed_through(tmp_path):
    handler, _ = wired(tmp_path)

    def tagged(**_a):
        exc = ValueError("tagged")
        exc.kind = "custom"
        raise exc
    handler.register_tool(name="tagged", description="d", input_schema={"type": "object"}, handler=tagged)
    assert error_of(call(handler, "tagged", {}))["kind"] == "custom"


def test_every_raise_in_pages_py_has_a_kind_except_the_runtime_ones():
    """A bare ``raise ValueError`` in pages.py is a new, unclassified error.
    The only three allowed are the bundled-runtime packaging faults, which are
    not about the pages themselves (see the kind table in pages.py)."""
    source = PAGES_PY.read_text()
    bare = re.findall(r"raise ValueError\(\s*f?\"([^\"]{0,30})", source)
    assert len(bare) == 3, bare


# -- 3. a unit typed after a value that already shows it -------------------------------------


@pytest.fixture
def uctx(ctx):  # noqa: F811
    ctx.indigo.devices[30] = RelayDevice(30, states={
        "batteryLevel": 85, "batteryLevel.ui": "85%",
        "temp": 21.5, "temp.ui": "21.5 °C",
        "power": 40, "power.ui": "40 W",
        "onOffState": True,
        "count": 7,
        "label": "Heating 5 min",
    })
    ctx.indigo.devices[31] = RelayDevice(31, states=_ExplodingStates({"bad": 1, "bad.ui": "9%"}))
    ctx.indigo.variables[40] = SimpleNamespace(value="63%")
    return ctx


def _s(key, extra=""):
    return f'<span data-indigo-state="30:{key}"{extra}></span>'


def doubled(ctx, html, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    with pytest.raises(PageError) as exc:
        ctx.store.save(good(html=html))
    assert exc.value.kind == "page_problems"
    return str(exc.value)


def test_unit_typed_after_a_percent_value_is_refused_with_the_wording(uctx, monkeypatch):
    msg = doubled(uctx, _s("batteryLevel") + "%", monkeypatch)
    assert 'data-indigo-state="30:batteryLevel" already shows "85%"; remove the "%" typed after it' in msg
    assert not uctx.folder.exists()


def test_a_space_between_the_value_and_the_unit_does_not_help(uctx, monkeypatch):
    msg = doubled(uctx, _s("batteryLevel") + " %", monkeypatch)
    assert "already shows" in msg


def test_a_newline_between_is_skipped_too(uctx, monkeypatch):
    assert "already shows" in doubled(uctx, _s("batteryLevel") + "\n  %", monkeypatch)


def test_degree_celsius_after_a_temperature_is_refused(uctx, monkeypatch):
    msg = doubled(uctx, _s("temp") + "°C", monkeypatch)
    assert 'already shows "21.5 °C"; remove the "°C" typed after it' in msg


@pytest.mark.parametrize("typed", ["&deg;C", "&#176;C", "&#xb0;C"])
def test_entity_forms_are_treated_as_their_characters(uctx, typed):
    assert "already shows" in doubled(uctx, _s("temp") + typed)


def test_percent_as_numeric_entity_is_refused(uctx):
    assert "already shows" in doubled(uctx, _s("batteryLevel") + "&#37;")


def test_a_variable_mark_is_checked_too(uctx):
    msg = doubled(uctx, '<span data-indigo-variable="40"></span>%')
    assert 'data-indigo-variable="40" already shows "63%"; remove the "%" typed after it' in msg


def test_a_word_after_the_value_is_fine(uctx):
    uctx.store.save(good(html=_s("batteryLevel") + " percent"))


def test_number_only_format_then_unit_is_fine(uctx):
    uctx.store.save(good(html=_s("batteryLevel", ' data-indigo-format="number"') + "%"))
    uctx.store.save(good(name="b", html=_s("temp", ' data-indigo-format="number"') + "°C"))


def test_a_value_with_no_digit_is_never_refused(uctx):
    uctx.store.save(good(html=_s("onOffState") + "on"))
    uctx.store.save(good(name="b", html=_s("onOffState") + "%"))


def test_a_value_with_no_trailing_unit_is_never_refused(uctx):
    uctx.store.save(good(html=_s("count") + "%"))


def test_a_letter_unit_must_not_continue_into_another_word(uctx, monkeypatch):
    uctx.store.save(good(html=_s("power") + "Watts"))
    uctx.store.save(good(name="b", html=_s("power") + " Wednesday"))
    assert "already shows" in doubled(uctx, _s("power") + "W", monkeypatch)
    assert "already shows" in doubled(uctx, _s("power") + " W today")
    assert "already shows" in doubled(uctx, _s("power") + "W.")


def test_the_comparison_is_case_sensitive(uctx):
    uctx.store.save(good(html=_s("power") + "w"))


def test_only_the_immediately_following_text_node_counts(uctx):
    # Known limit: a unit inside a following sibling element is not detected.
    uctx.store.save(good(html=_s("batteryLevel") + "<small>%</small>"))
    uctx.store.save(good(name="b", html=_s("batteryLevel") + "<b></b>%"))
    # and text BEFORE the element never counts
    uctx.store.save(good(name="c", html="%" + _s("batteryLevel")))


def test_a_mark_whose_preview_failed_is_not_refused_on_this_ground(uctx):
    uctx.store.save(good(html='<span data-indigo-state="31:bad"></span>%'))


def test_a_unit_after_a_missing_device_is_reported_as_the_missing_device_only(uctx):
    msg = doubled(uctx, '<span data-indigo-state="999:x"></span>%')
    assert "device 999 does not exist" in msg and "already shows" not in msg


def test_doubled_units_are_reported_together_with_the_other_problems(uctx):
    msg = doubled(uctx, '<div onclick="x()">a</div>' + _s("batteryLevel") + "%" + _s("temp") + "°C"
                  + '<span data-indigo-state="999:x"></span>')
    assert "event handler" in msg and "device 999 does not exist" in msg
    assert msg.count("already shows") == 2 and "3 problems" not in msg and "4 problems" in msg
    # the existing problems keep their order: markup first, then marks in page order
    assert msg.index("event handler") < msg.index("batteryLevel") < msg.index("30:temp") < msg.index("999")


def test_the_same_doubled_mark_twice_is_reported_once(uctx):
    msg = doubled(uctx, _s("batteryLevel") + "%" + "<br>" + _s("batteryLevel") + "%")
    assert msg.count("already shows") == 1


def test_a_clean_page_still_saves_and_keeps_the_values_note(uctx):
    result = uctx.store.save(good(html=_s("batteryLevel") + " <b>x</b>" + _s("temp")))
    assert result["values_note"] == ("what each live value shows now; where the text already includes a unit, "
                                     "do not add one in the page")


# -- self-closed SVG value marks ----------------------------------------------------------------


def _svg(inner):
    return f"<svg>{inner}</svg>"


def _sc(key):
    return f'<text data-indigo-state="30:{key}"/>'


def test_self_closed_svg_mark_then_percent_is_refused(uctx, monkeypatch):
    msg = doubled(uctx, _svg(_sc("batteryLevel") + "%"), monkeypatch)
    assert 'data-indigo-state="30:batteryLevel" already shows "85%"; remove the "%" typed after it' in msg


def test_self_closed_svg_variable_mark_then_percent_is_refused(uctx):
    msg = doubled(uctx, _svg('<text data-indigo-variable="40"/>%'))
    assert 'data-indigo-variable="40" already shows "63%"' in msg


def test_self_closed_svg_mark_then_a_word_is_fine(uctx):
    uctx.store.save(good(html=_svg(_sc("batteryLevel") + " percent")))


def test_self_closed_svg_mark_then_another_element_then_percent_is_fine(uctx):
    uctx.store.save(good(html=_svg(_sc("batteryLevel") + "<tspan>x</tspan>%")))


def test_explicitly_closed_svg_mark_then_percent_is_still_refused(uctx):
    msg = doubled(uctx, _svg('<text data-indigo-state="30:batteryLevel"></text>%'))
    assert "already shows" in msg


# -- private names must not clash with HTMLParser ----------------------------------------------

# Hooks the checker overrides on purpose (the only names allowed to exist on both).
_OVERRIDDEN_HOOKS = {
    "handle_starttag", "handle_startendtag", "handle_endtag", "handle_data", "handle_comment",
    "handle_decl", "handle_pi", "unknown_decl",
}


def test_checker_own_names_cannot_clash_with_htmlparser():
    import ast
    import inspect
    import textwrap
    from html.parser import HTMLParser

    import page_validator

    cls = page_validator._Checker
    base_names = set(dir(HTMLParser())) | set(vars(HTMLParser()))
    # Names the checker adds: its class body, plus every attribute it assigns on
    # self. Those are read from its source, not by subtracting the parser's own
    # instance attributes: a subtraction removes exactly the names both set,
    # which is the clash this test exists to catch.
    own_class = {n for n in vars(cls) if not (n.startswith("__") and n.endswith("__"))}
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    own_instance = {
        n.attr for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
        and isinstance(n.value, ast.Name) and n.value.id == "self"
    }
    assert own_instance, "found no attribute assignments in the checker's source"
    clashes = {n for n in own_class | own_instance if n in base_names} - _OVERRIDDEN_HOOKS
    assert not clashes, f"clash with HTMLParser: {sorted(clashes)}"
    # Every private instance attribute or method must carry the distinctive prefix.
    private_methods = {n for n in own_class if n.startswith("_") and callable(vars(cls)[n])}
    plain = {n for n in own_instance | private_methods if n.startswith("_") and not n.startswith("_lite_")}
    assert not plain, f"private names without the _lite_ prefix: {sorted(plain)}"
    # Overriding a hook must be deliberate: every override is in the list above.
    overrides = {n for n in vars(cls) if n in set(dir(HTMLParser))
                 and not (n.startswith("__") and n.endswith("__"))}
    assert overrides == _OVERRIDDEN_HOOKS & overrides, sorted(overrides - _OVERRIDDEN_HOOKS)
