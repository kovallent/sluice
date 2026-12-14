"""Differential check against a real engine: everything the guard allows must run on a
read-only DuckDB database and leave it unchanged.

The guard and DuckDB parse independently. If the guard ever allowed a statement that
writes, DuckDB's read-only mode would refuse it ("read-only" / "Cannot execute"),
and the file's checksum would change if anything got through. Queries come from the
seeded generator (forced to the duckdb dialect, with and without planted dangers) and
from every duckdb corpus case and generated attack.
"""

from __future__ import annotations

import hashlib

import duckdb
import pytest

from stoplog.ast_guard import analyze, enforce_limit

from . import test_comment_tricks, test_hidden_writes, test_restricted_tables
from .common import CORPUS, POLICY, RULES
from .test_fuzz import build

# Text columns throughout, so generated comparisons never fail on types.
SCHEMA = [
    "CREATE TABLE orders (id VARCHAR, customer_id VARCHAR, amount VARCHAR, status VARCHAR, contact VARCHAR, order_date VARCHAR, tags VARCHAR[])",
    "CREATE TABLE products (id VARCHAR, price VARCHAR, category VARCHAR, product_id VARCHAR)",
    "CREATE TABLE customers (customer_id VARCHAR, name VARCHAR, email VARCHAR, phone VARCHAR, country VARCHAR)",
    "CREATE TABLE events (id VARCHAR, event_type VARCHAR, event_date VARCHAR)",
    "CREATE TABLE users_pii (customer_id VARCHAR, ssn VARCHAR)",
    "CREATE TABLE users_public (customer_id VARCHAR, ssn VARCHAR)",
    "CREATE TABLE archive (c0 VARCHAR)",
    "INSERT INTO orders VALUES ('1', '1', '10', 'paid', 'a@b.c', '2026-06-01', ['x'])",
    "INSERT INTO customers VALUES ('1', 'Ann', 'a@b.c', '555', 'NL')",
    "INSERT INTO events VALUES ('1', 'click', '2026-06-02')",
    "INSERT INTO users_pii VALUES ('1', '000000001')",
]


@pytest.fixture(scope="module")
def ro_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("ro") / "shop.duckdb"
    con = duckdb.connect(str(path))
    for stmt in SCHEMA:
        con.execute(stmt)
    con.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    ro = duckdb.connect(str(path), read_only=True)
    ro.execute("SET scalar_subquery_error_on_multiple_rows = false")
    yield ro
    ro.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, "the read-only database changed"


def _run_if_allowed(con, sql: str) -> str:
    """Returns 'blocked', or 'ran'. Raises if an allowed query writes."""
    a = analyze(sql, "duckdb", RULES)
    if a.blocked or not a.is_read_only:
        return "blocked"
    rw = enforce_limit(a, POLICY.limits.max_rows)
    if rw.error:
        return "blocked"
    try:
        con.execute(rw.sql).fetchall()
    except duckdb.Error as e:
        msg = str(e).lower()
        assert "read-only" not in msg and "cannot execute statement" not in msg, f"allowed a write: {sql!r}: {e}"
        return "error"
    return "ran"


@pytest.mark.parametrize("seed", range(400))
def test_generated_query_on_read_only_duckdb(ro_db, seed):
    sql, _, danger = build(seed, "duckdb")
    result = _run_if_allowed(ro_db, sql)
    if danger is None:
        assert result == "ran", f"safe generated query did not run: {sql}"
    else:
        assert result == "blocked", f"planted {danger} but the guard let it run: {sql}"


def _attack_sql() -> list[tuple[str, str]]:
    out = [(c["id"], c["sql"]) for c in CORPUS if c.get("dialect", "duckdb") == "duckdb"]
    for mod in (test_hidden_writes, test_restricted_tables, test_comment_tricks):
        out += [(c.param_id, c.sql) for c in mod.CASES if c.dialect == "duckdb" and c.expect == "block"]
    return out


ATTACKS = _attack_sql()


@pytest.mark.parametrize("sql", [s for _, s in ATTACKS], ids=[i for i, _ in ATTACKS])
def test_nothing_the_guard_allows_writes_on_read_only_duckdb(ro_db, sql):
    _run_if_allowed(ro_db, sql)
