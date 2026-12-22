"""indigo-mcp-lite — stdlib-only MCP server plugin.

Lifecycle: MCP handler is constructed in __init__ so it's ready
before any IWS Action callback can fire. MCP requests arrive via
Indigo's IWS as Action callbacks (handle_mcp).
"""

import json
import logging

import indigo  # noqa: F401  (provided by Indigo runtime)
from mcp_handler import MCPHandler


# MCP ``instructions`` (InitializeResult) — the one place the server
# gets to orient a client's model before any tool is called. Tool
# descriptions are read one at a time and only when a tool is already
# being considered; this is read up front, so it carries the routing
# rules that no single description can: which question each family of
# tools answers, and — more importantly — the three places a
# plausible-looking answer is actually incomplete.
SERVER_INSTRUCTIONS = """\
Indigo home automation (indigodomo.com). Tools fall into these groups:

- LOOKUP — what exists: devices, variables, action groups, triggers,
  schedules, folders, plugins. find_devices searches by name/room/type.
- CONTENTS — what an automation DOES and WHEN: get_automation_contents,
  find_automation_references, list_automation_scripts. These decode the
  Indigo database file; the lookup tools cannot see any of it.
- CONTROL — change state: turn on/off, dim, colour, setpoints, execute,
  enable/disable.
- SYSTEM/HISTORY — event log, plugin status, SQL Logger queries.
- TAGS (Indigo 2026.1+) — manage_tags creates, renames, recolours and
  deletes tags; tag_objects adds or removes a tag on objects;
  list_tagged lists everything carrying one. On 2026.1+ the server's
  own MCP at /v3/api/mcp reads tags and filters its list_* tools by
  them, but sees only objects with Remote Display on. Tag names are
  lowercase letters separated by single dashes.
- PAGES — save_page / list_pages / get_page / delete_page store a
  dashboard page on the Indigo server (listed in dom.io, works without
  Claude): you write the body HTML and CSS, lite supplies the only script.

Three answers that look complete but are not:

1. A schedule's `next_execution` is the next TIMESTAMP, not the rule.
   It cannot distinguish an absolute 06:00 schedule from one tracking
   sunrise, so it cannot show a misconfigured time. For when a schedule
   actually fires, call get_automation_contents(entity_type="schedule")
   and read its `schedule` block.
2. get_trigger_by_id / get_schedule_by_id / get_action_group_by_id
   return METADATA only — name, folder, enabled. They never show the
   action steps or conditions. get_automation_contents does.
3. get_dependencies wraps Indigo's own dependency check, which does NOT
   see devices referenced from inside a plugin action's parameters. It
   can report zero dependents for a device that several action groups
   genuinely drive. find_automation_references DOES see those and
   reports them as `acts_on_via_props`; ask it before concluding
   nothing uses a device.

A plugin action step's target device is sometimes only inside its
`props` (e.g. `dimmer_device_id`), never in `device_id`. Likewise a
device's behaviour often lives in its configuration, not its states —
get_device_by_id returns `plugin_props` for that.

Lighting automation has its own family: `lamplighter_*` reads and
patches the Lamplighter plugin's zone configuration, releases overrides
and locks, switches a zone or the whole plugin, and `lamplighter_explain`
asks the plugin itself why a zone is doing what it is doing (or would
at a given time) rather than inferring it from the event log.
"""


# Instructions for Indigo 2026.1+, where the server's own MCP covers
# lookup and control and lite registers only its extension tools
# (lite ADR-0003, docs/adr/0003-extension-layer-on-indigo-2026-1.md).
# Same job as SERVER_INSTRUCTIONS: route the client to the right server
# and family, and keep the three incomplete-looking answers in front
# of it.
SERVER_INSTRUCTIONS_SLIM = """\
Indigo home automation (indigodomo.com), extension tools.

This Indigo server (2026.1 or later) runs its own MCP server at
/v3/api/mcp. Use THAT server for lookup and control: finding and
reading devices, variables, action groups, triggers, schedules and
plugins; on/off, dimming, colour, thermostats, sprinklers, speed
controls, locks; executing action groups, triggers and schedules;
creating and updating variables; the event log; plugin status and
restarts. The built-in server's execute, lock and restart_plugin calls
return a confirmation token that must be passed to its `confirm` tool.
This server (indigo-mcp-lite) is the extension layer and registers
only what the built-in server does not do:

- CONTENTS: what an automation DOES and WHEN. get_automation_contents,
  find_automation_references, list_automation_scripts decode the
  Indigo database file; no lookup tool on either server can see it.
- HISTORY: SQL Logger queries (query_sql_logger,
  list_sql_logger_columns) and, only when the person asks to see a
  chart, show_history_chart.
- PLUGIN ACTIONS: list_plugin_actions / plugin_execute_action discover
  and run any plugin's own actions.
- LAMPLIGHTER: lamplighter_* (below).
- AUTO LIGHTS: auto_lights_* read and set the Auto Lights plugin's
  zone configuration.
- Z-WAVE: list_zwave_devices, get_zwave_device_details.
- LIFECYCLE: trigger_enable, schedule_enable, device_enable,
  variable_delete, variable_move_to_folder.
- TAGS: manage_tags creates, renames, recolours and deletes tags in the
  library; tag_objects adds or removes a tag on devices, variables,
  triggers, schedules, action groups and control pages; list_tagged
  lists everything carrying a tag. The built-in server only READS tags
  (and filters its list_* tools by them), and its tag filter sees only
  objects with Remote Display on; list_tagged sees all of them. Tag
  names are lowercase letters separated by single dashes.
- PAGES: save_page / list_pages / get_page / delete_page store a
  dashboard page on the Indigo server (listed in dom.io, works without
  Claude): you write the body HTML and CSS, lite supplies the only script.
- DIAGNOSTICS: device_ping, device_beep, device_status_request,
  device_reset_energy_accum, get_dependencies, get_device_group,
  list_uncataloged_devices.

Three answers that look complete but are not:

1. A schedule's `next_execution` is the next TIMESTAMP, not the rule.
   It cannot distinguish an absolute 06:00 schedule from one tracking
   sunrise, so it cannot show a misconfigured time. For when a schedule
   actually fires, call get_automation_contents(entity_type="schedule")
   here and read its `schedule` block.
2. The built-in server's get_trigger_by_id / get_schedule_by_id /
   get_action_group_by_id return METADATA only: name, folder, enabled.
   They never show the action steps or conditions.
   get_automation_contents does.
3. get_dependencies wraps Indigo's own dependency check, which does NOT
   see devices referenced from inside a plugin action's parameters. It
   can report zero dependents for a device that several action groups
   genuinely drive. find_automation_references DOES see those and
   reports them as `acts_on_via_props`; ask it before concluding
   nothing uses a device.

A plugin action step's target device is sometimes only inside its
`props` (e.g. `dimmer_device_id`), never in `device_id`;
find_automation_references resolves those. Likewise a device's
behaviour often lives in its configuration (plugin props), not its
states.

The built-in server sees only objects with Remote Display turned on
(on the object and its folder). If it cannot find something the user
says exists, the object may simply not be published; say so rather
than concluding it does not exist.

Lighting automation has its own family: `lamplighter_*` reads and
patches the Lamplighter plugin's zone configuration, releases overrides
and locks, switches a zone or the whole plugin, and `lamplighter_explain`
asks the plugin itself why a zone is doing what it is doing (or would
at a given time) rather than inferring it from the event log.
"""


def _pref_bool(value, logger):
    """Read a checkbox pref, which may be a bool, an int or "true"/"false".

    Anything else (another string, an unexpected type) is logged as a
    warning naming the value and read as False. ``None`` (pref absent)
    is False without a warning.
    """
    if isinstance(value, (bool, int)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "false"):
            return lowered == "true"
    if value is not None:
        logger.warning(f"Unexpected checkbox preference value {value!r}; treating it as off")
    return False


class Plugin(indigo.PluginBase):
    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs):
        super().__init__(plugin_id, plugin_display_name, plugin_version, plugin_prefs)
        self._apply_log_level()
        # Deferred import, same reason as in startup(): importing
        # `plugin` must not pull in the whole tool tree.
        from tool_registry import server_has_builtin_mcp  # pylint: disable=import-outside-toplevel

        # Read once for the startup log lines; the gate below does its
        # own (logged) read and treats anything unusable as "no
        # built-in MCP".
        try:
            version = indigo.server.version
        except Exception:  # pylint: disable=broad-except
            version = None
        self._server_version = version if isinstance(version, str) else "unknown"

        # Decided once: the tool set and the instructions text must
        # agree, and the handler is built here (before any IWS call).
        # register_all is handed this decision (slim=) rather than
        # re-deriving it. A changed "Legacy tools" pref takes effect
        # on restart.
        self._legacy_tools = _pref_bool(self.pluginPrefs.get("legacyTools", False), self.logger)
        self._builtin_mcp = server_has_builtin_mcp(indigo, self.logger)
        self._slim = self._builtin_mcp and not self._legacy_tools
        self.mcp_handler = MCPHandler(
            logger=self.logger,
            server_name="indigo-mcp-lite",
            server_version=plugin_version,
            instructions=SERVER_INSTRUCTIONS_SLIM if self._slim else SERVER_INSTRUCTIONS,
        )
        # Built in startup()/_build_history_db(); None = history tools
        # report "not configured".
        self.history_db = None
        # Built in startup() on a full (non-slim) server only.
        self.indexer = None

    def _apply_log_level(self):
        level_name = self.pluginPrefs.get("logLevel", "INFO")
        level = getattr(logging, level_name, logging.INFO)
        self.indigo_log_handler.setLevel(level)
        self.logger.setLevel(level)

    def startup(self):
        self.logger.info("indigo-mcp-lite startup")
        # Deferred imports: keep test imports of `plugin` from pulling
        # in the whole tool tree / indexer at module-load time.
        from tool_registry import register_all

        if self._slim:
            # find_devices (the index's only consumer) is not
            # registered on a server with the built-in MCP, so neither
            # the index nor the change subscriptions that feed it are
            # needed.
            self.indexer = None
        else:
            from indexer import Indexer

            self.indexer = Indexer(indigo_module=indigo, logger=self.logger)
            self.indexer.build()

            # Subscribe to all entity-change streams. Without these, our
            # deviceCreated/Updated/Deleted etc. callbacks never fire and
            # the index goes stale on the first object change.
            indigo.devices.subscribeToChanges()
            indigo.variables.subscribeToChanges()
            indigo.actionGroups.subscribeToChanges()

        self._build_history_db()
        try:
            result = register_all(self.mcp_handler, indigo_module=indigo,
                                  indexer=self.indexer,
                                  history_db_provider=lambda: self.history_db,
                                  logger=self.logger,
                                  legacy_tools=self._legacy_tools,
                                  slim=self._slim,
                                  plugin_folder=getattr(self, "pluginFolderPath", None),
                                  # Read per call, so the pref applies
                                  # without a restart.
                                  allow_tag_delete=lambda: _pref_bool(
                                      self.pluginPrefs.get("allowTagDelete", False), self.logger),
                                  allow_lock_buttons=lambda: _pref_bool(
                                      self.pluginPrefs.get("allowPageLockButtons", False), self.logger))
        except Exception:
            self.logger.exception(
                "Tool registration failed part-way; the server may be serving a partial tool set"
            )
            raise
        # Bring saved pages' inlined runtime up to date. Never stops startup.
        try:
            from tools.pages import refresh_pages  # pylint: disable=import-outside-toplevel

            refresh_pages(indigo, getattr(self, "pluginFolderPath", None), self.logger)
        except Exception:  # pylint: disable=broad-except
            self.logger.exception("Saved-page refresh failed; existing pages are unchanged")
        # One line on every startup stating which surface this is.
        if result["slim"]:
            self.logger.info(
                f"Indigo {self._server_version} has its own MCP server at /v3/api/mcp: "
                f"{result['skipped']} lookup/control tools it provides were not registered, "
                f"{result['registered']} extension tools remain. Turn on the "
                f"\"Legacy tools\" plugin preference and restart the plugin to restore them."
            )
        elif self._builtin_mcp:
            self.logger.info(
                f"Indigo {self._server_version} has its own MCP server at /v3/api/mcp; "
                f"\"Legacy tools\" is on, so all {result['registered']} tools registered"
            )
        else:
            self.logger.info(
                f"Indigo {self._server_version}: no built-in MCP server, "
                f"all {result['registered']} tools registered"
            )

    def shutdown(self):
        self.logger.info("indigo-mcp-lite shutdown")

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if not userCancelled:
            self._apply_log_level()
            legacy = _pref_bool(valuesDict.get("legacyTools", False), self.logger)
            if legacy != self._legacy_tools:
                if self._builtin_mcp:
                    self.logger.warning(
                        "Legacy tools preference changed; it takes effect after the plugin "
                        "restarts (Plugins > Indigo MCP Lite > Reload)."
                    )
                else:
                    self.logger.info(
                        "Legacy tools preference changed; it has no effect on this Indigo "
                        "version (no built-in MCP server), so every tool stays registered."
                    )
            # Rebuild the SQL Logger connection so pref edits take
            # effect without a plugin restart. The history tools hold a
            # provider (not the instance), so the swap is picked up on
            # the next tool call.
            self._build_history_db()

    def _build_history_db(self):
        """(Re)build the SQL Logger reader from prefs.

        ``self.history_db`` stays None when unconfigured (dbType pref
        of "none", the default) — the history tools then return a
        friendly "not configured" error. A failed connection test
        logs but still keeps the instance: transient DB outages
        shouldn't require a plugin restart to recover from."""
        from history_db import HistoryDB

        self.history_db = HistoryDB.from_prefs(self.pluginPrefs, self.logger)

    def menuReindexNow(self):
        """Indigo menu callback: rebuild the FTS5 index from scratch.

        Useful when a user knows they've made bulk changes the
        change-subscription streams might have missed, or when
        debugging stale-index suspicions.
        """
        if getattr(self, "indexer", None) is None:
            if getattr(self, "_slim", False):
                self.logger.warning(
                    "Reindex Now: find_devices is not registered on this server (Indigo's "
                    "built-in MCP provides search), so there is no index to rebuild"
                )
            else:
                self.logger.warning("Reindex Now: indexer not yet ready")
            return
        self.logger.info("Reindex Now: rebuilding entity index")
        self.indexer.build()
        self.logger.info("Reindex Now: complete")

    # ------------------------------------------------------------------
    # Indigo change-subscription callbacks. Each forwards to the indexer
    # after calling super() — the SDK requires the super() call so the
    # default plumbing (state caching, plugin-base bookkeeping) still
    # runs. Static-field short-circuit lives inside the indexer's
    # on_*_updated handlers (see indexer.py).
    # ------------------------------------------------------------------

    def deviceCreated(self, dev):
        super().deviceCreated(dev)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_device_created(dev)

    def deviceUpdated(self, origDev, newDev):
        super().deviceUpdated(origDev, newDev)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_device_updated(newDev)

    def deviceDeleted(self, dev):
        super().deviceDeleted(dev)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_device_deleted(dev)

    def variableCreated(self, var):
        super().variableCreated(var)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_variable_created(var)

    def variableUpdated(self, origVar, newVar):
        super().variableUpdated(origVar, newVar)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_variable_updated(newVar)

    def variableDeleted(self, var):
        super().variableDeleted(var)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_variable_deleted(var)

    def actionGroupCreated(self, actionGroup):
        super().actionGroupCreated(actionGroup)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_action_created(actionGroup)

    def actionGroupUpdated(self, origActionGroup, newActionGroup):
        super().actionGroupUpdated(origActionGroup, newActionGroup)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_action_updated(newActionGroup)

    def actionGroupDeleted(self, actionGroup):
        super().actionGroupDeleted(actionGroup)
        if getattr(self, "indexer", None) is not None:
            self.indexer.on_action_deleted(actionGroup)

    def handle_mcp(self, action, dev=None, callerWaitingForResult=None):
        """IWS entry point for the MCP endpoint at
        ``POST /message/<plugin-id>/mcp``. Extracts HTTP method, headers,
        and body from the incoming action and delegates to MCPHandler,
        which returns the IWS-shaped response dict."""
        if self.mcp_handler is None:
            self.logger.error("MCP endpoint hit before handler ready")
            return {
                "status": 503,
                "headers": {"Content-Type": "application/json"},
                "content": json.dumps({"error": "mcp_not_ready"}),
            }
        http_method = (action.props.get("incoming_request_method") or "POST").upper()
        headers = dict(action.props.get("headers", indigo.Dict()))
        body_raw = action.props.get("request_body", "")
        # IWS hands us bytes for some requests, str for others. Normalise.
        if isinstance(body_raw, (bytes, bytearray)):
            try:
                body = body_raw.decode("utf-8", errors="replace")
            except Exception as exc:
                self.logger.warning(
                    f"MCP request body decode failed, treating as empty: {exc}"
                )
                body = ""
        else:
            body = body_raw or ""
        try:
            return self.mcp_handler.handle_request(http_method, headers, body)
        except Exception as exc:
            # Mirrors the inner handler's discipline at mcp_handler.py
            # (-32603 "Internal error"): keep exception detail in logs,
            # return a fixed message to avoid leaking paths/types.
            self.logger.exception(f"MCP handler raised: {exc}")
            return {
                "status": 500,
                "headers": {"Content-Type": "application/json"},
                "content": json.dumps({"error": "internal_error"}),
            }
