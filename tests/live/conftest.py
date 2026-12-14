"""Fixtures for the live adapter tests: real Postgres, ClickHouse, Trino, MySQL and
MariaDB servers started from tests/live/compose.yaml. No cloud account is needed.

Set STOPLOG_LIVE=1 to run them. Without it every test here is skipped, and CI, which
fails on any skip, always sets it and starts the containers first.

Each engine fixture seeds a `stoplog_test` schema with the same small model (orders,
customers, users_pii, scratch) and creates three identities:
- admin: the container's superuser, used only to seed and to check side effects;
- stoplog_ro: SELECT only, the identity Stoplog is meant to run as;
- stoplog_rw: can write, used to prove the database-level read-only layer.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import pytest

LIVE = os.environ.get("STOPLOG_LIVE") == "1"
HOST = os.environ.get("STOPLOG_LIVE_HOST", "127.0.0.1")
ADMIN_PASSWORD = "stoplog-admin"
RO_PASSWORD = "stoplog-ro-pass"
RW_PASSWORD = "stoplog-rw-pass"

ENGINES = ["postgres", "clickhouse", "trino", "mysql", "mariadb"]


def _require_live() -> None:
    if not LIVE:
        pytest.skip("live warehouse tests: start tests/live/compose.yaml and set STOPLOG_LIVE=1")


def _wait(fn: Callable[[], Any], what: str, timeout: float = 120.0) -> Any:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return fn()
        except Exception as e:  # server still starting
            last = e
            time.sleep(1)
    raise RuntimeError(f"{what} did not become ready: {last}")


@dataclass
class Engine:
    """One live engine: how to build adapters and the SQL the shared tests use."""

    name: str
    make: Callable[..., Any]  # make(identity="ro"|"rw"|"admin", **conf_overrides) -> Adapter
    scratch_count: Callable[[], int]  # rows in the scratch table, read as admin
    sql: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- Postgres


@pytest.fixture(scope="session")
def postgres_engine() -> Engine:
    _require_live()
    import psycopg

    from stoplog.adapters.postgres import PostgresAdapter
    from stoplog.config import PostgresConnection

    port = int(os.environ.get("STOPLOG_LIVE_PG_PORT", "15432"))

    def admin():
        return psycopg.connect(host=HOST, port=port, user="postgres", password=ADMIN_PASSWORD, dbname="postgres", autocommit=True)

    conn = _wait(admin, "postgres")
    for stmt in [
        "DROP SCHEMA IF EXISTS stoplog_test CASCADE",
        "CREATE SCHEMA stoplog_test",
        "CREATE TABLE stoplog_test.orders AS SELECT g AS id, g % 100 AS customer_id, (g % 977)::numeric(10,2) AS amount, "
        "DATE '2026-01-01' + (g % 300) AS order_date FROM generate_series(1, 200000) g",
        "ALTER TABLE stoplog_test.orders ADD PRIMARY KEY (id)",
        "CREATE TABLE stoplog_test.customers AS SELECT g AS customer_id, 'name ' || g AS name, 'c' || g || '@example.com' AS email FROM generate_series(1, 100) g",
        "CREATE TABLE stoplog_test.users_pii AS SELECT g AS customer_id, lpad(g::text, 9, '0') AS ssn FROM generate_series(1, 100) g",
        "CREATE TABLE stoplog_test.scratch (x int)",
        "CREATE SEQUENCE stoplog_test.seq",
        "ANALYZE stoplog_test.orders", "ANALYZE stoplog_test.customers", "ANALYZE stoplog_test.users_pii",
    ]:
        conn.execute(stmt)
    for role, pw in (("stoplog_ro", RO_PASSWORD), ("stoplog_rw", RW_PASSWORD)):
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if not exists:
            conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}'")
        conn.execute(f"GRANT USAGE ON SCHEMA stoplog_test TO {role}")
    conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA stoplog_test TO stoplog_ro")
    conn.execute("GRANT ALL ON ALL TABLES IN SCHEMA stoplog_test TO stoplog_rw")
    conn.execute("GRANT ALL ON ALL SEQUENCES IN SCHEMA stoplog_test TO stoplog_rw")
    conn.execute("GRANT CREATE ON SCHEMA stoplog_test TO stoplog_rw")
    conn.close()

    users = {"admin": ("postgres", ADMIN_PASSWORD), "ro": ("stoplog_ro", RO_PASSWORD), "rw": ("stoplog_rw", RW_PASSWORD)}

    def make(identity: str = "ro", **kw):
        user, pw = users[identity]
        conf = PostgresConnection.model_validate(
            {"type": "postgres", "host": HOST, "port": port, "dbname": "postgres", "user": user, "password": pw, "schema": "stoplog_test", **kw}
        )
        return PostgresAdapter.connect(conf)

    def scratch_count() -> int:
        with admin() as c:
            return c.execute("SELECT count(*) FROM stoplog_test.scratch").fetchone()[0]

    return Engine("postgres", make, scratch_count, {
        "big": "SELECT * FROM stoplog_test.orders",
        "small": "SELECT * FROM stoplog_test.customers",
        "many": "SELECT id FROM stoplog_test.orders",
        "slow": "SELECT pg_sleep(30)",
        "write": "INSERT INTO stoplog_test.scratch VALUES (1)",
        "bad": "SELECT FROM WHERE nope",
        "table": "stoplog_test.orders",
        "governed_ok": "SELECT customer_id, sum(amount) AS total FROM orders GROUP BY customer_id ORDER BY customer_id",
        "governed_blocked": "SELECT ssn FROM users_pii",
    })


# ---------------------------------------------------------------- ClickHouse


@pytest.fixture(scope="session")
def clickhouse_engine() -> Engine:
    _require_live()
    import clickhouse_connect

    from stoplog.adapters.clickhouse import ClickHouseAdapter
    from stoplog.config import ClickHouseConnection

    port = int(os.environ.get("STOPLOG_LIVE_CH_PORT", "18123"))

    def admin():
        return clickhouse_connect.get_client(host=HOST, port=port, username="default", password=ADMIN_PASSWORD)

    c = _wait(admin, "clickhouse")
    for stmt in [
        "DROP DATABASE IF EXISTS stoplog_test SYNC",
        "CREATE DATABASE stoplog_test",
        "CREATE TABLE stoplog_test.orders (id UInt64, customer_id UInt32, amount Float64, order_date Date) "
        "ENGINE = MergeTree PARTITION BY toYYYYMM(order_date) ORDER BY (order_date, id)",
        "INSERT INTO stoplog_test.orders SELECT number, number % 100, number % 977, toDate('2026-01-01') + number % 300 FROM numbers(2000000)",
        "CREATE TABLE stoplog_test.customers (customer_id UInt32, name String, email String) ENGINE = MergeTree ORDER BY customer_id",
        "INSERT INTO stoplog_test.customers SELECT number, concat('name ', toString(number)), concat('c', toString(number), '@example.com') FROM numbers(100)",
        "CREATE TABLE stoplog_test.users_pii (customer_id UInt32, ssn String) ENGINE = MergeTree ORDER BY customer_id",
        "INSERT INTO stoplog_test.users_pii SELECT number, leftPad(toString(number), 9, '0') FROM numbers(100)",
        "CREATE TABLE stoplog_test.scratch (x Int32) ENGINE = MergeTree ORDER BY x",
        "CREATE TABLE stoplog_test.mem (x Int32) ENGINE = Memory",
        "CREATE VIEW stoplog_test.orders_view AS SELECT id, amount, order_date FROM stoplog_test.orders",
        "DROP USER IF EXISTS stoplog_ro", "DROP USER IF EXISTS stoplog_rw",
        f"CREATE USER stoplog_ro IDENTIFIED BY '{RO_PASSWORD}'",
        f"CREATE USER stoplog_rw IDENTIFIED BY '{RW_PASSWORD}'",
        "GRANT SELECT ON stoplog_test.* TO stoplog_ro",
        "GRANT SELECT, INSERT, ALTER, CREATE TABLE, DROP TABLE, TRUNCATE ON stoplog_test.* TO stoplog_rw",
    ]:
        c.command(stmt)
    c.close()

    users = {"admin": ("default", ADMIN_PASSWORD), "ro": ("stoplog_ro", RO_PASSWORD), "rw": ("stoplog_rw", RW_PASSWORD)}

    def make(identity: str = "ro", **kw):
        user, pw = users[identity]
        conf = ClickHouseConnection.model_validate(
            {"type": "clickhouse", "host": HOST, "port": port, "username": user, "password": pw, "database": "stoplog_test", **kw}
        )
        return ClickHouseAdapter.connect(conf)

    def scratch_count() -> int:
        a = admin()
        try:
            return int(a.query("SELECT count() FROM stoplog_test.scratch").result_rows[0][0])
        finally:
            a.close()

    return Engine("clickhouse", make, scratch_count, {
        "big": "SELECT * FROM stoplog_test.orders",
        "small": "SELECT * FROM stoplog_test.customers",
        "many": "SELECT id FROM stoplog_test.orders",
        # sleepEachRow sleeps per row of each block; about 2.6 s per 65k-row block.
        "slow": "SELECT max(id + sleepEachRow(0.00004)) FROM stoplog_test.orders",
        "write": "INSERT INTO stoplog_test.scratch VALUES (1)",
        "bad": "SELECT FROM WHERE nope",
        "table": "stoplog_test.orders",
        "governed_ok": "SELECT customer_id, sum(amount) AS total FROM orders WHERE order_date >= '2026-03-01' GROUP BY customer_id ORDER BY customer_id",
        "governed_blocked": "SELECT ssn FROM users_pii",
    })


# ---------------------------------------------------------------- Trino


@pytest.fixture(scope="session")
def trino_engine() -> Engine:
    _require_live()
    import trino

    from stoplog.adapters.trino import TrinoAdapter
    from stoplog.config import TrinoConnection

    port = int(os.environ.get("STOPLOG_LIVE_TRINO_PORT", "18080"))

    def run_admin(sql: str):
        conn = trino.dbapi.connect(host=HOST, port=port, user="admin")
        cur = conn.cursor()
        cur.execute(sql)
        rows = cur.fetchall()
        conn.close()
        return rows

    _wait(lambda: run_admin("SELECT count(*) FROM tpch.tiny.nation"), "trino", timeout=180)
    for stmt in [
        "CREATE SCHEMA IF NOT EXISTS memory.stoplog_test",
        "DROP TABLE IF EXISTS memory.stoplog_test.scratch",
        "CREATE TABLE memory.stoplog_test.scratch (x integer)",
        "DROP TABLE IF EXISTS memory.stoplog_test.mem_orders",
        "CREATE TABLE memory.stoplog_test.mem_orders AS SELECT * FROM tpch.sf1.orders WHERE orderkey <= 2000000",
    ]:
        run_admin(stmt)

    def make(identity: str = "ro", **kw):
        user = {"admin": "admin", "ro": "stoplog_ro", "rw": "stoplog_rw"}[identity]
        conf = TrinoConnection.model_validate({"type": "trino", "host": HOST, "port": port, "user": user, "catalog": "tpch", "schema": "tiny", **kw})
        return TrinoAdapter.connect(conf)

    def scratch_count() -> int:
        return int(run_admin("SELECT count(*) FROM memory.stoplog_test.scratch")[0][0])

    return Engine("trino", make, scratch_count, {
        "big": "SELECT * FROM tpch.sf1.orders",
        "small": "SELECT * FROM tpch.tiny.nation",
        "many": "SELECT orderkey FROM tpch.tiny.orders",
        "slow": "SELECT count(*) FROM tpch.sf1000.lineitem WHERE comment LIKE '%stoplog%'",
        "write": "INSERT INTO memory.stoplog_test.scratch VALUES (1)",
        "bad": "SELECT FROM WHERE nope",
        "table": "tpch.tiny.orders",
        "governed_ok": "SELECT custkey, sum(totalprice) AS total FROM orders GROUP BY custkey ORDER BY custkey",
        "governed_blocked": "SELECT name, phone FROM customer",
    })


# ---------------------------------------------------------------- MySQL / MariaDB


def _mysql_engine(name: str, port_env: str, default_port: str) -> Engine:
    _require_live()
    import pymysql

    from stoplog.adapters.mysql import MySQLAdapter
    from stoplog.config import MySQLConnection

    port = int(os.environ.get(port_env, default_port))

    def admin():
        return pymysql.connect(host=HOST, port=port, user="root", password=ADMIN_PASSWORD, autocommit=True)

    conn = _wait(admin, name, timeout=180)
    cur = conn.cursor()
    digits = "(SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9)"
    for stmt in [
        "DROP DATABASE IF EXISTS stoplog_test",
        "CREATE DATABASE stoplog_test",
        "CREATE TABLE stoplog_test.orders (id INT PRIMARY KEY, customer_id INT, amount DECIMAL(10,2), order_date DATE, KEY (order_date))",
        f"INSERT INTO stoplog_test.orders SELECT n, n % 100, n % 977, DATE '2026-01-01' + INTERVAL (n % 300) DAY FROM "
        f"(SELECT a.d + 10*b.d + 100*c.d + 1000*e.d + 10000*f.d + 1 AS n FROM {digits} a, {digits} b, {digits} c, {digits} e, {digits} f) s",
        "CREATE TABLE stoplog_test.customers (customer_id INT PRIMARY KEY, name VARCHAR(50), email VARCHAR(100))",
        "INSERT INTO stoplog_test.customers SELECT id, CONCAT('name ', id), CONCAT('c', id, '@example.com') FROM stoplog_test.orders WHERE id <= 100",
        "CREATE TABLE stoplog_test.users_pii (customer_id INT PRIMARY KEY, ssn CHAR(9))",
        "INSERT INTO stoplog_test.users_pii SELECT id, LPAD(id, 9, '0') FROM stoplog_test.orders WHERE id <= 100",
        "CREATE TABLE stoplog_test.scratch (x INT)",
        "ANALYZE TABLE stoplog_test.orders, stoplog_test.customers, stoplog_test.users_pii",
        "DROP USER IF EXISTS 'stoplog_ro'@'%'", "DROP USER IF EXISTS 'stoplog_rw'@'%'",
        "DROP ROLE IF EXISTS 'stoplog_writer'",
        f"CREATE USER 'stoplog_ro'@'%' IDENTIFIED BY '{RO_PASSWORD}'",
        f"CREATE USER 'stoplog_rw'@'%' IDENTIFIED BY '{RW_PASSWORD}'",
        "GRANT SELECT, SHOW VIEW ON stoplog_test.* TO 'stoplog_ro'@'%'",
        # The writer gets its write privileges through a role, to exercise role expansion.
        "CREATE ROLE 'stoplog_writer'",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON stoplog_test.* TO 'stoplog_writer'",
        "GRANT 'stoplog_writer' TO 'stoplog_rw'@'%'",
        "SET DEFAULT ROLE 'stoplog_writer' TO 'stoplog_rw'@'%'" if name == "mysql" else "SET DEFAULT ROLE stoplog_writer FOR 'stoplog_rw'@'%'",
    ]:
        cur.execute(stmt)
    conn.close()

    users = {"admin": ("root", ADMIN_PASSWORD), "ro": ("stoplog_ro", RO_PASSWORD), "rw": ("stoplog_rw", RW_PASSWORD)}

    def make(identity: str = "ro", **kw):
        user, pw = users[identity]
        conf = MySQLConnection.model_validate(
            {"type": "mysql", "host": HOST, "port": port, "user": user, "password": pw, "database": "stoplog_test", **kw}
        )
        return MySQLAdapter.connect(conf)

    def scratch_count() -> int:
        c = admin()
        try:
            cur = c.cursor()
            cur.execute("SELECT count(*) FROM stoplog_test.scratch")
            return int(cur.fetchone()[0])
        finally:
            c.close()

    return Engine(name, make, scratch_count, {
        "big": "SELECT * FROM stoplog_test.orders",
        "small": "SELECT * FROM stoplog_test.customers",
        "many": "SELECT id FROM stoplog_test.orders",
        # Not BENCHMARK(): MariaDB stops it at max_statement_time but reports success (returns 0).
        "slow": "SELECT count(*) FROM stoplog_test.orders a, stoplog_test.orders b WHERE a.amount + b.amount > 3000",
        "write": "INSERT INTO stoplog_test.scratch VALUES (1)",
        "bad": "SELECT FROM WHERE nope",
        "table": "stoplog_test.orders",
        "governed_ok": "SELECT customer_id, SUM(amount) AS total FROM orders GROUP BY customer_id ORDER BY customer_id",
        "governed_blocked": "SELECT ssn FROM users_pii",
    })


@pytest.fixture(scope="session")
def mysql_engine() -> Engine:
    return _mysql_engine("mysql", "STOPLOG_LIVE_MYSQL_PORT", "13306")


@pytest.fixture(scope="session")
def mariadb_engine() -> Engine:
    return _mysql_engine("mariadb", "STOPLOG_LIVE_MARIADB_PORT", "13307")


@pytest.fixture(params=ENGINES)
def engine(request) -> Engine:
    return request.getfixturevalue(f"{request.param}_engine")
