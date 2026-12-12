/* indigo-mcp-lite saved-page runtime (ADR-0005).
 *
 * The only script on a saved page. The server inlines this exact text into
 * one script element and pins it with a CSP hash, so it must stay one
 * self-contained IIFE: no modules, no external requests, no eval.
 * Values are written with textContent and SVG is built with createElementNS;
 * nothing read from Indigo is ever written as markup.
 *
 * Marks it understands: data-indigo-state, data-indigo-variable,
 * data-indigo-chart, data-indigo-action.
 */
(function () {
  "use strict";

  var REFRESH_MS = 15000;
  var CHART_REFRESH_MS = 300000;
  var TIMEOUT_MS = 15000;
  var AFTER_COMMAND_MS = 1500;
  var MCP_PATH = "/message/com.simons-plugins.indigo-mcp-lite/mcp";
  var SVGNS = "http://www.w3.org/2000/svg";
  var RANGE_SECONDS = { "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000 };
  var BUCKET = { "6h": 120, "24h": 300, "7d": 1800, "30d": 10800 };  // 1h is raw
  var COMMANDS = { on: "indigo.device.turnOn", off: "indigo.device.turnOff", toggle: "indigo.device.toggle" };
  var DEFAULT_COLORS = ["#3b82f6", "#f59e0b", "#10b981", "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6", "#84cc16"];

  // ---- auth -------------------------------------------------------------
  var apiKey = "";
  var keyFromUrl = false;
  try {
    var cfg = window.INDIGO_CONFIG;
    if (cfg && typeof cfg.apiKey === "string" && cfg.apiKey) apiKey = cfg.apiKey;
    if (!apiKey) {
      var q = new URLSearchParams(window.location.search).get("api-key");
      if (q) { apiKey = q; keyFromUrl = true; }
    }
  } catch (e) { /* no key: rely on the signed-in session */ }

  // Shown inside another page, buttons are off (clickjacking). Reads still work.
  var framed;
  try { framed = window.top !== window.self; } catch (e) { framed = true; }

  var MAX_CHARTS = 24, MAX_MARKS = 300, MAX_BUTTONS = 60, MAX_INFLIGHT = 3;
  var TOO_MANY = "too many live elements on this page";
  var FRAMED_MSG = "buttons are disabled when the page is shown inside another page";

  function briefValidation(v) {
    var t = "";
    try { t = typeof v === "string" ? v : JSON.stringify(v); } catch (e) { return ""; }
    return t.length > 120 ? t.slice(0, 117) + "..." : t;
  }
  function api(method, path, body) {
    var headers = {};
    if (apiKey) headers.Authorization = "Bearer " + apiKey;
    var init = { method: method, headers: headers, credentials: "same-origin", cache: "no-store" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    var ctl = new AbortController();
    init.signal = ctl.signal;
    var timer = setTimeout(function () { ctl.abort(); }, TIMEOUT_MS);
    // One rejection handler covers both fetch() and the body read; the
    // timer is cleared on every path.
    return fetch(path, init).then(function (res) {
      return res.text().then(function (text) { return { res: res, text: text }; });
    }).then(function (r) {
      clearTimeout(timer);
      var res = r.res, text = r.text;
      if (res.status === 401 || res.status === 403) throw new Error("not signed in");
      var data = null, parsed = true;
      try { data = text ? JSON.parse(text) : null; } catch (e) { parsed = false; }
      var isObj = parsed && data && typeof data === "object";
      if (!res.ok) {
        var detail = "";
        if (isObj && typeof data.error === "string" && data.error) detail = ": " + data.error;
        if (isObj && data.validationErrors) {
          var v = briefValidation(data.validationErrors);
          if (v) detail += (detail ? " " : ": ") + "(" + v + ")";
        }
        throw new Error("HTTP " + res.status + detail);
      }
      if (!parsed) throw new Error(res.redirected ? "not signed in" : "unexpected non-JSON response");
      if (isObj && typeof data.error === "string" && data.error) throw new Error(data.error);
      return data;
    }, function (e) {
      clearTimeout(timer);
      throw new Error(e && e.name === "AbortError" ? "timed out" : "network error");
    });
  }

  // ---- failure bookkeeping ---------------------------------------------
  var failures = new Map();   // key -> reason
  var warned = {};
  var statusEl = null;
  var uid = 0;
  var info = new WeakMap();   // element -> { key, loaded, goodAt, title0 }

  function stateOf(el) {
    var s = info.get(el);
    if (!s) { s = { key: "e" + (++uid), loaded: false, goodAt: 0, title0: undefined }; info.set(el, s); }
    return s;
  }
  function warnOnce(msg) {
    if (warned[msg]) return;
    warned[msg] = true;
    console.warn("[lite-pages] " + msg);
  }
  function hhmm(ms) {
    return new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }
  var warnings = new Map();   // key -> count of chart series without an earlier value
  var statusHost = null, statusBar = null;
  function importantStyle(el, props) {
    Object.keys(props).forEach(function (k) { el.style.setProperty(k, props[k], "important"); });
  }
  function ensureStatus() {
    if (statusHost) return;
    statusHost = document.createElement("div");
    importantStyle(statusHost, {
      display: "block", position: "fixed", left: "8px", right: "8px",
      bottom: "calc(8px + env(safe-area-inset-bottom, 0px))", "z-index": "2147483647",
      margin: "0", padding: "0", opacity: "1", visibility: "visible", transform: "none",
      "pointer-events": "none", width: "auto", height: "auto", "max-width": "none",
      overflow: "visible", filter: "none", clip: "auto", "clip-path": "none"
    });
    var root = statusHost.attachShadow({ mode: "closed" });
    statusBar = document.createElement("div");
    statusBar.className = "lite-status";
    statusBar.setAttribute("role", "status");
    importantStyle(statusBar, {
      padding: "6px 10px", "border-radius": "6px", background: "#b3261e", color: "#fff",
      font: "13px/1.3 -apple-system, system-ui, sans-serif"
    });
    root.appendChild(statusBar);
  }
  function updateStatus() {
    var parts = [];
    if (failures.size) {
      var n = failures.size;
      parts.push(n + (n === 1 ? " item is" : " items are") + " not updating: " + failures.values().next().value);
    }
    var w = 0;
    warnings.forEach(function (c) { w += c; });
    if (w) parts.push(w + (w === 1 ? " chart series has" : " chart series have") + " no earlier value");
    if (!parts.length) {
      if (statusHost && statusHost.parentNode) statusHost.parentNode.removeChild(statusHost);
      return;
    }
    ensureStatus();
    statusBar.textContent = parts.join(" \u00b7 ");
    if (!statusHost.parentNode) document.documentElement.appendChild(statusHost);
  }
  function setWarning(key, count, text) {
    warnings.set(key, count);
    warnOnce(text);
    updateStatus();
  }
  function clearWarning(key) {
    if (warnings.delete(key)) updateStatus();
  }
  function setFailure(key, reason) {
    failures.set(key, reason);
    warnOnce(reason);
    updateStatus();
  }
  function clearFailure(key) {
    if (failures.delete(key)) updateStatus();
  }

  // ---- text marks (state / variable) -----------------------------------
  function restoreTitle(el, s) {
    if (s.title0 === undefined) return;
    if (s.title0 === null) el.removeAttribute("title"); else el.setAttribute("title", s.title0);
    s.title0 = undefined;
  }
  function markOk(el, raw, shown) {
    var s = stateOf(el);
    s.loaded = true;
    s.goodAt = Date.now();
    el.textContent = shown;
    if (raw === null || raw === undefined) el.setAttribute("data-indigo-value", "");
    else el.setAttribute("data-indigo-value", typeof raw === "object" ? JSON.stringify(raw) : String(raw));
    el.removeAttribute("data-indigo-error");
    el.classList.remove("lite-stale");
    restoreTitle(el, s);
    clearFailure(s.key);
  }
  function markBad(el, reason) {
    var s = stateOf(el);
    if (s.title0 === undefined) s.title0 = el.getAttribute("title");
    el.setAttribute("data-indigo-error", reason);
    if (!s.loaded) {
      el.textContent = "—";
      el.removeAttribute("data-indigo-value");
      el.setAttribute("title", reason);
    } else {
      el.classList.add("lite-stale");
      el.setAttribute("title", "Not current (" + reason + "). Last good value at " + hhmm(s.goodAt));
    }
    setFailure(s.key, reason);
  }
  function markTrouble(el, raw, shown, reason) {
    // The device answered but reports trouble: show the value it carries, not as current.
    var s = stateOf(el);
    if (s.title0 === undefined) s.title0 = el.getAttribute("title");
    s.loaded = true;
    el.textContent = shown;
    if (raw === null || raw === undefined) el.setAttribute("data-indigo-value", "");
    else el.setAttribute("data-indigo-value", typeof raw === "object" ? JSON.stringify(raw) : String(raw));
    el.classList.add("lite-stale");
    el.setAttribute("data-indigo-error", reason);
    el.setAttribute("title", "Not current (" + reason + "). Value is the last one the device reported.");
    setFailure(s.key, reason);
  }
  function show(v) {
    if (v === null || v === undefined) return "—";
    return typeof v === "object" ? JSON.stringify(v) : String(v);
  }
  // Display text for a state or variable. Rules: ui text wins; a JSON boolean
  // shows on/off; data-indigo-format="number" shows just the number.
  function plainText(raw, ui) {
    if (typeof ui === "string" && ui !== "") return ui;
    if (typeof raw === "boolean") return raw ? "on" : "off";
    return show(raw);
  }
  function displayText(el, raw, ui) {
    if (el.getAttribute("data-indigo-format") === "number") {
      if (typeof raw === "number" && isFinite(raw)) return String(raw);
      if (typeof raw === "string") {
        var m = /^\s*-?\d+(\.\d+)?/.exec(raw);
        if (m) return m[0].trim();
      }
    }
    return plainText(raw, ui);
  }
  function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

  var devices = {};    // id -> { id, marks: [{el,key}], seq }
  var variables = {};  // id -> { id, els: [el], seq }

  function readDevice(d) {
    var seq = ++d.seq;
    return api("GET", "/v2/api/indigo.devices/" + d.id).then(function (dev) {
      if (seq !== d.seq) return;
      var states = dev && typeof dev === "object" ? dev.states : null;
      var trouble = "";
      if (dev && typeof dev.errorState === "string" && dev.errorState !== "") trouble = "device " + d.id + " reports: " + dev.errorState;
      else if (dev && dev.enabled === false) trouble = "device " + d.id + " is disabled";
      d.marks.forEach(function (m) {
        if (!states || typeof states !== "object") { markBad(m.el, "device " + d.id + " returned no states"); return; }
        if (!has(states, m.key)) { markBad(m.el, "device " + d.id + " has no state '" + m.key + "'"); return; }
        var raw = states[m.key], ui = states[m.key + ".ui"];
        var shown = displayText(m.el, raw, ui);
        if (trouble) markTrouble(m.el, raw, shown, trouble);
        else markOk(m.el, raw, shown);
      });
    }, function (err) {
      if (seq !== d.seq) return;
      var reason = /^HTTP 404/.test(err.message) ? "device " + d.id + " not found" : err.message;
      d.marks.forEach(function (m) { markBad(m.el, reason); });
    });
  }
  function readVariable(v) {
    var seq = ++v.seq;
    return api("GET", "/v2/api/indigo.variables/" + v.id).then(function (obj) {
      if (seq !== v.seq) return;
      if (!obj || typeof obj !== "object" || !has(obj, "value")) {
        v.els.forEach(function (el) { markBad(el, "variable " + v.id + " returned no value"); });
        return;
      }
      v.els.forEach(function (el) { markOk(el, obj.value, displayText(el, obj.value)); });
    }, function (err) {
      if (seq !== v.seq) return;
      var reason = /^HTTP 404/.test(err.message) ? "variable " + v.id + " not found" : err.message;
      v.els.forEach(function (el) { markBad(el, reason); });
    });
  }
  function refreshStates() {
    Object.keys(devices).forEach(function (id) { readDevice(devices[id]); });
    Object.keys(variables).forEach(function (id) { readVariable(variables[id]); });
  }

  function collectText() {
    var marks = 0;
    var nodes = document.querySelectorAll("[data-indigo-state]");
    Array.prototype.forEach.call(nodes, function (el) {
      if (++marks > MAX_MARKS) { markBad(el, TOO_MANY); return; }
      var spec = el.getAttribute("data-indigo-state") || "";
      var i = spec.indexOf(":");
      var id = i > 0 ? spec.slice(0, i).trim() : "";
      var key = i > 0 ? spec.slice(i + 1).trim() : "";
      if (!/^\d+$/.test(id) || !key) { markBad(el, "bad data-indigo-state '" + spec + "'"); return; }
      var d = devices[id] || (devices[id] = { id: id, marks: [], seq: 0 });
      d.marks.push({ el: el, key: key });
    });
    nodes = document.querySelectorAll("[data-indigo-variable]");
    Array.prototype.forEach.call(nodes, function (el) {
      if (++marks > MAX_MARKS) { markBad(el, TOO_MANY); return; }
      var id = (el.getAttribute("data-indigo-variable") || "").trim();
      if (!/^\d+$/.test(id)) { markBad(el, "bad data-indigo-variable '" + id + "'"); return; }
      var v = variables[id] || (variables[id] = { id: id, els: [], seq: 0 });
      v.els.push(el);
    });
  }

  // ---- action buttons ---------------------------------------------------
  var buttonsWired = 0;
  function disableButton(btn, s, reason) {
    btn.disabled = true;
    btn.setAttribute("data-indigo-error", reason);
    btn.setAttribute("title", reason);
    setFailure(s.key, reason);
  }
  function wireAction(btn) {
    var s = stateOf(btn);
    if (framed) { disableButton(btn, s, FRAMED_MSG); return; }
    if (++buttonsWired > MAX_BUTTONS) { disableButton(btn, s, TOO_MANY); return; }
    var verb = btn.getAttribute("data-indigo-action");
    var id = (btn.getAttribute("data-device") || "").trim();
    if (!has(COMMANDS, verb) || !/^\d+$/.test(id)) {
      btn.setAttribute("data-indigo-error", "bad action mark");
      btn.setAttribute("title", "bad action mark");
      btn.disabled = true;
      setFailure(s.key, "bad action mark (" + verb + " / " + id + ")");
      return;
    }
    btn.addEventListener("click", function () {
      if (btn.disabled) return;
      btn.setAttribute("aria-busy", "true");
      btn.disabled = true;
      btn.removeAttribute("data-indigo-error");
      btn.removeAttribute("data-indigo-sent");
      if (s.title0 !== undefined) restoreTitle(btn, s);
      clearFailure(s.key);
      api("POST", "/v2/api/command", { message: COMMANDS[verb], objectId: parseInt(id, 10) }).then(function (reply) {
        if (reply && typeof reply === "object" && (reply.error || reply.success === false)) {
          throw new Error(String(reply.error || "command refused"));
        }
        btn.setAttribute("data-indigo-sent", "1");
        if (s.sentTimer) clearTimeout(s.sentTimer);
        s.sentTimer = setTimeout(function () { btn.removeAttribute("data-indigo-sent"); }, 2000);
        refreshDevice(id);
        setTimeout(function () { refreshDevice(id); }, AFTER_COMMAND_MS);
      }).then(null, function (err) {
        s.title0 = btn.getAttribute("title");
        btn.setAttribute("data-indigo-error", err.message);
        btn.setAttribute("title", "Command failed: " + err.message);
        setFailure(s.key, "command " + verb + " on device " + id + " failed: " + err.message);
      }).then(function () {
        btn.removeAttribute("aria-busy");
        btn.disabled = false;
      });
    });
  }
  function refreshDevice(id) {
    if (devices[id]) readDevice(devices[id]);
  }

  // ---- charts -----------------------------------------------------------
  var rpcId = 0;
  var charts = [];

  function svgEl(name, attrs) {
    var e = document.createElementNS(SVGNS, name);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    return e;
  }
  function divEl(cls, text) {
    var e = document.createElement("div");
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function spanEl(cls, text) {
    var e = document.createElement("span");
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function fmtNum(v) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var a = Math.abs(v);
    return (a !== 0 && (a >= 1e6 || a < 0.01)) ? v.toExponential(2) : String(Math.round(v * 100) / 100);
  }
  function fmtVal(d, v) {
    if (v === null || v === undefined) return "—";
    return d.type === "bool" ? (v ? "on" : "off") : fmtNum(v);
  }
  function fmtTime(t, withDate) {
    var d = new Date(t * 1000);
    var tm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return withDate ? d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + tm : tm;
  }
  function numericPoints(d) {
    return d.points.filter(function (p) { return p.v !== null && p.v !== undefined; });
  }
  // Vertices [t, v] for hold-last-value drawing; nothing before the first known value.
  function seriesVerts(d, t0, t1, range) {
    var pts = numericPoints(d), bool = d.type === "bool", bw = BUCKET[range];
    var straight = !bool && bw ? 2 * bw : -1;
    var out = [], prev = null, i;
    if (d.before && d.before.v !== null && d.before.v !== undefined) {
      prev = { t: t0, v: d.before.v, isBefore: true };
      out.push([t0, prev.v]);
    }
    for (i = 0; i < pts.length; i++) {
      var p = pts[i];
      if (prev === null) out.push([p.t, p.v]);
      else if (!prev.isBefore && straight > 0 && p.t - prev.t <= straight) out.push([p.t, p.v]);
      else { out.push([p.t, prev.v]); out.push([p.t, p.v]); }
      prev = p;
    }
    if (prev !== null) out.push([t1, prev.v]);
    return out;
  }

  function chartStyle(c) {
    var cs = getComputedStyle(c.el);
    function prop(n) { return cs.getPropertyValue(n).trim(); }
    var fs = parseFloat(prop("--chart-font-size"));
    var lw = parseFloat(prop("--chart-line-width"));
    var colors = [];
    for (var i = 1; i <= 8; i++) colors.push(prop("--chart-color-" + i) || DEFAULT_COLORS[i - 1]);
    var grid = prop("--chart-grid");
    return {
      text: prop("--chart-text") || cs.color || "currentColor",
      grid: grid || prop("--chart-text") || cs.color || "currentColor",
      gridOpacity: grid ? 1 : 0.2,
      fs: fs > 0 ? fs : 12,
      lw: lw > 0 ? lw : 2,
      colors: colors
    };
  }

  function parseChart(el) {
    var s = stateOf(el);
    var c = { el: el, key: s.key, seq: 0, data: null, win: null, goodAt: 0, err: null, loading: true, lastW: 0 };
    var id = (el.getAttribute("data-device") || "").trim();
    c.columns = (el.getAttribute("data-columns") || "").split(",").map(function (x) { return x.trim(); })
      .filter(function (x) { return x; });
    c.range = (el.getAttribute("data-range") || "24h").trim();
    c.deviceId = /^\d+$/.test(id) ? parseInt(id, 10) : null;
    if (c.deviceId === null) c.cfgErr = "chart needs a numeric data-device";
    else if (!c.columns.length) c.cfgErr = "chart needs data-columns";
    else if (!has(RANGE_SECONDS, c.range)) c.cfgErr = "unknown data-range '" + c.range + "'";
    return c;
  }
  function innerHeight(el) {
    var cs = getComputedStyle(el);
    return el.clientHeight - (parseFloat(cs.paddingTop) || 0) - (parseFloat(cs.paddingBottom) || 0);
  }
  function buildChartDom(c) {
    var el = c.el;
    var h0 = innerHeight(el);
    c.explicitH = h0 >= 60;
    el.textContent = "";
    c.plot = divEl("lite-chart-plot");
    c.plot.style.position = "relative";
    c.plot.style.width = "100%";
    c.svg = svgEl("svg", { width: "100%", role: "img" });
    c.svg.style.display = "block";
    c.msg = divEl("lite-chart-msg");
    c.msg.style.position = "absolute";
    c.msg.style.left = "0";
    c.msg.style.top = "0";
    c.msg.style.right = "0";
    c.msg.style.fontSize = "0.85em";
    c.msg.style.padding = "4px 6px";
    c.msg.hidden = true;
    c.plot.appendChild(c.svg);
    c.plot.appendChild(c.msg);
    c.legend = divEl("lite-legend");
    el.appendChild(c.plot);
    el.appendChild(c.legend);
  }

  var groups = {};
  var queue = [];
  var inflight = 0;
  function pump() {
    while (inflight < MAX_INFLIGHT && queue.length) {
      inflight++;
      queue.shift()().then(function () { inflight--; pump(); });
    }
  }
  function groupFor(c) {
    var cols = c.columns.slice().sort(function (x, y) {
      x = x.toLowerCase(); y = y.toLowerCase();
      return x < y ? -1 : (x > y ? 1 : 0);
    });
    var key = c.deviceId + "|" + cols.map(function (x) { return x.toLowerCase(); }).join(",") + "|" + c.range;
    var g = groups[key];
    if (!g) g = groups[key] = { deviceId: c.deviceId, columns: cols, range: c.range, charts: [], busy: false };
    g.charts.push(c);
    c.group = g;
  }
  function queryGroup(g) {
    if (g.busy) return;
    g.busy = true;
    g.charts.forEach(function (c) { c.loading = true; });
    queue.push(function () { return runGroup(g); });
    pump();
  }
  function runGroup(g) {
    var sentAt = Math.floor(Date.now() / 1000);
    var body = {
      jsonrpc: "2.0", id: ++rpcId, method: "tools/call",
      params: {
        name: "query_sql_logger",
        arguments: { device_id: g.deviceId, columns: g.columns, time_range: g.range },
        _meta: { "lite-page": true }
      }
    };
    return api("POST", MCP_PATH, body).then(function (rpc) {
      if (!rpc || typeof rpc !== "object") throw new Error("unexpected reply");
      if (rpc.error) throw new Error(String(rpc.error.message || "request failed"));
      var res = rpc.result;
      var text = res && res.content && res.content[0] && res.content[0].text;
      if (res && res.isError) {
        var m = text || "history query failed";
        try { var j = JSON.parse(text); if (j && j.error) m = j.error; } catch (e) { /* raw text */ }
        throw new Error(String(m));
      }
      if (typeof text !== "string") throw new Error("unexpected reply (no text content)");
      var data;
      try { data = JSON.parse(text); } catch (e) { throw new Error("could not parse history reply"); }
      if (!data || !Array.isArray(data.series)) throw new Error("unexpected reply (no series)");
      g.charts.forEach(function (c) {
        c.data = data;
        c.win = { t1: sentAt, t0: sentAt - RANGE_SECONDS[g.range], range: g.range };
        c.goodAt = Date.now();
        c.err = null;
      });
    }).then(null, function (err) {
      g.charts.forEach(function (c) { c.err = err.message; });
    }).then(function () {
      g.busy = false;
      g.charts.forEach(function (c) {
        c.loading = false;
        applyChartStatus(c);
        drawChart(c);
      });
    });
  }
  function applyChartStatus(c) {
    var el = c.el;
    var model = c.data ? seriesModel(c) : [];
    var failedCols = model.filter(function (m) { return m.err; }).length;
    var warnCols = model.filter(function (m) { return !m.err && m.d.before_error; }).length;
    if (warnCols) setWarning(c.key, warnCols, "chart series have no earlier value (before_error)");
    else clearWarning(c.key);
    if (c.err) {
      el.setAttribute("data-indigo-error", c.err);
      el.classList.toggle("lite-stale", !!c.data);
      setFailure(c.key, "chart: " + c.err);
    } else if (failedCols) {
      el.setAttribute("data-indigo-error", failedCols + " series failed");
      el.classList.remove("lite-stale");
      setFailure(c.key, "chart: " + failedCols + " series failed");
    } else {
      el.removeAttribute("data-indigo-error");
      el.classList.remove("lite-stale");
      clearFailure(c.key);
    }
  }

  // per-series view model from the query result, in requested order
  function seriesModel(c) {
    var by = {};
    c.data.series.forEach(function (e) {
      if (e && typeof e.column === "string") by[e.column.toLowerCase()] = e;
    });
    return c.columns.map(function (name, i) {
      var e = by[name.toLowerCase()];
      var m = { name: (e && e.column) || name, idx: i, d: e || null, err: null };
      if (!e) m.err = "column missing from result";
      else if (e.error) m.err = String(e.error);
      else if (!Array.isArray(e.points)) m.err = "unexpected result shape (no points list)";
      m.drawable = !m.err && e.type !== "text" && (e.points.length > 0 || !!(e.before && e.before.v != null));
      return m;
    });
  }
  function range(d) {
    var vals = numericPoints(d).map(function (p) { return p.v; });
    if (d.before && d.before.v !== null && d.before.v !== undefined) vals.push(d.before.v);
    return [Math.min.apply(null, vals), Math.max.apply(null, vals)];
  }
  function effSpan(r) {
    var s = r[1] - r[0];
    return s > 0 ? s : Math.max(Math.abs(r[0]) * 0.1, 1);
  }

  // "Nice" axis: step is 1, 2, 2.5 or 5 times a power of ten; the axis is
  // extended to the enclosing multiples of the step. Ticks run top to bottom.
  function niceAxis(lo, hi) {
    if (hi === lo) { var pad = Math.max(Math.abs(lo) * 0.1, 1); lo -= pad; hi += pad; }
    // Smallest nice step that keeps the axis at 6 gridlines or fewer.
    var mag = Math.pow(10, Math.floor(Math.log((hi - lo) / 10) / Math.LN10));
    var mults = [1, 2, 2.5, 5], step = mag, nlo = lo, nhi = hi, i, tries;
    for (tries = 0; tries < 40; tries++) {
      step = mag * Math.pow(10, Math.floor(tries / 4)) * mults[tries % 4];
      nlo = Math.floor(lo / step + 1e-9) * step;
      nhi = Math.ceil(hi / step - 1e-9) * step;
      if (Math.round((nhi - nlo) / step) + 1 <= 6) break;
    }
    var dec = 0;
    while (dec < 8 && Math.abs(step * Math.pow(10, dec) - Math.round(step * Math.pow(10, dec))) > 1e-7) dec++;
    var count = Math.round((nhi - nlo) / step), ticks = [];
    for (i = count; i >= 0; i--) ticks.push(nlo + i * step);
    return { lo: nlo, hi: nhi, ticks: ticks, labels: ticks.map(function (t) { return t.toFixed(dec); }) };
  }

  function needsSeparateScales(model) {
    var rs = model.filter(function (m) { return m.drawable && m.d.type !== "bool"; })
      .map(function (m) { return range(m.d); });
    if (rs.length < 2) return false;
    var lo = Math.min.apply(null, rs.map(function (r) { return r[0]; }));
    var hi = Math.max.apply(null, rs.map(function (r) { return r[1]; }));
    return (hi - lo) > 4 * Math.min.apply(null, rs.map(effSpan));
  }

  function drawChart(c) {
    var st = chartStyle(c);
    var svg = c.svg;
    svg.textContent = "";
    c.legend.textContent = "";
    var messages = [];
    if (c.cfgErr) messages.push(c.cfgErr);
    else if (c.err) {
      var when = c.data ? " Showing data from " + hhmm(c.goodAt) + "." : "";
      messages.push((c.data ? "Not updated: " : "Could not load history: ") + c.err + "." + when);
    } else if (c.loading && !c.data) messages.push("Loading…");

    var model = c.data ? seriesModel(c) : [];
    var W = Math.max(240, c.plot.clientWidth || c.el.clientWidth || 300);
    var fs = st.fs;
    var legendH = 0;
    c.separate = needsSeparateScales(model);
    renderLegend(c, model, st);
    legendH = c.legend.offsetHeight;
    var H = c.explicitH ? Math.max(120, innerHeight(c.el) - legendH) : 180;
    c.plot.style.height = H + "px";
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("height", H);
    svg.setAttribute("font-size", fs);
    svg.setAttribute("fill", st.text);

    var drawn = model.filter(function (m) { return m.drawable; });
    if (c.data && !drawn.length && !c.err) {
      messages.push(model.some(function (m) { return !m.err; }) ? "No history in this range." : "Every series failed.");
    }
    if (drawn.length && c.win) drawSeries(c, st, drawn, W, H);

    c.msg.hidden = !messages.length;
    c.msg.textContent = messages.join(" ");
    if (c.err) c.msg.setAttribute("data-indigo-error", c.err); else c.msg.removeAttribute("data-indigo-error");
  }

  function drawSeries(c, st, drawn, W, H) {
    var svg = c.svg, fs = st.fs;
    var t1 = c.win.t1, t0 = c.win.t0, span = t1 - t0;
    var bools = drawn.filter(function (m) { return m.d.type === "bool"; });
    var nums = drawn.filter(function (m) { return m.d.type !== "bool"; });
    var bandH = Math.round(fs + 4), bandGap = 4;
    var boolH = bools.length ? bools.length * (bandH + bandGap) : 0;
    var padT = fs, padB = fs * 2 + 2;
    var ih = H - padT - padB - boolH;
    if (ih < 24) ih = 24;

    // shared vs per-series scale
    var ranges = nums.map(function (m) { return range(m.d); });
    var shared = !c.separate;
    var sharedR = null;
    if (nums.length && shared) {
      sharedR = [Math.min.apply(null, ranges.map(function (r) { return r[0]; })),
                 Math.max.apply(null, ranges.map(function (r) { return r[1]; }))];
      var axis = niceAxis(sharedR[0], sharedR[1]);
      sharedR = [axis.lo, axis.hi];
    }
    var padL = 6;
    if (sharedR) {
      var maxLen = Math.max.apply(null, axis.labels.map(function (t) { return t.length; }));
      padL = Math.ceil(maxLen * fs * 0.6) + 8;
    }
    var padR = 8, iw = W - padL - padR;
    function X(t) { return padL + (Math.min(Math.max(t, t0), t1) - t0) / span * iw; }

    // grid and y labels
    var gridLines = [];
    if (sharedR) {
      axis.ticks.forEach(function (t, k) {
        gridLines.push({ y: padT + ih * (sharedR[1] - t) / (sharedR[1] - sharedR[0]), label: axis.labels[k] });
      });
    } else {
      for (var g = 0; g <= 4; g++) gridLines.push({ y: padT + ih * g / 4, label: null });
    }
    gridLines.forEach(function (gl) {
      svg.appendChild(svgEl("line", { x1: padL, x2: W - padR, y1: gl.y, y2: gl.y, stroke: st.grid, "stroke-opacity": st.gridOpacity, "stroke-width": 1 }));
      if (gl.label !== null) {
        var yl = svgEl("text", { x: padL - 4, y: gl.y + fs * 0.35, "text-anchor": "end" });
        yl.textContent = gl.label;
        svg.appendChild(yl);
      }
    });
    // time axis labels at the bottom
    var withDate = span > 86400;
    var nSeg = W < 520 ? (withDate ? 1 : 2) : 3;
    for (var n = 0; n <= nSeg; n++) {
      var tt = t0 + span * n / nSeg;
      var anchor = n === 0 ? "start" : (n === nSeg ? "end" : "middle");
      var xl = svgEl("text", { x: X(tt), y: H - 3, "text-anchor": anchor });
      xl.textContent = fmtTime(tt, withDate);
      svg.appendChild(xl);
    }

    function pathFor(verts, yOf) {
      var d = "";
      verts.forEach(function (p, j) { d += (j === 0 ? "M" : "L") + X(p[0]).toFixed(1) + " " + yOf(p[1]).toFixed(1); });
      if (verts.length === 1) d += "h0.1";
      return d;
    }
    nums.forEach(function (m, j) {
      var r = shared ? sharedR : ranges[j];
      if (r[1] === r[0]) { var pd = Math.max(Math.abs(r[0]) * 0.1, 1); r = [r[0] - pd, r[1] + pd]; }
      var yOf = function (v) { return padT + ih * (1 - (v - r[0]) / (r[1] - r[0])); };
      var verts = seriesVerts(m.d, t0, t1, c.range);
      svg.appendChild(svgEl("path", {
        d: pathFor(verts, yOf), fill: "none", stroke: st.colors[m.idx % 8], "stroke-width": st.lw,
        "stroke-linejoin": "round", "stroke-linecap": "round"
      }));
    });
    // boolean step bands sit under the plot area
    bools.forEach(function (m, j) {
      var top = padT + ih + 6 + j * (bandH + bandGap);
      var yOf = function (v) { return top + (v ? 1 : bandH - 1); };
      var verts = seriesVerts(m.d, t0, t1, c.range);
      var col = st.colors[m.idx % 8];
      if (verts.length) {
        var line = pathFor(verts, yOf);
        var first = verts[0], last = verts[verts.length - 1];
        svg.appendChild(svgEl("path", {
          d: line + "L" + X(last[0]).toFixed(1) + " " + (top + bandH) + "L" + X(first[0]).toFixed(1) + " " + (top + bandH) + "Z",
          fill: col, "fill-opacity": 0.18, stroke: "none"
        }));
        svg.appendChild(svgEl("path", { d: line, fill: "none", stroke: col, "stroke-width": st.lw, "stroke-linejoin": "round" }));
      }
    });
  }

  function renderLegend(c, model, st) {
    var box = c.legend;
    model.forEach(function (m) {
      var item = divEl("lite-legend-item");
      var sw = spanEl("lite-legend-swatch");
      sw.style.display = "inline-block";
      sw.style.width = "10px";
      sw.style.height = "10px";
      sw.style.borderRadius = "2px";
      sw.style.marginRight = "5px";
      sw.style.background = st.colors[m.idx % 8];
      item.appendChild(sw);
      item.appendChild(spanEl("lite-legend-name", m.name));
      var d = m.d, txt;
      if (m.err) {
        txt = " — error: " + m.err;
        item.setAttribute("data-indigo-error", m.err);
        warnOnce("chart series " + m.name + ": " + m.err);
      } else if (d.type === "text") {
        txt = " " + (d.current == null ? "—" : String(d.current));
      } else if (!d.points.length) {
        txt = d.before && d.before.v != null
          ? " " + fmtVal(d, d.before.v) + " (unchanged since " + fmtTime(d.before.t, true) + ")"
          : " no data in this range";
      } else {
        txt = " " + fmtVal(d, d.current != null ? d.current : d.points[d.points.length - 1].v);
      }
      if (!m.err && d.before_error) {
        item.setAttribute("data-indigo-warning", d.before_error);
        txt += " (earlier value unavailable: " + d.before_error + ")";
      }
      if (!m.err && c.separate && m.drawable && d.type !== "bool" && d.type !== "text") {
        txt += " [own scale " + fmtNum(d.min) + "–" + fmtNum(d.max) + "]";
      }
      item.appendChild(spanEl("lite-legend-value", txt));
      box.appendChild(item);
    });
    if (c.separate) {
      var note = divEl("lite-legend-item lite-legend-note", "Series use different scales and are not comparable by height.");
      box.appendChild(note);
    }
  }

  function startCharts() {
    var nodes = document.querySelectorAll("[data-indigo-chart]");
    var wired = 0;
    Array.prototype.forEach.call(nodes, function (el) {
      if (++wired > MAX_CHARTS) {
        el.setAttribute("data-indigo-error", TOO_MANY);
        setFailure(stateOf(el).key, TOO_MANY);
        return;
      }
      var c = parseChart(el);
      buildChartDom(c);
      charts.push(c);
      if (c.cfgErr) { applyCfgError(c); drawChart(c); return; }
      groupFor(c);
      drawChart(c);
      var ro = new ResizeObserver(function () {
        var w = c.plot.clientWidth;
        if (w !== c.lastW) { c.lastW = w; drawChart(c); }
      });
      ro.observe(el);
    });
    Object.keys(groups).forEach(function (k) { queryGroup(groups[k]); });
  }
  function applyCfgError(c) {
    c.el.setAttribute("data-indigo-error", c.cfgErr);
    setFailure(c.key, "chart: " + c.cfgErr);
  }
  function refreshCharts() {
    Object.keys(groups).forEach(function (k) { queryGroup(groups[k]); });
  }

  // ---- default styling (classes only, zero specificity so page CSS wins) --
  function injectStyle() {
    var st = document.createElement("style");
    st.textContent =
      ":where(.lite-stale){opacity:.55;text-decoration:underline dotted}" +
      ":where(.lite-legend){display:flex;flex-wrap:wrap;gap:2px 14px;font-size:.85em;margin-top:4px}" +
      ":where(.lite-legend-item){white-space:normal}" +
      ":where([data-indigo-error].lite-legend-item,.lite-chart-msg[data-indigo-error]){color:#d33}" +
      ":where(button[data-indigo-error]){outline:2px solid #d33}";
    document.head.appendChild(st);
  }

  // ---- page-to-page links: carry a URL-supplied key to same-folder pages ----
  // The only navigation this runtime may cause. The target is built from the
  // href attribute alone, and only when it starts with the pages folder.
  if (keyFromUrl) {
    document.addEventListener("click", function (ev) {
      if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      var a = ev.target && ev.target.closest ? ev.target.closest("a") : null;
      if (!a) return;
      var href = a.getAttribute("href");
      if (typeof href !== "string" || href.indexOf("/static/pages/") !== 0) return;
      var h = href.indexOf("#");
      var path = h < 0 ? href : href.slice(0, h);
      var frag = h < 0 ? "" : href.slice(h);
      if (path.indexOf("api-key=") >= 0) return;
      ev.preventDefault();
      window.location.assign(path + (path.indexOf("?") < 0 ? "?" : "&") + "api-key=" + encodeURIComponent(apiKey) + frag);
    });
  }

  // ---- start ------------------------------------------------------------
  function visible() { return document.visibilityState === "visible"; }

  injectStyle();
  collectText();
  Array.prototype.forEach.call(document.querySelectorAll("[data-indigo-action]"), wireAction);
  startCharts();
  refreshStates();

  setInterval(function () { if (visible()) refreshStates(); }, REFRESH_MS);
  setInterval(function () { if (visible()) refreshCharts(); }, CHART_REFRESH_MS);
  document.addEventListener("visibilitychange", function () {
    if (visible()) { refreshStates(); refreshCharts(); }
  });
})();
