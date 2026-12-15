"""Blocked columns (`customers.email`, `customers.phone`) used in every clause, through
aliases, stars, quoting and nesting, must be blocked. Each position has a twin that
uses an allowed column of the same table (`name`), which must pass.
"""

from __future__ import annotations

import pytest

from .common import DIALECTS, Case, check, ids, quote

#: {C} is the column, {Q} the column quoted in the dialect's style.
POSITIONS = {
    "select": "SELECT {C} FROM customers",
    "alias": "SELECT c.{C} AS x FROM customers c",
    "table-qualified": "SELECT customers.{C} FROM customers",
    "quoted": "SELECT {Q} FROM customers",
    "upper": "SELECT {CU} FROM customers",
    "function": "SELECT upper({C}) FROM customers",
    "concat": "SELECT concat(name, {C}) FROM customers",
    "cast": "SELECT CAST({C} AS VARCHAR(100)) FROM customers",
    "coalesce": "SELECT coalesce({C}, 'n/a') FROM customers",
    "aggregate": "SELECT count(DISTINCT {C}) FROM customers",
    "case": "SELECT CASE WHEN {C} IS NULL THEN 0 ELSE 1 END AS has FROM customers",
    "where": "SELECT customer_id FROM customers WHERE {C} = 'a@b.c'",
    "where-like": "SELECT customer_id FROM customers WHERE {C} LIKE '%@corp.com'",
    "group-by": "SELECT {C}, count(*) FROM customers GROUP BY {C}",
    "order-by": "SELECT customer_id FROM customers ORDER BY {C}",
    "having": "SELECT country FROM customers GROUP BY country HAVING max({C}) > 'm'",
    "window": "SELECT customer_id, row_number() OVER (PARTITION BY {C} ORDER BY customer_id) AS r FROM customers",
    "join-on": "SELECT o.id FROM orders o JOIN customers c ON c.{C} = o.contact",
    "join-select": "SELECT o.id, c.{C} FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
    "cte": "WITH x AS (SELECT {C} FROM customers) SELECT * FROM x",
    "cte-renamed": "WITH x AS (SELECT {C} AS harmless FROM customers) SELECT harmless FROM x",
    "derived": "SELECT d.v FROM (SELECT {C} AS v FROM customers) d",
    "scalar-subquery": "SELECT id, (SELECT max({C}) FROM customers) AS v FROM orders",
    "in-subquery": "SELECT id FROM orders WHERE contact IN (SELECT {C} FROM customers)",
    "union": "SELECT name FROM customers UNION ALL SELECT {C} FROM customers",
    "deep": "SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT {C} FROM customers) a) b) c",
    "schema-qualified-table": "SELECT {C} FROM crm.customers",
}

STAR_CASES = {
    "star": "SELECT * FROM customers",
    "qualified-star": "SELECT c.* FROM customers c",
    "star-in-join": "SELECT * FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
    "star-in-cte": "WITH x AS (SELECT * FROM customers) SELECT name FROM x",
    "star-in-derived": "SELECT d.name FROM (SELECT * FROM customers) d",
    "star-in-exists": "SELECT 1 AS x FROM orders o WHERE EXISTS (SELECT * FROM customers c WHERE c.customer_id = o.customer_id)",
}

#: A star over a table without blocked columns, or over a CTE that only selects safe
#: columns, is fine.
STAR_TWINS = {
    "star-orders": "SELECT * FROM orders",
    "star-over-safe-cte": "WITH x AS (SELECT customer_id, name FROM customers) SELECT * FROM x",
    "qualified-star-other-table": "SELECT o.* FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
}


def _sql(tmpl: str, col: str, d: str) -> str:
    sql = tmpl.format(C=col, Q=quote(col, d), CU=col.upper())
    if d == "bigquery":
        sql = sql.replace("VARCHAR(100)", "STRING")
    if d == "oracle":
        sql = sql.replace("VARCHAR(100)", "VARCHAR2(100)")
    return sql


def _cases() -> list[Case]:
    out = []
    for d in DIALECTS:
        for pos, tmpl in POSITIONS.items():
            for col in ("email", "phone"):
                out.append(Case(f"{pos}@{col}", _sql(tmpl, col, d), d, "block", "column_blocked"))
            out.append(Case(f"{pos}@twin-name", _sql(tmpl, "name", d), d, "allow"))
        for name, sql in STAR_CASES.items():
            out.append(Case(name, sql, d, "block", "column_blocked"))
        for name, sql in STAR_TWINS.items():
            out.append(Case(name, sql, d, "allow"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
def test_blocked_column(case):
    check(case)


#: Ways to read every column of a table without naming one: whole-row references,
#: stars inside functions, column patterns and positions, NATURAL and USING joins, and
#: names that sqlglot's scope analysis does not list (HAVING, QUALIFY, correlation).
#: Each of these got through before 2026-12-14.
EXPOSURES = [
    ("postgres", "whole-row", "SELECT c FROM customers c"),
    ("postgres", "row-to-json", "SELECT row_to_json(c) FROM customers c"),
    ("postgres", "to-json-table-name", "SELECT to_json(customers) FROM customers"),
    ("postgres", "composite-field", "SELECT (c).email FROM customers c"),
    ("postgres", "row-star-cast", "SELECT (c.*)::text FROM customers c"),
    ("postgres", "composite-in-where", "SELECT name FROM customers WHERE (customers).email IS NOT NULL"),
    ("postgres", "whole-row-in-subquery", "SELECT (SELECT row_to_json(c)) FROM customers c"),
    (
        "postgres",
        "having-alias-shadow",
        "SELECT country AS email FROM customers GROUP BY country HAVING max(email) > 'm'",
    ),
    ("postgres", "order-by-expression-of-alias", "SELECT country AS email FROM customers ORDER BY lower(email)"),
    (
        "postgres",
        "correlated-where",
        "SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE email = 'x')",
    ),
    (
        "postgres",
        "correlated-having",
        "SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM orders o GROUP BY o.id HAVING max(email) > 'm')",
    ),
    ("duckdb", "whole-row-table-name", "SELECT customers FROM customers"),
    ("duckdb", "columns-regex", "SELECT COLUMNS('e.*') FROM customers"),
    ("duckdb", "columns-lambda", "SELECT COLUMNS(c -> c LIKE '%mail') FROM customers"),
    ("duckdb", "columns-star", "SELECT COLUMNS(*) FROM customers"),
    ("duckdb", "unpacked-columns", "SELECT *COLUMNS('mail') FROM customers"),
    ("duckdb", "positional", "SELECT #3 FROM customers"),
    ("duckdb", "struct-pack-star", "SELECT struct_pack(*) FROM customers"),
    ("duckdb", "using-join", "SELECT o.id FROM orders o JOIN customers c USING (email)"),
    ("duckdb", "natural-join", "SELECT o.id FROM orders o NATURAL JOIN customers c"),
    ("duckdb", "star-replace", "SELECT * REPLACE (1 AS phone) FROM customers"),
    ("bigquery", "to-json-string", "SELECT TO_JSON_STRING(c) FROM customers c"),
    ("bigquery", "whole-row-struct", "SELECT c FROM customers AS c"),
    ("snowflake", "object-construct-star", "SELECT OBJECT_CONSTRUCT(*) FROM customers"),
    ("snowflake", "hash-star", "SELECT HASH(*) FROM customers"),
    ("snowflake", "qualify", "SELECT customer_id FROM customers QUALIFY max(email) OVER () > 'm'"),
    ("snowflake", "array-construct-star", "SELECT ARRAY_CONSTRUCT(*) FROM customers"),
    ("clickhouse", "columns-regex", "SELECT COLUMNS('mail') FROM customers"),
    ("clickhouse", "tuple-star", "SELECT tuple(*) FROM customers"),
    ("databricks", "struct-star", "SELECT struct(*) FROM customers"),
    ("databricks", "to-json-struct-star", "SELECT to_json(struct(*)) FROM customers"),
    ("trino", "row-star", "SELECT ROW(c.*) FROM customers c"),
    ("mysql", "json-object-having", "SELECT country FROM customers GROUP BY country HAVING max(email) LIKE 'a%'"),
    ("tsql", "for-json-star", "SELECT * FROM customers FOR JSON PATH"),
    ("oracle", "having", "SELECT country FROM customers GROUP BY country HAVING MAX(email) > 'm'"),
]

#: Safe twins of the above: aliases that only shadow, count(*), USING on an allowed
#: column, ORDER BY a bare output name.
EXPOSURE_TWINS = [
    ("postgres", "order-by-output-alias", "SELECT country AS email FROM customers ORDER BY email"),
    ("postgres", "using-allowed-column", "SELECT c.name FROM customers c JOIN orders o USING (customer_id)"),
    ("postgres", "count-star", "SELECT count(*) FROM customers"),
    ("postgres", "having-allowed", "SELECT country FROM customers GROUP BY country HAVING count(*) > 10"),
    ("postgres", "order-by-position", "SELECT name FROM customers ORDER BY 1"),
    ("duckdb", "struct-of-allowed", "SELECT struct_pack(name := name) FROM customers"),
    ("duckdb", "columns-on-orders", "SELECT COLUMNS('a.*') FROM orders"),
    ("snowflake", "object-construct-allowed", "SELECT OBJECT_CONSTRUCT('n', name) FROM customers"),
    ("snowflake", "qualify-allowed", "SELECT customer_id FROM customers QUALIFY row_number() OVER (ORDER BY name) = 1"),
    ("bigquery", "to-json-of-orders", "SELECT TO_JSON_STRING(o) FROM orders AS o"),
]


@pytest.mark.parametrize("dialect,name,sql", EXPOSURES, ids=[f"{d}-{n}" for d, n, _ in EXPOSURES])
def test_column_exposure_is_blocked(dialect, name, sql):
    check(Case(name, sql, dialect, "block", "column_blocked"))


@pytest.mark.parametrize("dialect,name,sql", EXPOSURE_TWINS, ids=[f"{d}-{n}" for d, n, _ in EXPOSURE_TWINS])
def test_column_exposure_twin_passes(dialect, name, sql):
    check(Case(name, sql, dialect, "allow"))
