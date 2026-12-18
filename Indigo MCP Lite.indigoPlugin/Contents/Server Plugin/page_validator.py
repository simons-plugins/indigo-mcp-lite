"""Allow-list validator for saved-page markup and CSS (lite ADR-0005).

Pure stdlib, no ``indigo``. The caller of ``save_page`` is a model that
supplies a body fragment and a CSS string; lite supplies the only
script. So the contract is: refuse, never repair. ``check_fragment`` and
``check_css`` collect EVERY problem they can find (the model fixes and
resends once, not once per problem) and the caller raises one error.

``check_fragment`` also returns the ``data-indigo-*`` marks it found, as
plain dicts, so the Indigo-aware module (``tools/pages.py``) can verify
that the devices, variables and columns they name exist. Nothing here
talks to Indigo.
"""

import html
import re
from html.parser import HTMLParser

MAX_FRAGMENT_BYTES = 200 * 1024
MAX_CSS_BYTES = 100 * 1024

NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
MAX_NAME = 40
ICON_RE = re.compile(r"[a-z0-9.]+")
DEFAULT_ICON = "square.grid.2x2"
MAX_TITLE = 60
MAX_DESCRIPTION = 200

SVG_NS = "http://www.w3.org/2000/svg"

HTML_ELEMENTS = frozenset("""
div span section header footer main article aside nav h1 h2 h3 h4 h5 h6 p ul ol li dl dt dd
table thead tbody tfoot tr th td caption strong em b i u small sub sup br hr pre code blockquote
figure figcaption details summary time mark a button label progress meter
""".split())

SVG_ELEMENTS = frozenset("""
svg g path circle ellipse rect line polyline polygon text tspan title desc defs lineargradient
radialgradient stop
""".split())

# Elements that only make sense inside an <svg>. ``title`` is among them on
# purpose: in HTML it is a raw-text element, which an HTML parser and a
# browser read differently.
SVG_ONLY = SVG_ELEMENTS - {"svg"}

VOID_ELEMENTS = frozenset({"br", "hr"})

# Named in the refusal message so the model learns why, not just "unknown tag".
NAMED_REFUSALS = {
    "script": "script is never allowed; lite supplies the only script",
    "style": "put CSS in the css argument, not a style element",
    "iframe": "frames are not allowed", "frame": "frames are not allowed",
    "object": "embedded objects are not allowed", "embed": "embedded objects are not allowed",
    "link": "external references are not allowed", "meta": "meta tags are not allowed",
    "base": "base is not allowed", "form": "forms are not allowed; use a data-indigo-action button",
    "input": "form controls are not allowed", "textarea": "form controls are not allowed",
    "select": "form controls are not allowed", "img": "images are not allowed (draw with inline svg)",
    "video": "media is not allowed", "audio": "media is not allowed", "canvas": "canvas is not allowed",
    "foreignobject": "foreignObject can embed arbitrary HTML inside svg",
    "use": "svg use can reference other documents", "animate": "svg animation can change href",
    "set": "svg animation can change href", "animatetransform": "svg animation is not allowed",
    "animatemotion": "svg animation is not allowed", "template": "template is not allowed",
    "slot": "slot is not allowed", "math": "math is not allowed",
}

GLOBAL_ATTRS = frozenset("""
class id style title role lang dir hidden tabindex colspan rowspan scope
viewbox d cx cy r rx ry x y x1 y1 x2 y2 width height points fill stroke stroke-width
stroke-linecap stroke-linejoin stroke-dasharray opacity fill-opacity stroke-opacity transform
offset stop-color stop-opacity gradientunits gradienttransform text-anchor font-size
font-weight preserveaspectratio
""".split())

# Attributes valid only on particular elements.
ELEMENT_ATTRS = {
    "datetime": {"time"},
    "open": {"details"},
    "value": {"progress", "meter"}, "min": {"meter"}, "max": {"progress", "meter"},
    "low": {"meter"}, "high": {"meter"}, "optimum": {"meter"},
    "href": {"a"},
}

KNOWN_MARKS = ("data-indigo-state", "data-indigo-variable", "data-indigo-chart", "data-indigo-action")
SUPPORT_ATTRS = ("data-device", "data-columns", "data-range")
# Optional modifier of a state/variable mark: "number" shows just the number,
# without Indigo's unit text. Not a mark itself, so not in KNOWN_MARKS.
FORMAT_ATTR = "data-indigo-format"
FORMATS = ("number",)
RANGES = ("1h", "6h", "24h", "7d", "30d")
ACTIONS = ("on", "off", "toggle")
MAX_COLUMNS = 8
MAX_ID = 2 ** 32 - 1

# Per-page caps on live marks (the runtime polls for each one).
MAX_CHARTS = 24
MAX_VALUE_MARKS = 300  # data-indigo-state plus data-indigo-variable
MAX_ACTIONS = 60

_ATTR_NAME_RE = re.compile(r"[a-z][a-z0-9:_-]*")
# Another page in the pages folder, or a fragment. Nothing looser: browsers strip
# tabs and newlines from URLs, so "/<tab>/host" would otherwise become "//host".
_HREF_OK_RE = re.compile(r"/static/pages/[A-Za-z0-9._-]+\.html(#[A-Za-z0-9_-]*)?|#[A-Za-z0-9_-]*")
_ID_RE = re.compile(r"[0-9]{1,10}")
_OPENER_RE = re.compile(r"<(?=[A-Za-z/!?])")
_STRIP_RE = re.compile(r"[\x00-\x20\x7f]+")
_BAD_SCHEMES = ("javascript:", "vbscript:", "data:", "url(")

# Substring tokens refused anywhere in CSS, checked on the raw text and on
# the comment-stripped text, lower-cased.
_CSS_TOKENS = ("</style", "<", "@import", "@font-face", "@namespace", "url(", "image-set(", "expression(",
               "-moz-binding", "javascript:", "src(", "cross-fade(", "image(", "lite:css", "\\")
# ``behavior`` is the legacy IE property. Matched as a property so the
# harmless ``scroll-behavior`` / ``overscroll-behavior`` still pass.
_CSS_BEHAVIOR_RE = re.compile(r"(?<![a-z-])behavior\s*:")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)


def check_name(name):
    """Return a problem string for a bad page name, else None."""
    if not isinstance(name, str) or not name:
        return "name is required: lowercase letters, digits and single dashes, e.g. 'living-room'"
    if len(name) > MAX_NAME or not NAME_RE.fullmatch(name):
        return (f"name {name[:60]!r} is not valid: use lowercase letters, digits and single dashes only "
                f"(pattern ^[a-z0-9]+(-[a-z0-9]+)*$, at most {MAX_NAME} characters, e.g. 'living-room')")
    return None


def check_meta(title, description, icon):
    """Problems with title/description/icon (all optional except title)."""
    problems = []
    for label, value in (("title", title), ("description", description), ("icon", icon)):
        if isinstance(value, str) and _unencodable(value):
            problems.append(_SURROGATE_PROBLEM.format(where=label))
    if problems:
        return problems
    if not isinstance(title, str) or not title.strip():
        problems.append("title is required: a short non-empty string")
    elif len(title) > MAX_TITLE or _has_control(title):
        problems.append(f"title must be at most {MAX_TITLE} characters with no line breaks or control characters")
    if description is not None:
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION or _has_control(description):
            problems.append(f"description must be at most {MAX_DESCRIPTION} characters with no line breaks "
                            "or control characters")
    if icon is not None:
        if not isinstance(icon, str) or not ICON_RE.fullmatch(icon):
            problems.append(f"icon must be an SF Symbol name of lowercase letters, digits and dots "
                            f"(e.g. {DEFAULT_ICON!r}); got {str(icon)[:40]!r}")
    return problems


def _unencodable(text):
    """True when ``text`` cannot be written as UTF-8 (an unpaired surrogate)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


_SURROGATE_PROBLEM = "{where} contains an invalid character (unpaired surrogate)"


def _has_control(text):
    return any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in text)


def _normalise(value):
    """Decoded, case-folded value with ASCII whitespace/control chars removed."""
    return _STRIP_RE.sub("", value).casefold()


def check_css(css, where):
    """Problems in a CSS string (the css argument or one style attribute)."""
    problems = []
    raw = css.casefold()
    stripped = _CSS_COMMENT_RE.sub("", css).casefold()
    no_space = _STRIP_RE.sub("", stripped)
    seen = set()
    for token in _CSS_TOKENS:
        if token in raw or token in stripped or token in no_space:
            seen.add(token)
    if _CSS_BEHAVIOR_RE.search(raw) or _CSS_BEHAVIOR_RE.search(stripped):
        seen.add("behavior")
    for token in sorted(seen):
        if token == "\\":
            problems.append(f"{where}: backslash is not allowed in CSS (escapes can hide forbidden text)")
        elif token == "<":
            problems.append(f"{where}: '<' is not allowed in CSS")
        elif token == "lite:css":
            problems.append(f"{where}: the text 'lite:css' is reserved")
        else:
            problems.append(f"{where}: {token!r} is not allowed in CSS (no external references or imports)")
    return problems


class _Checker(HTMLParser):
    """Collects problems and marks. Unclosed or mismatched elements are
    problems: the structure must be unambiguous, because the runtime script
    follows the fragment in the same body."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.problems = []
        self.marks = []
        self.events = 0
        self.attr_lt = False
        self._lite_stack = []
        self._lite_svg_depth = 0
        # The text node right after a value mark's element is recorded on the
        # mark as ``after`` (raw, not stripped), so the caller can tell a unit
        # typed after a value that already shows it. Only that one text node:
        # a unit inside a following element (``</span><small>%</small>``) is a
        # known limit and is not detected.
        # Every private name here carries the ``_lite_`` prefix to stay clear
        # of HTMLParser's own private names: newer Python releases added
        # ``_pending`` themselves, and a future one may add another.
        self._lite_value_mark_at = {}
        self._lite_after_mark = None

    # -- helpers --
    def _lite_problem(self, text):
        self.problems.append(text)

    def _lite_refuse_tag(self, tag):
        why = NAMED_REFUSALS.get(tag)
        if why:
            self._lite_problem(f"<{tag}> is not allowed: {why}")
        else:
            self._lite_problem(f"<{tag}> is not an allowed element")

    # -- events --
    def handle_starttag(self, tag, attrs):
        self._lite_open(tag, attrs, self_closed=False)

    def handle_startendtag(self, tag, attrs):
        self._lite_open(tag, attrs, self_closed=True)

    def handle_data(self, data):
        if self._lite_after_mark is not None:
            self._lite_after_mark["after"] = data
            self._lite_after_mark = None

    def _lite_open(self, tag, attrs, self_closed):
        self.events += 1
        self._lite_after_mark = None
        allowed = tag in HTML_ELEMENTS or tag in SVG_ELEMENTS
        if not allowed:
            self._lite_refuse_tag(tag)
        elif tag in SVG_ONLY and self._lite_svg_depth == 0:
            self._lite_problem(f"<{tag}> is only allowed inside an <svg>")
        before = len(self.marks)
        self._lite_check_attrs(tag, attrs)
        if not allowed:
            return
        if tag in VOID_ELEMENTS:
            return
        if self_closed and self._lite_svg_depth > 0 and tag in SVG_ELEMENTS:
            # Self-closed SVG elements are never pushed (no end tag follows),
            # but a value mark on one still owns the text right after it.
            if len(self.marks) > before and self.marks[-1]["kind"] in ("state", "variable"):
                self._lite_after_mark = self.marks[-1]
            return
        self._lite_stack.append(tag)
        if len(self.marks) > before and self.marks[-1]["kind"] in ("state", "variable"):
            self._lite_value_mark_at[len(self._lite_stack) - 1] = self.marks[-1]
        if tag == "svg":
            self._lite_svg_depth += 1

    def handle_endtag(self, tag):
        self.events += 1
        self._lite_after_mark = None
        if tag not in HTML_ELEMENTS and tag not in SVG_ELEMENTS:
            self._lite_problem(f"</{tag}> is not allowed")
            return
        if tag in VOID_ELEMENTS:
            self._lite_problem(f"</{tag}> is not valid: <{tag}> has no closing tag")
            return
        if not self._lite_stack or self._lite_stack[-1] != tag:
            expected = f"</{self._lite_stack[-1]}>" if self._lite_stack else "nothing"
            self._lite_problem(f"unexpected </{tag}>: close elements in order (expected {expected})")
            return
        self._lite_stack.pop()
        self._lite_after_mark = self._lite_value_mark_at.pop(len(self._lite_stack), None)
        if tag == "svg":
            self._lite_svg_depth -= 1

    def handle_comment(self, data):
        self.events += 1
        self._lite_after_mark = None
        self._lite_problem("comments are not allowed in the html")

    def handle_decl(self, decl):
        self.events += 1
        self._lite_after_mark = None
        self._lite_problem("doctype/declarations are not allowed (supply only the body fragment)")

    def handle_pi(self, data):
        self.events += 1
        self._lite_after_mark = None
        self._lite_problem("processing instructions are not allowed")

    def unknown_decl(self, data):
        self.events += 1
        self._lite_after_mark = None
        self._lite_problem("CDATA sections and other declarations are not allowed")

    def finish(self):
        for tag in reversed(self._lite_stack):
            self._lite_problem(f"<{tag}> is never closed (close every element, including <li> and <p>)")

    # -- attributes --
    def _lite_check_attrs(self, tag, attrs):
        seen = set()
        values = {}
        for raw_name, raw_value in attrs:
            name = raw_name
            value = raw_value if raw_value is not None else ""
            if not _ATTR_NAME_RE.fullmatch(name):
                self._lite_problem(f"<{tag}>: attribute name {name[:40]!r} is not valid")
                continue
            if name in seen:
                self._lite_problem(f"<{tag}>: attribute {name!r} appears more than once")
                continue
            seen.add(name)
            values[name] = value
            if "<" in value:
                self.attr_lt = True
                self._lite_problem(f"<{tag} {name}>: '<' is not allowed in an attribute value")
            self._lite_check_attr(tag, name, value)
        self._lite_collect_mark(tag, values)

    def _lite_check_attr(self, tag, name, value):
        where = f"<{tag} {name}>"
        if name.startswith("on"):
            self._lite_problem(f"{where}: event handler attributes are never allowed")
            return
        norm = _normalise(value)
        for scheme in _BAD_SCHEMES:
            if scheme in norm:
                self._lite_problem(f"{where}: value contains {scheme!r}, which is not allowed in any attribute")
                break
        if name == "target":
            self._lite_problem(f"{where}: target is not allowed")
        elif name == "style":
            self.problems.extend(check_css(value, f"<{tag} style>"))
        elif name == "href":
            if tag != "a":
                self._lite_problem(f"{where}: href is only allowed on <a>")
            elif not _HREF_OK_RE.fullmatch(value):
                self._lite_problem(f"{where}: href must be a path to another page in the pages folder "
                              f"(like /static/pages/lite-other.html) or a #fragment; got {value[:60]!r}")
        elif name == "xmlns":
            if value != SVG_NS:
                self._lite_problem(f"{where}: xmlns is only allowed with the value {SVG_NS}")
        elif name.startswith("aria-"):
            pass
        elif name.startswith("data-indigo-"):
            if name not in KNOWN_MARKS and name != FORMAT_ATTR:
                self._lite_problem(f"{where}: unknown mark; the marks are {', '.join(KNOWN_MARKS)}")
        elif name.startswith("data-"):
            if name in SUPPORT_ATTRS:
                pass  # validated together with the mark that uses it
        elif name in ELEMENT_ATTRS:
            if tag not in ELEMENT_ATTRS[name]:
                self._lite_problem(f"{where}: {name} is only allowed on <{'>, <'.join(sorted(ELEMENT_ATTRS[name]))}>")
        elif name not in GLOBAL_ATTRS:
            self._lite_problem(f"{where}: attribute {name!r} is not allowed")

    # -- marks --
    def _lite_collect_mark(self, tag, values):
        present = [m for m in KNOWN_MARKS if m in values]
        fmt = values.get(FORMAT_ATTR)
        if fmt is not None:
            if fmt not in FORMATS:
                self._lite_problem(f"<{tag} {FORMAT_ATTR}>: the only value is \"number\"; got {fmt[:20]!r}")
            if not any(m in present for m in ("data-indigo-state", "data-indigo-variable")):
                self._lite_problem(f"<{tag} {FORMAT_ATTR}>: only works on an element that also has "
                              "data-indigo-state or data-indigo-variable")
        fmt = "number" if fmt == "number" else None
        support = [a for a in SUPPORT_ATTRS if a in values]
        if not present:
            if support:
                self._lite_problem(f"<{tag}>: {', '.join(support)} only work with data-indigo-chart or "
                              "data-indigo-action")
            return
        if len(present) > 1:
            self._lite_problem(f"<{tag}>: use only one data-indigo mark per element (found {', '.join(present)})")
            return
        mark = present[0]
        where = f"<{tag} {mark}>"
        if mark in ("data-indigo-state", "data-indigo-variable"):
            if support:
                self._lite_problem(f"{where}: {', '.join(support)} do not apply to this mark")
        if mark == "data-indigo-state":
            device_id, _, state = values[mark].partition(":")
            if not _valid_id(device_id) or not state.strip():
                self._lite_problem(f"{where}: value must be '<device id>:<state key>' like '1234:onOffState'; "
                              f"got {values[mark][:60]!r}")
                return
            self.marks.append({"kind": "state", "tag": tag, "device": int(device_id), "state": state, "format": fmt,
                               "after": ""})
        elif mark == "data-indigo-variable":
            if not _valid_id(values[mark]):
                self._lite_problem(f"{where}: value must be a variable id (an integer); got {values[mark][:60]!r}")
                return
            self.marks.append({"kind": "variable", "tag": tag, "variable": int(values[mark]), "format": fmt,
                               "after": ""})
        elif mark == "data-indigo-chart":
            self._lite_collect_chart(tag, values, where)
        else:
            self._lite_collect_action(tag, values, where)

    def _lite_collect_chart(self, tag, values, where):
        if values["data-indigo-chart"] != "":
            self._lite_problem(f"{where}: takes no value; write data-indigo-chart on its own")
        if not _valid_id(values.get("data-device", "")):
            self._lite_problem(f"{where}: needs data-device=\"<device id>\" (an integer)")
            return
        columns_raw = values.get("data-columns", "")
        columns = [c.strip() for c in columns_raw.split(",")]
        if not columns_raw or any(not c for c in columns):
            self._lite_problem(f"{where}: needs data-columns=\"col1,col2\" (1 to {MAX_COLUMNS} SQL Logger columns)")
            return
        if len(columns) > MAX_COLUMNS:
            self._lite_problem(f"{where}: data-columns has {len(columns)} columns; at most {MAX_COLUMNS}")
            return
        if len({c.lower() for c in columns}) != len(columns):
            self._lite_problem(f"{where}: data-columns repeats a column")
            return
        rng = values.get("data-range", "24h")
        if rng not in RANGES:
            self._lite_problem(f"{where}: data-range must be one of {', '.join(RANGES)}; got {rng[:20]!r}")
            return
        self.marks.append({"kind": "chart", "tag": tag, "device": int(values["data-device"]),
                           "columns": columns, "range": rng})

    def _lite_collect_action(self, tag, values, where):
        if tag != "button":
            self._lite_problem(f"{where}: data-indigo-action is only allowed on a <button>")
        if values["data-indigo-action"] not in ACTIONS:
            self._lite_problem(f"{where}: value must be one of {', '.join(ACTIONS)}; "
                          f"got {values['data-indigo-action'][:20]!r}")
            return
        extra = [a for a in ("data-columns", "data-range") if a in values]
        if extra:
            self._lite_problem(f"{where}: {', '.join(extra)} only work with data-indigo-chart")
        if not _valid_id(values.get("data-device", "")):
            self._lite_problem(f"{where}: needs data-device=\"<device id>\" (an integer)")
            return
        if tag == "button":
            self.marks.append({"kind": "action", "tag": tag, "device": int(values["data-device"]),
                               "action": values["data-indigo-action"]})


def _valid_id(text):
    return bool(_ID_RE.fullmatch(text)) and int(text) <= MAX_ID


def check_fragment(fragment):
    """Validate a body fragment. Returns ``(problems, marks)``."""
    problems = []
    if not isinstance(fragment, str) or not fragment.strip():
        return ["html is required: a non-empty body fragment"], []
    if _unencodable(fragment):
        return [_SURROGATE_PROBLEM.format(where="html")], []
    if len(fragment.encode("utf-8")) > MAX_FRAGMENT_BYTES:
        return [f"html is larger than the {MAX_FRAGMENT_BYTES // 1024} KB limit"], []
    checker = _Checker()
    try:
        checker.feed(fragment)
        checker.close()
    except Exception as exc:  # pylint: disable=broad-except
        # The parser failing is a refusal, not a pass.
        return [f"html could not be parsed ({type(exc).__name__}: {exc})"], []
    checker.finish()
    problems.extend(checker.problems)
    problems.extend(_mark_cap_problems(checker.marks))
    openers = len(_OPENER_RE.findall(fragment))
    if openers != checker.events and not checker.attr_lt:
        problems.append("the html has a malformed or unterminated tag (a '<' that does not start a complete "
                        "tag); write a literal less-than sign as &lt;")
    return problems, checker.marks


def _mark_cap_problems(marks):
    kinds = [m["kind"] for m in marks]
    problems = []
    for label, count, limit in (
            ("data-indigo-chart", kinds.count("chart"), MAX_CHARTS),
            ("data-indigo-state and data-indigo-variable", kinds.count("state") + kinds.count("variable"),
             MAX_VALUE_MARKS),
            ("data-indigo-action", kinds.count("action"), MAX_ACTIONS)):
        if count > limit:
            problems.append(f"too many {label} marks: {count} on one page, the limit is {limit}")
    return problems


def check_css_argument(css):
    """Validate the css argument (optional, may be empty)."""
    if css is None or css == "":
        return []
    if not isinstance(css, str):
        return ["css must be a string"]
    if _unencodable(css):
        return [_SURROGATE_PROBLEM.format(where="css")]
    if len(css.encode("utf-8")) > MAX_CSS_BYTES:
        return [f"css is larger than the {MAX_CSS_BYTES // 1024} KB limit"]
    return check_css(css, "css")


def unescape(text):
    """Inverse of the HTML escaping used for title/description/icon."""
    return html.unescape(text)
