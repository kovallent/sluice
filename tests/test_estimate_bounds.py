"""Estimate formulas that keep self-hosted estimates at or above what the engine reads
(measured live in tests/live/test_estimate_accuracy.py)."""

from __future__ import annotations

import math
from types import SimpleNamespace

from stoplog.adapters.mysql import innodb_pages
from stoplog.adapters.postgres import INDEX_DESCENT_PAGES, PostgresAdapter

META = (15_220_736, 1_589_248, 100_000)  # data_length, index_length, table_rows
PAGE = 16384


def test_innodb_full_scan_reads_the_whole_clustered_index():
    pages, runs = innodb_pages({"access_type": "ALL"}, 1, META, PAGE, "mysql")
    assert pages == math.ceil(META[0] / PAGE) + 1 and runs == 1


def test_innodb_hash_join_scan_runs_once():
    _, runs = innodb_pages({"access_type": "ALL", "using_join_buffer": "hash join"}, 5000, META, PAGE, "mysql")
    assert runs == 1


def test_innodb_primary_lookup_is_a_descent_per_run():
    pages, runs = innodb_pages(
        {"access_type": "eq_ref", "key": "PRIMARY", "rows_examined_per_scan": 1}, 2000, META, PAGE, "mysql"
    )
    assert runs == 2000 and 2 <= pages <= 5


def test_innodb_secondary_lookup_adds_a_clustered_descent_per_row():
    t = {"access_type": "range", "key": "order_date", "rows_examined_per_scan": 300}
    plain, _ = innodb_pages(t, 1, META, PAGE, "mysql")
    covering, _ = innodb_pages({**t, "using_index": True}, 1, META, PAGE, "mysql")
    assert plain >= covering + 300


def test_mariadb_uses_loops():
    _, runs = innodb_pages(
        {"access_type": "eq_ref", "key": "PRIMARY", "rows": 1, "loops": 777}, 1, META, PAGE, "mariadb"
    )
    assert runs == 777


def _pg(plan):
    a = PostgresAdapter(SimpleNamespace(usd_per_tib=6.25, dbname="db", schema_="s"), lambda: None)
    a._query = lambda sql, params=None: (["QUERY PLAN"], [([{"Plan": plan}],)])
    return a


def test_postgres_counts_repeated_index_probes():
    inner = {
        "Node Type": "Index Scan",
        "Parent Relationship": "Inner",
        "Relation Name": "orders",
        "Plan Rows": 1,
        "Total Cost": 0.3,
    }
    outer = {
        "Node Type": "Seq Scan",
        "Parent Relationship": "Outer",
        "Relation Name": "orders",
        "Plan Rows": 2000,
        "Total Cost": 3000,
    }
    plan = {"Node Type": "Nested Loop", "Total Cost": 5000.0, "Plan Rows": 2000, "Plans": [outer, inner]}
    e = _pg(plan).estimate("SELECT 1")
    assert e.ok, e.error
    assert e.details["repeated_probe_pages"] == 2000 * (INDEX_DESCENT_PAGES + 1)
    assert e.bytes == (5000 + 2000 * (INDEX_DESCENT_PAGES + 1)) * 8192


def test_postgres_single_index_scan_adds_nothing():
    plan = {"Node Type": "Index Scan", "Relation Name": "orders", "Plan Rows": 1, "Total Cost": 8.44}
    e = _pg(plan).estimate("SELECT 1")
    assert e.details["repeated_probe_pages"] == 0 and e.bytes == int(8.44 * 8192)
