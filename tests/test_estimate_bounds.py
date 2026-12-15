"""Estimate formulas that keep self-hosted estimates at or above what the engine reads
(measured live in tests/live/test_estimate_accuracy.py)."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from stoplog.adapters.mysql import STALE_STATS_MARGIN, MySQLAdapter, innodb_pages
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


# --- MySQL / MariaDB: every table at its full size, unique lookups exact -------------

ORDERS = ("shop", "orders", 15_220_736, 1_589_248, 100_000, "InnoDB", "")
FULL_ORDERS = math.ceil(math.ceil((ORDERS[2] + ORDERS[3]) / PAGE) * STALE_STATS_MARGIN) + 1


def _mysql(plan: dict, tables=(ORDERS,), auto_recalc="1", flavor="mysql"):
    ad = MySQLAdapter(SimpleNamespace(database="shop", usd_per_tib=6.25), lambda: None)
    ad.flavor = flavor

    def run(sql, params=None, **kw):
        if sql.startswith("EXPLAIN"):
            return ["EXPLAIN"], [[json.dumps(plan)]]
        if sql.startswith("SELECT @@innodb_page_size"):
            return [], [[PAGE, "shop", auto_recalc]]
        return [], [list(t) for t in tables if t[1] in (params or ())]

    ad._run = run
    return ad


def _table(access, rows=1, key=None, name="orders"):
    return {"table_name": name, "access_type": access, "key": key, "rows_examined_per_scan": rows}


@pytest.mark.parametrize(
    "access,key,rows",
    [
        ("ALL", None, 100_000),
        ("ref", "order_date", 3),
        ("range", "PRIMARY", 10),
        ("index", "order_date", 100_000),
        ("eq_ref", "PRIMARY", 1),
        ("index_merge", "a,b", 5),
        ("fulltext", "ft", 1),
        ("ref_or_null", "k", 2),
    ],
)
def test_mysql_any_access_that_may_read_more_than_one_row_prices_the_whole_table(access, key, rows):
    """Row counts in a plan are guesses: a skewed key read 36x the guess live."""
    est = _mysql({"query_block": {"table": _table(access, rows, key)}}).estimate("SELECT * FROM orders")
    assert est.ok and est.bytes == FULL_ORDERS * PAGE
    assert est.details["scans"][0]["priced_as"] == "whole table"


def test_mysql_unique_lookup_is_priced_by_its_descent():
    est = _mysql({"query_block": {"table": _table("const", 1, "PRIMARY")}}).estimate(
        "SELECT * FROM orders WHERE id = 5"
    )
    assert est.ok and 2 * PAGE <= est.bytes <= 6 * PAGE
    assert est.details["scans"][0]["priced_as"] == "unique-key lookup"


def test_mysql_each_access_is_priced_a_table_read_twice_counts_twice():
    plan = {
        "query_block": {
            "nested_loop": [
                {"table": {**_table("const", 1, "PRIMARY"), "table_name": "a"}},
                {"table": {**_table("ALL", 100_000), "table_name": "b"}},
            ]
        }
    }
    est = _mysql(plan).estimate("SELECT * FROM orders a JOIN orders b ON a.id = 5")
    lookup = est.details["scans"][0]["pages"]
    assert est.ok and 2 <= lookup <= 6 and est.bytes == (FULL_ORDERS + lookup) * PAGE
    union = {
        "query_block": {
            "union_result": {
                "query_specifications": [
                    {"query_block": {"table": _table("ALL", 100_000)}},
                    {"query_block": {"table": _table("ALL", 100_000)}},
                ]
            }
        }
    }
    est = _mysql(union).estimate("SELECT * FROM orders UNION ALL SELECT * FROM orders")
    assert est.ok and est.bytes == 2 * FULL_ORDERS * PAGE


def test_mysql_eq_ref_inside_a_join_is_the_whole_table():
    """Its runs come from the outer side's row guess, so it is not a single-row access."""
    customers = ("shop", "customers", 1_000_000, 0, 10_000, "InnoDB", "")
    plan = {
        "query_block": {
            "nested_loop": [
                {"table": _table("ALL", 100_000)},
                {"table": _table("eq_ref", 1, "PRIMARY", name="customers")},
            ]
        }
    }
    est = _mysql(plan, tables=(ORDERS, customers)).estimate(
        "SELECT * FROM orders JOIN customers ON customers.id = orders.customer_id"
    )
    full_customers = math.ceil(math.ceil(customers[2] / PAGE) * STALE_STATS_MARGIN) + 1
    assert est.ok and est.bytes == (FULL_ORDERS + full_customers) * PAGE


@pytest.mark.parametrize(
    "options,auto_recalc",
    [("stats_auto_recalc=0", "1"), ("", "0"), ("stats_persistent=1 stats_auto_recalc=0", "ON"), ("", "OFF")],
)
def test_mysql_sizes_without_automatic_statistics_fail_closed(options, auto_recalc):
    t = (*ORDERS[:6], options)
    est = _mysql({"query_block": {"table": _table("ALL", 100_000)}}, tables=(t,), auto_recalc=auto_recalc).estimate(
        "SELECT * FROM orders"
    )
    assert not est.ok and "STATS_AUTO_RECALC" in est.error


def test_mysql_table_level_auto_recalc_overrides_a_global_off():
    t = (*ORDERS[:6], "stats_auto_recalc=1")
    est = _mysql({"query_block": {"table": _table("ALL", 100_000)}}, tables=(t,), auto_recalc="0").estimate(
        "SELECT * FROM orders"
    )
    assert est.ok


def test_mysql_non_innodb_tables_need_no_statistics():
    t = ("shop", "orders", 1_000_000, 0, 1000, "MEMORY", "")
    est = _mysql({"query_block": {"table": _table("ALL", 1000)}}, tables=(t,), auto_recalc="0").estimate(
        "SELECT * FROM orders"
    )
    assert est.ok


def test_mysql_unsized_table_fails_closed():
    est = _mysql({"query_block": {"table": _table("ALL", 100_000)}}, tables=()).estimate("SELECT * FROM orders")
    assert not est.ok and "fail-closed" in est.error


def test_mariadb_prices_the_same_way():
    plan = {"query_block": {"table": {**_table("ref", 3, "order_date"), "loops": 1}}}
    est = _mysql(plan, flavor="mariadb").estimate("SELECT * FROM orders WHERE order_date = '2026-01-01'")
    assert est.ok and est.bytes == FULL_ORDERS * PAGE
