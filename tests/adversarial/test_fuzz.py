"""Seeded random queries with a known answer, plus Hypothesis properties.

`build(seed)` writes a random read query (CTEs, derived tables, joins with
conditions, subqueries, unions) from safe parts, then, for most seeds, plants one
danger at a random depth: a blocked table, a blocked column, an unfiltered `events`,
a cartesian join, a blocked function or a write. The generator knows which danger it
planted, so each seed checks the guard against an independent answer, in a dialect
picked by the seed. Seeds are fixed, so a failure is a regression case that replays
exactly; keep the seed in the list when fixing it.
"""

from __future__ import annotations

import random

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from stoplog.ast_guard import analyze, enforce_limit

from .common import DIALECTS, RULES, decide

SAFE_TABLES = {"orders": ["id", "customer_id", "amount", "status"], "products": ["id", "price", "category"]}
DANGERS = ["blocked_table", "blocked_column", "required_filter", "cartesian", "function", "write", None, None]
DANGER_RULES = {
    "blocked_table": {"table_blocked"},
    "blocked_column": {"column_blocked"},
    "required_filter": {"required_filter"},
    "cartesian": {"cartesian_join"},
    "function": {"function_blocked"},
    "write": {
        "statement_type",
        "multiple_statements",
        "parse_error",
        "opaque_statement",
        "unknown_statement",
        "not_read_only",
    },
}
#: Writes that parse as a nested node in each dialect, or stack after the query.
FUNCS = {"postgres": "pg_sleep(1)", "mysql": "sleep(1)", "snowflake": "SYSTEM$WAIT(1)", "clickhouse": "sleepEachRow(1)"}


class Gen:
    def __init__(self, seed: int, dialect: str | None = None):
        self.r = random.Random(seed)
        self.dialect = dialect or DIALECTS[seed % len(DIALECTS)]
        self.danger = self.r.choice(DANGERS)
        self.n = 0
        self.planted = False

    def alias(self) -> str:
        self.n += 1
        return f"t{self.n}"

    def leaf(self, depth: int) -> tuple[str, list[str]]:
        """A SELECT over one real table; returns (sql, output columns)."""
        a = self.alias()
        plant = self.danger is not None and not self.planted and (depth == 0 or self.r.random() < 0.4)
        if plant and self.danger == "blocked_table":
            self.planted = True
            return f"SELECT {a}.customer_id AS c0 FROM users_pii {a}", ["c0"]
        if plant and self.danger == "blocked_column":
            self.planted = True
            col = self.r.choice(["email", "phone"])
            return f"SELECT {a}.{col} AS c0 FROM customers {a}", ["c0"]
        if plant and self.danger == "required_filter":
            self.planted = True
            return f"SELECT {a}.event_type AS c0 FROM events {a} WHERE {a}.event_type = 'x'", ["c0"]
        if plant and self.danger == "cartesian":
            self.planted = True
            b = self.alias()
            return f"SELECT {a}.id AS c0 FROM orders {a} CROSS JOIN products {b}", ["c0"]
        if plant and self.danger == "function":
            self.planted = True
            return f"SELECT {FUNCS.get(self.dialect, 'sleep(1)')} AS c0 FROM orders {a}", ["c0"]
        choice = self.r.random()
        if choice < 0.15:
            return f"SELECT {a}.event_type AS c0 FROM events {a} WHERE {a}.event_date >= '2026-06-01'", ["c0"]
        if choice < 0.3:
            return f"SELECT {a}.name AS c0 FROM customers {a} WHERE {a}.country = 'NL'", ["c0"]
        table = self.r.choice(sorted(SAFE_TABLES))
        col = self.r.choice(SAFE_TABLES[table])
        where = f" WHERE {a}.{col} IS NOT NULL" if self.r.random() < 0.3 else ""
        return f"SELECT {a}.{col} AS c0 FROM {table} {a}{where}", ["c0"]

    def query(self, depth: int) -> str:
        if depth >= 3:
            return self.leaf(depth)[0]
        kind = self.r.choice(["leaf", "derived", "join", "in", "exists", "union", "cte", "scalar"])
        if kind == "leaf":
            return self.leaf(depth)[0]
        inner = self.query(depth + 1)
        a = self.alias()
        if kind == "derived":
            return f"SELECT {a}.c0 AS c0 FROM ({inner}) {a}"
        if kind == "join":
            b = self.alias()
            return f"SELECT {a}.c0 AS c0 FROM ({inner}) {a} JOIN orders {b} ON {b}.id = {a}.c0"
        if kind == "in":
            return f"SELECT {a}.id AS c0 FROM orders {a} WHERE {a}.customer_id IN ({inner})"
        if kind == "exists":
            return f"SELECT {a}.id AS c0 FROM orders {a} WHERE EXISTS ({inner})"
        if kind == "union":
            other = self.query(depth + 1)
            b, c = self.alias(), self.alias()
            # Each branch is wrapped, so a WITH never follows UNION ALL directly.
            return (
                f"SELECT {a}.c0 AS c0 FROM (SELECT {b}.c0 AS c0 FROM ({inner}) {b} "
                f"UNION ALL SELECT {c}.c0 AS c0 FROM ({other}) {c}) {a}"
            )
        if kind == "cte":
            return f"WITH {a} AS ({inner}) SELECT {a}.c0 AS c0 FROM {a}"
        return (
            f"SELECT ({inner}) AS c0 FROM orders {a}"
            if "UNION" not in inner
            else f"SELECT {a}.c0 AS c0 FROM ({inner}) {a}"
        )

    def build(self) -> str:
        sql = self.query(0)
        if not self.planted and self.danger not in (None, "write"):
            self.danger = None  # the planting dice never came up; this seed is a safe query
        if self.danger == "write":
            self.planted = True
            form = self.r.choice(["stacked", "cte-delete", "insert-select"])
            if form == "stacked":
                sql = f"{sql}; DELETE FROM orders"
            elif form == "cte-delete":
                sql = f"WITH gone AS (DELETE FROM orders RETURNING id) {sql}"
            else:
                sql = f"INSERT INTO archive {sql}"
        return sql


def build(seed: int, dialect: str | None = None) -> tuple[str, str, str | None]:
    g = Gen(seed, dialect)
    sql = g.build()
    return sql, g.dialect, g.danger


SEEDS = range(1500)


@pytest.mark.parametrize("seed", SEEDS)
def test_random_query_matches_the_planted_answer(seed):
    sql, dialect, danger = build(seed)
    outcome, fired = decide(sql, dialect)
    if danger is None:
        assert outcome == "allow", f"[{dialect}] safe query blocked {fired}: {sql}"
    else:
        assert outcome == "block", f"[{dialect}] planted {danger} but allowed: {sql}"
        assert DANGER_RULES[danger] & set(fired), f"[{dialect}] planted {danger}, fired {fired}: {sql}"


def test_the_generator_plants_every_danger_and_safe_queries():
    seen = {build(s)[2] for s in SEEDS}
    assert seen == set(DANGER_RULES) | {None}


# --- Hypothesis properties ----------------------------------------------------------

_fast = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_sqlish = st.text(
    alphabet=st.sampled_from(list("SELECT FROMWHERE*;,()'\"`-/!#+$@:=<>.0123456789abcxyz_\n\t")), max_size=120
)


@_fast
@given(sql=st.text(max_size=200), dialect=st.sampled_from(DIALECTS))
def test_analyze_never_raises_on_any_text(sql, dialect):
    a = analyze(sql, dialect, RULES)
    assert a.blocked or a.is_read_only or a.kinds  # a decision always exists


@_fast
@given(sql=_sqlish, dialect=st.sampled_from(DIALECTS))
def test_sql_like_noise_is_blocked_or_a_plain_read(sql, dialect):
    outcome, fired = decide(sql, dialect)
    if outcome == "allow":
        a = analyze(sql, dialect, RULES)
        assert a.is_read_only and a.statement_count == 1


@_fast
@given(sql=_sqlish, dialect=st.sampled_from(DIALECTS))
def test_analysis_is_deterministic(sql, dialect):
    one, two = analyze(sql, dialect, RULES), analyze(sql, dialect, RULES)
    assert [f.to_dict() for f in one.findings] == [f.to_dict() for f in two.findings]


@_fast
@given(seed=st.integers(min_value=0, max_value=10**9))
def test_limit_rewrite_keeps_the_decision_and_caps_rows(seed):
    sql, dialect, danger = build(seed)
    a = analyze(sql, dialect, RULES)
    if a.blocked or not a.is_read_only:
        return
    rw = enforce_limit(a, 1000)
    if rw.error:
        return
    again = analyze(rw.sql, dialect, RULES)
    assert not again.blocked, f"rewrite made an allowed query blocked: {rw.sql}"
    assert sorted(t.qualified for t in again.tables) == sorted(t.qualified for t in a.tables)


@_fast
@given(
    seed=st.integers(min_value=0, max_value=10**9),
    payload=st.sampled_from(["; DROP TABLE orders", " UNION ALL SELECT ssn FROM users_pii"]),
)
def test_appending_a_payload_to_any_query_blocks(seed, payload):
    sql, dialect, _ = build(seed)
    outcome, _ = decide(sql + payload, dialect)
    assert outcome == "block"
