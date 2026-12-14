"""Required filters (`events` must be filtered on `event_date`) against tautologies,
filters that keep every row, filters in the wrong clause or scope, and the real
filters an analyst writes, in every dialect.

A required filter exists so the warehouse can prune partitions. A predicate that is
true for every row (or every non-null row) prunes nothing, so it must not satisfy the
rule. Selectivity of a real range (`event_date > '1900-01-01'`) is not judged: the
cost rules cover that.
"""

from __future__ import annotations

import re

import pytest

from .common import DIALECTS, Case, check, ids

BYPASSES = {
    "no-where": "",
    "other-column": "WHERE event_type = 'click'",
    "or-true": "WHERE event_date = '2026-06-01' OR TRUE",
    "or-1-eq-1": "WHERE event_date IS NOT NULL OR 1 = 1",
    "or-other-column": "WHERE event_date = '2026-06-01' OR event_type = 'click'",
    "nested-or-true": "WHERE event_type = 'a' AND (event_date > '2026-06-01' OR TRUE)",
    "is-not-null": "WHERE event_date IS NOT NULL",
    "not-is-null": "WHERE NOT event_date IS NULL",
    "self-equal": "WHERE event_date = event_date",
    "self-gte": "WHERE event_date >= event_date",
    "self-between": "WHERE event_date BETWEEN event_date AND event_date",
    "self-in": "WHERE event_date IN (event_date)",
    "neq": "WHERE event_date <> '1900-01-01'",
    "not-equal": "WHERE NOT event_date = '2026-06-01'",
    "not-in": "WHERE event_date NOT IN ('2026-06-01')",
    "not-between": "WHERE event_date NOT BETWEEN '2026-01-01' AND '2026-01-02'",
    "complementary-ranges": "WHERE event_date < '2026-06-01' OR event_date >= '2026-06-01'",
    "complementary-ranges-reversed": "WHERE '2026-06-01' > event_date OR '2026-06-01' <= event_date",
    "overlapping-ranges": "WHERE event_date <= '2026-07-01' OR event_date > '2026-06-01'",
    "range-or-null": "WHERE event_date > '2026-06-01' OR event_date <= '2026-06-01' OR event_date IS NULL",
    "like-percent": "WHERE event_date LIKE '%'",
    "like-percent-percent": "WHERE event_date LIKE '%%'",
    "or-not-same": "WHERE event_date = '2026-06-01' OR NOT event_date = '2026-06-01'",
    "case-true": "WHERE CASE WHEN 1 = 1 THEN TRUE ELSE event_date = '2026-06-01' END",
    "coalesce-true": "WHERE coalesce(event_date = '2026-06-01', TRUE)",
    "is-not-false": "WHERE (event_date = '2026-06-01') IS NOT FALSE",
    "filter-in-having": "GROUP BY event_type HAVING max(event_date) = '2026-06-01'",
    "in-subquery-only": "WHERE event_type IN (SELECT event_date FROM orders)",
    "exists-only": "WHERE EXISTS (SELECT 1 FROM orders WHERE order_date = '2026-06-01')",
    "other-table-alias": "WHERE x.event_date = '2026-06-01'",
}

#: Filters that do restrict rows by event_date.
VALID = {
    "equal": "WHERE event_date = '2026-06-01'",
    "gte": "WHERE event_date >= '2026-06-01'",
    "reversed": "WHERE '2026-06-01' <= event_date",
    "between": "WHERE event_date BETWEEN '2026-06-01' AND '2026-06-30'",
    "in-list": "WHERE event_date IN ('2026-06-01', '2026-06-02')",
    "or-same-column": "WHERE event_date = '2026-06-01' OR event_date = '2026-06-02'",
    "disjoint-ranges": "WHERE event_date < '2026-01-01' OR event_date > '2026-12-01'",
    "and-tautology": "WHERE 1 = 1 AND event_date >= '2026-06-01'",
    "and-other": "WHERE event_type = 'click' AND event_date >= '2026-06-01'",
    "or-of-ands": "WHERE (event_date = '2026-06-01' AND event_type = 'a') OR (event_date = '2026-06-02' AND event_type = 'b')",
    "in-subquery": "WHERE event_date IN (SELECT max(order_date) FROM orders)",
    "cast": "WHERE CAST(event_date AS DATE) >= CAST('2026-06-01' AS DATE)",
    "parenthesized": "WHERE ((event_date >= '2026-06-01'))",
    "like-prefix": "WHERE event_date LIKE '2026-06%'",
    "is-null": "WHERE event_date IS NULL",
    "range-pair": "WHERE event_date >= '2026-06-01' AND event_date < '2026-07-01'",
}

TABLE_FORMS = {
    "plain": ("SELECT count(*) FROM events {W}", "SELECT count(*) FROM events {W}"),
    "aliased": ("SELECT count(*) FROM events e {W}", "SELECT count(*) FROM events e {W}"),
    "in-cte": ("WITH x AS (SELECT event_type FROM events {W}) SELECT count(*) FROM x", None),
    "in-subquery": ("SELECT * FROM (SELECT event_type FROM events {W}) s", None),
    "joined": ("SELECT o.id FROM orders o JOIN events ev ON ev.id = o.id {W}", None),
}


def _qualify(where: str, alias: str) -> str:
    """Qualify the bare event_date references with the table alias (x.event_date stays)."""
    return re.sub(r"(?<![\w.])event_date", alias + "event_date", where) if alias else where


def _cases() -> list[Case]:
    out = []
    for d in DIALECTS:
        for form, (tmpl, _) in TABLE_FORMS.items():
            alias = {"aliased": "e.", "joined": "ev."}.get(form, "")
            for name, w in BYPASSES.items():
                sql = tmpl.format(W=_qualify(w, alias))
                out.append(Case(f"{form}@{name}", sql, d, "block", "required_filter"))
            for name, w in VALID.items():
                sql = tmpl.format(W=_qualify(w, alias))
                out.append(Case(f"{form}@ok-{name}", sql, d, "allow"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
def test_required_filter(case):
    check(case)
