"""Tests for the SQL Logger history tools and the trimmed HistoryDB.

The SQLite path is exercised against a real temp-file database — the
strict column allowlist, bucketing, and read-only PRAGMA are asserted
on actual sqlite3 behaviour, not mocks. The PG path is only tested at
the env-construction level (no live psql in CI).
"""

import os
import sqlite3
import time
from unittest.mock import MagicMock, patch

import pytest

from history_db import HistoryDB
from tools.history import (
    _list_columns_handler,
    _query_sql_logger_handler,
)


# ----- fixtures ----------------------------------------------------------


@pytest.fixture
def sqlite_db(tmp_path):
    """Real SQL-Logger-shaped SQLite DB with one device table."""
    path = str(tmp_path / "indigo_history.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE device_history_42 ("
        "id INTEGER PRIMARY KEY, ts TIMESTAMP, "
        "onOffState BOOLEAN, brightness INTEGER, sensorValue REAL, "
        "operationState TEXT)"
    )
    # Anchor mid-bucket for the largest bucket size (30d → 10800s) so all
    # five rows always share one bucket — wall-clock `now` straddles a
    # bucket boundary ~22% of the time, which made the latest-per-bucket
    # test flaky. Nudged forward a bucket when the anchor would push the
    # newest rows outside the 1h raw window.
    now = (int(time.time()) // 10800) * 10800 + 5400
    if now < time.time() - 1200:
        now += 10800
    states = ["Ready", "Run", "Run", "Finished", "Idle"]
    rows = [
        (i, _ts(now - 600 * i), i % 2 == 0, 10 * i, 20.5 + i, states[i])
        for i in range(5)
    ]
    conn.executemany(
        "INSERT INTO device_history_42 VALUES (?, ?, ?, ?, ?, ?)", rows
    )
    conn.commit()
    conn.close()
    return path


def _ts(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(
        epoch, datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")


def _db(sqlite_path):
    return HistoryDB(db_type="sqlite", logger=MagicMock(), sqlite_path=sqlite_path)


def _provider(db):
    return lambda: db


# ----- HistoryDB against real SQLite -------------------------------------


def test_get_columns_excludes_id_ts(sqlite_db):
    cols = _db(sqlite_db).get_columns(42)
    names = {c["name"] for c in cols}
    assert names == {"onOffState", "brightness", "sensorValue", "operationState"}


def test_query_history_case_folds_column(sqlite_db):
    result = _db(sqlite_db).query_history(42, "sensorvalue", "1h")
    assert result["type"] == "float"
    assert result["points"]
    assert result["current"] is not None


def test_query_history_unknown_column_raises_with_available(sqlite_db):
    with pytest.raises(ValueError, match="available: .*brightness"):
        _db(sqlite_db).query_history(42, 'evil"; DROP TABLE x;--', "1h")


def test_query_history_missing_table_raises(sqlite_db):
    with pytest.raises(ValueError, match="no SQL Logger history for device 999"):
        _db(sqlite_db).query_history(999, "brightness", "1h")


def test_query_history_bool_column_maps_to_floats(sqlite_db):
    result = _db(sqlite_db).query_history(42, "onOffState", "1h")
    assert result["type"] == "bool"
    assert set(p["v"] for p in result["points"]) <= {0.0, 1.0}


def test_query_history_bucketed_numeric(sqlite_db):
    result = _db(sqlite_db).query_history(42, "brightness", "24h")
    assert result["points"]
    assert result["min"] is not None and result["max"] is not None


def test_sqlite_is_read_only(sqlite_db):
    db = _db(sqlite_db)
    with pytest.raises(Exception):
        db._execute_sqlite("INSERT INTO device_history_42 (id) VALUES (99)")


def test_get_device_tables(sqlite_db):
    assert _db(sqlite_db).get_device_tables() == [42]


# ----- text columns: latest-per-bucket, never AVG (issue #49) -------------


def test_query_history_text_raw_returns_strings(sqlite_db):
    result = _db(sqlite_db).query_history(42, "operationState", "1h")
    assert result["type"] == "text"
    assert [p["v"] for p in result["points"]] == [
        "Idle", "Finished", "Run", "Run", "Ready"]
    assert result["min"] is None and result["max"] is None
    assert result["current"] == "Ready"


def test_query_history_text_bucketed_latest_per_bucket(sqlite_db):
    # 30d → 3h buckets: the fixture anchors all five rows into ONE bucket,
    # and the latest row ("Ready") must win over the earliest ("Idle") —
    # a MIN-vs-MAX regression flips this to "Idle".
    result = _db(sqlite_db).query_history(42, "operationState", "30d")
    assert result["type"] == "text"
    assert len(result["points"]) == 1
    assert result["points"][0]["v"] == "Ready"
    assert result["current"] == "Ready"


def _capture_pg_sql(db, *responses):
    """Run a query_history against canned psql stdout, returning the SQL
    strings handed to psql (the value after each -c)."""
    seen = []
    canned = list(responses) + [""]  # trailing: the `before` lookup (no earlier row)

    def fake_run(cmd, capture_output, text, timeout, env):
        seen.append(cmd[cmd.index("-c") + 1])
        return type("R", (), {"returncode": 0,
                              "stdout": canned.pop(0), "stderr": ""})()

    return seen, patch("history_db.subprocess.run", side_effect=fake_run)


def _window_sql(seen):
    """The window query (``ts >= ...``), picked by content, not position."""
    hits = [q for q in seen if "ts >= '" in q]
    assert len(hits) == 1, seen
    return hits[0]


def test_pg_text_column_uses_distinct_on_not_avg():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "operationState\ttext\n",              # get_columns
        "1753100000\tRun\n1753100300\tReady\n",  # bucketed text rows
    )
    with patcher:
        result = db.query_history(42, "operationstate", "24h")
    query_sql = _window_sql(seen)
    assert "AVG(" not in query_sql
    assert "DISTINCT ON (bucket)" in query_sql
    assert 'ORDER BY bucket, ts DESC' in query_sql
    assert [p["v"] for p in result["points"]] == ["Run", "Ready"]
    assert result["min"] is None and result["max"] is None
    assert result["current"] == "Ready"


def test_pg_numeric_still_uses_avg():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "programProgress\tinteger\n",
        "1753100000\t40\n1753100300\t60\n",
    )
    with patcher:
        result = db.query_history(42, "programprogress", "24h")
    assert "AVG(" in _window_sql(seen)
    assert [p["v"] for p in result["points"]] == [40.0, 60.0]


# ----- naive-local ts: AT TIME ZONE + local window (issue #48) ------------


def test_pg_epoch_extraction_interprets_ts_as_local():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "onOffState\tboolean\n",
        "1753100000\tt\n",
    )
    with patcher:
        db.query_history(42, "onoffstate", "1h")
    assert "EXTRACT(EPOCH FROM (ts AT TIME ZONE 'Europe/London'))" in _window_sql(seen)
    assert "EXTRACT(EPOCH FROM ts)" not in _window_sql(seen)


def test_pg_bucketed_epoch_extraction_interprets_ts_as_local():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "sensorValue\tdouble precision\n",
        "1753100000\t20.5\n",
    )
    with patcher:
        db.query_history(42, "sensorvalue", "24h")
    assert "EXTRACT(EPOCH FROM (ts AT TIME ZONE 'Europe/London'))" in _window_sql(seen)


def test_pg_window_start_is_local_wall_time():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "onOffState\tboolean\n",
        "1753100000\tt\n",
    )
    with patcher:
        db.query_history(42, "onoffstate", "1h")
    # WHERE ts >= '<start>' must be ~1h before *local* now, not UTC now.
    start_str = _window_sql(seen).split("ts >= '")[1].split("'")[0]
    start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
    expected = datetime.now(ZoneInfo("Europe/London")).replace(tzinfo=None) - timedelta(hours=1)
    assert abs((start - expected).total_seconds()) < 30


def test_pg_custom_timezone_reaches_sql_and_window():
    # Asia/Tokyo: UTC+9 year-round, no DST — unlike Europe/London this
    # assertion can never go season-blind (London == UTC all winter, so
    # a regression to UTC would pass a London-based test half the year).
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    db = HistoryDB(db_type="postgresql", logger=MagicMock(),
                   pg_timezone="Asia/Tokyo")
    seen, patcher = _capture_pg_sql(
        db,
        "onOffState\tboolean\n",
        "1753100000\tt\n",
    )
    with patcher:
        db.query_history(42, "onoffstate", "1h")
    assert "AT TIME ZONE 'Asia/Tokyo'" in _window_sql(seen)
    start_str = _window_sql(seen).split("ts >= '")[1].split("'")[0]
    start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
    expected = datetime.now(
        ZoneInfo("Asia/Tokyo")).replace(tzinfo=None) - timedelta(hours=1)
    assert abs((start - expected).total_seconds()) < 30


def test_pg_text_raw_path_keeps_strings():
    # 1h + text: the only _pg_epoch() call site the bucketed tests miss.
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "operationState\ttext\n",
        "1753100000\tRun\n1753100600\tReady\n",
    )
    with patcher:
        result = db.query_history(42, "operationstate", "1h")
    assert "AVG(" not in _window_sql(seen)
    assert "AT TIME ZONE 'Europe/London'" in _window_sql(seen)
    assert [p["v"] for p in result["points"]] == ["Run", "Ready"]
    assert result["current"] == "Ready"


def test_pg_text_empty_string_is_a_real_value():
    # '' means "state cleared" — the WHERE clause excludes NULL, so an
    # empty psql field in the text path is a genuine value, and psql's
    # trailing "epoch\t" row must survive stdout parsing.
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db,
        "operationState\ttext\n",
        "1753100000\tRun\n1753100300\t\n",
    )
    with patcher:
        result = db.query_history(42, "operationstate", "24h")
    assert [p["v"] for p in result["points"]] == ["Run", ""]
    assert result["current"] == ""


def test_pg_timezone_pref_flows_through_and_validates():
    with patch.object(HistoryDB, "test_connection", return_value=True):
        db = HistoryDB.from_prefs(
            {"dbType": "postgresql", "pgTimezone": "America/New_York"},
            MagicMock())
    assert db.pg_timezone == "America/New_York"

    logger = MagicMock()
    db = HistoryDB(db_type="postgresql", logger=logger,
                   pg_timezone="Narnia/Lantern")
    assert db.pg_timezone == "Europe/London"
    warnings = " ".join(str(c) for c in logger.warning.call_args_list)
    assert "Narnia/Lantern" in warnings

    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    assert db.pg_timezone == "Europe/London"

    db = HistoryDB(db_type="postgresql", logger=MagicMock(),
                   pg_timezone="   ")
    assert db.pg_timezone == "Europe/London"


# ----- PG env hardening ---------------------------------------------------


def test_pg_env_sets_read_only_and_password():
    db = HistoryDB(db_type="postgresql", logger=MagicMock(), pg_password="pw")
    captured = {}

    def fake_run(cmd, capture_output, text, timeout, env):
        captured["env"] = env
        return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()

    with patch("history_db.subprocess.run", side_effect=fake_run):
        db._execute_pg("SELECT 1")
    assert captured["env"]["PGOPTIONS"] == "-c default_transaction_read_only=on"
    assert captured["env"]["PGPASSWORD"] == "pw"


# ----- tool handlers ------------------------------------------------------


def test_tool_query_happy_path(sqlite_db):
    result = _query_sql_logger_handler(
        {"device_id": 42, "column": "brightness", "time_range": "1h"},
        _provider(_db(sqlite_db)),
    )
    assert result["points"]


def test_tool_query_defaults_time_range(sqlite_db):
    result = _query_sql_logger_handler(
        {"device_id": 42, "column": "brightness"}, _provider(_db(sqlite_db))
    )
    assert "points" in result


def test_tool_query_rejects_bad_time_range(sqlite_db):
    with pytest.raises(ValueError, match="time_range"):
        _query_sql_logger_handler(
            {"device_id": 42, "column": "brightness", "time_range": "99d"},
            _provider(_db(sqlite_db)),
        )


def test_tool_query_rejects_non_string_column():
    with pytest.raises(ValueError, match="column"):
        _query_sql_logger_handler(
            {"device_id": 42, "column": 7}, _provider(None)
        )


def test_tool_query_unconfigured_friendly_error():
    with pytest.raises(ValueError, match="not configured"):
        _query_sql_logger_handler(
            {"device_id": 42, "column": "brightness"}, lambda: None
        )


def test_tool_query_db_failure_becomes_value_error(sqlite_db):
    db = _db(sqlite_db)
    db.query_history = MagicMock(side_effect=RuntimeError("psql exploded"))
    with pytest.raises(ValueError, match="SQL Logger query failed"):
        _query_sql_logger_handler(
            {"device_id": 42, "column": "brightness"}, _provider(db)
        )


def test_tool_list_columns(sqlite_db):
    result = _list_columns_handler({"device_id": 42}, _provider(_db(sqlite_db)))
    assert result["device_id"] == 42
    assert {"name": "brightness", "type": "int"} in result["columns"]


def test_tool_list_columns_missing_table(sqlite_db):
    with pytest.raises(ValueError, match="999"):
        _list_columns_handler({"device_id": 999}, _provider(_db(sqlite_db)))


def test_register_all_registers_history_tools(mock_indigo):
    from tool_registry import register_all

    handler = MagicMock()
    register_all(handler, indigo_module=mock_indigo)
    names = [
        (call.kwargs.get("name") or (call.args[0] if call.args else None))
        for call in handler.register_tool.call_args_list
    ]
    assert "query_sql_logger" in names
    assert "list_sql_logger_columns" in names


# ----- review-driven coverage (from_prefs, PG parsing, hints order) ------


def test_from_prefs_none_and_blank_sqlite():
    assert HistoryDB.from_prefs({"dbType": "none"}, MagicMock()) is None
    logger = MagicMock()
    assert HistoryDB.from_prefs(
        {"dbType": "sqlite", "sqlitePath": " "}, logger) is None
    assert logger.warning.called


def test_from_prefs_sqlite_ready(sqlite_db):
    logger = MagicMock()
    db = HistoryDB.from_prefs(
        {"dbType": "sqlite", "sqlitePath": sqlite_db}, logger)
    assert db is not None and db.db_type == "sqlite"
    assert any("SQL Logger ready" in str(c) for c in logger.info.call_args_list)


def test_from_prefs_bad_pg_port_returns_none_logs_error():
    logger = MagicMock()
    db = HistoryDB.from_prefs(
        {"dbType": "postgresql", "pgPort": "not-a-port"}, logger)
    assert db is None
    assert logger.error.called


def test_from_prefs_failed_connection_keeps_instance(tmp_path):
    logger = MagicMock()
    db = HistoryDB.from_prefs(
        {"dbType": "sqlite", "sqlitePath": str(tmp_path / "missing.sqlite")},
        logger)
    assert db is not None
    assert logger.warning.called


def test_sqlite_wrong_path_does_not_create_file(tmp_path):
    path = tmp_path / "typo.sqlite"
    db = HistoryDB(db_type="sqlite", logger=MagicMock(), sqlite_path=str(path))
    assert db.test_connection() is False
    assert not path.exists()


def test_get_columns_connection_failure_propagates(tmp_path):
    db = HistoryDB(db_type="sqlite", logger=MagicMock(),
                   sqlite_path=str(tmp_path / "missing.sqlite"))
    with pytest.raises(Exception):
        db.get_columns(42)
    with pytest.raises(ValueError, match="SQL Logger query failed"):
        _list_columns_handler({"device_id": 42}, _provider(db))


def test_pg_stdout_parsing_through_query_history():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    responses = [
        "onOffState\tboolean\nsensorValue\tdouble precision\n",  # get_columns
        "1753100000\tt\n1753100600\tf\n1753101200\t\n",           # raw rows
        "",                                                       # before
    ]

    def fake_run(cmd, capture_output, text, timeout, env):
        return type("R", (), {"returncode": 0,
                              "stdout": responses.pop(0), "stderr": ""})()

    with patch("history_db.subprocess.run", side_effect=fake_run):
        result = db.query_history(42, "onoffstate", "1h")
    assert result["type"] == "bool"
    assert [p["v"] for p in result["points"]] == [1.0, 0.0]


def test_pg_error_hints_order():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    assert "database doesn't exist" in db._diagnose_pg_error(
        'FATAL: database "typo" does not exist')
    assert "role (user)" in db._diagnose_pg_error(
        'FATAL: role "Simon" does not exist')


# ----- `before` (value in force at window start) and `columns` -------------


@pytest.fixture
def sparse_db(tmp_path):
    """Device 7: SQL Logger writes only on change, so `setpoint` is sparse
    (one row before the 24h window, none inside) and `flat` has a row
    before the window and none after; `fresh` has no row before it."""
    path = str(tmp_path / "sparse.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE device_history_7 (id INTEGER PRIMARY KEY, ts TIMESTAMP, "
        "sensorValue REAL, setpoint REAL, mode TEXT, onOff BOOLEAN, fresh REAL)"
    )
    now = int(time.time())
    rows = [
        # before the 24h window: setpoint=19, mode='auto', onOff=1
        (1, _ts(now - 3 * 86400), 18.0, 19.0, "auto", 1, None),
        (2, _ts(now - 2 * 86400), 18.5, None, None, None, None),  # NULLs skipped
        # inside the 1h..24h windows: only sensorValue and fresh change
        (3, _ts(now - 1800), 20.0, None, None, None, 5.0),
        (4, _ts(now - 600), 21.25, None, None, None, 6.0),
    ]
    conn.executemany("INSERT INTO device_history_7 VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return path


def test_before_numeric_present_with_correct_value(sparse_db):
    r = _db(sparse_db).query_history(7, "sensorValue", "24h")
    # latest row strictly before the 24h window is the now-2d one
    assert r["before"]["v"] == 18.5
    assert abs(r["before"]["t"] - (time.time() - 2 * 86400)) < 5
    assert [p["v"] for p in r["points"]] != []


def test_before_null_when_no_earlier_row(sparse_db):
    r = _db(sparse_db).query_history(7, "fresh", "24h")
    assert r["before"] is None
    assert "before_error" not in r


def test_before_on_empty_window_sets_current_and_keeps_min_max_null(sparse_db):
    r = _db(sparse_db).query_history(7, "setpoint", "24h")
    assert r["points"] == []
    assert r["before"]["v"] == 19.0
    assert r["current"] is None  # current is only ever a value from inside the window
    assert r["min"] is None and r["max"] is None


def test_empty_window_without_earlier_row_is_all_null(sparse_db):
    # a column with no rows at all: no points, no before, no current
    conn = sqlite3.connect(sparse_db)
    conn.execute("ALTER TABLE device_history_7 ADD COLUMN never REAL")
    conn.commit()
    conn.close()
    r = _db(sparse_db).query_history(7, "never", "24h")
    assert r["points"] == [] and r["before"] is None and r["current"] is None


def test_before_bool_and_text_conversion(sparse_db):
    db = _db(sparse_db)
    assert db.query_history(7, "onOff", "24h")["before"]["v"] == 1.0
    assert db.query_history(7, "mode", "24h")["before"]["v"] == "auto"
    # `before` is not an in-window value, so it never becomes `current`
    assert db.query_history(7, "mode", "24h")["current"] is None


def test_before_is_strictly_before_window_start(sparse_db):
    # rows at now-1800 and now-600 are inside the 1h window, so `before`
    # is the newest row older than that: the now-2d one.
    r = _db(sparse_db).query_history(7, "sensorValue", "1h")
    assert r["before"]["v"] == 18.5
    assert [p["v"] for p in r["points"]] == [20.0, 21.25]


def test_before_lookup_failure_reports_before_error_keeps_points(sparse_db):
    db = _db(sparse_db)
    db._query_before = MagicMock(side_effect=RuntimeError("psql exploded"))
    r = db.query_history(7, "sensorValue", "24h")
    assert r["before"] is None
    assert "psql exploded" in r["before_error"]
    assert [p["v"] for p in r["points"]] == [20.0, 21.25]


def test_before_lookup_failure_in_execute_layer(sparse_db):
    """Fail the actual SQL execution of the before query only."""
    db = _db(sparse_db)
    real = db._execute

    def flaky(sql, params=()):
        if "ORDER BY ts DESC LIMIT" in sql:  # only the before query has a LIMIT
            raise RuntimeError("db went away")
        return real(sql, params)

    db._execute = flaky
    r = db.query_history(7, "setpoint", "24h")
    assert r["points"] == [] and r["before"] is None
    assert "db went away" in r["before_error"]
    assert r["current"] is None  # not invented


def test_pg_before_query_shape():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db, "setpoint\tdouble precision\n", "", "1753000000\t19.5\n")
    with patcher:
        r = db.query_history(42, "setpoint", "24h")
    sql = seen[-1]
    assert "ts < '" in sql and "ORDER BY ts DESC LIMIT 20" in sql
    assert "AT TIME ZONE 'Europe/London'" in sql and '"setpoint" IS NOT NULL' in sql
    assert r["before"] == {"t": 1753000000, "v": 19.5}
    assert r["current"] is None


def test_pg_before_text_empty_string_is_a_real_value():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db, "mode\ttext\n", "", "1753000000\t\n")
    with patcher:
        r = db.query_history(42, "mode", "24h")
    assert r["before"] == {"t": 1753000000, "v": ""}


# ----- tool: columns -------------------------------------------------------


def _tool(sparse_db, **args):
    return _query_sql_logger_handler(
        {"device_id": 7, **args}, _provider(_db(sparse_db)))


def test_tool_columns_happy_path_shape(sparse_db):
    r = _tool(sparse_db, columns=["sensorvalue", "setpoint"], time_range="24h")
    assert set(r) == {"device_id", "time_range", "series"}
    assert r["device_id"] == 7 and r["time_range"] == "24h"
    a, b = r["series"]
    assert a["column"] == "sensorValue"  # exact case
    assert set(a) == {"column", "points", "min", "max", "current", "type", "before"}
    assert b["column"] == "setpoint" and b["points"] == [] and b["before"]["v"] == 19.0


def test_tool_columns_one_bad_column_is_visible_others_return(sparse_db):
    r = _tool(sparse_db, columns=["sensorValue", "nope"])
    good, bad = r["series"]
    assert good["points"]
    assert bad["column"] == "nope" and "not found" in bad["error"]
    assert "points" not in bad


def test_tool_columns_all_bad_is_a_failed_call(sparse_db):
    with pytest.raises(ValueError, match="every requested column failed.*nope.*zip"):
        _tool(sparse_db, columns=["nope", "zip"])


def test_tool_columns_per_column_query_error_is_per_series(sparse_db):
    db = _db(sparse_db)
    real = db._query_raw

    def boom(table, column, start_ts):
        if column == "sensorValue":
            raise RuntimeError("bad read")
        return real(table, column, start_ts)

    db._query_raw = boom
    r = _query_sql_logger_handler(
        {"device_id": 7, "columns": ["sensorValue", "onOff"], "time_range": "1h"},
        _provider(db))
    assert "bad read" in r["series"][0]["error"]
    assert "RuntimeError" in r["series"][0]["error"]  # unexpected errors name their type
    assert r["failed_columns"] == ["sensorValue"]
    assert r["series"][1]["type"] == "bool"


def test_tool_columns_reads_column_metadata_once(sparse_db):
    db = _db(sparse_db)
    real = db.get_columns
    db.get_columns = MagicMock(side_effect=real)
    _query_sql_logger_handler(
        {"device_id": 7, "columns": ["sensorValue", "setpoint", "mode"]}, _provider(db))
    assert db.get_columns.call_count == 1


def test_tool_columns_missing_table_is_failed_call(sparse_db):
    with pytest.raises(ValueError, match="no SQL Logger history for device 999"):
        _query_sql_logger_handler(
            {"device_id": 999, "columns": ["a"]}, _provider(_db(sparse_db)))


def test_tool_columns_metadata_connection_failure_is_failed_call(sparse_db):
    db = _db(sparse_db)
    db.get_columns = MagicMock(side_effect=RuntimeError("conn refused"))
    with pytest.raises(ValueError, match="SQL Logger query failed: conn refused"):
        _query_sql_logger_handler(
            {"device_id": 7, "columns": ["a", "b"]}, _provider(db))


@pytest.mark.parametrize("args,match", [
    ({"column": "a", "columns": ["a"]}, "not both"),
    ({}, "one of `column`"),
    ({"columns": []}, "non-empty list"),
    ({"columns": "setpoint"}, "non-empty list"),
    ({"columns": ["a", "A"]}, "more than once"),
    ({"columns": [f"c{i}" for i in range(9)]}, "at most 8"),
    ({"columns": ["a", ""]}, "non-empty string"),
    ({"columns": ["a", 3]}, "non-empty string"),
])
def test_tool_columns_argument_errors_are_friendly(sparse_db, args, match):
    with pytest.raises(ValueError, match=match):
        _tool(sparse_db, **args)


def test_tool_eight_columns_allowed(sparse_db):
    # exactly 8 names; the 3 unknown ones are per-series errors, not a rejection
    cols = ["sensorValue", "setpoint", "mode", "onOff", "fresh", "x1", "x2", "x3"]
    assert len(cols) == 8
    r = _tool(sparse_db, columns=cols)
    assert len(r["series"]) == 8
    assert r["failed_columns"] == ["x1", "x2", "x3"]


def test_tool_single_column_shape_unchanged_plus_before(sparse_db):
    r = _tool(sparse_db, column="sensorValue", time_range="1h")
    assert set(r) == {"points", "min", "max", "current", "type", "before"}


def test_tool_schema_required_is_device_id_only(mock_indigo):
    from mcp_handler import MCPHandler
    from tools import history
    h = MCPHandler()
    history.register(h, history_db_provider=lambda: None)
    schema = h._tools["query_sql_logger"]["inputSchema"]
    assert schema["required"] == ["device_id"]
    assert schema["properties"]["columns"]["maxItems"] == 8
    assert schema["properties"]["column"]["type"] == "string"


# ----- review fixes: unconvertible `before`, malformed rows, failed_columns ---


@pytest.fixture
def odd_db(tmp_path):
    """Device 9: `onlytext` has only non-numeric earlier rows, `mixed` has a
    newer non-numeric earlier row over an older numeric one, `price` holds a
    stored 18.456 before the window and a row inside it."""
    path = str(tmp_path / "odd.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE device_history_9 (id INTEGER PRIMARY KEY, ts TIMESTAMP, "
        "onlytext REAL, mixed REAL, price REAL)"
    )
    now = int(time.time())
    rows = [
        (1, _ts(now - 4 * 86400), "abc", 5.0, 18.456),
        (2, _ts(now - 3 * 86400), "def", "oops", None),
        (3, _ts(now - 600), None, None, 20.0),
    ]
    conn.executemany("INSERT INTO device_history_9 VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return path


def test_before_all_earlier_rows_unconvertible_is_an_error_not_null(odd_db):
    r = _db(odd_db).query_history(9, "onlytext", "24h")
    assert r["before"] is None
    assert "unconvertible" in r["before_error"]


def test_before_skips_unconvertible_newest_row_to_older_numeric(odd_db):
    r = _db(odd_db).query_history(9, "mixed", "24h")
    assert r["before"]["v"] == 5.0
    assert abs(r["before"]["t"] - (time.time() - 4 * 86400)) < 5
    assert "before_error" not in r


def test_before_rounded_on_bucketed_range_raw_on_1h(odd_db):
    db = _db(odd_db)
    assert db.query_history(9, "price", "24h")["before"]["v"] == 18.46
    assert db.query_history(9, "price", "1h")["before"]["v"] == 18.456


def test_pg_before_all_unconvertible_is_error():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db, "num\tdouble precision\n", "", "1753000300\tabc\n1753000200\tdef\n")
    with patcher:
        r = db.query_history(42, "num", "24h")
    assert r["before"] is None
    assert "unconvertible" in r["before_error"]


def test_pg_before_skips_unconvertible_newest_row():
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(
        db, "num\tdouble precision\n", "", "1753000300\tabc\n1753000200\t7.5\n")
    with patcher:
        r = db.query_history(42, "num", "24h")
    assert r["before"] == {"t": 1753000200, "v": 7.5}
    assert "before_error" not in r


@pytest.mark.parametrize("stdout,expected", [("1753000000\tt\n", 1.0), ("1753000000\tf\n", 0.0)])
def test_pg_before_boolean(stdout, expected):
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(db, "flag\tboolean\n", "", stdout)
    with patcher:
        r = db.query_history(42, "flag", "24h")
    assert r["before"] == {"t": 1753000000, "v": expected}
    assert "before_error" not in r


@pytest.mark.parametrize("stdout", ["\t5.0\n", "1753000000\n"])
def test_pg_malformed_earlier_row_is_error_not_silent_null(stdout):
    # empty epoch, or a short row (psql trimmed the trailing field)
    db = HistoryDB(db_type="postgresql", logger=MagicMock())
    seen, patcher = _capture_pg_sql(db, "num\tdouble precision\n", "", stdout)
    with patcher:
        r = db.query_history(42, "num", "24h")
    assert r["before"] is None
    assert "malformed" in r["before_error"]


def test_text_column_failing_before_over_window_with_points(sqlite_db):
    db = _db(sqlite_db)
    db._query_before = MagicMock(side_effect=RuntimeError("psql exploded"))
    r = db.query_history(42, "operationState", "1h")
    assert r["points"]
    assert r["before"] is None
    assert "psql exploded" in r["before_error"]


def test_empty_window_with_before_has_null_current(sparse_db):
    r = _db(sparse_db).query_history(7, "setpoint", "24h")
    assert r["points"] == []
    assert r["current"] is None
    assert r["before"]["v"] == 19.0 and isinstance(r["before"]["t"], int)


def test_failed_columns_lists_exactly_the_failed(sparse_db):
    r = _tool(sparse_db, columns=["sensorValue", "nope", "setpoint", "zip"])
    assert r["failed_columns"] == ["nope", "zip"]
    assert [e["column"] for e in r["series"] if "error" in e] == ["nope", "zip"]


def test_failed_columns_absent_when_all_succeed(sparse_db):
    assert "failed_columns" not in _tool(sparse_db, columns=["sensorValue", "setpoint"])


def test_query_description_states_before_semantics():
    from mcp_handler import MCPHandler
    from tools import history
    h = MCPHandler()
    history.register(h, history_db_provider=lambda: None)
    desc = h._tools["query_sql_logger"]["description"]
    assert "last value LOGGED before the window" in desc
    assert "Indigo server's own tools" in desc
