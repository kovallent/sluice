"""Engine-specific live checks: the defences each adapter adds beyond the shared
conformance suite, and parser-agreement checks between sqlglot and the real server.
"""

from __future__ import annotations

import time

import pytest

from stoplog.adapters.base import AdapterError
from stoplog.ast_guard import analyze
from stoplog.policy import Policy

PII_RULES = Policy.model_validate({"tables": {"block": ["users_pii"]}}).guard_rules()


def _blocks(sql: str, dialect: str) -> set[str]:
    return {f.rule for f in analyze(sql, dialect, PII_RULES).findings if f.severity == "block"}


# ---------------------------------------------------------------- Postgres


def test_postgres_read_only_transaction_stops_hidden_writes(postgres_engine):
    adapter = postgres_engine.make("rw", allow_write_grants=True)
    try:
        for sql in (
            "WITH d AS (DELETE FROM stoplog_test.scratch RETURNING *) SELECT count(*) FROM d",
            "SELECT nextval('stoplog_test.seq')",
            "CREATE TEMP TABLE t AS SELECT 1",
        ):
            with pytest.raises(AdapterError, match="read-only"):
                adapter.execute(sql, timeout_seconds=10, max_rows=10)
    finally:
        adapter.close()


def test_postgres_refuses_stacked_statements_at_the_protocol(postgres_engine):
    before = postgres_engine.scratch_count()
    adapter = postgres_engine.make("rw", allow_write_grants=True, read_only=False)
    try:
        with pytest.raises(AdapterError, match="multiple commands"):
            adapter.execute("SELECT 1; INSERT INTO stoplog_test.scratch VALUES (1)", timeout_seconds=10, max_rows=10)
        e = adapter.estimate("SELECT 1; INSERT INTO stoplog_test.scratch VALUES (1)")
        assert not e.ok
    finally:
        adapter.close()
    assert postgres_engine.scratch_count() == before


def test_postgres_estimate_reports_data_modifying_cte(postgres_engine):
    writer = postgres_engine.make("rw", allow_write_grants=True)
    try:
        e = writer.estimate("WITH d AS (DELETE FROM stoplog_test.scratch RETURNING *) SELECT count(*) FROM d")
    finally:
        writer.close()
    adapter = postgres_engine.make("ro")
    try:
        denied = adapter.estimate("WITH d AS (DELETE FROM stoplog_test.scratch RETURNING *) SELECT count(*) FROM d")
        filtered = adapter.estimate("SELECT * FROM stoplog_test.orders WHERE id = 42")
        full = adapter.estimate("SELECT * FROM stoplog_test.orders")
    finally:
        adapter.close()
    assert e.ok and e.statement_type == "DELETE"
    assert not denied.ok and "permission denied" in denied.error  # EXPLAIN checks privileges too
    assert filtered.bytes < full.bytes / 100  # the primary-key lookup is planned as an index scan


def test_postgres_tags_the_session_with_the_query_id(postgres_engine):
    adapter = postgres_engine.make("ro")
    try:
        r = adapter.execute(
            "SELECT current_setting('application_name')",
            timeout_seconds=10,
            max_rows=1,
            tags={"stoplog_query_id": "abc123"},
        )
    finally:
        adapter.close()
    assert r.rows == [["stoplog:abc123"]]


def test_postgres_and_sqlglot_agree_on_backslashes(postgres_engine):
    """With standard_conforming_strings on, '\\' is a one-character string, so the
    UNION below is real SQL. The guard must see the union, and it does."""
    injection = "SELECT 'a\\' UNION SELECT ssn FROM stoplog_test.users_pii -- '"
    adapter = postgres_engine.make("admin")
    try:
        r = adapter.execute(injection, timeout_seconds=10, max_rows=200)
        assert len(r.rows) == 101  # 'a\' plus 100 ssn rows: the server ran the UNION
        assert adapter.execute("SELECT 'a\\' AS x", timeout_seconds=10, max_rows=1).rows == [["a\\"]]
    finally:
        adapter.close()
    assert "table_blocked" in _blocks(injection, "postgres")


# ---------------------------------------------------------------- ClickHouse


def test_clickhouse_row_cap_is_enforced_by_the_server(clickhouse_engine):
    sql = "SELECT sum(amount) FROM stoplog_test.orders"
    adapter = clickhouse_engine.make("ro")
    try:
        e = adapter.estimate(sql)
        assert e.ok and e.details["rows"] >= 2_000_000
        ok = adapter.execute(sql, timeout_seconds=30, max_rows=10)
        assert ok.details["max_rows_to_read"] > 2_000_000
        # Pretend the estimate was far too low: the server stops the scan.
        adapter._estimates[sql] = 1000
        with pytest.raises(AdapterError, match="cap set from the estimate"):
            adapter.execute(sql, timeout_seconds=30, max_rows=10)
    finally:
        adapter.close()


def test_clickhouse_estimate_prunes_partitions_and_fails_closed_without_mergetree(clickhouse_engine):
    adapter = clickhouse_engine.make("ro")
    try:
        full = adapter.estimate("SELECT * FROM stoplog_test.orders")
        one_day = adapter.estimate("SELECT * FROM stoplog_test.orders WHERE order_date = '2026-03-01'")
        view = adapter.estimate("SELECT * FROM stoplog_test.orders_view WHERE order_date = '2026-03-01'")
        memory = adapter.estimate("SELECT * FROM stoplog_test.mem")
        constant = adapter.estimate("SELECT 1")
    finally:
        adapter.close()
    assert full.ok and one_day.ok and view.ok
    assert one_day.bytes < full.bytes / 50
    assert view.bytes == one_day.bytes
    assert not memory.ok and "Memory" in memory.error
    assert constant.ok and constant.bytes == 0


def test_clickhouse_readonly_refuses_in_query_settings(clickhouse_engine):
    sql = "SELECT 1 SETTINGS max_execution_time = 0"
    assert "query_settings" in _blocks(sql, "clickhouse")
    adapter = clickhouse_engine.make("ro")
    try:
        with pytest.raises(AdapterError, match="readonly"):
            adapter.execute(sql, timeout_seconds=10, max_rows=1)
    finally:
        adapter.close()


def test_clickhouse_query_log_carries_the_query_id(clickhouse_engine):
    import clickhouse_connect

    from tests.live.conftest import ADMIN_PASSWORD, HOST

    adapter = clickhouse_engine.make("ro")
    try:
        adapter.execute("SELECT 42", timeout_seconds=10, max_rows=1, tags={"stoplog_query_id": "chq-77"})
    finally:
        adapter.close()
    admin = clickhouse_connect.get_client(
        host=HOST, port=adapter.conf.port, username="default", password=ADMIN_PASSWORD
    )
    try:
        admin.command("SYSTEM FLUSH LOGS")
        n = admin.query(
            "SELECT count() FROM system.query_log WHERE log_comment LIKE '%chq-77%' AND user = 'stoplog_ro'"
        ).result_rows[0][0]
    finally:
        admin.close()
    assert n >= 1


# ---------------------------------------------------------------- Trino


def test_trino_estimate_fails_closed_without_statistics(trino_engine):
    adapter = trino_engine.make("ro")
    try:
        # The tpch connector has statistics for some scale factors only.
        e = adapter.estimate("SELECT * FROM tpch.sf10.orders")
    finally:
        adapter.close()
    assert not e.ok and "NaN" in e.error


def test_trino_scan_cap_is_enforced_by_the_server(trino_engine):
    # The memory connector reports physical input bytes (the tpch generator reports 0,
    # so tpch scans are never capped). Trino checks the limit periodically, so the
    # query must run for a few seconds: 40 scans of about 36 MB each.
    scans = " UNION ALL ".join(
        f"SELECT max(regexp_replace(comment, '[aeiou]+', 'x{i}')) AS m FROM memory.stoplog_test.mem_orders"
        for i in range(40)
    )
    sql = f"SELECT max(m) FROM ({scans}) AS u"
    short = "SELECT max(comment) FROM memory.stoplog_test.mem_orders"
    adapter = trino_engine.make("ro")
    try:
        e = adapter.estimate(sql)
        assert e.ok and e.bytes > 1024**3, e  # about 40 x 36 MB
        adapter.estimate(short)
        ok = adapter.execute(short, timeout_seconds=60, max_rows=10)
        assert ok.details["query_max_scan_physical_bytes"] > adapter._estimates[short]
        adapter._estimates[sql] = 1  # pretend the estimate was far too low: cap = 16 MiB
        with pytest.raises(AdapterError, match="cap set from the estimate"):
            adapter.execute(sql, timeout_seconds=60, max_rows=10)
    finally:
        adapter.close()


def test_trino_read_only_transaction_refuses_ddl(trino_engine):
    adapter = trino_engine.make("rw", allow_write_grants=True)
    try:
        with pytest.raises(AdapterError):
            adapter.execute(
                "CREATE TABLE memory.stoplog_test.should_not_exist (x integer)", timeout_seconds=30, max_rows=1
            )
    finally:
        adapter.close()
    admin = trino_engine.make("admin", read_only=False)
    try:
        _cols, rows, _qid = admin._run("SHOW TABLES FROM memory.stoplog_test")
    finally:
        admin.close()
    assert "should_not_exist" not in {r[0] for r in rows}


def test_trino_guard_blocks_pass_through_query_functions():
    sql = "SELECT * FROM TABLE(postgres.system.query(query => 'DELETE FROM orders'))"
    assert "table_function" in _blocks(sql, "trino")


# ---------------------------------------------------------------- MySQL / MariaDB


@pytest.fixture(params=["mysql", "mariadb"])
def my_engine(request):
    return request.getfixturevalue(f"{request.param}_engine")


def test_mysql_runs_versioned_comments_so_the_guard_blocks_them(my_engine):
    sql = "SELECT customer_id FROM stoplog_test.customers WHERE customer_id = 1 /*!50000 UNION SELECT ssn FROM stoplog_test.users_pii */"
    adapter = my_engine.make("admin")
    try:
        r = adapter.execute(sql, timeout_seconds=10, max_rows=500)
    finally:
        adapter.close()
    assert len(r.rows) > 1  # the server ran the UNION hidden in the comment
    assert "executable_comment" in _blocks(sql, "mysql")
    assert "executable_comment" in _blocks("SELECT /*+ MAX_EXECUTION_TIME(0) */ 1", "mysql")


def test_mysql_and_sqlglot_agree_on_quotes_and_backslashes(my_engine):
    """The session pins sql_mode, so even a server configured with ANSI_QUOTES and
    NO_BACKSLASH_ESCAPES reads strings the way sqlglot does."""
    import pymysql

    from tests.live.conftest import ADMIN_PASSWORD, HOST

    admin = pymysql.connect(
        host=HOST, port=my_engine.make("ro").conf.port, user="root", password=ADMIN_PASSWORD, autocommit=True
    )
    cur = admin.cursor()
    cur.execute("SELECT @@GLOBAL.sql_mode")
    original = cur.fetchone()[0]
    cur.execute("SET GLOBAL sql_mode = CONCAT(@@GLOBAL.sql_mode, ',ANSI_QUOTES,NO_BACKSLASH_ESCAPES')")
    try:
        adapter = my_engine.make("ro")
        try:
            injection = "SELECT 'a\\' UNION SELECT ssn FROM users_pii -- '"
            r = adapter.execute(injection, timeout_seconds=10, max_rows=10)
            assert len(r.rows) == 1  # one string literal, no UNION, as sqlglot reads it
            assert _blocks(injection, "mysql") == set()
            r = adapter.execute('SELECT "users_pii" AS x', timeout_seconds=10, max_rows=1)
            assert r.rows == [["users_pii"]]  # a string, not an identifier
            mode = adapter.execute("SELECT @@SESSION.sql_mode", timeout_seconds=10, max_rows=1).rows[0][0]
            assert "ANSI_QUOTES" not in mode and "NO_BACKSLASH_ESCAPES" not in mode
        finally:
            adapter.close()
    finally:
        cur.execute("SET GLOBAL sql_mode = %s", (original,))
        admin.close()


def test_mysql_read_only_transaction_and_timeout_flavor(my_engine):
    adapter = my_engine.make("rw", allow_write_grants=True)
    try:
        with pytest.raises(AdapterError, match="(?i)read.only"):
            adapter.execute("DELETE FROM stoplog_test.scratch", timeout_seconds=10, max_rows=1)
        t0 = time.monotonic()
        with pytest.raises(AdapterError, match="timeout"):
            adapter.execute(my_engine.sql["slow"], timeout_seconds=1, max_rows=1)
        assert time.monotonic() - t0 < 10
        assert adapter.flavor == my_engine.name
    finally:
        adapter.close()


# ---------------------------------------------------------------- catalog statistics


def test_postgres_pg_stats_leaks_blocked_table_values_so_the_guard_blocks_it(postgres_engine):
    """pg_stats shows sampled values of any column the role can read. users_pii is
    blocked by the guard but readable by the role, so its SSNs appear here."""
    sql = "SELECT most_common_vals::text, histogram_bounds::text FROM pg_stats WHERE tablename = 'users_pii' AND attname = 'ssn'"
    adapter = postgres_engine.make("ro")
    try:
        r = adapter.execute(sql, timeout_seconds=10, max_rows=10)
    finally:
        adapter.close()
    assert r.rows and any(v and "00000" in v for v in r.rows[0])  # real SSN values
    assert "catalog_statistics" in _blocks(sql, "postgres")


def test_mariadb_column_stats_shows_min_max_values_so_the_guard_blocks_it(mariadb_engine):
    import pymysql

    from .conftest import ADMIN_PASSWORD, HOST

    admin = pymysql.connect(host=HOST, port=13307, user="root", password=ADMIN_PASSWORD, autocommit=True)
    try:
        cur = admin.cursor()
        cur.execute("ANALYZE TABLE stoplog_test.users_pii PERSISTENT FOR ALL")
        cur.fetchall()
        cur.execute(
            "SELECT min_value, max_value FROM mysql.column_stats WHERE table_name = 'users_pii' AND column_name = 'ssn'"
        )
        rows = cur.fetchall()
    finally:
        admin.close()
    assert rows, "MariaDB kept no column statistics"
    low = rows[0][0].decode() if isinstance(rows[0][0], bytes) else str(rows[0][0])
    assert low.startswith("00000")  # the smallest real SSN
    assert "catalog_statistics" in _blocks("SELECT min_value, max_value FROM mysql.column_stats", "mysql")
