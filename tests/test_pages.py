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
    def __init__(self, dev_id, states=None, supports=True, subtype=""):
        self.id = dev_id
        self.states = states if states is not None else {"onOffState": True, "sensorValue": 1.0}
        self.supportsOnState = supports
        self.subType = subtype
        self.deviceTypeId = "relay"


class NoKindDevice:
    """A device whose subType cannot be read."""
    id = 99
    states = {"onOffState": True}
    supportsOnState = True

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
    with pytest.raises(ValueError):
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
    refused(ctx, "garage or door controller", html=_button(3))


def test_action_on_a_door_controller_is_refused(ctx):
    refused(ctx, "garage or door controller", html=_button(6))


def test_action_on_a_device_whose_kind_cannot_be_read_is_refused(ctx):
    refused(ctx, "kind could not be read", html=_button(5))


def test_action_on_a_device_without_on_off_is_refused(ctx):
    refused(ctx, "does not support on/off", html=_button(4))


def test_action_on_a_lock_class_with_empty_subtype_is_refused():
    class LockDevice(RelayDevice):
        pass
    assert "lock" in action_refusal(LockDevice(1))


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
    refused_icon = pytest.raises(ValueError)
    with refused_icon:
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
    target = tmp_path / "elsewhere.html"
    target.write_text("keep")
    (ctx.folder / "lite-link.html").symlink_to(target)
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        save(ctx, name="link")
    with pytest.raises(ValueError, match="not a page saved by this plugin"):
        ctx.store.delete({"name": "link"})
    assert target.read_text() == "keep"


# -- list / get / delete degradation ----------------------------------------------------------


def test_list_with_only_the_pages_folder_missing_is_an_empty_list(ctx):
    (ctx.tmp / "Web Assets" / "static").mkdir(parents=True)
    assert ctx.store.list({}) == {"pages": [], "total_count": 0, "unreadable": []}


def test_list_with_the_static_folder_missing_is_a_failed_call_not_an_empty_list(ctx):
    with pytest.raises(ValueError, match="web folder cannot be found"):
        ctx.store.list({})


def test_get_and_delete_with_only_the_pages_folder_missing_say_the_page_does_not_exist(ctx):
    (ctx.tmp / "Web Assets" / "static").mkdir(parents=True)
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
    save(ctx, css=".a{color:red}", description="d", icon="flame", html="<p>keep</p>")
    ctx.store._runtime_provider = lambda: NEW_RUNTIME
    summary = ctx.store.refresh()
    assert summary["refreshed"] == ["lite-kitchen.html"]
    doc = _read(ctx)
    assert doc.split("<script>", 1)[1].rsplit("</script>", 1)[0] == NEW_RUNTIME
    assert pages.csp_hash(NEW_RUNTIME) in doc and pages.csp_hash(RUNTIME) not in doc
    got = ctx.store.get({"name": "kitchen"})
    assert (got["html"], got["css"], got["description"], got["icon"]) == ("<p>keep</p>", ".a{color:red}", "d", "flame")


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
