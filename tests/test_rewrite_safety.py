"""Parser-mismatch defense for the one place Stoplog changes SQL: the LIMIT rewrite.

Stoplog runs the agent's text verbatim unless it has to add or lower the row cap. Then
it runs SQL that sqlglot generates, which nobody has checked yet. These tests hold the
rewrite to the same standard as input: comments are dropped, the generated text must
parse back to the same query, pass every rule again and already carry the cap, and any
failure blocks. They also check that each adapter parses with the sqlglot dialect of its
own engine.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest
import sqlglot
from sqlglot import exp

import stoplog.adapters as adapters_pkg
from stoplog.adapters.base import Adapter
from stoplog.ast_guard import analyze, enforce_limit
from stoplog.engine import Guard

from .adversarial.common import CORPUS, DIALECTS, RULES
from .conftest import FakeAdapter

MAX = 1000


def _rewrite(sql: str, dialect: str, max_rows: int = MAX):
    a = analyze(sql, dialect, RULES)
    assert not a.blocked, [f.rule for f in a.findings if f.severity == "block"]
    return a, enforce_limit(a, max_rows)


def _assert_safe_rewrite(sql: str, dialect: str, max_rows: int = MAX) -> str:
    a, rw = _rewrite(sql, dialect, max_rows)
    assert rw.error is None, rw.error
    if not rw.changed:
        assert rw.sql == sql  # verbatim, never regenerated
        return rw.sql
    again = analyze(rw.sql, dialect, RULES)
    assert not again.blocked, [f.rule for f in again.findings if f.severity == "block"]
    assert again.statement_count == 1 and again.is_read_only
    assert again.parsed.sql(dialect=dialect, comments=False) == rw.sql  # stable text
    second = enforce_limit(again, max_rows)
    assert second.error is None and not second.changed  # the cap is in place
    assert all(not n.comments for n in again.parsed.walk()), "a rewrite must carry no comments"
    return rw.sql


# --- Every allowed corpus query, in every dialect, survives its own rewrite ----------


def _corpus_cases():
    out = []
    for c in CORPUS:
        if c["expect"] != "allow":
            continue
        for d in [c["dialect"]] if "dialect" in c else DIALECTS:
            a = analyze(c["sql"], d, RULES)
            if a.blocked or not a.is_read_only:
                continue  # not portable to this dialect: the dialect matrix covers it
            for max_rows in (1, MAX):
                out.append(pytest.param(c["sql"], d, max_rows, id=f"{d}-{c['id']}-max{max_rows}"))
    return out


@pytest.mark.parametrize("sql,dialect,max_rows", _corpus_cases())
def test_corpus_rewrite_rechecks_clean(sql, dialect, max_rows):
    _assert_safe_rewrite(sql, dialect, max_rows)


# --- LIMIT forms that do not cap total rows ------------------------------------------

UNBOUNDED_LIMITS = [
    ("tsql", "SELECT TOP 10 PERCENT id FROM orders"),
    ("tsql", "SELECT TOP 5 WITH TIES id FROM orders ORDER BY id"),
    ("oracle", "SELECT id FROM orders FETCH FIRST 10 PERCENT ROWS ONLY"),
    ("oracle", "SELECT id FROM orders ORDER BY id FETCH FIRST 5 ROWS WITH TIES"),
    ("postgres", "SELECT id FROM orders ORDER BY id FETCH FIRST 5 ROWS WITH TIES"),
    ("trino", "SELECT id FROM orders ORDER BY id FETCH FIRST 5 ROWS WITH TIES"),
    ("duckdb", "SELECT id FROM orders LIMIT 10%"),
    ("duckdb", "SELECT id FROM orders LIMIT 10 PERCENT"),
    ("clickhouse", "SELECT id FROM orders LIMIT 1 BY id"),
    ("clickhouse", "SELECT id FROM orders ORDER BY id LIMIT 5 WITH TIES"),
]


@pytest.mark.parametrize("dialect,sql", UNBOUNDED_LIMITS, ids=[f"{d}-{s}" for d, s in UNBOUNDED_LIMITS])
def test_limit_that_does_not_cap_rows_gets_an_outer_limit(dialect, sql):
    """A percentage scales with the table, WITH TIES returns every tied row (all of them on
    a constant sort key) and LIMIT n BY caps rows per group. They were treated as a cap
    below max_rows and ran unchanged; each must now be wrapped in an outer LIMIT."""
    out = _assert_safe_rewrite(sql, dialect)
    assert out != sql
    assert "stoplog_limited" in out


@pytest.mark.parametrize(
    "dialect,sql",
    [
        ("tsql", "SELECT TOP 5 id FROM orders"),
        ("oracle", "SELECT id FROM orders FETCH FIRST 5 ROWS ONLY"),
        ("clickhouse", "SELECT id FROM orders LIMIT 5"),
        ("postgres", "SELECT id FROM orders LIMIT 5 OFFSET 2"),
    ],
)
def test_plain_cap_below_max_still_runs_verbatim(dialect, sql):
    a, rw = _rewrite(sql, dialect)
    assert not rw.changed and rw.error is None and rw.sql == sql


# --- Text the generator re-spells ----------------------------------------------------

RESPELLED = [
    # sqlglot turns `--` comments into /* */; a `*/` inside one, or a CR before the line
    # feed, would then be read differently. Comments are dropped from rewrites instead.
    ("postgres", "SELECT id FROM orders -- */ UNION SELECT email FROM customers"),
    ("snowflake", "SELECT id -- x */ y\nFROM orders"),
    ("mysql", "SELECT id FROM orders -- note\r\n"),
    ("clickhouse", "SELECT id FROM orders -- note\r\n"),
    ("mysql", "SELECT id FROM orders # hash comment"),
    ("duckdb", "SELECT id /* inline */ FROM orders /* end */"),
    # Quote forms sqlglot re-writes in another spelling
    ("postgres", "SELECT $$a'b$$ AS x FROM orders"),
    ("postgres", "SELECT E'a\\'b' AS x FROM orders"),
    ("snowflake", "SELECT $$a'b$$ AS x FROM orders"),
    ("bigquery", "SELECT r'a\\b' AS x, '''a'b''' AS y FROM ds.orders"),
    ("oracle", "SELECT q'[a'b]' AS x FROM orders"),
    ("mysql", "SELECT 'a\\'b' AS x, \"c\" AS y FROM orders"),
    ("starrocks", "SELECT 'a\\'b' AS x FROM orders"),
    ("clickhouse", "SELECT 'a\\'b' AS x FROM orders"),
    ("databricks", "SELECT 'a\\'b' AS x FROM orders"),
    # Syntax sqlglot normalizes
    ("snowflake", "SELECT v:a.b::string AS x FROM orders"),
    ("snowflake", "SELECT id FROM orders FETCH 5000"),
    ("snowflake", "SELECT TOP 5000 id FROM orders"),
    ("snowflake", "SELECT id FROM orders SAMPLE (10)"),
    ("mysql", "SELECT id FROM orders LIMIT 10, 5000"),
    ("mysql", "SELECT 0x41 AS h FROM orders"),
    ("postgres", "SELECT 1_000 AS n FROM orders"),
    ("trino", "SELECT id FROM orders OFFSET 2 LIMIT 5000"),
    ("duckdb", "FROM orders SELECT id"),
    ("duckdb", "SELECT id FROM orders USING SAMPLE 10"),
    ("tsql", "SELECT TOP (5000) id FROM orders"),
    ("tsql", "SELECT [a b] FROM orders WITH (NOLOCK) ORDER BY id"),
    ("oracle", "SELECT id FROM orders WHERE ROWNUM <= 5000 ORDER BY id"),
    # Optimizer hints are not comments: an allowed hint must survive
    ("oracle", "SELECT /*+ FULL(o) */ id FROM orders o"),
    ("databricks", "SELECT /*+ BROADCAST(o) */ id FROM orders o"),
]


@pytest.mark.parametrize("dialect,sql", RESPELLED, ids=[f"{d}-{s}" for d, s in RESPELLED])
def test_respelled_text_rechecks_clean(dialect, sql):
    out = _assert_safe_rewrite(sql, dialect)
    assert "--" not in out and "#" not in out.replace("[a b]", "")
    if "/*+" in sql:
        assert "/*+" in out


def test_trino_hex_literal_rewrite_is_refused():
    """Found live: Trino reads 0x41 as 65, sqlglot rewrites it as X'41' (varbinary)."""
    a, rw = _rewrite("SELECT 0x41 AS a FROM orders", "trino")
    assert rw.error and "re-spelled" in rw.error
    a, rw = _rewrite("SELECT 0x41 AS a FROM orders LIMIT 5", "trino")
    assert rw.error is None and not rw.changed  # under the cap it runs verbatim


def test_comment_hiding_a_union_never_becomes_code():
    out = _assert_safe_rewrite("SELECT id FROM orders -- */ UNION SELECT email FROM customers", "postgres")
    assert out == "SELECT id FROM orders LIMIT 1000"


# --- Fail closed when the generator misbehaves ---------------------------------------


def _patch_generation(monkeypatch, fn):
    original = exp.Expression.sql

    def patched(self, dialect=None, **opts):
        text = original(self, dialect=dialect, **opts)
        if opts.get("comments") is False and isinstance(self, exp.Query) and self.parent is None:
            return fn(text)
        return text

    monkeypatch.setattr(exp.Expression, "sql", patched)


@pytest.mark.parametrize(
    "mutation,why",
    [
        (lambda t: t + " UNION ALL SELECT email FROM customers", "rule"),
        (lambda t: t.replace(" LIMIT 1000", ""), "row cap"),
        (lambda t: t.replace("orders", "users_pii"), "rule"),
        (lambda t: t + "; DROP TABLE orders", "rule"),
        (lambda t: t.replace("LIMIT 1000", "LIMIT 1000 /* x */"), "comment"),
        (lambda t: "SELECT", "blocked"),
    ],
    ids=["adds-union", "drops-limit", "renames-table", "stacks-statement", "adds-comment", "garbage"],
)
def test_bad_generated_sql_blocks(monkeypatch, mutation, why):
    _patch_generation(monkeypatch, mutation)
    a, rw = _rewrite("SELECT id FROM orders", "duckdb")
    assert rw.error and "blocked" in rw.error
    assert why in rw.error
    assert not rw.changed and rw.sql == "SELECT id FROM orders"


def test_text_that_parses_back_differently_blocks(monkeypatch):
    calls = []

    def first_call_only(text):
        calls.append(text)
        return text.replace("SELECT id", "SELECT  id") if len(calls) == 1 else text

    _patch_generation(monkeypatch, first_call_only)
    a, rw = _rewrite("SELECT id FROM orders", "duckdb")
    assert rw.error and "different query" in rw.error


def test_generator_crash_blocks(monkeypatch):
    def boom(text):
        raise RuntimeError("generator bug")

    _patch_generation(monkeypatch, boom)
    a, rw = _rewrite("SELECT id FROM orders", "duckdb")
    assert rw.error and "Could not generate" in rw.error


def test_bad_rewrite_blocks_in_the_engine_and_nothing_runs(monkeypatch, policy_factory):
    _patch_generation(monkeypatch, lambda t: t + " UNION ALL SELECT email FROM customers")
    p = policy_factory(columns={"block": ["customers.email"]})
    ad = FakeAdapter()
    o = Guard(p, ad).run("SELECT id FROM orders", agent_id="a", session_id="s")
    assert o.status == "blocked"
    assert any(r["rule"] == "limit" for r in o.reasons)
    assert ad.executed == [] and ad.estimated == []


def test_engine_runs_the_rechecked_rewrite_without_comments(policy_factory):
    ad = FakeAdapter()
    o = Guard(policy_factory(), ad).run(
        "SELECT id FROM orders -- */ UNION SELECT email FROM customers", agent_id="a", session_id="s"
    )
    assert o.status == "rewritten"
    assert ad.executed[0]["sql"] == "SELECT id FROM orders LIMIT 1000"


def test_engine_runs_unchanged_sql_verbatim_with_its_comments(policy_factory):
    ad = FakeAdapter()
    sql = "SELECT id /* why */ FROM orders LIMIT 5"
    o = Guard(policy_factory(), ad).run(sql, agent_id="a", session_id="s")
    assert o.status == "allowed"
    assert ad.executed[0]["sql"] == sql


# --- Each adapter parses with its own engine's dialect --------------------------------

#: Adapter module -> the sqlglot dialect its engine speaks.
EXPECTED_DIALECT = {
    "duckdb": "duckdb",
    "snowflake": "snowflake",
    "bigquery": "bigquery",
    "databricks": "databricks",
    "postgres": "postgres",
    "clickhouse": "clickhouse",
    "trino": "trino",
    "mysql": "mysql",
    "sqlserver": "tsql",
    "oracle": "oracle",
    "starrocks": "starrocks",
    "dremio": "dremio",
}


def _adapter_classes():
    out = {}
    for info in pkgutil.iter_modules(adapters_pkg.__path__):
        if info.name == "base":
            continue
        mod = importlib.import_module(f"stoplog.adapters.{info.name}")
        for _, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, Adapter) and cls is not Adapter and cls.__module__ == mod.__name__:
                out[info.name] = cls
    return out


ADAPTERS = _adapter_classes()


def test_every_adapter_module_is_listed():
    assert set(ADAPTERS) == set(EXPECTED_DIALECT)


@pytest.mark.parametrize("module", sorted(EXPECTED_DIALECT))
def test_adapter_dialect_is_its_engine(module):
    cls = ADAPTERS[module]
    assert cls.dialect == EXPECTED_DIALECT[module]
    d = sqlglot.Dialect.get_or_raise(cls.dialect)
    assert type(d).__name__.lower() == {"tsql": "tsql"}.get(cls.dialect, cls.dialect)


def test_suite_dialect_list_matches_the_adapters():
    """The adversarial and dialect-matrix suites run on DIALECTS; it must cover every adapter."""
    assert set(DIALECTS) == {c.dialect for c in ADAPTERS.values()}


@pytest.mark.parametrize(
    "dialect,expected",
    [
        ("tsql", "SELECT TOP 1000 id FROM orders"),
        ("oracle", "SELECT id FROM orders FETCH FIRST 1000 ROWS ONLY"),
        ("postgres", "SELECT id FROM orders LIMIT 1000"),
    ],
)
def test_engine_parses_and_generates_with_the_adapter_dialect(policy_factory, dialect, expected):
    class Fake(FakeAdapter):
        pass

    Fake.dialect = dialect
    ad = Fake()
    Guard(policy_factory(), ad).run("SELECT id FROM orders", agent_id="a", session_id="s")
    assert ad.executed[0]["sql"] == expected
