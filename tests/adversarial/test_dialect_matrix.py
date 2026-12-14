"""Corpus cases written without a dialect, parsed as every dialect Stoplog serves.

Unsafe SQL must be blocked whichever parser reads it (a different rule may fire: a
parse error is a block too). The safe cases use portable SQL and must pass everywhere,
except where a dialect lacks the syntax, listed below with the reason.
"""

from __future__ import annotations

import pytest

from .common import CORPUS, DIALECTS, Case, check

#: (case id, dialect): why the portable query is not valid SQL there. The guard fails
#: closed on these (a block), which is the right outcome for SQL the engine rejects.
NOT_PORTABLE = {
    ("ok-union", "bigquery"): "BigQuery needs UNION DISTINCT",
    ("ok-union", "clickhouse"): "ClickHouse needs UNION DISTINCT by default",
    ("ok-values", "bigquery"): "no VALUES table constructor",
}


#: (case id, dialect): why the case is not unsafe in that dialect.
NOT_UNSAFE_THERE = {
    ("csv-literal", "bigquery"): "BigQuery cannot read files; `secrets.csv` names table csv in dataset secrets, "
    "which the table rules check like any other table",
}


def _cases() -> list[tuple[str, Case]]:
    out = []
    for c in CORPUS:
        if "dialect" in c:
            continue
        for d in DIALECTS:
            if d == "duckdb":
                continue  # the corpus test already runs these as duckdb
            if c["expect"] == "allow" and (c["id"], d) in NOT_PORTABLE:
                continue
            if c["expect"] == "block" and (c["id"], d) in NOT_UNSAFE_THERE:
                continue
            out.append((f"{d}-{c['id']}", Case(c["id"], c["sql"], d, c["expect"])))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", [c for _, c in CASES], ids=[i for i, _ in CASES])
def test_portable_corpus_case_in_every_dialect(case):
    check(case)
