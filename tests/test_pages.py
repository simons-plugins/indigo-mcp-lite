"""Tests for the saved-page tools (lite ADR-0005): validator refusals,
marks, file handling, document shape and the startup refresh.

Each test pins one promise, phrased adversarially. The fake Indigo is built
from small real classes (not MagicMock) so a missing attribute fails the way
it would in Indigo. "This did not happen" is proved by handing the code a
dependency that raises ``_MustNotBeCalled`` (a BaseException, so the module's
own ``except Exception`` guards cannot swallow it).
"""

import base64
import hashlib
import os
import pathlib
import re
from types import SimpleNamespace

import pytest

from page_validator import check_css, check_fragment
from tools import pages
from tools.pages import PageStore, action_refusal, build_document, parse_document

RUNTIME = "/* runtime v1 */\nwindow.__lite = 1;\n"
NEW_RUNTIME = "/* runtime v2 */\nwindow.__lite = 2;\n"


class _MustNotBeCalled(BaseException):
    pass


def _boom(what):
    def fail(*_a, **_k):
        raise _MustNotBeCalled(what)
    return fail


# -- fake Indigo ---------------------------------------------------------------


class RelayDevice:
    def __init__(self, dev_id, states=None, supports=True, subtype="", type_id="relay", owner_props=None):
        self.id = dev_id
        self.ownerProps = owner_props if owner_props is not None else {}
        self.states = states if states is not None else {"onOffState": True, "sensorValue": 1.0}
        self.supportsOnState = supports
        self.subType = subtype
        self.deviceTypeId = type_id


class NoKindDevice:
    """A device whose subType cannot be read."""
    id = 99
    states = {"onOffState": True}
    supportsOnState = True
    ownerProps = {}

    @property
    def subType(self):
        raise RuntimeError("subType exploded")


class _Collection(dict):
    pass


class _BrokenCollection:
    def __getitem__(self, _key):
        raise RuntimeError("database is locked")


class _History:
    def __init__(self, columns=None, fail=None):
        self._columns = columns or {}
        self._fail = fail

    def get_columns(self, device_id):
        if self._fail:
            raise self._fail
        return [{"name": n, "type": "float"} for n in self._columns.get(device_id, [])]


def make_indigo(tmp_path, devices=None, variables=None):
    return SimpleNamespace(
        devices=_Collection(devices if devices is not None else {
            1: RelayDevice(1), 2: RelayDevice(2, subtype="Lock"),
            3: RelayDevice(3, subtype="Garage Controller"), 4: RelayDevice(4, supports=False),
            5: NoKindDevice(), 6: RelayDevice(6, subtype="Door Controller")}),
        variables=_Collection(variables if variables is not None else {10: object()}),
        server=SimpleNamespace(getInstallFolderPath=lambda: str(tmp_path)),
    )


class _Log:
    def __init__(self):
        self.lines = []

    def info(self, msg):
        self.lines.append(("info", msg))

    def warning(self, msg):
        self.lines.append(("warning", msg))


@pytest.fixture
def ctx(tmp_path):
    log = _Log()
    indigo = make_indigo(tmp_path)
    history = _History({1: ["sensorValue", "onOffState"]})
    store = PageStore(indigo_module=indigo, history_db_provider=lambda: history,
                      logger=log, runtime_provider=lambda: RUNTIME)
    folder = tmp_path / "Web Assets" / "static" / "pages"
    folder.parent.mkdir(parents=True)  # a real install has Web Assets/static
    return SimpleNamespace(store=store, folder=folder, indigo=indigo, log=log, tmp=tmp_path, history=history)


def good(**over):
    args = {"name": "kitchen", "title": "Kitchen", "html": '<div class="tile">Hi</div>'}
    args.update(over)
    return args


def save(ctx, **over):
    return ctx.store.save(good(**over))


def refused(ctx, needle, **over):
    with pytest.raises(ValueError) as exc:
        save(ctx, **over)
    assert needle.lower() in str(exc.value).lower(), str(exc.value)
    assert not ctx.folder.exists() or not list(ctx.folder.iterdir()), "a refused save must write nothing"
    return str(exc.value)


# -- ADR-0005 confirmation list: markup refusals ---------------------------------


@pytest.mark.parametrize("html,needle", [
    pytest.param("<script>alert(1)</script>", "<script>", id="script-tag"),
    pytest.param('<div onclick="x()">a</div>', "event handler", id="onclick"),
    pytest.param('<div ONCLICK="x()">a</div>', "event handler", id="onclick-uppercase"),
    pytest.param('<a href="javascript:alert(1)">a</a>', "javascript:", id="javascript-url"),
    pytest.param('<a href="JaVaScRiPt:alert(1)">a</a>', "javascript:", id="javascript-url-mixed-case"),
    pytest.param('<a href="java\tscript:alert(1)">a</a>', "javascript:", id="javascript-url-embedded-tab"),
    pytest.param('<a href="&#106;avascript:alert(1)">a</a>', "javascript:", id="javascript-url-numeric-entity"),
    pytest.param('<a href="&#x6A;avascript&colon;alert(1)">a</a>', "javascript:", id="javascript-url-hex-and-colon"),
    pytest.param('<a href="jav&Tab;ascript:alert(1)">a</a>', "javascript:", id="javascript-url-named-tab"),
    pytest.param('<a href="data:text/html,x">a</a>', "data:", id="data-url"),
    pytest.param('<link rel="stylesheet" href="https://evil.example/x.css">', "<link>", id="external-stylesheet"),
    pytest.param('<div style="background:url(https://evil.example/x.png)">a</div>', "url(", id="style-attr-url"),
    pytest.param('<iframe src="https://evil.example"></iframe>', "<iframe>", id="iframe"),
    pytest.param('<meta http-equiv="refresh" content="0;url=https://evil.example">', "<meta>", id="meta-http-equiv"),
    pytest.param('<base href="https://evil.example/">', "<base>", id="base"),
    pytest.param("<svg><script>alert(1)</script></svg>", "<script>", id="svg-script"),
    pytest.param('<svg><a href="javascript:alert(1)"><text>x</text></a></svg>', "javascript:", id="svg-a-javascript"),
    pytest.param('<svg><foreignObject><div>x</div></foreignObject></svg>', "foreignobject", id="foreignobject"),
    pytest.param('<svg><use href="https://evil.example/s.svg#a"/></svg>', "<use>", id="use-href"),
    pytest.param('<svg><animate attributeName="href" to="javascript:x"/></svg>', "<animate>", id="svg-animate"),
    pytest.param('<a href="https://evil.example/">a</a>', "href must be a path", id="external-link"),
    pytest.param('<a href="//evil.example/">a</a>', "href must be a path", id="protocol-relative-link"),
    pytest.param('<a href="/\\evil.example">a</a>', "href must be a path", id="backslash-link"),
    pytest.param('<a href="/\t/evil.example/x">a</a>', "href must be a path", id="tab-collapses-to-protocol-relative"),
    pytest.param('<a href="/\n/evil.example/x">a</a>', "href must be a path", id="newline-collapses-to-protocol-relative"),
    pytest.param('<a href="/v2/api/indigo.devices">a</a>', "href must be a path", id="link-outside-pages-folder"),
    pytest.param('<a href="/static/pages/../../x.html">a</a>', "href must be a path", id="link-with-dotdot"),
    pytest.param('<a href="/x" target="_blank">a</a>', "target", id="target"),
    pytest.param('<div href="/x">a</div>', "only allowed on <a>", id="href-on-div"),
    pytest.param('<img src="x">', "<img>", id="img"),
    pytest.param('<form><button>x</button></form>', "<form>", id="form"),
    pytest.param('<blink>x</blink>', "not an allowed element", id="unknown-tag"),
    pytest.param('<div xmlns="http://evil.example/">x</div>', "xmlns", id="bad-xmlns"),
    pytest.param('<div title="a<b">x</div>', "'<' is not allowed", id="lt-in-attribute"),
    pytest.param('<div class="a" class="b">x</div>', "more than once", id="duplicate-attribute"),
    pytest.param('<div data-evil="x">a</div><div data-indigo-bogus="x">b</div>', "unknown mark", id="unknown-data-indigo"),
    pytest.param('<div>a<!-- c --></div>', "comments", id="comment-in-fragment"),
    pytest.param('<!DOCTYPE html><div>a</div>', "doctype", id="doctype"),
    pytest.param('<div><![CDATA[x]]></div>', "cdata", id="cdata"),
    pytest.param('<div>a</span></div>', "unexpected </span>", id="mismatched-close"),
    pytest.param('<div>a', "never closed", id="unclosed"),
    pytest.param('<div>a</div><div', "malformed", id="unterminated-tag-at-end"),
    pytest.param('<title>x</title>', "inside an <svg>", id="title-outside-svg"),
])
def test_markup_is_refused_with_the_reason(ctx, html, needle):
    refused(ctx, needle, html=html)


def test_href_to_same_server_path_and_fragment_is_allowed(ctx):
    save(ctx, html='<a href="/static/pages/lite-x.html">x</a><a href="#top">top</a>')


# -- names -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a/b", "../x", "..", "Kitchen", "a b", "a--b", "-a", "a-", "", "x" * 41,
                                  "a.html", "a\n", "caf\u00e9"])
def test_bad_names_are_refused_before_any_path_is_built(ctx, monkeypatch, name):
    monkeypatch.setattr(os.path, "join", _boom("path join with an unchecked name"))
    with pytest.raises(ValueError):
        ctx.store.save(good(name=name))


def test_non_string_name_is_refused(ctx):
    with pytest.raises(ValueError, match="name"):
        ctx.store.save(good(name=["a"]))


# -- CSS -------------------------------------------------------------------------


@pytest.mark.parametrize("css,needle", [
    pytest.param(".a{background:url(https://evil.example/x.png)}", "url(", id="url-other-host"),
    pytest.param(".a{background:\\75rl(https://evil.example/x.png)}", "backslash", id="backslash-escape-bypass"),
    pytest.param("@import 'https://evil.example/x.css';", "@import", id="import"),
    pytest.param("@font-face{font-family:x;src:local(x)}", "@font-face", id="font-face"),
    pytest.param(".a{background:u/**/rl(x)}", "url(", id="comment-split-url"),
    pytest.param(".a{background:URL (x)}", "url(", id="space-before-paren"),
    pytest.param(".a{background:image-set('x' 1x)}", "image-set(", id="image-set"),
    pytest.param(".a{width:expression(alert(1))}", "expression(", id="expression"),
    pytest.param(".a{-moz-binding:x}", "-moz-binding", id="moz-binding"),
    pytest.param(".a{behavior:x}", "behavior", id="behavior"),
    pytest.param("</style><script>x</script>", "</style", id="style-breakout"),
    pytest.param(".a{content:'<'}", "'<'", id="lt"),
    pytest.param("/*lite:css-end*/", "lite:css", id="sentinel"),
])
def test_css_is_refused_with_the_reason(ctx, css, needle):
    refused(ctx, needle, css=css)


def test_scroll_behavior_is_not_mistaken_for_ie_behavior(ctx):
    save(ctx, css="html{scroll-behavior:smooth}.a{overscroll-behavior:contain}")


def test_css_check_runs_on_the_raw_text_as_well_as_the_comment_stripped_text():
    assert check_css(".a{background:url(x)/* c */}", "css")
    # Forbidden text hidden inside a comment is still refused (raw-text pass).
    assert check_css("/* url(x) */.a{color:red}", "css")
    assert not check_css(".a{color:red}", "css")


def test_size_caps(ctx):
    refused(ctx, "200 KB", html="<div>" + "x" * (200 * 1024) + "</div>")
    refused(ctx, "100 KB", css="a{}" + " " * (100 * 1024))


# -- marks -----------------------------------------------------------------------


def test_unknown_data_indigo_attribute_is_refused(ctx):
    refused(ctx, "unknown mark", html='<span data-indigo-evil="1">x</span>')


def test_state_mark_for_unknown_device_is_refused(ctx):
    refused(ctx, "device 404 does not exist", html='<span data-indigo-state="404:onOffState"></span>')


def test_state_mark_for_unknown_state_key_names_the_real_keys(ctx):
    msg = refused(ctx, "no state 'nope'", html='<span data-indigo-state="1:nope"></span>')
    assert "onOffState" in msg


def test_state_mark_malformed_value(ctx):
    refused(ctx, "<device id>:<state key>", html='<span data-indigo-state="abc"></span>')


def test_variable_mark_unknown_variable_is_refused(ctx):
    refused(ctx, "variable 11 does not exist", html='<span data-indigo-variable="11"></span>')


def test_variable_mark_for_existing_variable_saves(ctx):
    save(ctx, html='<span data-indigo-variable="10"></span>')


def test_no_such_device_and_failed_lookup_are_told_apart(ctx):
    missing = refused(ctx, "does not exist", html='<span data-indigo-state="404:onOffState"></span>')
    ctx.indigo.devices = _BrokenCollection()
    failed = refused(ctx, "lookup itself failed", html='<span data-indigo-state="1:onOffState"></span>')
    assert "does not exist" not in failed
    assert "database is locked" in failed
    assert "lookup itself failed" not in missing


def test_failed_variable_lookup_is_not_reported_as_missing(ctx):
    ctx.indigo.variables = _BrokenCollection()
    msg = refused(ctx, "lookup itself failed", html='<span data-indigo-variable="10"></span>')
    assert "does not exist" not in msg


def test_unreadable_states_is_a_failed_call_not_a_pass(ctx):
    class Bad(RelayDevice):
        @property
        def states(self):
            raise RuntimeError("states exploded")

        @states.setter
        def states(self, _v):
            pass
    ctx.indigo.devices[7] = Bad(7)
    refused(ctx, "could not read the states", html='<span data-indigo-state="7:onOffState"></span>')


CHART = '<div data-indigo-chart data-device="1" data-columns="sensorValue"></div>'


def test_chart_with_known_columns_saves(ctx):
    save(ctx, html=CHART.replace('data-columns="sensorValue"', 'data-columns="sensorvalue,onOffState" data-range="7d"'))


def test_chart_unknown_column_names_the_available_ones(ctx):
    msg = refused(ctx, "no such column", html=CHART.replace("sensorValue", "nope"))
    assert "sensorValue" in msg


def test_chart_when_history_is_not_configured_is_a_failed_call(ctx):
    store = PageStore(indigo_module=ctx.indigo, history_db_provider=lambda: None, runtime_provider=lambda: RUNTIME)
    with pytest.raises(ValueError, match="not configured"):
        store.save(good(html=CHART))
    assert not ctx.folder.exists()


def test_chart_when_history_query_fails_names_the_cause_not_missing_columns(ctx):
    ctx.history._fail = RuntimeError("connection refused")
    msg = refused(ctx, "connection refused", html=CHART)
    assert "no such column" not in msg


def test_chart_device_without_history_table_is_refused(ctx):
    refused(ctx, "no SQL Logger history", html=CHART.replace('data-device="1"', 'data-device="2"'))


@pytest.mark.parametrize("attrs,needle", [
    ('data-indigo-chart="x" data-device="1" data-columns="a"', "takes no value"),
    ('data-indigo-chart data-columns="sensorValue"', "data-device"),
    ('data-indigo-chart data-device="1"', "data-columns"),
    ('data-indigo-chart data-device="1" data-columns="a,b,c,d,e,f,g,h,i"', "at most 8"),
    ('data-indigo-chart data-device="1" data-columns="a" data-range="1y"', "data-range"),
])
def test_chart_attribute_contract(ctx, attrs, needle):
    refused(ctx, needle, html=f"<div {attrs}></div>")


def test_support_attributes_without_a_mark_are_refused(ctx):
    refused(ctx, "only work with", html='<div data-device="1"></div>')


def test_two_marks_on_one_element_are_refused(ctx):
    refused(ctx, "only one", html='<span data-indigo-variable="10" data-indigo-state="1:onOffState"></span>')


# -- action marks ------------------------------------------------------------------


def _button(dev, action="toggle"):
    return f'<button data-indigo-action="{action}" data-device="{dev}">x</button>'


def test_action_button_on_a_plain_relay_saves(ctx):
    save(ctx, html=_button(1))


def test_action_on_a_lock_is_refused(ctx):
    refused(ctx, "it is a lock", html=_button(2))


def test_action_on_a_garage_controller_is_refused(ctx):
    refused(ctx, "it is a garage or door controller", html=_button(3))


def test_action_on_a_door_controller_is_refused(ctx):
    refused(ctx, "it is a garage or door controller", html=_button(6))


def test_action_on_a_device_whose_kind_cannot_be_read_is_refused(ctx):
    refused(ctx, "kind could not be read", html=_button(5))


def test_action_on_a_device_without_on_off_is_refused(ctx):
    refused(ctx, "does not support on/off", html=_button(4))


def test_action_on_unknown_device_is_refused(ctx):
    refused(ctx, "device 404 does not exist", html=_button(404))


def test_action_only_on_button(ctx):
    refused(ctx, "only allowed on a <button>", html='<div data-indigo-action="on" data-device="1">x</div>')


def test_action_value_must_be_known(ctx):
    refused(ctx, "must be one of on, off, toggle", html=_button(1, "explode"))


# -- multiple problems -------------------------------------------------------------


def test_every_problem_is_reported_in_one_error(ctx):
    msg = refused(ctx, "4 problems", html='<script>x</script><div onclick="y">a</div>'
                  '<span data-indigo-state="404:onOffState"></span>')
    for needle in ("<script>", "event handler", "device 404"):
        assert needle in msg
    assert "NOT saved" in msg


def test_problem_list_is_capped(ctx):
    msg = refused(ctx, "more", html="".join('<div onclick="x"></div>' for _ in range(60)))
    assert msg.count("\n- ") <= pages.MAX_PROBLEMS + 1


# -- nothing happens on refusal ----------------------------------------------------


def test_validation_failure_never_reads_the_runtime_or_writes(ctx, monkeypatch):
    ctx.store._runtime_provider = _boom("runtime read")
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    with pytest.raises(ValueError):
        save(ctx, html="<script></script>")


def test_missing_runtime_is_a_clear_failed_call(ctx, tmp_path):
    store = PageStore(indigo_module=ctx.indigo, plugin_folder=str(tmp_path / "nope"))
    with pytest.raises(ValueError, match="lite-pages.js"):
        store.save(good())
    assert not ctx.folder.exists()


def test_runtime_containing_script_close_is_refused():
    with pytest.raises(RuntimeError, match="</script"):
        build_document(title="t", description="", icon="x", css="", fragment="<p>a</p>",
                       runtime="a = '</SCRIPT>';")


# -- document shape, CSP, round trip --------------------------------------------------


def _read(ctx, name="kitchen"):
    return (ctx.folder / f"lite-{name}.html").read_text(encoding="utf-8")


def test_saved_document_has_exactly_the_agreed_shape(ctx):
    save(ctx, css=".tile{color:red}", description="the kitchen", icon="flame")
    doc = _read(ctx)
    lines = doc.split("\n")
    assert lines[0] == "<!DOCTYPE html>"
    assert lines[1] == '<html lang="en"><head>'
    assert '<meta name="generator" content="indigo-mcp-lite saved-page 1">' in doc
    assert '<meta name="indigo-page-name" content="Kitchen">' in doc
    assert '<meta name="indigo-page-icon" content="flame">' in doc
    assert '<meta name="indigo-page-description" content="the kitchen">' in doc
    assert "<title>Kitchen</title>" in doc
    assert "<style>/*lite:css*/\n.tile{color:red}\n/*lite:css-end*/</style>" in doc
    assert '<!--lite:body-->\n<div class="tile">Hi</div>\n<!--lite:body-end-->\n<script>' in doc
    assert doc.endswith("</script>\n</body></html>\n")
    assert pages.csp_hash(RUNTIME) in doc
    assert "form-action 'none'" in doc and "connect-src 'self'" in doc


def test_default_icon_and_empty_description(ctx):
    save(ctx)
    doc = _read(ctx)
    assert 'indigo-page-icon" content="square.grid.2x2"' in doc
    assert 'indigo-page-description" content=""' in doc


def test_title_description_and_icon_are_escaped_and_icon_is_validated(ctx):
    save(ctx, title='A "b" <i> & c', description="<x>")
    doc = _read(ctx)
    assert 'content="A &quot;b&quot; &lt;i&gt; &amp; c"' in doc
    assert "<title>A &quot;b&quot; &lt;i&gt; &amp; c</title>" in doc
    with pytest.raises(ValueError, match="icon"):
        save(ctx, name="other", icon='x" onload="y')
    with pytest.raises(ValueError, match="title"):
        save(ctx, name="other", title="t" * 61)
    with pytest.raises(ValueError, match="description"):
        save(ctx, name="other", description="d" * 201)


def test_csp_hash_matches_the_inlined_runtime_bytes(ctx):
    save(ctx)
    doc = _read(ctx)
    inlined = doc.split("<script>", 1)[1].rsplit("</script>", 1)[0]
    assert inlined == RUNTIME
    digest = base64.b64encode(hashlib.sha256(inlined.encode("utf-8")).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in doc
    assert re.search(r"script-src 'sha256-[A-Za-z0-9+/]{43}='", doc)


def test_csp_hash_covers_non_ascii_and_crlf_runtime_bytes(ctx):
    runtime = "// caf\u00e9\r\nvar x = 1;\r\n"
    store = PageStore(indigo_module=ctx.indigo, runtime_provider=lambda: runtime)
    store.save(good())
    raw = (ctx.folder / "lite-kitchen.html").read_bytes()
    inlined = raw.split(b"<script>", 1)[1].rsplit(b"</script>", 1)[0]
    assert inlined == runtime.encode("utf-8")
    digest = base64.b64encode(hashlib.sha256(inlined).digest()).decode()
    assert digest.encode() in raw


def test_round_trip_returns_identical_html_and_css(ctx):
    html = '<div class="a">\n  <p>caf\u00e9 &amp; tea</p>\n  <svg viewBox="0 0 10 10"><path d="M0 0L10 10"/></svg>\n</div>\n'
    css = ".a{color:red}\n\n/* note */\n.b{margin:0}\n"
    save(ctx, html=html, css=css, description="d", icon="flame")
    got = ctx.store.get({"name": "kitchen"})
    assert got["html"] == html
    assert got["css"] == css
    assert (got["title"], got["description"], got["icon"]) == ("Kitchen", "d", "flame")
    assert got["address"] == "/static/pages/lite-kitchen.html"


def test_round_trip_with_no_css(ctx):
    save(ctx)
    assert ctx.store.get({"name": "kitchen"})["css"] == ""


def test_overwrite_replaces_a_lite_page(ctx):
    save(ctx)
    result = save(ctx, html="<p>new</p>")
    assert result["replaced_existing"] is True
    assert ctx.store.get({"name": "kitchen"})["html"] == "<p>new</p>"


def test_no_temp_file_is_left_behind(ctx):
    save(ctx)
    assert [p.name for p in ctx.folder.iterdir()] == ["lite-kitchen.html"]


def test_failed_write_removes_its_temp_file_and_raises(ctx, monkeypatch):
    save(ctx)
    monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        save(ctx, html="<p>new</p>")
    assert sorted(p.name for p in ctx.folder.iterdir()) == ["lite-kitchen.html"]
    assert "Hi" in _read(ctx)


def test_save_and_delete_each_log_one_info_line_naming_the_page(ctx):
    save(ctx)
    ctx.store.delete({"name": "kitchen"})
    infos = [m for level, m in ctx.log.lines if level == "info"]
    assert len(infos) == 2 and all("kitchen" in m for m in infos)


# -- files that are not ours ------------------------------------------------------------


def _foreign(ctx, name="lite-hand.html", text="<html><head></head><body>mine</body></html>"):
    ctx.folder.mkdir(parents=True, exist_ok=True)
    path = ctx.folder / name
    path.write_text(text)
    return path


def test_overwrite_is_refused_for_a_lite_named_file_without_the_marker(ctx, monkeypatch):
    path = _foreign(ctx)
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        save(ctx, name="hand")
    assert path.read_text().endswith("mine</body></html>")


def test_marker_only_counts_inside_the_head(ctx):
    path = _foreign(ctx, text="<html><head></head><body>" + pages.MARKER + "</body></html>")
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        ctx.store.delete({"name": "hand"})
    assert path.exists()


def test_delete_never_touches_a_non_lite_file(ctx, monkeypatch):
    path = _foreign(ctx)
    monkeypatch.setattr(os, "remove", _boom("remove"))
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        ctx.store.delete({"name": "hand"})
    assert path.exists()


def test_get_refuses_a_non_lite_file(ctx):
    _foreign(ctx)
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        ctx.store.get({"name": "hand"})


def test_list_reports_a_non_lite_file_without_touching_it(ctx, monkeypatch):
    save(ctx)
    _foreign(ctx)
    monkeypatch.setattr(os, "remove", _boom("remove"))
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    result = ctx.store.list({})
    assert [p["name"] for p in result["pages"]] == ["kitchen"]
    assert result["not_saved_by_this_plugin"] == ["lite-hand.html"]


def test_list_ignores_files_that_are_not_lite_pages_at_all(ctx):
    save(ctx)
    _foreign(ctx, "majordomo.html")
    _foreign(ctx, "lite-Bad.html")
    result = ctx.store.list({})
    assert result["total_count"] == 1
    assert "not_saved_by_this_plugin" not in result


def test_a_symlink_named_like_a_page_is_not_followed(ctx, tmp_path):
    save(ctx, name="real")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "lite-real.html"
    target.write_text((ctx.folder / "lite-real.html").read_text())  # a genuine lite page, elsewhere
    before = target.read_text()
    (ctx.folder / "lite-link.html").symlink_to(target)
    for call in (lambda: save(ctx, name="link"), lambda: ctx.store.get({"name": "link"}),
                 lambda: ctx.store.delete({"name": "link"})):
        with pytest.raises(ValueError, match="not a page saved by this plugin"):
            call()
    assert target.read_text() == before


# -- list / get / delete degradation ----------------------------------------------------------


def test_list_with_only_the_pages_folder_missing_is_an_empty_list(ctx):
    assert ctx.store.list({}) == {"pages": [], "total_count": 0, "unreadable": [],
                                  "note": "no page has been saved yet"}


def test_list_with_the_static_folder_missing_is_a_failed_call_not_an_empty_list(ctx):
    ctx.folder.parent.rmdir()
    with pytest.raises(ValueError, match="web folder cannot be found"):
        ctx.store.list({})


def test_get_and_delete_with_only_the_pages_folder_missing_say_the_page_does_not_exist(ctx):
    for verb in (ctx.store.get, ctx.store.delete):
        with pytest.raises(ValueError, match="no saved page named 'nope'") as exc:
            verb({"name": "nope"})
        assert "folder" not in str(exc.value)


def test_list_with_an_unreadable_folder_is_a_failed_call(ctx, monkeypatch):
    save(ctx)
    monkeypatch.setattr(os, "listdir", lambda _p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(ValueError, match="cannot be read"):
        ctx.store.list({})


def test_list_names_an_unreadable_file_instead_of_skipping_it(ctx):
    save(ctx)
    (ctx.folder / "lite-broken.html").write_bytes(b"\xff\xfe\x00bad")
    result = ctx.store.list({})
    assert [u["file"] for u in result["unreadable"]] == ["lite-broken.html"]
    assert result["total_count"] == 1


def test_list_names_a_lite_page_whose_layout_is_unrecognised(ctx):
    save(ctx)
    _foreign(ctx, "lite-odd.html", "<html><head>" + pages.MARKER + "</head><body>x</body></html>")
    result = ctx.store.list({})
    assert [u["file"] for u in result["unreadable"]] == ["lite-odd.html"]


def test_list_rows(ctx):
    save(ctx, description="the kitchen")
    row = ctx.store.list({})["pages"][0]
    assert row["name"] == "kitchen" and row["title"] == "Kitchen" and row["description"] == "the kitchen"
    assert row["address"] == "/static/pages/lite-kitchen.html"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["modified"])


def test_get_and_delete_of_a_missing_page_say_so(ctx):
    save(ctx)
    with pytest.raises(ValueError, match="no saved page named 'nope'"):
        ctx.store.get({"name": "nope"})
    with pytest.raises(ValueError, match="no saved page named 'nope'"):
        ctx.store.delete({"name": "nope"})


def test_get_and_delete_validate_the_name_before_building_a_path(ctx, monkeypatch):
    monkeypatch.setattr(os.path, "join", _boom("path join with an unchecked name"))
    for tool in (ctx.store.get, ctx.store.delete):
        with pytest.raises(ValueError):
            tool({"name": "../etc/passwd"})


def test_delete_removes_the_page(ctx):
    save(ctx)
    assert ctx.store.delete({"name": "kitchen"}) == {"name": "kitchen", "deleted": True}
    assert not (ctx.folder / "lite-kitchen.html").exists()


def test_install_folder_failure_is_a_failed_call(ctx):
    ctx.indigo.server = SimpleNamespace(getInstallFolderPath=_raise_runtime)
    with pytest.raises(ValueError, match="install folder"):
        ctx.store.list({})


def _raise_runtime():
    raise RuntimeError("no server")


# -- startup refresh ----------------------------------------------------------------------------


def test_refresh_rerenders_a_page_with_an_old_runtime(ctx):
    save(ctx, css=".a{color:red}", title='A "b" & c', description='the <kitchen> & "more"', icon="flame",
         html="<p>keep</p>")
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert summary["refreshed"] == ["lite-kitchen.html"]
    doc = _read(ctx)
    assert doc.split("<script>", 1)[1].rsplit("</script>", 1)[0] == NEW_RUNTIME
    assert pages.csp_hash(NEW_RUNTIME) in doc and pages.csp_hash(RUNTIME) not in doc
    got = ctx.store.get({"name": "kitchen"})
    assert (got["html"], got["css"], got["title"], got["description"], got["icon"]) == (
        "<p>keep</p>", ".a{color:red}", 'A "b" & c', 'the <kitchen> & "more"', "flame")


def test_refresh_leaves_a_current_page_alone(ctx, monkeypatch):
    save(ctx)
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    assert ctx.store.refresh()["current"] == ["lite-kitchen.html"]


def test_refresh_leaves_an_unparseable_lite_page_untouched_and_logs_its_name(ctx, monkeypatch):
    save(ctx)
    odd = _foreign(ctx, "lite-odd.html", "<html><head>" + pages.MARKER + "</head><body>x</body></html>")
    before = odd.read_text()
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert odd.read_text() == before
    assert summary["left_alone"] == ["lite-odd.html"]
    assert summary["refreshed"] == ["lite-kitchen.html"]
    assert any(level == "warning" and "lite-odd.html" in m for level, m in ctx.log.lines)


def test_refresh_never_touches_a_non_lite_file(ctx, monkeypatch):
    path = _foreign(ctx)
    before = path.read_text()
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    monkeypatch.setattr(PageStore, "_write_atomic", _boom("write"))
    ctx.store.refresh()
    assert path.read_text() == before


def test_refresh_leaves_a_page_that_no_longer_validates(ctx):
    save(ctx)
    path = ctx.folder / "lite-kitchen.html"
    path.write_text(path.read_text().replace('<div class="tile">Hi</div>', '<div onclick="x()">Hi</div>'))
    before = path.read_text()
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert summary["left_alone"] == ["lite-kitchen.html"] and path.read_text() == before


def test_refresh_with_no_folder_or_no_pages_does_not_need_the_runtime(ctx):
    ctx.store._runtime_provider = _boom("runtime read")
    assert ctx.store.refresh()["refreshed"] == []
    ctx.folder.mkdir(parents=True)
    assert ctx.store.refresh()["refreshed"] == []


def test_refresh_pages_entry_point_uses_the_given_runtime(ctx):
    save(ctx)
    summary = pages.refresh_pages(ctx.indigo, None, ctx.log, runtime_provider=lambda: NEW_RUNTIME)
    assert summary["refreshed"] == ["lite-kitchen.html"]


# -- a realistic page -------------------------------------------------------------------------------


REALISTIC_HTML = """<main class="wrap">
  <header><h1>Dining room</h1><p class="sub">Heating and temperature</p></header>
  <section class="tiles">
    <div class="tile"><span class="label">Temperature</span>
      <span class="value" data-indigo-state="1:sensorValue"></span></div>
    <div class="tile"><span class="label">Mode</span>
      <span class="value" data-indigo-variable="10"></span></div>
    <div class="tile">
      <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
        <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f60"/>
        <stop offset="1" stop-color="#fa0"/></linearGradient></defs>
        <circle cx="12" cy="12" r="10" fill="url"/>
        <path d="M12 2v20" stroke="#fff" stroke-width="2" stroke-linecap="round"/>
        <title>flame</title>
      </svg>
    </div>
  </section>
  <div class="chart" data-indigo-chart data-device="1" data-columns="sensorValue" data-range="7d"></div>
  <button class="btn" data-indigo-action="toggle" data-device="1">Boost</button>
  <progress value="3" max="10"></progress>
  <a href="/static/pages/lite-other.html">Other</a>
</main>"""


def test_realistic_page_saves_and_round_trips(ctx):
    html = REALISTIC_HTML.replace('fill="url"', 'fill="#f60"')
    css = ":root{--chart-line:#f60}.wrap{font:16px system-ui}.tiles{display:grid;gap:8px}"
    result = save(ctx, name="dining-room", title="Dining room", html=html, css=css,
                  description="Heating", icon="thermometer")
    assert result["address"] == "/static/pages/lite-dining-room.html"
    assert result["marks"] == 4
    assert ctx.store.get({"name": "dining-room"})["html"] == html


def test_realistic_page_with_a_css_url_fill_is_refused(ctx):
    refused(ctx, "'url('", html=REALISTIC_HTML.replace('fill="url"', 'fill="url(#g)"'))


def test_validator_returns_marks_for_the_runtime_contract():
    problems, marks = check_fragment(REALISTIC_HTML.replace('fill="url"', 'fill="#f60"'))
    assert not problems
    assert {m["kind"] for m in marks} == {"state", "variable", "chart", "action"}


def test_parse_document_of_a_foreign_document_is_none():
    assert parse_document("<html><head></head><body></body></html>") is None


# -- registration ------------------------------------------------------------------------------------


def test_register_exposes_four_tools_and_does_no_io(tmp_path):
    class H:
        def __init__(self):
            self.names = []

        def register_tool(self, name, **_k):
            self.names.append(name)
    handler = H()
    indigo = SimpleNamespace(server=SimpleNamespace(getInstallFolderPath=_boom("install folder read")))
    pages.register(handler, indigo_module=indigo)
    assert handler.names == ["save_page", "list_pages", "get_page", "delete_page"]


def test_save_page_description_states_the_contract(tmp_path):
    captured = {}

    class H:
        def register_tool(self, name, description, **_k):
            captured[name] = description
    pages.register(H(), indigo_module=SimpleNamespace())
    text = captured["save_page"]
    for needle in ("dom.io", "REFUSED", "data-indigo-state", "data-indigo-variable", "data-indigo-chart",
                   "data-indigo-action", "without Claude", "body fragment"):
        assert needle in text


# -- allowPageLockButtons -------------------------------------------------------------


def _store_with(ctx, allow):
    return PageStore(indigo_module=ctx.indigo, history_db_provider=lambda: ctx.history, logger=ctx.log,
                     runtime_provider=lambda: RUNTIME, allow_lock_buttons=allow)


@pytest.mark.parametrize("dev", [2, 3, 6])
def test_lock_like_buttons_name_the_setting_when_it_is_off(ctx, dev):
    msg = refused(ctx, "allowPageLockButtons", html=_button(dev))
    assert "Allow lock buttons on pages" in msg


def test_lock_like_buttons_name_the_setting_when_the_callable_is_absent_or_false(ctx):
    for allow in (None, lambda: False):
        store = _store_with(ctx, allow)
        with pytest.raises(ValueError, match="allowPageLockButtons"):
            store.save(good(html=_button(2)))


@pytest.mark.parametrize("dev", [2, 3, 6])
def test_lock_like_buttons_are_accepted_when_the_setting_is_on(ctx, dev):
    _store_with(ctx, lambda: True).save(good(html=_button(dev)))
    assert (ctx.folder / "lite-kitchen.html").exists()


def test_the_setting_is_read_on_every_save(ctx):
    answer = {"on": False}
    store = _store_with(ctx, lambda: answer["on"])
    with pytest.raises(ValueError, match="allowPageLockButtons"):
        store.save(good(html=_button(2)))
    answer["on"] = True
    store.save(good(html=_button(2)))
    answer["on"] = False
    with pytest.raises(ValueError, match="allowPageLockButtons"):
        store.save(good(html=_button(2)))


def test_a_raising_setting_callable_is_treated_as_off_and_logged(ctx):
    def broken():
        raise RuntimeError("prefs gone")
    with pytest.raises(ValueError, match="allowPageLockButtons"):
        _store_with(ctx, broken).save(good(html=_button(2)))
    assert any(level == "warning" and "prefs gone" in msg for level, msg in ctx.log.lines)


def test_unknown_kind_and_no_on_off_are_still_refused_with_the_setting_on(ctx):
    store = _store_with(ctx, lambda: True)
    with pytest.raises(ValueError, match="kind could not be read"):
        store.save(good(html=_button(5)))
    with pytest.raises(ValueError, match="does not support on/off"):
        store.save(good(html=_button(4)))


def test_register_passes_the_setting_through_to_save_page(tmp_path):
    handlers = {}

    class H:
        def register_tool(self, name, handler, **_k):
            handlers[name] = handler
    indigo = make_indigo(tmp_path)
    pages.register(H(), indigo_module=indigo, plugin_folder=None, allow_lock_buttons=lambda: True)
    # the runtime is not bundled in this fake plugin folder, so the save fails
    # AFTER validation: the lock button was not what refused it.
    with pytest.raises(ValueError) as exc:
        handlers["save_page"](**good(html=_button(2)))
    assert "allowPageLockButtons" not in str(exc.value)
    assert "lite-pages.js" in str(exc.value)


# =============================================================================
# Review fix pass
# =============================================================================

BUNDLE = pathlib.Path(__file__).parent.parent / "Indigo MCP Lite.indigoPlugin"


# -- B2: the CSP is exactly the agreed policy --------------------------------------


def test_csp_is_exactly_the_agreed_policy(ctx):
    save(ctx)
    doc = _read(ctx)
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)">', doc)
    assert match, doc[:400]
    digest = pages.csp_hash(RUNTIME)
    assert match.group(1) == (
        f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'")
    position = doc.index(match.group(0))
    assert position < doc.index(pages.MARKER)
    assert position < doc.index("<style>")
    assert position < doc.index("<body>")
    assert position < doc.index("<title>")


# -- A2 / B3: the temp file ---------------------------------------------------------


def test_save_never_writes_through_a_symlinked_temp_file(ctx, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("KEEP")
    ctx.folder.mkdir(parents=True)
    for predictable in ("lite-kitchen.html.tmp", ".lite-kitchen.html.tmp", "lite-kitchen.tmp", ".lite-.tmp",
                        ".lite-kitchen.tmp", "lite-kitchen.html~"):
        (ctx.folder / predictable).symlink_to(outside)
    save(ctx)
    assert outside.read_text() == "KEEP"
    assert "Hi" in _read(ctx)


def test_a_stale_temp_file_is_left_alone_and_does_not_break_a_save(ctx):
    ctx.folder.mkdir(parents=True)
    stale = ctx.folder / ".lite-stale.tmp"
    stale.write_text("old")
    save(ctx)
    assert stale.read_text() == "old"
    assert sorted(p.name for p in ctx.folder.iterdir()) == [".lite-stale.tmp", "lite-kitchen.html"]


def test_the_temp_file_is_made_with_mkstemp_in_the_pages_folder(ctx, monkeypatch):
    seen = {}
    real = pages.tempfile.mkstemp

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)
    monkeypatch.setattr(pages.tempfile, "mkstemp", spy)
    save(ctx)
    assert seen["dir"] == str(ctx.folder) and seen["prefix"] == ".lite-" and seen["suffix"] == ".tmp"


def test_the_temp_file_is_removed_on_any_exception_not_only_oserror(ctx, monkeypatch):
    save(ctx)
    monkeypatch.setattr(os, "replace", _boom("replace"))
    with pytest.raises(_MustNotBeCalled):
        save(ctx, html="<p>new</p>")
    assert [p.name for p in ctx.folder.iterdir()] == ["lite-kitchen.html"]
    assert "Hi" in _read(ctx)


# -- A3 / B9: unencodable text ------------------------------------------------------


@pytest.mark.parametrize("over,where", [
    ({"html": "<p>\ud800</p>"}, "html"),
    ({"css": ".a{content:'\udc00'}"}, "css"),
    ({"title": "bad \ud800 title"}, "title"),
    ({"description": "bad \ud800"}, "description"),
])
def test_unpaired_surrogates_are_refused_and_nothing_is_written(ctx, over, where):
    msg = refused(ctx, "invalid character (unpaired surrogate)", **over)
    assert where in msg


# -- A4 / B8: folders ----------------------------------------------------------------


def test_save_refuses_when_the_static_folder_is_missing_and_creates_nothing(ctx):
    ctx.folder.parent.rmdir()
    with pytest.raises(ValueError, match="Indigo web folder cannot be found"):
        save(ctx)
    assert not ctx.folder.parent.exists()
    assert not ctx.folder.exists()


def test_save_creates_only_the_final_pages_folder(ctx, monkeypatch):
    made = []
    real_makedirs, real_mkdir = os.makedirs, os.mkdir
    monkeypatch.setattr(os, "makedirs", lambda *a, **k: (made.append(("makedirs", a)), real_makedirs(*a, **k)))
    monkeypatch.setattr(os, "mkdir", lambda *a, **k: (made.append(("mkdir", a)), real_mkdir(*a, **k)))
    save(ctx)
    assert made == [("mkdir", (str(ctx.folder),))]


def test_a_pages_path_that_is_a_regular_file_is_a_failed_call_for_every_tool(ctx):
    ctx.folder.write_text("not a folder")
    for call in (lambda: ctx.store.list({}), lambda: ctx.store.get({"name": "kitchen"}),
                 lambda: ctx.store.delete({"name": "kitchen"}), lambda: save(ctx)):
        with pytest.raises(ValueError, match="not a folder"):
            call()
    assert ctx.folder.read_text() == "not a folder"


def test_a_stat_failure_other_than_not_found_is_a_failed_call(ctx, monkeypatch):
    real = os.stat

    def flaky(path, *a, **k):
        if str(path) == str(ctx.folder):
            raise PermissionError("denied")
        return real(path, *a, **k)
    monkeypatch.setattr(os, "stat", flaky)
    with pytest.raises(ValueError, match="cannot be checked"):
        ctx.store.list({})


def test_save_refuses_to_replace_an_unreadable_file(ctx):
    save(ctx)
    path = ctx.folder / "lite-kitchen.html"
    before = path.read_bytes()
    path.chmod(0)
    try:
        with pytest.raises(ValueError, match="cannot be read"):
            save(ctx, html="<p>new</p>")
    finally:
        path.chmod(0o644)
    assert path.read_bytes() == before


def _unparseable_lite_page(ctx, name="kitchen"):
    """A file carrying lite's marker whose layout parse_document cannot read back."""
    text = "<html><head>" + pages.MARKER + "</head><body>my hand-made page</body></html>"
    assert parse_document(text) is None
    _foreign(ctx, f"lite-{name}.html", text)
    return ctx.folder / f"lite-{name}.html"


def test_save_refuses_to_replace_a_lite_page_whose_layout_cannot_be_read(ctx, monkeypatch):
    path = _unparseable_lite_page(ctx)
    before = path.read_bytes()
    monkeypatch.setattr(PageStore, "_write_atomic",
                        staticmethod(lambda *_a: (_ for _ in ()).throw(AssertionError("must not write"))))
    with pytest.raises(ValueError) as exc:
        save(ctx, html="<p>new</p>")
    assert str(exc.value) == (
        "lite-kitchen.html was saved by this plugin but its layout cannot be read back (it may have been "
        "edited by hand), so it was not replaced. Delete it with delete_page first if you mean to replace "
        "it, or choose another name. Nothing was written.")
    assert path.read_bytes() == before


def test_unparseable_lite_page_can_be_deleted_then_saved_again(ctx):
    _unparseable_lite_page(ctx)
    assert ctx.store.delete({"name": "kitchen"}) == {"name": "kitchen", "deleted": True}
    assert not (ctx.folder / "lite-kitchen.html").exists()
    assert save(ctx)["replaced_existing"] is False


def test_get_unreadable_is_not_reported_as_missing(ctx):
    save(ctx)
    path = ctx.folder / "lite-kitchen.html"
    path.chmod(0)
    try:
        with pytest.raises(ValueError) as exc:
            ctx.store.get({"name": "kitchen"})
    finally:
        path.chmod(0o644)
    assert "cannot be read" in str(exc.value) and "no saved page" not in str(exc.value)


def test_delete_unreadable_is_not_reported_as_missing_and_deletes_nothing(ctx):
    save(ctx)
    path = ctx.folder / "lite-kitchen.html"
    path.chmod(0)
    try:
        with pytest.raises(ValueError) as exc:
            ctx.store.delete({"name": "kitchen"})
    finally:
        path.chmod(0o644)
    assert "cannot be read" in str(exc.value) and "no saved page" not in str(exc.value)
    assert path.exists()


def test_empty_list_says_nothing_has_been_saved(ctx):
    assert ctx.store.list({})["note"] == "no page has been saved yet"
    ctx.folder.mkdir()
    assert ctx.store.list({})["note"] == "no page has been saved yet"
    save(ctx)
    assert "note" not in ctx.store.list({})


# -- A5 / B9: caps on marks ------------------------------------------------------------


def _many(fragment, count):
    return "".join(fragment for _ in range(count))


def test_charts_are_capped_at_24(ctx):
    save(ctx, html=_many(CHART, 24))
    msg = refused_after_save(ctx, "limit is 24", html=_many(CHART, 25))
    assert "data-indigo-chart" in msg and "25" in msg


def test_state_and_variable_marks_are_capped_at_300_together(ctx):
    save(ctx, html=_many('<span data-indigo-variable="10"></span>', 300))
    msg = refused_after_save(ctx, "limit is 300", html=_many('<span data-indigo-variable="10"></span>', 150)
                             + _many('<span data-indigo-state="1:onOffState"></span>', 151))
    assert "301" in msg


def test_action_buttons_are_capped_at_60(ctx):
    save(ctx, html=_many(_button(1), 60))
    msg = refused_after_save(ctx, "limit is 60", html=_many(_button(1), 61))
    assert "data-indigo-action" in msg and "61" in msg


def refused_after_save(ctx, needle, **over):
    """Like ``refused`` for a folder that already holds a page: the refused
    save must leave that page as it was."""
    before = {p.name: p.read_bytes() for p in ctx.folder.iterdir()}
    with pytest.raises(ValueError) as exc:
        save(ctx, name="second", **over)
    assert needle.lower() in str(exc.value).lower(), str(exc.value)
    assert {p.name: p.read_bytes() for p in ctx.folder.iterdir()} == before
    return str(exc.value)


# -- A6: once per id ---------------------------------------------------------------------


def test_a_missing_device_is_reported_once_however_many_marks_use_it(ctx):
    msg = refused(ctx, "device 404 does not exist", html='<span data-indigo-state="404:a"></span>'
                  '<span data-indigo-state="404:b"></span>' + _button(404) + CHART.replace('"1"', '"404"'))
    assert msg.count("device 404 does not exist") == 1


def test_a_missing_variable_is_reported_once(ctx):
    msg = refused(ctx, "variable 11 does not exist", html=_many('<span data-indigo-variable="11"></span>', 3))
    assert msg.count("variable 11 does not exist") == 1


def test_a_failed_device_lookup_is_reported_once(ctx):
    ctx.indigo.devices = _BrokenCollection()
    msg = refused(ctx, "lookup itself failed", html=_many('<span data-indigo-state="1:onOffState"></span>', 3))
    assert msg.count("could not check device 1") == 1


def test_a_failed_variable_lookup_is_reported_once(ctx):
    ctx.indigo.variables = _BrokenCollection()
    msg = refused(ctx, "lookup itself failed", html=_many('<span data-indigo-variable="10"></span>', 3))
    assert msg.count("could not check variable 10") == 1


# -- A7: the history provider raising ---------------------------------------------------------


def test_a_raising_history_provider_is_a_friendly_failed_call(ctx):
    def provider():
        raise RuntimeError("provider exploded")
    store = PageStore(indigo_module=ctx.indigo, history_db_provider=provider, runtime_provider=lambda: RUNTIME)
    with pytest.raises(ValueError) as exc:
        store.save(good(html=_many(CHART, 2)))
    text = str(exc.value)
    assert "SQL Logger history could not be opened" in text and "provider exploded" in text
    assert text.count("SQL Logger history could not be opened") == 1
    assert not ctx.folder.exists()


# -- A1 / B7: lock and door detection ----------------------------------------------------------


def _dev(type_id="", subtype="", owner=None, **extra):
    dev = RelayDevice(1, subtype=subtype, type_id=type_id, owner_props=owner)
    for key, value in extra.items():
        setattr(dev, key, value)
    return dev


@pytest.mark.parametrize("type_id", ["smartlock", "garageDoor", "frontDoorStrike", "alarmPartition", "blockHeater",
                                     "clock", "outdoorPlug", "zwLockType", "gateRelay", "deadbolt", "myqOpener"])
def test_the_plugin_does_not_guess_a_kind_from_a_device_type_id(type_id):
    assert action_refusal(_dev(type_id=type_id, subtype="")) is None


def test_the_plugin_does_not_guess_a_kind_from_the_class_name():
    class NukiLockDevice(RelayDevice):
        pass
    assert action_refusal(NukiLockDevice(1)) is None


@pytest.mark.parametrize("subtype,needle", [
    ("Lock", "it is a lock"), (" lock ", "it is a lock"), ("LOCK", "it is a lock"),
    ("Door Controller", "it is a garage or door controller"),
    ("garage controller", "it is a garage or door controller"),
    (" Garage Controller\n", "it is a garage or door controller"),
])
def test_indigos_own_subtypes_are_refused_whole_value_case_insensitively(subtype, needle):
    why = action_refusal(_dev(subtype=subtype))
    assert why and needle in why and "allowPageLockButtons" in why
    assert action_refusal(_dev(subtype=subtype), allow_lock_buttons=True) is None


@pytest.mark.parametrize("subtype", ["Padlock Sensor", "Lockout Relay", "Door Bell", "Garage Light", "Outlet",
                                     "Switch", "Door Controllers", "Siren", ""])
def test_a_subtype_that_merely_contains_a_word_is_allowed(subtype):
    assert action_refusal(_dev(subtype=subtype)) is None


def test_a_lock_only_via_the_is_lock_sub_type_property_is_refused():
    why = action_refusal(_dev(type_id="relay", owner={"IsLockSubType": True}))
    assert why and "it is a lock" in why and "allowPageLockButtons" in why
    assert action_refusal(_dev(owner={"IsLockSubType": "false"})) is None
    assert action_refusal(_dev(owner={"IsLockSubType": True}), allow_lock_buttons=True) is None


def test_must_confirm_is_refused_wherever_it_is_set():
    for kwargs in ({"owner": {"MCPMustConfirm": True}},
                   {"pluginProps": {"MCPMustConfirm": "true"}},
                   {"sharedProps": {"MCPMustConfirm": 1}},
                   {"globalProps": {"com.example": {"MCPMustConfirm": True}}}):
        owner = kwargs.pop("owner", None)
        why = action_refusal(_dev(owner=owner, **kwargs))
        assert why and "it is flagged in Indigo as needing confirmation" in why, kwargs
        assert "allowPageLockButtons" in why
    assert action_refusal(_dev(owner={"MCPMustConfirm": False})) is None
    assert action_refusal(_dev(owner={"MCPMustConfirm": True}), allow_lock_buttons=True) is None


def test_an_owner_props_read_failure_fails_closed():
    class Broken(RelayDevice):
        @property
        def ownerProps(self):
            raise RuntimeError("ownerProps exploded")

        @ownerProps.setter
        def ownerProps(self, _v):
            pass
    why = action_refusal(Broken(1))
    assert why and "kind could not be read" in why and "RuntimeError" in why
    assert action_refusal(Broken(1), allow_lock_buttons=True) == why


def test_a_device_with_no_owner_props_at_all_fails_closed():
    class Bare:
        supportsOnState = True
        subType = ""
        deviceTypeId = "relay"
    assert "kind could not be read" in action_refusal(Bare())


def test_is_open_close_sub_type_alone_is_not_a_refusal():
    # Blinds and shades share IsOpenCloseSubType, so it must not refuse on its own.
    assert action_refusal(_dev(type_id="relay", owner={"IsOpenCloseSubType": True})) is None


def test_device_type_id_is_not_read_at_all():
    class NoTypeId:
        supportsOnState = True
        subType = ""
        ownerProps = {}
        id = 1

        @property
        def deviceTypeId(self):
            raise _MustNotBeCalled("deviceTypeId was read")
    assert action_refusal(NoTypeId()) is None


@pytest.mark.parametrize("supports,subtype", [("yes", ""), (True, None), (True, 5)])
def test_a_marker_of_the_wrong_type_fails_closed_even_with_the_preference_on(supports, subtype):
    dev = _dev()
    dev.supportsOnState, dev.subType = supports, subtype
    for allow in (False, True):
        assert "could not be determined" in action_refusal(dev, allow_lock_buttons=allow)


def test_no_on_off_support_is_refused_even_with_the_preference_on():
    assert "does not support on/off" in action_refusal(RelayDevice(1, supports=False), allow_lock_buttons=True)


# -- A8: the refresh summary and its log line ---------------------------------------------------------


def _old_page(ctx, name="kitchen", **over):
    save(ctx, name=name, **over)
    ctx.store._runtime_provider = lambda: NEW_RUNTIME


def test_refresh_logs_exactly_one_info_line_when_something_was_refreshed(ctx):
    _old_page(ctx, name="a")
    save_log_count = len(ctx.log.lines)
    ctx.store.refresh()
    infos = [m for level, m in ctx.log.lines[save_log_count:] if level == "info"]
    assert infos == ["Saved pages: 1 refreshed"]


def test_refresh_logs_nothing_when_there_are_no_lite_pages_or_all_are_current(ctx):
    ctx.store.refresh()
    ctx.folder.mkdir()
    (ctx.folder / "majordomo.html").write_text("x")
    ctx.store.refresh()
    save(ctx)
    before = len(ctx.log.lines)
    ctx.store.refresh()
    assert ctx.log.lines[before:] == []
    assert not [m for level, m in ctx.log.lines if level == "warning"]


def test_refresh_one_unreadable_or_unwritable_page_does_not_stop_the_others(ctx, monkeypatch):
    for name in ("aaa", "bbb", "ccc", "ddd"):
        save(ctx, name=name)
    (ctx.folder / "lite-bbb.html").chmod(0)
    real_write = PageStore._write_atomic

    def selective(path, text):
        if path.endswith("lite-ccc.html"):
            raise OSError("disk full")
        return real_write(path, text)
    monkeypatch.setattr(PageStore, "_write_atomic", staticmethod(selective))
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    before = len(ctx.log.lines)
    try:
        summary = ctx.store.refresh()
    finally:
        (ctx.folder / "lite-bbb.html").chmod(0o644)
    assert summary["refreshed"] == ["lite-aaa.html", "lite-ddd.html"]
    assert summary["unreadable"] == ["lite-bbb.html"]
    assert summary["failed"] == ["lite-ccc.html"]
    assert NEW_RUNTIME not in (ctx.folder / "lite-ccc.html").read_text()
    new = ctx.log.lines[before:]
    assert ("info", "Saved pages: 2 refreshed, 2 left unchanged (see warnings)") in new
    warnings = " ".join(m for level, m in new if level == "warning")
    assert "lite-bbb.html" in warnings and "lite-ccc.html" in warnings and "disk full" in warnings


def test_refresh_leaves_a_page_whose_css_no_longer_validates(ctx):
    save(ctx, css=".a{color:red}")
    path = ctx.folder / "lite-kitchen.html"
    path.write_text(path.read_text().replace(".a{color:red}", ".a{background:url(https://evil.example/x)}"))
    before = path.read_text()
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert summary["left_alone"] == ["lite-kitchen.html"] and summary["refreshed"] == []
    assert path.read_text() == before
    assert any(level == "warning" and "lite-kitchen.html" in m and "url(" in m for level, m in ctx.log.lines)


def test_refresh_does_not_recheck_marks_or_locks(ctx):
    save(ctx, html=_button(1))
    ctx.indigo.devices[1] = RelayDevice(1, subtype="Lock")  # became a lock afterwards
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    assert ctx.store.refresh()["refreshed"] == ["lite-kitchen.html"]


# -- B5: the real bundled runtime ----------------------------------------------------------------------


def test_bundled_runtime_saves_and_hash_matches_file_bytes(ctx):
    store = PageStore(indigo_module=ctx.indigo, history_db_provider=lambda: ctx.history, logger=ctx.log,
                      plugin_folder=str(BUNDLE))
    store.save(good())
    file_bytes = (BUNDLE / "Contents" / "Server Plugin" / "ui" / "lite-pages.js").read_bytes()
    raw = (ctx.folder / "lite-kitchen.html").read_bytes()
    inlined = raw.split(b"<script>", 1)[1].rsplit(b"</script>", 1)[0]
    assert inlined == file_bytes
    digest = base64.b64encode(hashlib.sha256(file_bytes).digest()).decode()
    assert f"script-src 'sha256-{digest}'".encode() in raw
    assert store.get({"name": "kitchen"})["html"] == good()["html"]


# -- B6: validator pins, from literal lists ---------------------------------------------------------------


_CSS_DENY = [
    ("url(", "background:url(x)"), ("@import", "@import 'x';"), ("@font-face", "@font-face{font-family:x}"),
    ("@namespace", "@namespace x 'y';"), ("image-set(", "background:image-set(x)"),
    ("image(", "background:image(x)"), ("cross-fade(", "background:cross-fade(x)"), ("src(", "background:src(x)"),
    ("expression(", "width:expression(x)"), ("behavior:", "behavior:x"), ("-moz-binding", "-moz-binding:x"),
    ("javascript:", "background:javascript:x"), ("backslash", "content:\\41"), ("<", "content:a<b"),
    ("</style", "x</style>"),
]


@pytest.mark.parametrize("token,snippet", _CSS_DENY, ids=[d[0] for d in _CSS_DENY])
def test_every_css_deny_token_is_refused_in_the_css_argument(ctx, token, snippet):
    refused(ctx, "css:", css=f".a{{{snippet}}}")


@pytest.mark.parametrize("token,snippet", _CSS_DENY, ids=[d[0] for d in _CSS_DENY])
def test_every_css_deny_token_is_refused_in_a_style_attribute(ctx, token, snippet):
    refused(ctx, "<div style>", html=f'<div style="{snippet}">x</div>')


def test_vbscript_in_an_attribute_is_refused(ctx):
    refused(ctx, "'vbscript:'", html='<div title="vbscript:x">x</div>')


@pytest.mark.parametrize("href", ["/static/pages/a.html/../../v2/api/x", "#x<y", "/static/pages/a.html?x=//evil",
                                  "/static/pages/a.html/", "/v2/api/x", "x/static/pages/a.html"])
def test_href_must_match_as_a_whole_value(ctx, href):
    refused(ctx, "href must be", html=f'<a href="{href}">x</a>')


@pytest.mark.parametrize("tag", ["object", "embed", "noscript", "xmp", "plaintext", "noembed"])
def test_dangerous_html_elements_stay_refused(ctx, tag):
    refused(ctx, f"<{tag}>", html=f"<{tag}></{tag}>")


@pytest.mark.parametrize("tag", ["image", "feImage", "foreignObject", "use", "animate", "set"])
def test_dangerous_svg_elements_stay_refused(ctx, tag):
    refused(ctx, f"<{tag.lower()}>", html=f"<svg><{tag}></{tag}></svg>")


@pytest.mark.parametrize("attr", ["src", "srcdoc", "formaction", "ping", "action", "background", "xlink:href",
                                  "xml:base"])
def test_dangerous_attributes_stay_refused(ctx, attr):
    refused(ctx, f"attribute '{attr}' is not allowed", html=f'<div {attr}="x">x</div>')


# -- B12: tools/call from a page logs at debug ---------------------------------------------------------------


def _handler_with_logger():
    from unittest.mock import MagicMock
    from mcp_handler import MCPHandler
    logger = MagicMock()
    handler = MCPHandler(logger=logger, server_name="t", server_version="0")
    handler.register_tool(name="noop", description="d", input_schema={"type": "object"}, handler=lambda **_a: {})
    return handler, logger


def _call(handler, params):
    import json
    response = handler.handle_request(
        http_method="POST", headers={"Content-Type": "application/json", "remote-addr": "1.2.3.4"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}))
    assert response["status"] == 200, response


def test_a_tools_call_marked_as_from_a_page_logs_at_debug_not_info():
    handler, logger = _handler_with_logger()
    _call(handler, {"name": "noop", "arguments": {}, "_meta": {"lite-page": True}})
    logger.debug.assert_any_call("MCP: tools/call | 1.2.3.4")
    assert not [c for c in logger.info.call_args_list if "MCP: tools/call" in c.args[0]]


def test_a_tools_call_without_the_marker_still_logs_at_info():
    handler, logger = _handler_with_logger()
    for params in ({"name": "noop", "arguments": {}},
                   {"name": "noop", "arguments": {}, "_meta": {}},
                   {"name": "noop", "arguments": {}, "_meta": {"lite-page": False}},
                   {"name": "noop", "arguments": {}, "_meta": {"lite-page": "yes"}},
                   {"name": "noop", "arguments": {}, "_meta": "lite-page"}):
        logger.reset_mock()
        _call(handler, params)
        logger.info.assert_any_call("MCP: tools/call | 1.2.3.4")


# =============================================================================
# Surviving-mutation pins
# =============================================================================


@pytest.mark.parametrize("handler_attr", ["onerror", "onload", "onmouseover", "onfocus", "onpointerdown",
                                          "onanimationend", "ontoggle", "ONCLICK", "onfoo"])
def test_every_on_prefixed_attribute_is_refused_as_an_event_handler(ctx, handler_attr):
    msg = refused(ctx, "event handler attributes are never allowed", html=f'<div {handler_attr}="x()">x</div>')
    assert "is not allowed" not in msg.replace("event handler attributes are never allowed", "")


def test_action_mark_on_a_non_button_is_refused_without_any_device_lookup(ctx):
    class Forbidden:
        def __getitem__(self, _key):
            raise _MustNotBeCalled("device lookup for an action mark on a non-button")
    ctx.indigo.devices = Forbidden()
    refused(ctx, "only allowed on a <button>", html='<div data-indigo-action="on" data-device="1">x</div>')


_ABOVE_MAX_ID = "4294967296"  # page_validator.MAX_ID is 2**32 - 1 = 4294967295


@pytest.mark.parametrize("html,needle", [
    (f'<span data-indigo-state="{_ABOVE_MAX_ID}:onOffState"></span>', "<device id>:<state key>"),
    (f'<span data-indigo-variable="{_ABOVE_MAX_ID}"></span>', "must be a variable id"),
    (f'<div data-indigo-chart data-device="{_ABOVE_MAX_ID}" data-columns="a"></div>', "data-device"),
    (f'<button data-indigo-action="on" data-device="{_ABOVE_MAX_ID}">x</button>', "data-device"),
], ids=["state", "variable", "chart-data-device", "action-data-device"])
def test_an_id_above_the_maximum_is_refused_with_no_indigo_lookup(ctx, html, needle):
    class Forbidden:
        def __getitem__(self, _key):
            raise _MustNotBeCalled("lookup for an out-of-range id")
    ctx.indigo.devices = Forbidden()
    ctx.indigo.variables = Forbidden()
    refused(ctx, needle, html=html)


def test_the_largest_valid_id_is_still_looked_up(ctx):
    refused(ctx, "variable 4294967295 does not exist", html='<span data-indigo-variable="4294967295"></span>')


@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a\x00b", "a\x7fb"], ids=["newline", "tab", "nul", "del"])
def test_a_title_with_control_characters_is_refused_naming_the_field(ctx, bad):
    msg = refused(ctx, "title must be at most 60 characters with no line breaks or control characters", title=bad)
    assert "description" not in msg


@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a\x00b", "a\x7fb"], ids=["newline", "tab", "nul", "del"])
def test_a_description_with_control_characters_is_refused_naming_the_field(ctx, bad):
    msg = refused(ctx, "description must be at most 200 characters with no line breaks or control characters",
                  description=bad)
    assert "title must" not in msg


def test_refresh_names_a_non_utf8_lite_file_and_still_refreshes_the_pages_around_it(ctx):
    save(ctx, name="aaa")
    save(ctx, name="ccc")
    bad = ctx.folder / "lite-bbb.html"
    bad.write_bytes(b"\xff\xfe\x00 not utf-8")
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert summary["refreshed"] == ["lite-aaa.html", "lite-ccc.html"]
    assert summary["unreadable"] == ["lite-bbb.html"]
    assert bad.read_bytes() == b"\xff\xfe\x00 not utf-8"
    assert any(level == "warning" and "lite-bbb.html" in m and "cannot be read" in m for level, m in ctx.log.lines)


def test_refresh_leaves_a_page_shaped_like_ours_but_without_the_marker_unchanged(ctx):
    save(ctx)
    shaped = (ctx.folder / "lite-kitchen.html").read_text().replace(pages.MARKER + "\n", "")
    assert pages.MARKER not in shaped and "<!--lite:body-->" in shaped and RUNTIME in shaped
    hand = ctx.folder / "lite-hand.html"
    hand.write_text(shaped)
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert hand.read_text() == shaped
    assert "lite-hand.html" not in sum(summary.values(), [])
    assert summary["refreshed"] == ["lite-kitchen.html"]


def test_a_failed_delete_is_a_friendly_error_and_the_page_stays_listed(ctx, monkeypatch):
    save(ctx)
    real_remove = os.remove

    def denied(path, *a, **k):
        if str(path).endswith("lite-kitchen.html"):
            raise PermissionError("denied")
        return real_remove(path, *a, **k)
    monkeypatch.setattr(os, "remove", denied)
    with pytest.raises(ValueError) as exc:
        ctx.store.delete({"name": "kitchen"})
    assert not isinstance(exc.value, OSError)
    assert "could not be deleted" in str(exc.value) and "denied" in str(exc.value)
    assert [p["name"] for p in ctx.store.list({})["pages"]] == ["kitchen"]


# =============================================================================
# Live value preview and data-indigo-format
# =============================================================================


class _Var:
    def __init__(self, value):
        self.value = value


class _ExplodingStates(dict):
    def __getitem__(self, key):
        if key == "bad":
            raise RuntimeError("state read exploded")
        return super().__getitem__(key)


@pytest.fixture
def vctx(ctx):
    ctx.indigo.devices[20] = RelayDevice(20, states={
        "sensorValue": 19.0, "sensorValue.ui": "19.0 °C",
        "power": 5, "power.ui": "5 W",
        "humidity": "63%", "humidity.ui": "63%",
        "temp": "19.0 °C",
        "mode": "heating", "mode.ui": "Heating",
        "count": 7,
        "onOffState": True, "lamp": False,
        "nothing": None,
        "neg": -3.5, "neg.ui": "-3.5 °C",
    })
    ctx.indigo.variables[11] = _Var("home")
    ctx.indigo.variables[12] = _Var("63%")
    ctx.indigo.variables[13] = _Var(None)
    return ctx


def _shows(ctx, html):
    result = save(ctx, html=html)
    return {(e["mark"], e.get("format")): e for e in result["values"]}, result


def _state(key, fmt=None):
    extra = f' data-indigo-format="{fmt}"' if fmt else ""
    return f'<span data-indigo-state="20:{key}"{extra}></span>'


def test_preview_shows_the_display_text_when_the_device_has_one(vctx):
    entries, result = _shows(vctx, _state("sensorValue"))
    assert entries[("20:sensorValue", None)]["shows"] == "19.0 °C"
    assert "do not add one" in result["values_note"]


def test_preview_falls_back_to_the_raw_value_without_display_text(vctx):
    entries, _ = _shows(vctx, _state("count"))
    assert entries[("20:count", None)]["shows"] == "7"


def test_preview_shows_a_bool_as_on_off(vctx):
    entries, _ = _shows(vctx, _state("onOffState") + _state("lamp"))
    assert entries[("20:onOffState", None)]["shows"] == "on"
    assert entries[("20:lamp", None)]["shows"] == "off"


def test_preview_shows_none_as_empty(vctx):
    entries, _ = _shows(vctx, _state("nothing") + '<span data-indigo-variable="13"></span>')
    assert entries[("20:nothing", None)]["shows"] == ""
    assert entries[("variable 13", None)]["shows"] == ""


@pytest.mark.parametrize("key,expected", [
    ("sensorValue", "19"),     # float: as the browser prints it
    ("power", "5"),            # int (display text "5 W" is not used)
    ("temp", "19.0"),          # string with a leading number and a unit
    ("humidity", "63"),
    ("neg", "-3.5"),
])
def test_number_format_shows_only_the_number(vctx, key, expected):
    entries, _ = _shows(vctx, _state(key, "number"))
    entry = entries[(f"20:{key}", "number")]
    assert entry["shows"] == expected and entry["format"] == "number"


def test_number_format_falls_back_to_the_display_text_when_there_is_no_number(vctx):
    entries, _ = _shows(vctx, _state("mode", "number") + _state("onOffState", "number"))
    assert entries[("20:mode", "number")]["shows"] == "Heating"
    assert entries[("20:onOffState", "number")]["shows"] == "on"  # a bool is not a number


def test_preview_covers_variables_with_and_without_number_format(vctx):
    html = ('<span data-indigo-variable="11"></span><span data-indigo-variable="12"></span>'
            '<span data-indigo-variable="12" data-indigo-format="number"></span>')
    entries, _ = _shows(vctx, html)
    assert entries[("variable 11", None)]["shows"] == "home"
    assert entries[("variable 12", None)]["shows"] == "63%"
    assert entries[("variable 12", "number")]["shows"] == "63"


def test_one_preview_entry_per_distinct_mark(vctx):
    entries, result = _shows(vctx, _many(_state("count"), 4) + _many('<span data-indigo-variable="11"></span>', 3)
                             + _state("count", "number"))
    assert len(result["values"]) == 3 == len(entries)
    assert result["marks"] == 8


def test_preview_is_capped_at_150_with_a_truncation_count(vctx):
    vctx.indigo.devices[21] = RelayDevice(21, states={f"k{i}": i for i in range(152)})
    html = "".join(f'<span data-indigo-state="21:k{i}"></span>' for i in range(152))
    result = save(vctx, html=html)
    assert len(result["values"]) == 150 and result["values_truncated"] == 2
    assert result["values"][0] == {"mark": "21:k0", "shows": "0"}
    exact = save(vctx, name="exact", html="".join(f'<span data-indigo-state="21:k{i}"></span>' for i in range(150)))
    assert len(exact["values"]) == 150 and "values_truncated" not in exact


def test_a_value_that_cannot_be_read_gets_an_error_entry_and_the_page_is_still_saved(vctx):
    vctx.indigo.devices[22] = RelayDevice(22, states=_ExplodingStates({"bad": 1, "good": 2}))
    vctx.indigo.variables[14] = object()  # no .value
    result = save(vctx, html='<span data-indigo-state="22:bad"></span><span data-indigo-state="22:good"></span>'
                  '<span data-indigo-variable="14"></span>')
    by_mark = {e["mark"]: e for e in result["values"]}
    assert "state read exploded" in by_mark["22:bad"]["error"] and "shows" not in by_mark["22:bad"]
    assert by_mark["22:good"]["shows"] == "2"
    assert "AttributeError" in by_mark["variable 14"]["error"]
    assert (vctx.folder / "lite-kitchen.html").exists()


def test_no_preview_is_returned_without_value_marks(vctx):
    result = save(vctx)
    assert "values" not in result and "values_note" not in result


def test_preview_reuses_the_fetched_objects(vctx):
    reads = []

    class Counting(dict):
        def __getitem__(self, key):
            reads.append(key)
            return super().__getitem__(key)
    vctx.indigo.devices = Counting(vctx.indigo.devices)
    vctx.indigo.variables = Counting(vctx.indigo.variables)
    save(vctx, html=_many(_state("count"), 3) + _many('<span data-indigo-variable="11"></span>', 3))
    assert sorted(reads) == [11, 20]


# -- data-indigo-format --------------------------------------------------------------------


def test_format_number_is_accepted_on_state_and_variable_marks(vctx):
    save(vctx, html=_state("count", "number") + '<span data-indigo-variable="11" data-indigo-format="number"></span>')


@pytest.mark.parametrize("value", ["text", "Number", "", "decimal"])
def test_any_other_format_value_is_refused(vctx, value):
    refused(vctx, 'the only value is "number"', html=f'<span data-indigo-state="20:count" '
            f'data-indigo-format="{value}"></span>')


def test_format_on_an_unmarked_element_is_refused(vctx):
    refused(vctx, "only works on an element that also has data-indigo-state or data-indigo-variable",
            html='<span data-indigo-format="number"></span>')


def test_format_on_chart_and_action_elements_is_refused(vctx):
    refused(vctx, "only works on an element that also has", html=CHART.replace("<div", '<div data-indigo-format="number"'))
    refused(vctx, "only works on an element that also has",
            html=_button(1).replace("<button", '<button data-indigo-format="number"'))


def test_format_is_not_confused_with_an_unknown_mark(vctx):
    msg = refused(vctx, "unknown mark", html='<span data-indigo-formatt="number"></span>')
    assert "data-indigo-format>" not in msg.replace("data-indigo-formatt", "")


def test_the_validator_reports_the_format_on_the_mark():
    _, marks = check_fragment('<span data-indigo-state="1:a" data-indigo-format="number"></span>'
                              '<span data-indigo-variable="2"></span>')
    assert [m["format"] for m in marks] == ["number", None]


# -- description guidance ----------------------------------------------------------------------


def test_save_page_description_carries_the_unit_and_fixed_text_guidance():
    captured = {}

    class H:
        def register_tool(self, name, description, **_k):
            captured[name] = description
    pages.register(H(), indigo_module=SimpleNamespace())
    text = captured["save_page"]
    for phrase in ("already includes its unit", "do not write a unit", "is refused", "`values` list",
                   'data-indigo-format="number"',
                   '"on"/"off"', "data-indigo-value", "Only marked elements are live", "goes stale",
                   "label them with the time"):
        assert phrase in text, phrase
