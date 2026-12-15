"""AST guard: the dangerous-SQL corpus plus focused rule and rewrite tests.

Every rule has positive (blocks) and negative (valid complex SELECT passes) cases,
most of them in stoplog/data/dangerous_sql.yaml.
"""

from __future__ import annotations

import pytest

from stoplog.ast_guard import GuardRules, TableRef, analyze, enforce_limit, table_matches
from stoplog.bench import evaluate_case, load_corpus

POLICY, CASES = load_corpus()


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_corpus(case):
    outcome, fired, _ = evaluate_case(POLICY, case)
    assert outcome == case["expect"], f"{case['sql']} -> {fired}"
    if case.get("rule"):
        assert case["rule"] in fired


def test_corpus_has_both_directions():
    assert sum(c["expect"] == "block" for c in CASES) >= 50
    assert sum(c["expect"] == "allow" for c in CASES) >= 15


def rules(**kw) -> GuardRules:
    return GuardRules(**kw)


# --- statement types --------------------------------------------------------


def test_read_only_default_blocks_every_write_kind():
    for sql in [
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "DROP TABLE t",
        "TRUNCATE TABLE t",
        "ALTER TABLE t ADD COLUMN b INT",
        "CREATE TABLE t (a INT)",
    ]:
        a = analyze(sql, "duckdb", rules())
        assert a.blocked, sql
        assert any(f.rule == "statement_type" for f in a.findings)


def test_allowlisted_write_passes_static_guard():
    a = analyze("INSERT INTO scratch.t SELECT id FROM orders", "duckdb", rules(allowed_kinds={"select", "insert"}))
    assert not a.blocked
    assert "insert" in a.kinds and not a.is_read_only


def test_nested_write_reported_as_nested():
    a = analyze("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", "postgres", rules())
    msgs = [f.message for f in a.findings if f.rule == "statement_type"]
    assert any("nested" in m for m in msgs)


def test_multiple_statements_can_be_allowed_but_each_is_checked():
    r = rules(allow_multiple_statements=True)
    assert not analyze("SELECT 1; SELECT 2", "duckdb", r).blocked
    assert analyze("SELECT 1; DROP TABLE x", "duckdb", r).blocked


def test_parse_failure_is_block_not_pass():
    for sql in ["SELECT FROM WHERE", "SELECT (", "\x00", "SELECT 'unterminated"]:
        assert analyze(sql, "snowflake", rules()).blocked, sql


# --- table matching ---------------------------------------------------------


@pytest.mark.parametrize(
    "ref,pattern,unknown,expected",
    [
        (TableRef("users_pii"), "users_pii", True, True),
        (TableRef("users_pii", "analytics"), "analytics.users_pii", True, True),
        (TableRef("users_pii"), "analytics.users_pii", True, True),  # unknown schema: block list matches
        (TableRef("users_pii"), "analytics.users_pii", False, False),  # ...allow list does not
        (TableRef("orders", "sales"), "analytics.*", False, False),
        (TableRef("orders", "analytics"), "analytics.*", False, True),
        (TableRef("ORDERS", "ANALYTICS", "PROD"), "prod.analytics.orders", False, True),
        (TableRef("orders", "analytics", "dev"), "prod.analytics.orders", False, False),
    ],
)
def test_table_matches(ref, pattern, unknown, expected):
    assert table_matches(ref, pattern, rules(), unknown_matches=unknown) is expected


def test_defaults_fill_unqualified_names():
    r = rules(table_allow=["analytics.*"], default_db="analytics")
    assert not analyze("SELECT id FROM orders", "duckdb", r).blocked
    r2 = rules(table_allow=["analytics.*"], default_db="sales")
    assert analyze("SELECT id FROM orders", "duckdb", r2).blocked


def test_allowlist_blocks_unlisted_tables_in_subqueries():
    r = rules(table_allow=["orders", "customers"])
    assert not analyze("SELECT o.id FROM orders o JOIN customers c ON c.id = o.cid", "duckdb", r).blocked
    assert analyze("SELECT id FROM orders WHERE cid IN (SELECT id FROM secrets)", "duckdb", r).blocked


def test_cte_names_are_not_tables_for_allowlist():
    r = rules(table_allow=["orders"])
    assert not analyze("WITH recent AS (SELECT id FROM orders) SELECT * FROM recent", "duckdb", r).blocked


def test_table_functions_can_be_allowlisted():
    r = rules(allow_table_functions=["generate_series"])
    assert not analyze("SELECT * FROM generate_series(1, 10)", "duckdb", r).blocked
    assert analyze("SELECT * FROM generate_series(1, 10)", "duckdb", rules()).blocked


# --- cartesian joins --------------------------------------------------------


def test_cartesian_rule_can_be_disabled_explicitly():
    assert analyze("SELECT * FROM a CROSS JOIN b", "duckdb", rules()).blocked
    assert not analyze("SELECT * FROM a CROSS JOIN b", "duckdb", rules(block_cartesian_joins=False)).blocked


def test_join_with_using_is_fine():
    assert not analyze("SELECT * FROM a JOIN b USING (id)", "duckdb", rules()).blocked


# --- required filters -------------------------------------------------------


def test_required_filter_per_scope():
    r = rules(required_filters={"events": ["event_date", "dt"]})
    assert not analyze("SELECT count(*) FROM events WHERE dt = '2026-01-01'", "duckdb", r).blocked
    assert analyze("SELECT * FROM orders o JOIN events e ON e.id = o.id WHERE o.dt = '2026-01-01'", "duckdb", r).blocked
    assert not analyze(
        "SELECT * FROM orders o JOIN events e ON e.id = o.id WHERE e.event_date > '2026-01-01'", "duckdb", r
    ).blocked


# --- LIMIT rewrite ------------------------------------------------------------


def _limit(sql, n=1000, dialect="duckdb"):
    return enforce_limit(analyze(sql, dialect, rules()), n)


def test_limit_injected_on_outer_query_only():
    rw = _limit("WITH a AS (SELECT * FROM t LIMIT 5000) SELECT * FROM a")
    assert rw.changed
    assert rw.sql.endswith("LIMIT 1000")
    assert "LIMIT 5000" in rw.sql  # inner LIMIT untouched: semantics of the CTE preserved


def test_limit_kept_when_smaller():
    rw = _limit("SELECT * FROM t LIMIT 10")
    assert not rw.changed and rw.sql == "SELECT * FROM t LIMIT 10"


def test_limit_lowered_when_larger():
    rw = _limit("SELECT * FROM t ORDER BY x LIMIT 50000")
    assert rw.changed and "LIMIT 1000" in rw.sql and "ORDER BY x" in rw.sql


def test_limit_on_union_applies_to_whole_union():
    rw = _limit("SELECT a FROM t UNION ALL SELECT a FROM u")
    assert rw.sql == "SELECT a FROM t UNION ALL SELECT a FROM u LIMIT 1000"


def test_fetch_first_is_clamped():
    rw = _limit("SELECT * FROM t FETCH FIRST 5000 ROWS ONLY", dialect="postgres")
    assert rw.changed and "1000" in rw.sql and "5000" not in rw.sql


def test_non_literal_limit_is_an_error():
    rw = _limit("SELECT * FROM t LIMIT (SELECT 5)")
    assert rw.error


def test_unchanged_sql_is_returned_verbatim():
    sql = "select  id from t   limit 3 -- keep my formatting"
    assert _limit(sql).sql == sql


def test_analysis_is_deterministic():
    sql = "WITH a AS (SELECT * FROM users_pii) SELECT * FROM a CROSS JOIN b"
    r = rules(table_block=["users_pii"])
    first = [(f.rule, f.message) for f in analyze(sql, "duckdb", r).findings]
    for _ in range(20):
        assert [(f.rule, f.message) for f in analyze(sql, "duckdb", r).findings] == first


def test_latency_budget_under_30ms():
    """CLAUDE.md: AST + policy checks must add < 30 ms. Checked on every corpus case."""
    import time

    for c in CASES:
        evaluate_case(POLICY, c)  # warm
    worst = 0.0
    for c in CASES:
        t0 = time.perf_counter()
        evaluate_case(POLICY, c)
        worst = max(worst, (time.perf_counter() - t0) * 1000)
    assert worst < 30, f"slowest case took {worst:.1f} ms"
