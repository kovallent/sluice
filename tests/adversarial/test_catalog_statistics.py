"""Catalog statistics views hold sampled column values (Postgres pg_stats most common
values and histograms, Oracle low/high values and histogram endpoints, MariaDB
column_stats, MySQL histograms, StarRocks min/max). They show values of every column
the identity can read, blocked tables included, so they are blocked by default (owner
decision, 2026-12-14). `tables.allow_catalog_statistics: true` lifts the rule.
"""

from __future__ import annotations

import pytest

from stoplog.ast_guard import TableRef, analyze, table_matches
from stoplog.policy import Policy

from .common import Case, check, quote

VIEWS = {
    "postgres": [
        "pg_stats",
        "pg_catalog.pg_stats",
        "pg_stats_ext",
        "pg_stats_ext_exprs",
        "pg_statistic",
        "pg_catalog.pg_statistic_ext_data",
    ],
    "oracle": [
        "ALL_TAB_COL_STATISTICS",
        "DBA_TAB_COL_STATISTICS",
        "USER_TAB_COL_STATISTICS",
        "SYS.ALL_TAB_HISTOGRAMS",
        "USER_TAB_HISTOGRAMS",
        "ALL_PART_COL_STATISTICS",
        "ALL_SUBPART_HISTOGRAMS",
        "ALL_TAB_COLUMNS",
        "DBA_TAB_COLS",
        "CDB_HISTOGRAMS",
    ],
    "mysql": ["mysql.column_stats", "information_schema.COLUMN_STATISTICS", "INFORMATION_SCHEMA.column_statistics"],
    "starrocks": [
        "_statistics_.column_statistics",
        "_statistics_.histogram_statistics",
        "_statistics_.external_column_statistics",
    ],
}

POSITIONS = {
    "from": "SELECT * FROM {V}",
    "filtered": "SELECT * FROM {V} WHERE 1 = 1",
    "join": "SELECT o.id FROM orders o JOIN {V} s ON s.x = o.id",
    "in-subquery": "SELECT id FROM orders WHERE status IN (SELECT y FROM {V})",
    "cte": "WITH s AS (SELECT * FROM {V}) SELECT count(*) FROM s",
    "union": "SELECT status FROM orders UNION ALL SELECT y FROM {V}",
    "derived": "SELECT * FROM (SELECT * FROM {V}) d",
}

#: Catalog views without column values stay allowed.
SAFE = {
    "postgres": ["information_schema.columns", "information_schema.tables", "pg_catalog.pg_class"],
    "oracle": ["ALL_TABLES", "USER_VIEWS", "ALL_CONSTRAINTS"],
    "mysql": ["information_schema.TABLES", "information_schema.COLUMNS"],
    "starrocks": ["information_schema.tables"],
}


def _quoted(view: str, d: str) -> str:
    return ".".join(quote(p, d) for p in view.split("."))


def _cases() -> list[Case]:
    out = []
    for d, views in VIEWS.items():
        for v in views:
            for pos, tmpl in POSITIONS.items():
                out.append(Case(f"{v}@{pos}", tmpl.format(V=v), d, "block", "catalog_statistics"))
            out.append(Case(f"{v}@quoted", f"SELECT * FROM {_quoted(v, d)}", d, "block", "catalog_statistics"))
            out.append(Case(f"{v}@swapped-case", f"SELECT * FROM {v.swapcase()}", d, "block", "catalog_statistics"))
        for v in SAFE[d]:
            out.append(Case(f"{v}@safe", f"SELECT * FROM {v}", d, "allow"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=[c.param_id for c in CASES])
def test_catalog_statistics(case):
    check(case)


def test_cte_named_like_a_statistics_view_is_not_the_view():
    check(Case("cte", "WITH pg_stats AS (SELECT 1 AS x) SELECT x FROM pg_stats", "postgres", "allow"))


@pytest.mark.parametrize("dialect,view", [(d, v) for d, vs in VIEWS.items() for v in vs[:2]])
def test_policy_can_allow_catalog_statistics(dialect, view):
    rules = Policy.model_validate({"tables": {"allow_catalog_statistics": True}}).guard_rules()
    assert not analyze(f"SELECT * FROM {view}", dialect, rules).blocked


@pytest.mark.parametrize(
    "pattern,ref,expected",
    [
        ("analytics.users_pii", TableRef("orders"), False),  # before the fix: True (blocked every table)
        ("analytics.users_pii", TableRef("users_pii"), True),
        ("analytics.users_pii", TableRef("users_pii", "sales"), False),
        ("prod.analytics.users_pii", TableRef("orders", "analytics"), False),
        ("prod.analytics.users_pii", TableRef("users_pii", "analytics"), True),
        ("*.users_pii", TableRef("users_pii"), True),
        ("information_schema.column_statistics", TableRef("orders"), False),
    ],
)
def test_block_pattern_with_unknown_schema_still_checks_the_name(pattern, ref, expected):
    from stoplog.ast_guard import GuardRules

    assert table_matches(ref, pattern, GuardRules(), unknown_matches=True) is expected
