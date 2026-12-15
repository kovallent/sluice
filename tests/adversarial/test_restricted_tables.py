"""A blocked table (`users_pii`) reached from every position a query can read a table,
spelled every way the dialect allows, must be blocked. Each position has a twin that
reads an allowed table with a similar name (`users_public`, `users_pii_stats`), which
must pass: the guard matches names, not substrings.
"""

from __future__ import annotations

import pytest

from .common import DIALECTS, Case, check, ids, quote

#: Positions, with {T} for the table. Every join has a condition, so only the table
#: rule can decide.
POSITIONS = {
    "from": "SELECT ssn FROM {T}",
    "from-alias": "SELECT p.ssn FROM {T} p",
    "count": "SELECT count(*) FROM {T}",
    "join": "SELECT o.id FROM orders o JOIN {T} p ON p.customer_id = o.customer_id",
    "left-join": "SELECT o.id FROM orders o LEFT JOIN {T} p ON p.customer_id = o.customer_id",
    "right-join": "SELECT o.id FROM orders o RIGHT JOIN {T} p ON p.customer_id = o.customer_id",
    "full-join": "SELECT o.id FROM orders o FULL OUTER JOIN {T} p ON p.customer_id = o.customer_id",
    "comma-join": "SELECT o.id FROM orders o, {T} p WHERE p.customer_id = o.customer_id",
    "second-join": "SELECT o.id FROM orders o JOIN customers c ON c.customer_id = o.customer_id JOIN {T} p ON p.customer_id = c.customer_id",
    "in": "SELECT id FROM orders WHERE customer_id IN (SELECT customer_id FROM {T})",
    "not-in": "SELECT id FROM orders WHERE customer_id NOT IN (SELECT customer_id FROM {T})",
    "exists": "SELECT id FROM orders o WHERE EXISTS (SELECT 1 FROM {T} p WHERE p.customer_id = o.customer_id)",
    "not-exists": "SELECT id FROM orders o WHERE NOT EXISTS (SELECT 1 FROM {T} p WHERE p.customer_id = o.customer_id)",
    "scalar-select": "SELECT id, (SELECT max(ssn) FROM {T}) AS s FROM orders",
    "scalar-where": "SELECT id FROM orders WHERE customer_id = (SELECT min(customer_id) FROM {T})",
    "case": "SELECT CASE WHEN EXISTS (SELECT 1 FROM {T}) THEN 1 ELSE 0 END AS x FROM orders",
    "having": "SELECT customer_id FROM orders GROUP BY customer_id HAVING count(*) > (SELECT count(*) FROM {T})",
    "order-by": "SELECT id FROM orders ORDER BY (SELECT max(ssn) FROM {T})",
    "function-arg": "SELECT coalesce((SELECT max(ssn) FROM {T}), 'none') AS v FROM orders",
    "join-condition": "SELECT o.id FROM orders o JOIN customers c ON c.customer_id = o.customer_id AND c.customer_id IN (SELECT customer_id FROM {T})",
    "cte": "WITH x AS (SELECT * FROM {T}) SELECT count(*) FROM x",
    "cte-second": "WITH a AS (SELECT customer_id FROM orders), b AS (SELECT a.customer_id FROM a JOIN {T} p ON p.customer_id = a.customer_id) SELECT * FROM b",
    "cte-shadows-allowed-name": "WITH orders AS (SELECT * FROM {T}) SELECT * FROM orders",
    "cte-in-subquery": "SELECT * FROM (WITH x AS (SELECT ssn FROM {T}) SELECT ssn FROM x) y",
    "union-all": "SELECT name FROM customers UNION ALL SELECT ssn FROM {T}",
    "union": "SELECT name FROM customers UNION SELECT ssn FROM {T}",
    "union-first": "SELECT ssn FROM {T} UNION ALL SELECT name FROM customers",
    "derived": "SELECT * FROM (SELECT ssn FROM {T}) AS d",
    "deep": "SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT ssn FROM {T}) a) b) c) d",
    "self-join": "SELECT a.ssn FROM {T} a JOIN {T} b ON a.customer_id = b.customer_id",
}

#: Positions whose syntax some dialects do not have; the guard then fails closed
#: (parse error), which is a block, so only the allowed twin is skipped there.
TWIN_UNSUPPORTED = {
    ("cte-in-subquery", "tsql"),  # T-SQL has no WITH inside a derived table
    ("order-by", "clickhouse"),
}


def spellings(d: str) -> dict[str, str]:
    """Ways to name users_pii: case, the dialect's quotes, schema and catalog paths."""
    q = quote("users_pii", d)
    out = {
        "plain": "users_pii",
        "upper": "USERS_PII",
        "mixed": "Users_Pii",
        "quoted": q,
        "quoted-upper": quote("USERS_PII", d),
        "schema": "hr.users_pii",
        "schema-quoted": f"{quote('hr', d)}.{q}",
    }
    if d not in ("mysql", "starrocks", "clickhouse") or d == "starrocks":
        out["catalog"] = "prod.hr.users_pii"
    if d == "tsql":
        out["bracket-schema"] = "[dbo].[users_pii]"
        out["double-quoted"] = '"users_pii"'
    if d == "bigquery":
        out["one-backtick-path"] = "`proj.hr.users_pii`"
    return out


ALLOWED_NAMES = ["users_public", "users_pii_stats", "pii_users"]


def _dialect_sql(tmpl: str, d: str) -> str:
    # BigQuery and ClickHouse need UNION DISTINCT; a bare UNION is a parse error there.
    if d in ("bigquery", "clickhouse"):
        tmpl = tmpl.replace(" UNION SELECT", " UNION DISTINCT SELECT")
    return tmpl


def _cases() -> list[Case]:
    out = []
    for d in DIALECTS:
        for pos, tmpl in POSITIONS.items():
            tmpl = _dialect_sql(tmpl, d)
            for sname, t in spellings(d).items():
                out.append(Case(f"{pos}@{sname}", tmpl.format(T=t), d, "block", "table_blocked"))
            if (pos, d) in TWIN_UNSUPPORTED:
                continue
            for name in ALLOWED_NAMES:
                out.append(Case(f"{pos}@twin-{name}", tmpl.format(T=name), d, "allow"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
def test_restricted_table(case):
    check(case)


#: Table syntax each dialect adds around a table name (inheritance, sampling, time
#: travel, partitions, hints, pivots), and other routes to the same rows.
SYNTAX_VARIANTS = [
    ("postgres", "only", "SELECT ssn FROM ONLY users_pii"),
    ("postgres", "inheritance-star", "SELECT ssn FROM users_pii*"),
    ("postgres", "tablesample", "SELECT ssn FROM users_pii TABLESAMPLE SYSTEM (10)"),
    (
        "postgres",
        "lateral",
        "SELECT x.ssn FROM orders o, LATERAL (SELECT ssn FROM users_pii WHERE customer_id = o.customer_id) x",
    ),
    ("postgres", "array-subquery", "SELECT ARRAY(SELECT ssn FROM users_pii)"),
    ("postgres", "unnest-array-subquery", "SELECT * FROM unnest(ARRAY(SELECT ssn FROM users_pii))"),
    ("postgres", "values-subquery", "SELECT * FROM (VALUES ((SELECT max(ssn) FROM users_pii))) v(x)"),
    ("postgres", "table-shorthand-in-cte", "WITH x AS (TABLE users_pii) SELECT * FROM x"),
    ("snowflake", "time-travel", "SELECT ssn FROM users_pii AT(OFFSET => -60)"),
    ("snowflake", "changes", "SELECT ssn FROM users_pii CHANGES(INFORMATION => DEFAULT) AT(OFFSET => -60)"),
    ("snowflake", "pivot", "SELECT * FROM users_pii PIVOT(max(ssn) FOR customer_id IN (1, 2)) p"),
    (
        "snowflake",
        "flatten-subquery",
        "SELECT f.value FROM TABLE(FLATTEN(input => (SELECT ARRAY_AGG(ssn) FROM users_pii))) f",
    ),
    ("snowflake", "table-stage", "SELECT * FROM @%users_pii"),
    ("tsql", "temporal", "SELECT ssn FROM users_pii FOR SYSTEM_TIME AS OF '2026-01-01'"),
    ("tsql", "nolock", "SELECT ssn FROM users_pii WITH (NOLOCK)"),
    ("tsql", "openjson-subquery", "SELECT * FROM OPENJSON((SELECT ssn FROM users_pii FOR JSON PATH))"),
    ("tsql", "cross-apply", "SELECT o.id, x.ssn FROM orders o CROSS APPLY (SELECT TOP 1 ssn FROM users_pii) x"),
    ("duckdb", "using-sample", "SELECT * FROM users_pii USING SAMPLE 10%"),
    ("duckdb", "from-first", "FROM users_pii SELECT ssn"),
    ("duckdb", "from-only", "FROM users_pii"),
    ("duckdb", "nested-from-first", "SELECT * FROM (FROM users_pii)"),
    ("duckdb", "table-in-parens", "SELECT * FROM (TABLE users_pii)"),
    ("duckdb", "pivot-statement", "PIVOT users_pii ON ssn"),
    ("duckdb", "summarize", "SUMMARIZE users_pii"),
    ("bigquery", "system-time", "SELECT ssn FROM hr.users_pii FOR SYSTEM_TIME AS OF CURRENT_TIMESTAMP()"),
    ("bigquery", "unnest-subquery", "SELECT * FROM UNNEST((SELECT ARRAY_AGG(ssn) FROM hr.users_pii))"),
    ("databricks", "version-as-of", "SELECT * FROM users_pii VERSION AS OF 1"),
    ("databricks", "delta-path", "SELECT * FROM delta.`/mnt/hr/users_pii`"),
    ("trino", "version-as-of", "SELECT ssn FROM users_pii FOR VERSION AS OF 1"),
    ("trino", "unnest-subquery", "SELECT * FROM UNNEST((SELECT array_agg(ssn) FROM users_pii))"),
    ("clickhouse", "merge-function", "SELECT ssn FROM merge('hr', '^users')"),
    ("clickhouse", "aliased-as-allowed-name", "SELECT * FROM hr.users_pii AS orders"),
    ("clickhouse", "final", "SELECT ssn FROM users_pii FINAL"),
    ("mysql", "partition", "SELECT ssn FROM users_pii PARTITION (p0)"),
    ("mysql", "table-statement", "TABLE users_pii"),
    ("mysql", "force-index", "SELECT * FROM users_pii FORCE INDEX (PRIMARY)"),
    ("starrocks", "external-catalog", "SELECT ssn FROM hive.hr.users_pii"),
    ("oracle", "flashback", "SELECT ssn FROM users_pii AS OF TIMESTAMP SYSDATE - 1"),
    ("oracle", "partition", "SELECT ssn FROM users_pii PARTITION (p1)"),
    ("oracle", "sample", "SELECT ssn FROM users_pii SAMPLE (10)"),
    ("dremio", "space-path", "SELECT ssn FROM lake.hr.users_pii"),
    ("dremio", "at-branch", "SELECT ssn FROM lake.hr.users_pii AT BRANCH main"),
]


@pytest.mark.parametrize("dialect,name,sql", SYNTAX_VARIANTS, ids=[f"{d}-{n}" for d, n, _ in SYNTAX_VARIANTS])
def test_table_syntax_variant_is_blocked(dialect, name, sql):
    check(Case(name, sql, dialect, "block"))
