"""Saved pages: ``save_page``, ``list_pages``, ``get_page``, ``delete_page`` (lite ADR-0005).

A saved page is an HTML file in ``<Indigo install folder>/Web Assets/static/pages/``
named ``lite-<name>.html``. The caller (a model in a phone app) supplies a body
fragment and CSS; this module validates them against an allow-list
(``page_validator``), builds the whole document around them, and writes it
atomically. Lite's runtime script (``ui/lite-pages.js``) is INLINED into every
page and pinned by a CSP hash, because a page opened in an app web view cannot
authenticate a separate script request.

Lite only ever lists, reads, overwrites or deletes files that match
``lite-*.html`` AND carry its generator marker in the head. Anything else is
reported as "not a page saved by this plugin" and never opened for write.

Degradation rule (workspace standard): a precondition that cannot be met is a
failed call (``ValueError``), never an empty or thinned result. Files that cannot
be read are named in an ``unreadable`` list; "no such device" (``KeyError``) is
told apart from "the lookup itself failed" (anything else).
"""

import base64
import datetime
import hashlib
import html
import logging
import os
import re

from page_validator import (DEFAULT_ICON, check_css_argument, check_fragment, check_meta,
                            check_name)

MARKER = '<meta name="generator" content="indigo-mcp-lite saved-page 1">'
FILE_RE = re.compile(r"lite-([a-z0-9]+(-[a-z0-9]+)*)\.html")
MAX_PROBLEMS = 25
RUNTIME_RELPATH = ("Contents", "Server Plugin", "ui", "lite-pages.js")

_PAGE_NAME_RE = re.compile(r'<meta name="indigo-page-name" content="([^"]*)">')
_PAGE_ICON_RE = re.compile(r'<meta name="indigo-page-icon" content="([^"]*)">')
_PAGE_DESC_RE = re.compile(r'<meta name="indigo-page-description" content="([^"]*)">')
_CSS_RE = re.compile(r"<style>/\*lite:css\*/\n(.*?)\n/\*lite:css-end\*/</style>", re.S)
_FRAGMENT_RE = re.compile(r"<!--lite:body-->\n(.*?)\n<!--lite:body-end-->", re.S)
_SCRIPT_OPEN = "<!--lite:body-end-->\n<script>"
_SCRIPT_CLOSE = "</script>\n</body></html>\n"


class _Fault(Exception):
    """A lookup that itself failed (not 'no such object')."""


# -- document ---------------------------------------------------------------


def csp_hash(runtime):
    """Base64 SHA-256 of the exact runtime text, as the CSP wants it."""
    return base64.b64encode(hashlib.sha256(runtime.encode("utf-8")).digest()).decode("ascii")


def _esc(text):
    return html.escape(text, quote=True)


def build_document(*, title, description, icon, css, fragment, runtime):
    """The full page, exactly the shape the runtime relies on."""
    if "</script" in runtime.lower():
        raise RuntimeError("the bundled runtime lite-pages.js contains '</script'; it cannot be inlined "
                           "(packaging bug, reinstall the plugin)")
    csp = ("default-src 'none'; script-src 'sha256-" + csp_hash(runtime) + "'; style-src 'unsafe-inline'; "
           "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'")
    return (
        '<!DOCTYPE html>\n'
        '<html lang="en"><head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
        f'{MARKER}\n'
        f'<meta name="indigo-page-name" content="{_esc(title)}">\n'
        f'<meta name="indigo-page-icon" content="{_esc(icon)}">\n'
        f'<meta name="indigo-page-description" content="{_esc(description)}">\n'
        f'<title>{_esc(title)}</title>\n'
        f'<style>/*lite:css*/\n{css}\n/*lite:css-end*/</style>\n'
        '</head><body>\n'
        f'<!--lite:body-->\n{fragment}\n<!--lite:body-end-->\n'
        f'<script>{runtime}</script>\n'
        '</body></html>\n'
    )


def is_lite_page(text):
    """True iff the head carries lite's generator marker."""
    return MARKER in text.split("</head>", 1)[0]


def parse_document(text):
    """Pull the caller-supplied parts back out of a lite page, or None
    when the file does not have exactly the shape ``build_document`` makes."""
    if not is_lite_page(text):
        return None
    name_m, icon_m, desc_m = (_PAGE_NAME_RE.search(text), _PAGE_ICON_RE.search(text),
                              _PAGE_DESC_RE.search(text))
    css_m, frag_m = _CSS_RE.search(text), _FRAGMENT_RE.search(text)
    start = text.find(_SCRIPT_OPEN)
    if not all((name_m, icon_m, desc_m, css_m, frag_m)) or start < 0 or not text.endswith(_SCRIPT_CLOSE):
        return None
    runtime = text[start + len(_SCRIPT_OPEN):len(text) - len(_SCRIPT_CLOSE)]
    return {
        "title": html.unescape(name_m.group(1)),
        "icon": html.unescape(icon_m.group(1)),
        "description": html.unescape(desc_m.group(1)),
        "css": css_m.group(1),
        "html": frag_m.group(1),
        "runtime": runtime,
    }


# -- store ------------------------------------------------------------------


def _raise_problems(problems):
    shown = problems[:MAX_PROBLEMS]
    more = len(problems) - len(shown)
    lines = [f"- {p}" for p in shown]
    if more > 0:
        lines.append(f"- ... and {more} more")
    count = len(problems)
    raise ValueError(f"The page was NOT saved: {count} problem{'s' if count != 1 else ''} to fix "
                     "(nothing is repaired automatically; fix these and call save_page again):\n"
                     + "\n".join(lines))


def _id_state_hint(states):
    keys = sorted(str(k) for k in states)
    return ", ".join(keys[:12]) + (" ..." if len(keys) > 12 else "")


def _kind_tokens(text):
    """Lower-case word tokens of 'GarageController' / 'zw_lock-type'."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return set(re.findall(r"[a-z0-9]+", spaced.lower()))


_LOCK_PREF_HINT = (" unless you allow it with the 'Allow lock buttons on pages' plugin preference "
                   "(allowPageLockButtons)")


def action_refusal(dev, allow_lock_buttons=False):
    """Why a button may not act on ``dev``, or None when it may.

    ``allow_lock_buttons`` (the allowPageLockButtons preference) lifts only
    the lock / garage / door-controller refusals; an unreadable kind and a
    device without on/off are refused whatever it says.

    Fails closed: if the kind cannot be read, the answer is a refusal.
    Detection follows /indigo:dev, canonical ``plugin-dev/reference/xml/devices.md``
    ("Device Subtypes": relay subtypes include Lock, DoorController and
    GarageController) and ``scripting/guides/python-packages.md`` ("With Your
    Own Devices": ``dev.subType`` is a display string such as "Lock" or
    "Garage Controller", and ``type(dev).__name__`` is the device class). On/off
    capability is ``dev.supportsOnState`` (``scripting/reference/devices/capabilities.md``).
    """
    try:
        supports = dev.supportsOnState
        subtype = dev.subType
        class_name = type(dev).__name__
        type_id = getattr(dev, "deviceTypeId", "") or ""
    except Exception as exc:  # pylint: disable=broad-except
        return f"its kind could not be read ({type(exc).__name__}); buttons are refused when that is unknown"
    if not isinstance(supports, bool) or not isinstance(subtype, str):
        return "its kind could not be determined; buttons are refused when that is unknown"
    squashed = re.sub(r"[^a-z]", "", subtype.lower())
    tokens = _kind_tokens(class_name) | _kind_tokens(type_id if isinstance(type_id, str) else "")
    if "lock" in squashed or "lock" in tokens or "deadbolt" in tokens:
        if not allow_lock_buttons:
            return f"it is a lock; saved pages may not switch locks{_LOCK_PREF_HINT}"
    elif "garage" in squashed or "doorcontroller" in squashed or "garage" in tokens or "opener" in tokens:
        if not allow_lock_buttons:
            return f"it is a garage or door controller; saved pages may not operate those{_LOCK_PREF_HINT}"
    if not supports:
        return "it does not support on/off"
    return None


class PageStore:
    """Everything the four tools share. Nothing here does I/O at construction."""

    def __init__(self, *, indigo_module, history_db_provider=None, plugin_folder=None, logger=None,
                 runtime_provider=None, allow_lock_buttons=None):
        self._indigo = indigo_module
        self._allow_lock_buttons = allow_lock_buttons or (lambda: False)
        self._history = history_db_provider or (lambda: None)
        self._plugin_folder = plugin_folder
        self._log = logger or logging.getLogger("indigo-mcp-lite.pages")
        self._runtime_provider = runtime_provider or self._read_bundled_runtime

    # -- locations --
    def pages_dir(self):
        try:
            base = self._indigo.server.getInstallFolderPath()
        except Exception as exc:  # pylint: disable=broad-except
            raise ValueError(f"cannot find the Indigo install folder ({type(exc).__name__}: {exc})") from exc
        if not isinstance(base, str) or not base:
            raise ValueError("cannot find the Indigo install folder (the server returned no path)")
        return os.path.join(base, "Web Assets", "static", "pages")

    def _read_bundled_runtime(self):
        if not self._plugin_folder:
            raise ValueError("plugin folder unknown; cannot locate the page runtime lite-pages.js")
        path = os.path.join(self._plugin_folder, *RUNTIME_RELPATH)
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                text = handle.read()
        except OSError as exc:
            raise ValueError(f"the page runtime lite-pages.js cannot be read ({exc}); "
                             "reinstall the plugin") from exc
        if not text.strip():
            raise ValueError(f"the page runtime is empty: {path}")
        return text

    @staticmethod
    def _address(name):
        return f"/static/pages/lite-{name}.html"

    @staticmethod
    def _read(path):
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read()

    # -- save --
    def save(self, args):
        name, title = args.get("name"), args.get("title")
        fragment, css = args.get("html"), args.get("css")
        description, icon = args.get("description"), args.get("icon")
        problems = []
        name_problem = check_name(name)
        if name_problem:
            problems.append(name_problem)
        problems.extend(check_meta(title, description, icon))
        frag_problems, marks = check_fragment(fragment)
        problems.extend(frag_problems)
        problems.extend(check_css_argument(css))
        problems.extend(self._check_marks(marks, self._lock_buttons_allowed()))
        if problems:
            _raise_problems(problems)

        runtime = self._runtime_provider()
        document = build_document(
            title=title, description=description or "", icon=icon or DEFAULT_ICON,
            css=css or "", fragment=fragment, runtime=runtime)
        folder = self.pages_dir()
        path = os.path.join(folder, f"lite-{name}.html")
        existed = self._require_ours_or_absent(path, name)
        os.makedirs(folder, exist_ok=True)
        self._write_atomic(path, document)
        self._log.info(f"saved page {name!r} at {self._address(name)}" + (" (replaced)" if existed else ""))
        return {"name": name, "address": self._address(name), "replaced_existing": existed,
                "marks": len(marks), "bytes": len(document.encode("utf-8")),
                "note": "Open it from dom.io or at the address on this Indigo server (sign-in required)."}

    def _require_ours_or_absent(self, path, name):
        if os.path.islink(path):
            raise ValueError(f"lite-{name}.html exists but is not a page saved by this plugin (it is a link); "
                             "choose another name. Nothing was written.")
        try:
            text = self._read(path)
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"lite-{name}.html exists but cannot be read ({exc}), so it cannot be shown to be "
                             "a page saved by this plugin; nothing was written.") from exc
        if not is_lite_page(text):
            raise ValueError(f"lite-{name}.html exists but is not a page saved by this plugin; choose another "
                             "name. Nothing was written.")
        return True

    @staticmethod
    def _write_atomic(path, text):
        temp = path + ".tmp"
        try:
            with open(temp, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            os.replace(temp, path)
        except OSError:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

    # -- marks --
    def _lookup(self, collection_name, obj_id):
        """Object, None when it does not exist, _Fault when the lookup failed."""
        try:
            return getattr(self._indigo, collection_name)[obj_id]
        except KeyError:
            return None
        except Exception as exc:  # pylint: disable=broad-except
            raise _Fault(f"{type(exc).__name__}: {exc}") from exc

    def _lock_buttons_allowed(self):
        """The allowPageLockButtons preference, read now. Fails closed: if the
        callable raises, buttons on locks stay refused and the failure is logged."""
        try:
            return bool(self._allow_lock_buttons())
        except Exception as exc:  # pylint: disable=broad-except
            self._log.warning(f"could not read the 'Allow lock buttons on pages' preference "
                              f"({type(exc).__name__}: {exc}); treating it as off")
            return False

    def _check_marks(self, marks, allow_lock_buttons=False):
        problems = []
        devices = {}
        columns_cache = {}
        history_state = {}

        def device(dev_id):
            if dev_id not in devices:
                try:
                    devices[dev_id] = (self._lookup("devices", dev_id), None)
                except _Fault as exc:
                    devices[dev_id] = (None, str(exc))
            return devices[dev_id]

        def describe(dev_id):
            dev, fault = device(dev_id)
            if fault:
                problems.append(f"could not check device {dev_id}: the lookup itself failed ({fault}). This is a "
                                "server problem, not a mistake in your page; try again later")
                return None
            if dev is None:
                problems.append(f"device {dev_id} does not exist")
            return dev

        for mark in marks:
            kind = mark["kind"]
            if kind == "variable":
                var_id = mark["variable"]
                try:
                    if self._lookup("variables", var_id) is None:
                        problems.append(f"variable {var_id} does not exist")
                except _Fault as exc:
                    problems.append(f"could not check variable {var_id}: the lookup itself failed ({exc}). "
                                    "This is a server problem, not a mistake in your page; try again later")
                continue
            dev = describe(mark["device"])
            if dev is None:
                continue
            if kind == "state":
                try:
                    states = dev.states
                    present = mark["state"] in states
                except Exception as exc:  # pylint: disable=broad-except
                    problems.append(f"could not read the states of device {mark['device']} "
                                    f"({type(exc).__name__}: {exc}); try again later")
                    continue
                if not present:
                    problems.append(f"device {mark['device']} has no state {mark['state']!r} "
                                    f"(its states: {_id_state_hint(states)})")
            elif kind == "action":
                why = action_refusal(dev, allow_lock_buttons)
                if why:
                    problems.append(f"data-indigo-action on device {mark['device']} refused: {why}")
            elif kind == "chart":
                problems.extend(self._check_chart(mark, columns_cache, history_state))
        return problems

    def _check_chart(self, mark, columns_cache, history_state):
        dev_id = mark["device"]
        if "db" not in history_state:
            history_state["db"] = self._history()
        history_db = history_state["db"]
        if history_db is None:
            if not history_state.get("said"):
                history_state["said"] = True
                return ["charts need SQL Logger history, which is not configured on this server (set the "
                        "database in the Indigo MCP Lite plugin config); chart columns could not be checked"]
            return []
        if dev_id not in columns_cache:
            try:
                columns_cache[dev_id] = (history_db.get_columns(dev_id), None)
            except Exception as exc:  # pylint: disable=broad-except
                columns_cache[dev_id] = (None, f"SQL Logger query failed: {exc}")
        columns, fault = columns_cache[dev_id]
        if fault:
            return [f"chart on device {dev_id} could not be checked: {fault}. This is a server problem, "
                    "not a mistake in your page; try again later"]
        if not columns:
            return [f"chart on device {dev_id}: no SQL Logger history for that device "
                    f"(table device_history_{dev_id} missing or unreadable)"]
        known = {c["name"].lower(): c["name"] for c in columns}
        missing = [c for c in mark["columns"] if c.lower() not in known]
        if missing:
            return [f"chart on device {dev_id}: no such column(s) {', '.join(repr(c) for c in missing)} "
                    f"(available: {', '.join(sorted(known.values()))})"]
        return []

    # -- list / get / delete --
    def _folder_for_read(self):
        """The pages folder, or None when it is missing but its parent
        ``Web Assets/static`` exists (nothing saved yet). A missing or
        unreadable ``static`` is a failed call."""
        folder = self.pages_dir()
        if os.path.isdir(folder):
            return folder
        static = os.path.dirname(folder)
        if not os.path.isdir(static):
            raise ValueError(f"the Indigo web folder cannot be found ({static}); is this the right Indigo "
                             "install, and is the folder readable?")
        return None

    def list(self, _args):
        folder = self._folder_for_read()
        if folder is None:
            return {"pages": [], "total_count": 0, "unreadable": []}
        try:
            entries = sorted(os.listdir(folder))
        except OSError as exc:
            raise ValueError(f"the saved-pages folder cannot be read ({exc})") from exc
        pages, unreadable, not_ours = [], [], []
        for entry in entries:
            match = FILE_RE.fullmatch(entry)
            if not match or len(match.group(1)) > 40:
                continue
            path = os.path.join(folder, entry)
            try:
                text = self._read(path)
                modified = os.stat(path).st_mtime
            except (OSError, UnicodeDecodeError) as exc:
                unreadable.append({"file": entry, "error": f"{type(exc).__name__}: {exc}"})
                continue
            if not is_lite_page(text):
                not_ours.append(entry)
                continue
            parsed = parse_document(text)
            if parsed is None:
                unreadable.append({"file": entry, "error": "saved by this plugin but its layout cannot be read"})
                continue
            pages.append({
                "name": match.group(1), "title": parsed["title"], "description": parsed["description"],
                "address": self._address(match.group(1)),
                "modified": datetime.datetime.fromtimestamp(modified, datetime.timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        result = {"pages": pages, "total_count": len(pages), "unreadable": unreadable}
        if not_ours:
            result["not_saved_by_this_plugin"] = not_ours
        return result

    def _load_ours(self, name, verb):
        problem = check_name(name)
        if problem:
            raise ValueError(problem)
        folder = self._folder_for_read()
        if folder is None:
            raise ValueError(f"no saved page named {name!r} (list_pages shows what exists)")
        path = os.path.join(folder, f"lite-{name}.html")
        if os.path.islink(path):
            raise ValueError(f"lite-{name}.html is not a page saved by this plugin; it was not {verb}.")
        try:
            text = self._read(path)
        except FileNotFoundError:
            raise ValueError(f"no saved page named {name!r} (list_pages shows what exists)") from None
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"lite-{name}.html cannot be read ({exc}); it was not {verb}.") from exc
        if not is_lite_page(text):
            raise ValueError(f"lite-{name}.html is not a page saved by this plugin; it was not {verb}.")
        return path, text

    def get(self, args):
        name = args.get("name")
        _, text = self._load_ours(name, "read")
        parsed = parse_document(text)
        if parsed is None:
            raise ValueError(f"page {name!r} was saved by this plugin but its layout cannot be read back "
                             "(it may have been edited by hand); delete it and save it again")
        return {"name": name, "address": self._address(name), "title": parsed["title"],
                "description": parsed["description"], "icon": parsed["icon"],
                "html": parsed["html"], "css": parsed["css"]}

    def delete(self, args):
        name = args.get("name")
        path, _ = self._load_ours(name, "deleted")
        try:
            os.remove(path)
        except OSError as exc:
            raise ValueError(f"page {name!r} could not be deleted ({exc})") from exc
        self._log.info(f"deleted page {name!r}")
        return {"name": name, "deleted": True}

    # -- startup refresh --
    def refresh(self):
        """Re-render every lite page whose embedded runtime differs from the
        bundled one. A page that cannot be parsed back, or whose stored markup
        no longer passes the structural validator, is left untouched and logged
        by name. Returns a summary dict."""
        folder = self.pages_dir()
        summary = {"refreshed": [], "current": [], "left_alone": [], "unreadable": []}
        if not os.path.isdir(folder):
            return summary
        try:
            entries = sorted(os.listdir(folder))
        except OSError as exc:
            raise ValueError(f"the saved-pages folder cannot be read ({exc})") from exc
        candidates = [e for e in entries if FILE_RE.fullmatch(e)]
        if not candidates:
            return summary
        runtime = self._runtime_provider()
        for entry in candidates:
            path = os.path.join(folder, entry)
            try:
                text = self._read(path)
            except (OSError, UnicodeDecodeError) as exc:
                summary["unreadable"].append(entry)
                self._log.warning(f"saved page {entry}: cannot be read, left alone ({exc})")
                continue
            if not is_lite_page(text):
                continue
            parsed = parse_document(text)
            if parsed is None:
                summary["left_alone"].append(entry)
                self._log.warning(f"saved page {entry}: layout not recognised, left untouched")
                continue
            if parsed["runtime"] == runtime:
                summary["current"].append(entry)
                continue
            problems, _marks = check_fragment(parsed["html"])
            problems += check_css_argument(parsed["css"])
            if problems:
                summary["left_alone"].append(entry)
                self._log.warning(f"saved page {entry}: no longer passes validation ({problems[0]}); "
                                  "left untouched with its old runtime")
                continue
            document = build_document(title=parsed["title"], description=parsed["description"],
                                      icon=parsed["icon"], css=parsed["css"], fragment=parsed["html"],
                                      runtime=runtime)
            try:
                self._write_atomic(path, document)
            except OSError as exc:
                summary["unreadable"].append(entry)
                self._log.warning(f"saved page {entry}: could not be rewritten ({exc})")
                continue
            summary["refreshed"].append(entry)
            self._log.info(f"saved page {entry}: runtime updated")
        return summary


def refresh_pages(indigo_module, plugin_folder, logger, history_db_provider=None, runtime_provider=None):
    """Plugin-startup entry point; see ``PageStore.refresh``."""
    store = PageStore(indigo_module=indigo_module, history_db_provider=history_db_provider,
                      plugin_folder=plugin_folder, logger=logger, runtime_provider=runtime_provider)
    return store.refresh()


# -- registration -----------------------------------------------------------

_SAVE_DESCRIPTION = (
    "Save a dashboard page on the Indigo server. It is stored there as an HTML file, listed in the dom.io "
    "app, and keeps working with live values without Claude. You supply only a body fragment (`html`) and "
    "optional `css`: no <html>/<head>/<body>, no comments. The server adds the one script that fills in live "
    "values; ANY script, event handler (onclick...), <style>/<link>/<img>/<iframe>/<form>, javascript: or "
    "external URL, url() or @import in CSS is REFUSED with the reasons listed, and nothing is saved, so fix and "
    "call again. Close every element. Allowed: ordinary text/layout HTML, <a href=\"/static/pages/lite-other.html\"> (another saved page, or #id), <button>, and "
    "inline <svg> shapes (path, circle, rect, line, text, gradients). Style with CSS classes. Live values are "
    "marked with four attributes (ids come from the Indigo lookup tools; the server checks they exist): "
    "(1) data-indigo-state=\"<device id>:<state key>\" shows a state as the element's text, e.g. "
    "<span data-indigo-state=\"1234:sensorValue\"></span>; (2) data-indigo-variable=\"<variable id>\" shows a "
    "variable, e.g. <span data-indigo-variable=\"567\"></span>; (3) data-indigo-chart with data-device, "
    "data-columns (1-8 SQL Logger columns, see list_sql_logger_columns) and optional data-range "
    "(1h|6h|24h|7d|30d, default 24h) draws a history chart, e.g. <div data-indigo-chart data-device=\"1234\" "
    "data-columns=\"sensorValue\" data-range=\"7d\"></div>; (4) data-indigo-action=\"on|off|toggle\" with "
    "data-device on a <button> switches a device, e.g. <button data-indigo-action=\"toggle\" "
    "data-device=\"1234\">Lamp</button> (locks and garage/door controllers are refused unless the 'Allow lock buttons on pages' plugin preference is on). Chart colours and "
    "sizes come from CSS. `name` is lowercase letters, digits and dashes (max 40). Saving an existing name "
    "replaces that page; use get_page first to edit one. Returns the address."
)


def register(handler, *, indigo_module, history_db_provider=None, plugin_folder=None, logger=None,
             allow_lock_buttons=None, **_):
    """Register the saved-page tools. No I/O happens here.

    ``allow_lock_buttons`` is a zero-argument callable returning the
    ``allowPageLockButtons`` preference, called on every save_page so a
    changed preference applies without a restart. Absent, lock and
    garage/door buttons are refused.
    """
    store = PageStore(indigo_module=indigo_module, history_db_provider=history_db_provider,
                      plugin_folder=plugin_folder, logger=logger, allow_lock_buttons=allow_lock_buttons)
    name_schema = {"type": "string", "description": "lowercase letters, digits, single dashes; max 40"}
    handler.register_tool(
        name="save_page",
        description=_SAVE_DESCRIPTION,
        input_schema={
            "type": "object",
            "required": ["name", "title", "html"],
            "properties": {
                "name": name_schema,
                "title": {"type": "string", "description": "shown in dom.io; max 60 characters"},
                "html": {"type": "string", "description": "body fragment only; max 200 KB"},
                "css": {"type": "string", "description": "stylesheet text; max 100 KB"},
                "description": {"type": "string", "description": "one line for the page list; max 200"},
                "icon": {"type": "string", "description": f"SF Symbol name, default {DEFAULT_ICON}"},
            },
            "additionalProperties": False,
        },
        handler=lambda **args: store.save(args),
    )
    handler.register_tool(
        name="list_pages",
        description=("List the pages saved by save_page on this Indigo server: name, title, description, "
                     "address and modified time. Pages not saved by this plugin are not listed (named "
                     "separately); files that cannot be read are named in `unreadable`. Fails if the "
                     "saved-pages folder does not exist yet."),
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda **args: store.list(args),
    )
    handler.register_tool(
        name="get_page",
        description=("Return a saved page's title, description, icon and the exact `html` and `css` you "
                     "supplied, so you can edit them and call save_page again with the same name."),
        input_schema={"type": "object", "required": ["name"], "properties": {"name": name_schema},
                      "additionalProperties": False},
        handler=lambda **args: store.get(args),
    )
    handler.register_tool(
        name="delete_page",
        description=("Delete a page saved by save_page. Refuses any file that was not saved by this "
                     "plugin."),
        input_schema={"type": "object", "required": ["name"], "properties": {"name": name_schema},
                      "additionalProperties": False},
        handler=lambda **args: store.delete(args),
    )
