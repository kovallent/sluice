"""Snowflake adapter against a REAL Snowflake account.

Runs only with STOPLOG_LIVE=1 and STOPLOG_LIVE_ENGINES naming snowflake, after
tests/live/snowflake/setup.sql has prepared the account (CI: the live-snowflake
workflow, with credentials in the `snowflake-live` environment). The checks follow
the self-hosted conformance suite, adapted to what Snowflake offers: there is no
read-only session, so the read-only layer is the role's grants plus secondary roles
turned off, and routing is supported.

test_cost_estimate_accuracy runs a fixed set of queries, compares each EXPLAIN
estimate with what QUERY_HISTORY reports, and writes the table to
$STOPLOG_LIVE_REPORT_DIR/snowflake-accuracy.json (and the CI run summary).
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from stoplog.adapters.base import AdapterError, PreflightError
from stoplog.adapters.snowflake import _no_secondary_roles
from stoplog.cost import snowflake_usd
from stoplog.engine import Guard
from tests.conftest import make_policy

T = "STOPLOG_TEST.STOPLOG"
# A query that runs for `TIMELIMIT` seconds on the warehouse without scanning data.
SLOW = "SELECT COUNT(*) FROM TABLE(GENERATOR(TIMELIMIT => 40))"


def history(adapter, query_id: str, warehouse: str | None = None, wait: float = 60.0) -> dict:
    """This session's QUERY_HISTORY row for `query_id` (history lags a few seconds)."""
    deadline = time.monotonic() + wait
    while True:
        cols, rows = adapter._query(
            "SELECT * FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY_BY_SESSION(RESULT_LIMIT => 1000)) WHERE QUERY_ID = %s",
            (query_id,),
            warehouse=warehouse,
        )
        if rows:
            row = dict(zip([c.upper() for c in cols], rows[0]))
            if row.get("EXECUTION_STATUS") not in ("RUNNING", "QUEUED", "RESUMING_WAREHOUSE"):
                return row
        if time.monotonic() > deadline:
            raise AssertionError(f"query {query_id} not in QUERY_HISTORY after {wait}s")
        time.sleep(2)


@pytest.fixture
def ro(snowflake_engine):
    adapter = snowflake_engine.make("ro")
    yield adapter
    adapter.close()


# ---------------------------------------------------------------- preflight


@pytest.mark.parametrize("role", ["ACCOUNTADMIN", "SYSADMIN", "SECURITYADMIN"])
def test_preflight_refuses_admin_roles(snowflake_engine, role):
    adapter = snowflake_engine.make(role)
    with pytest.raises(PreflightError, match="admin role"):
        adapter.preflight()
    adapter.close()


@pytest.mark.parametrize("identity, via", [("rw", "STOPLOG_RW"), ("nested", "STOPLOG_RW")])
def test_preflight_refuses_write_capable_roles(snowflake_engine, identity, via):
    adapter = snowflake_engine.make(identity)
    try:
        with pytest.raises(PreflightError) as e:
            adapter.preflight()
        msg = str(e.value)
        # Refused for the INSERT grant, found by reading real SHOW GRANTS output.
        assert "allow_write_grants" in msg and "INSERT" in msg and f"via {via}" in msg, msg
        assert "fail-closed" not in msg, msg
    finally:
        adapter.close()


def test_preflight_accepts_read_only_role(ro):
    warnings = ro.preflight()
    # Snowflake grants Snowsight and agent features to PUBLIC; reported, not refused.
    assert all(w.startswith("account feature privileges") for w in warnings), warnings


# ---------------------------------------------------------------- secondary roles


def test_secondary_roles_are_turned_off(snowflake_engine, ro):
    """The setup gives STOPLOG_CI DEFAULT_SECONDARY_ROLES = ('ALL') and the STOPLOG_RW
    role. A plain STOPLOG_RO session can then write through the secondary role; the
    adapter's session cannot."""
    raw = snowflake_engine.raw("STOPLOG_RO")
    try:
        cur = raw.cursor()
        cur.execute("SELECT CURRENT_SECONDARY_ROLES()")
        secondary = cur.fetchone()[0]
        assert not _no_secondary_roles(secondary), (
            f"expected the CI user's secondary roles to be on (setup.sql step 6), got {secondary}"
        )
        before = snowflake_engine.scratch_count()
        cur.execute(f"INSERT INTO {T}.SCRATCH VALUES (1)")  # the hazard: a 'read-only' session writes
        assert snowflake_engine.scratch_count() == before + 1
    finally:
        raw.close()

    _, rows = ro._query("SELECT CURRENT_SECONDARY_ROLES(), CURRENT_ROLE()")
    assert json.loads(rows[0][0]).get("roles") == "" and rows[0][1] == "STOPLOG_RO"
    before = snowflake_engine.scratch_count()
    with pytest.raises(AdapterError, match="(?i)insufficient privileges|not authorized|does not exist"):
        ro.execute(f"INSERT INTO {T}.SCRATCH VALUES (2)", timeout_seconds=30, max_rows=1)
    assert snowflake_engine.scratch_count() == before


def test_routing_connection_has_secondary_roles_off_too(snowflake_engine, ro):
    _, rows = ro._query(
        "SELECT CURRENT_SECONDARY_ROLES(), CURRENT_WAREHOUSE()", warehouse=snowflake_engine.capped_warehouse
    )
    assert json.loads(rows[0][0]).get("roles") == "" and rows[0][1] == snowflake_engine.capped_warehouse


# ---------------------------------------------------------------- estimates


def test_estimate_comes_from_explain_and_prunes(ro):
    full = ro.estimate(f"SELECT SUM(amount) FROM {T}.ORDERS")
    narrow = ro.estimate(f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date = '2026-03-01'")
    small = ro.estimate(f"SELECT * FROM {T}.CUSTOMERS")
    for e in (full, narrow, small):
        assert e.ok, e.error
        assert e.source == "snowflake.explain" and e.accuracy == "heuristic"
        assert e.details["bytes_accuracy"] == "planner_estimate"
    assert full.bytes > small.bytes > 0
    assert full.details["partitions_total"] > 1, full.details
    # ORDERS is sorted by order_date, so one day's filter prunes most micro-partitions.
    assert narrow.details["partitions_assigned"] < full.details["partitions_assigned"], (narrow.details, full.details)
    assert narrow.bytes < full.bytes


def test_estimate_counts_columns(ro):
    one = ro.estimate(f"SELECT SUM(id) FROM {T}.ORDERS")
    wide = ro.estimate(f"SELECT * FROM {T}.ORDERS")
    assert one.ok and wide.ok
    # Found live 2026-12-14: bytesAssigned is the size of the assigned micro-partitions,
    # all columns included, so it does not shrink when fewer columns are read. It stays
    # an upper bound; it is not column-aware.
    assert wide.bytes >= one.bytes


def test_estimate_counts_repeated_scans(ro):
    once = ro.estimate(f"SELECT SUM(amount) FROM {T}.ORDERS")
    twice = ro.estimate(f"SELECT SUM(amount) FROM {T}.ORDERS UNION ALL SELECT SUM(amount) FROM {T}.ORDERS")
    assert once.ok and twice.ok
    assert twice.bytes >= 2 * once.bytes * 0.99, (once.bytes, twice.bytes)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT FROM WHERE nope",
        f"SELECT * FROM {T}.NO_SUCH_TABLE",
        "SELECT no_such_column FROM STOPLOG_TEST.STOPLOG.ORDERS",
    ],
)
def test_estimate_errors_are_returned_not_raised(ro, sql):
    e = ro.estimate(sql)
    assert not e.ok and e.error and e.source == "snowflake.explain"


def test_estimate_never_executes(snowflake_engine):
    rw = snowflake_engine.make("rw")
    try:
        before = snowflake_engine.scratch_count()
        e = rw.estimate(f"INSERT INTO {T}.SCRATCH SELECT id FROM {T}.ORDERS")
        assert e.ok, e.error  # EXPLAIN compiles the insert ...
        assert snowflake_engine.scratch_count() == before  # ... and runs nothing
    finally:
        rw.close()


def test_estimate_on_shared_sample_data(ro):
    e = ro.estimate("SELECT SUM(l_quantity) FROM SNOWFLAKE_SAMPLE_DATA.TPCH_SF10.LINEITEM")
    assert e.ok, e.error
    assert e.bytes > 100 * 1024**2 and e.details["partitions_total"] > 10


# ---------------------------------------------------------------- execution


def test_execute_caps_rows(ro):
    r = ro.execute(f"SELECT id FROM {T}.ORDERS ORDER BY id LIMIT 50", timeout_seconds=60, max_rows=10)
    assert len(r.rows) == 10 and r.truncated and r.columns == ["ID"]
    assert r.query_id and r.warehouse == "STOPLOG_WH"


def test_statement_timeout_is_enforced(ro):
    start = time.monotonic()
    with pytest.raises(AdapterError, match="(?i)timeout|canceled|cancelled"):
        ro.execute(SLOW, timeout_seconds=3, max_rows=1)
    assert time.monotonic() - start < 30


def test_a_slow_query_does_not_hold_up_other_requests(ro):
    errors: list = []

    def slow():
        try:
            ro.execute(SLOW, timeout_seconds=15, max_rows=1)
        except AdapterError as e:
            errors.append(e)

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(4)  # the slow query is running on the other thread's connection
    start = time.monotonic()
    e = ro.estimate(f"SELECT * FROM {T}.CUSTOMERS")
    cols = ro.describe_table("CUSTOMERS")
    took = time.monotonic() - start
    t.join(60)
    assert e.ok and cols
    assert took < 8, f"estimate and describe waited {took:.1f}s behind the slow query"
    assert errors, "the slow query should have hit its 15 s timeout"


def test_stacked_statements_are_refused_by_the_connector(snowflake_engine):
    rw = snowflake_engine.make("rw")
    try:
        before = snowflake_engine.scratch_count()
        with pytest.raises(AdapterError):
            rw.execute(f"SELECT 1; INSERT INTO {T}.SCRATCH VALUES (3)", timeout_seconds=30, max_rows=1)
        assert snowflake_engine.scratch_count() == before
    finally:
        rw.close()


def test_query_tag_and_timeout_reach_query_history(ro):
    r = ro.execute(
        f"SELECT COUNT(*) AS n FROM {T}.CUSTOMERS",
        timeout_seconds=45,
        max_rows=1,
        tags={"agent_id": "live-agent", "session_id": "s-1", "query_id": "q-1"},
    )
    row = history(ro, r.query_id)
    tag = json.loads(row["QUERY_TAG"])
    assert tag == {"app": "stoplog", "agent_id": "live-agent", "session_id": "s-1", "query_id": "q-1"}
    assert row["WAREHOUSE_NAME"] == "STOPLOG_WH" and row["ROLE_NAME"] == "STOPLOG_RO"
    _, rows = ro._query("SHOW PARAMETERS LIKE 'STATEMENT_TIMEOUT_IN_SECONDS' IN SESSION")
    assert str(rows[0][1]) == "45", rows


def test_estimate_reads_the_real_warehouse(snowflake_engine, ro):
    """SHOW WAREHOUSES on a real account gives the type, size and generation the
    credit model needs, for the default and the routing warehouse."""
    e = ro.estimate(f"SELECT SUM(amount) FROM {T}.ORDERS")
    assert e.ok, e.error
    d = e.details
    assert d["warehouse_type"] == "STANDARD" and d["actual_size"] == "X-SMALL", d
    assert d["generation"] in ("gen1", "gen2", "unknown (priced as gen2)"), d
    routed = ro.estimate_on_warehouse(e, snowflake_engine.capped_warehouse)
    assert routed.ok and routed.usd >= e.usd and routed.details["routed"]["warehouse_type"] == "STANDARD"
    report = os.environ.get("STOPLOG_LIVE_REPORT_DIR")
    if report:
        Path(report).mkdir(parents=True, exist_ok=True)
        (Path(report) / "snowflake-warehouses.json").write_text(
            json.dumps({"default": d, "routed": routed.details["routed"]}, indent=2, default=str)
        )
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(
                "\n### Snowflake warehouses as priced\n\n| warehouse | type | size | generation | credit multiplier |\n|---|---|---|---|---|\n"
            )
            for w in (d, routed.details["routed"]):
                f.write(
                    f"| {w['warehouse']} | {w['warehouse_type']} | {w['actual_size']} | {w['generation']} | {w['credit_multiplier']} |\n"
                )


ADAPTIVE_WH = os.environ.get("SNOWFLAKE_ADAPTIVE_WAREHOUSE", "STOPLOG_ADAPTIVE_WH")


def test_adaptive_warehouse_is_blocked_while_cost_rules_are_on(snowflake_engine, tmp_path):
    """With the optional adaptive warehouse from tests/live/snowflake/adaptive.sql, a
    query on it is blocked. Without it, the same path must block a warehouse that does
    not exist (fail-closed), and the report says adaptive was not covered. Nothing runs
    on either: the estimate is compile-only and SHOW WAREHOUSES is metadata."""
    ad = snowflake_engine.make("ro", warehouse=ADAPTIVE_WH)
    try:
        try:
            ad._warehouse_row(ADAPTIVE_WH)
            exists = True
        except AdapterError:
            exists = False
        sql = f"SELECT COUNT(*) AS n FROM {T}.CUSTOMERS"
        e = ad.estimate(sql)
        assert not e.ok, e
        o = Guard(make_policy(tmp_path), ad).run(sql, agent_id="live", session_id="adaptive")
        assert o.status == "blocked" and not o.executed, o.to_dict()
        if os.environ.get("SNOWFLAKE_ADAPTIVE_REQUIRED") == "1":
            assert exists, (
                f"{ADAPTIVE_WH} is required (SNOWFLAKE_ADAPTIVE_REQUIRED=1) but not visible to the read-only role"
            )
        if exists:
            assert "ADAPTIVE" in e.error and "ADAPTIVE" in o.reasons[0]["message"], (e.error, o.reasons)
            assert any("ADAPTIVE" in w for w in ad.preflight())
        else:
            print(
                f"::warning::{ADAPTIVE_WH} does not exist, so the adaptive block was checked with mocks only; "
                "run tests/live/snowflake/adaptive.sql to cover it live"
            )
        report = os.environ.get("STOPLOG_LIVE_REPORT_DIR")
        if report:
            Path(report).mkdir(parents=True, exist_ok=True)
            (Path(report) / "snowflake-adaptive.json").write_text(
                json.dumps(
                    {"adaptive_warehouse_exists": exists, "estimate_error": e.error, "status": o.status}, indent=2
                )
            )
    finally:
        ad.close()


def test_routed_query_runs_on_the_capped_warehouse(snowflake_engine, ro):
    capped = snowflake_engine.capped_warehouse
    r = ro.execute(
        f"SELECT COUNT(*) AS n FROM {T}.CUSTOMERS",
        timeout_seconds=60,
        max_rows=1,
        warehouse=capped,
        tags={"routed": True},
    )
    assert r.warehouse == capped and r.rows == [[100]]
    row = history(ro, r.query_id, warehouse=capped)
    assert row["WAREHOUSE_NAME"] == capped and json.loads(row["QUERY_TAG"])["routed"] is True


def test_list_and_describe_tables(ro):
    tables = {t["name"] for t in ro.list_tables()}
    assert {"ORDERS", "CUSTOMERS", "USERS_PII", "SCRATCH"} <= tables
    cols = {c["name"] for c in ro.describe_table("ORDERS")}
    assert {"ID", "CUSTOMER_ID", "AMOUNT", "ORDER_DATE"} <= cols


# ---------------------------------------------------------------- governed path


def test_governed_path_end_to_end(snowflake_engine, tmp_path):
    adapter = snowflake_engine.make("ro")
    adapter.preflight()
    policy = make_policy(
        tmp_path,
        tables={"block": ["users_pii"]},
        limits={"max_rows": 5},
        cost={"approval_usd": 1.0, "max_usd": 10.0},
    )
    guard = Guard(policy, adapter)
    try:
        ok = guard.run(
            "SELECT customer_id, SUM(amount) AS total FROM orders GROUP BY customer_id ORDER BY customer_id",
            agent_id="a",
            session_id="s",
        )
        assert ok.status in ("allowed", "rewritten"), ok.reasons
        assert ok.executed and len(ok.result.rows) == 5
        assert ok.estimate and ok.estimate["accuracy"] == "heuristic" and ok.estimate["source"] == "snowflake.explain"

        for sql in (
            "SELECT ssn FROM users_pii",
            "SELECT * FROM STOPLOG_TEST.STOPLOG.USERS_PII",
            "INSERT INTO scratch VALUES (1)",
            "USE SECONDARY ROLES ALL",
            "SELECT 1; SELECT 2",
        ):
            blocked = guard.run(sql, agent_id="a", session_id="s")
            assert blocked.status == "blocked" and not blocked.executed, (sql, blocked.status)

        hold_policy = make_policy(tmp_path / "hold", cost={"approval_usd": 0.0, "max_usd": 10.0})
        held = Guard(hold_policy, adapter).run("SELECT COUNT(*) FROM orders", agent_id="a", session_id="s")
        assert held.status == "held" and not held.executed and held.approval_id

        routed_policy = make_policy(
            tmp_path / "route",
            cost={"approval_usd": 5.0, "max_usd": 10.0},
            routing={"heavy_query_usd": 0.0, "warehouse": snowflake_engine.capped_warehouse},
        )
        routed = Guard(routed_policy, adapter).run("SELECT COUNT(*) AS n FROM customers", agent_id="a", session_id="s")
        assert routed.status == "routed" and routed.executed, (routed.status, routed.reasons)
        assert routed.result.warehouse == snowflake_engine.capped_warehouse
    finally:
        adapter.close()
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert {r["decision"] for r in records} >= {"blocked"}
    assert all(r["adapter"] == "snowflake" for r in records)


# ---------------------------------------------------------------- cost accuracy

S1, S10 = "SNOWFLAKE_SAMPLE_DATA.TPCH_SF1", "SNOWFLAKE_SAMPLE_DATA.TPCH_SF10"
ACCURACY_QUERIES = {
    "orders-sum-one-column": f"SELECT SUM(amount) FROM {T}.ORDERS",
    "orders-all-columns": f"SELECT COUNT(DISTINCT note), MAX(order_date), SUM(amount), MAX(customer_id) FROM {T}.ORDERS",
    "orders-one-day": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date = '2026-03-01'",
    "orders-one-month": f"SELECT customer_id, SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-05-01' AND '2026-05-31' GROUP BY 1",
    "orders-one-month-again": f"SELECT customer_id, SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-05-01' AND '2026-05-31' GROUP BY 1",
    "orders-one-month-no-group": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-05-01' AND '2026-05-31'",
    "orders-one-week": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date >= '2026-07-01' AND order_date < '2026-07-08'",
    "orders-group-by": f"SELECT customer_id, COUNT(*), AVG(amount) FROM {T}.ORDERS GROUP BY 1",
    "orders-self-join": f"SELECT COUNT(*) FROM {T}.ORDERS a JOIN {T}.CUSTOMERS c ON a.customer_id = c.customer_id WHERE c.name LIKE 'name 1%'",
    "orders-top-n": f"SELECT id, amount FROM {T}.ORDERS ORDER BY amount DESC, id LIMIT 10",
    "orders-limit-no-order": f"SELECT * FROM {T}.ORDERS LIMIT 100",
    "sf1-lineitem-sum": f"SELECT SUM(l_extendedprice) FROM {S1}.LINEITEM",
    "sf1-lineitem-q1": f"SELECT l_returnflag, l_linestatus, SUM(l_quantity), SUM(l_extendedprice * (1 - l_discount)), COUNT(*) "
    f"FROM {S1}.LINEITEM WHERE l_shipdate <= DATEADD(day, -90, '1998-12-01'::DATE) GROUP BY 1, 2",
    "sf1-orders-join": f"SELECT o_orderpriority, COUNT(*) FROM {S1}.ORDERS o JOIN {S1}.LINEITEM l ON l.l_orderkey = o.o_orderkey "
    f"WHERE o.o_orderdate >= '1995-01-01' AND o.o_orderdate < '1995-04-01' GROUP BY 1",
    "sf1-customer-point": f"SELECT * FROM {S1}.CUSTOMER WHERE c_custkey = 42",
    "sf10-lineitem-sum": f"SELECT SUM(l_quantity) FROM {S10}.LINEITEM",
    "sf10-lineitem-wide": f"SELECT SUM(l_quantity), SUM(l_extendedprice), SUM(l_discount), SUM(l_tax), MAX(l_comment) FROM {S10}.LINEITEM",
    "sf10-lineitem-shipdate-year": f"SELECT SUM(l_extendedprice) FROM {S10}.LINEITEM WHERE l_shipdate BETWEEN '1996-01-01' AND '1996-12-31'",
    "sf10-orders-group": f"SELECT o_orderstatus, COUNT(*), SUM(o_totalprice) FROM {S10}.ORDERS GROUP BY 1",
    "sf10-join-agg": f"SELECT c_mktsegment, SUM(o_totalprice) FROM {S10}.CUSTOMER c JOIN {S10}.ORDERS o ON o.o_custkey = c.c_custkey GROUP BY 1",
    "sf10-partsupp-scan": f"SELECT SUM(ps_supplycost * ps_availqty) FROM {S10}.PARTSUPP",
}


def test_cost_estimate_accuracy(ro):
    """Each query: EXPLAIN estimate, then run it (no result cache) and read
    QUERY_HISTORY. Asserts that the USD estimate is never below the marginal compute
    the query used (the claim cost rules rely on) and that the warehouse is standard;
    reports the byte error, which is not bounded (see the first live run below)."""
    ro._query("ALTER SESSION SET USE_CACHED_RESULT = FALSE")
    rows = []
    for name, sql in ACCURACY_QUERIES.items():
        est = ro.estimate(sql)
        assert est.ok, (name, est.error)
        raw_plan = ro._query("EXPLAIN USING JSON " + sql)[1][0][0]
        r = ro.execute(sql, timeout_seconds=300, max_rows=100, tags={"accuracy": name})
        h = history(ro, r.query_id)
        scans = _table_scans(ro, r.query_id)
        exec_s = (h.get("EXECUTION_TIME") or 0) / 1000.0
        scanned = int(h.get("BYTES_SCANNED") or 0)
        rows.append(
            {
                "name": name,
                "estimated_bytes": est.bytes,
                "bytes_assigned": est.details.get("bytes_assigned"),
                "pruned_scan_factor": est.details.get("pruned_scan_factor"),
                "scanned_bytes": scanned,
                "bytes_ratio": round(scanned / est.bytes, 4) if est.bytes else None,
                "partitions_assigned": est.details.get("partitions_assigned"),
                "partitions_total": est.details.get("partitions_total"),
                "partitions_scanned": h.get("PARTITIONS_SCANNED"),
                "cache_percent": h.get("PERCENTAGE_SCANNED_FROM_CACHE"),
                "estimated_seconds": est.details.get("estimated_seconds"),
                "estimated_usd": est.usd,
                "execution_seconds": exec_s,
                "elapsed_seconds": (h.get("TOTAL_ELAPSED_TIME") or 0) / 1000.0,
                "warehouse_size": h.get("WAREHOUSE_SIZE"),
                "generation": est.details.get("generation"),
                # Marginal compute on a running X-Small (1 credit/hour), at the configured $/credit
                # times the generation multiplier the estimate assumed (1.0 on generation 1).
                "actual_usd_marginal": round(
                    exec_s / 3600.0 * ro.conf.credit_usd * est.details.get("credit_multiplier", 1.0), 6
                ),
                "throughput_bytes_per_s": round(scanned / exec_s) if exec_s > 0.5 else None,
                "plan_global_stats": json.loads(raw_plan).get("GlobalStats"),
                "table_scans": scans,
                "operator_bytes_scanned": sum(int(x.get("bytes_scanned") or 0) for x in scans),
                "operator_partitions_scanned": sum(int(x.get("partitions_scanned") or 0) for x in scans),
                "history_query_text_matches": (h.get("QUERY_TEXT") or "").strip() == sql.strip(),
                "history_bytes_written_to_result": h.get("BYTES_WRITTEN_TO_RESULT"),
                "history_bytes_spilled": (
                    h.get("BYTES_SPILLED_TO_LOCAL_STORAGE"),
                    h.get("BYTES_SPILLED_TO_REMOTE_STORAGE"),
                ),
            }
        )
    timed = [x for x in rows if x["throughput_bytes_per_s"]]
    summary = {
        "queries": len(rows),
        "operator_bytes_within_estimate": sum(1 for x in rows if x["operator_bytes_scanned"] <= x["estimated_bytes"]),
        "operator_partitions_within_assigned": sum(
            1 for x in rows if x["operator_partitions_scanned"] <= (x["partitions_assigned"] or 0)
        ),
        "history_bytes_within_estimate": sum(1 for x in rows if x["scanned_bytes"] <= x["estimated_bytes"]),
        "max_history_over_estimate": max(
            round(x["scanned_bytes"] / x["estimated_bytes"], 3) for x in rows if x["estimated_bytes"]
        ),
        "median_operator_over_estimate": sorted(
            round(x["operator_bytes_scanned"] / x["estimated_bytes"], 4) for x in rows if x["estimated_bytes"]
        )[len(rows) // 2],
        "median_bytes_ratio": sorted(x["bytes_ratio"] for x in rows if x["bytes_ratio"] is not None)[len(rows) // 2],
        "median_throughput_bytes_per_s": sorted(x["throughput_bytes_per_s"] for x in timed)[len(timed) // 2]
        if timed
        else None,
        "configured_throughput_bytes_per_s": ro.conf.scan_bytes_per_second_per_credit,
        "estimate_at_least_actual": sum(1 for x in rows if x["estimated_usd"] >= x["actual_usd_marginal"]),
        "estimate_no_minimum_at_least_actual": sum(
            1
            for x in rows
            if snowflake_usd(
                x["estimated_bytes"],
                warehouse_size="X-SMALL",
                credit_usd=ro.conf.credit_usd,
                scan_bytes_per_second_per_credit=ro.conf.scan_bytes_per_second_per_credit,
                min_seconds=0,
            )[0]
            >= x["actual_usd_marginal"]
        ),
    }
    report = {"summary": summary, "queries": rows}
    out = Path(os.environ.get("STOPLOG_LIVE_REPORT_DIR", ".")) / "snowflake-accuracy.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(
                "### Snowflake estimate accuracy\n\n| query | est MB | scanned MB | ratio | part. assigned/total | exec s | est $ | marginal $ |\n|---|---|---|---|---|---|---|---|\n"
            )
            for x in rows:
                f.write(
                    f"| {x['name']} | {x['estimated_bytes'] / 1e6:.1f} | {x['scanned_bytes'] / 1e6:.1f} | {x['bytes_ratio']} | "
                    f"{x['partitions_assigned']}/{x['partitions_total']} | {x['execution_seconds']:.2f} | {x['estimated_usd']:.4f} | {x['actual_usd_marginal']:.5f} |\n"
                )
            f.write(f"\n```json\n{json.dumps(summary, indent=2)}\n```\n")
    print(json.dumps(summary, indent=2))
    for x in rows:
        print(json.dumps({k: v for k, v in x.items() if k != "plan_global_stats"}, default=str))
    # Live, 2026-12-14: every TableScan read exactly the partitions compile-time pruning
    # assigned and at most 0.22% more bytes than bytesAssigned, while QUERY_HISTORY's
    # BYTES_SCANNED reported up to 4.2x on range filters (more than the table holds).
    # The estimate bounds what the scans read; QUERY_HISTORY's figure is reported.
    over = [x["name"] for x in rows if x["operator_bytes_scanned"] > x["estimated_bytes"]]
    assert not over, f"a table scan read more than the estimate: {over}"
    extra = [x["name"] for x in rows if x["operator_partitions_scanned"] > (x["partitions_assigned"] or 0)]
    assert not extra, f"a table scan read partitions that compile-time pruning did not assign: {extra}"
    assert all(x["history_query_text_matches"] for x in rows)
    under = [x["name"] for x in rows if x["estimated_usd"] < x["actual_usd_marginal"]]
    assert not under, f"estimated USD below the marginal compute actually used: {under}"
    assert all(str(x["warehouse_size"]).upper().replace("-", "") == "XSMALL" for x in rows), [
        x["warehouse_size"] for x in rows
    ]


# ---------------------------------------------------------------- range-scan probe

RANGE_PROBES = {
    "day-equality": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date = '2026-03-01'",
    "day-as-range": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date >= '2026-03-01' AND order_date < '2026-03-02'",
    "week-string-literals": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date >= '2026-07-01' AND order_date < '2026-07-08'",
    "week-date-literals": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date >= DATE '2026-07-01' AND order_date < DATE '2026-07-08'",
    "week-between": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-07-01' AND '2026-07-07'",
    "week-in-list": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date IN ('2026-07-01', '2026-07-02', '2026-07-03', "
    f"'2026-07-04', '2026-07-05', '2026-07-06', '2026-07-07')",
    "week-count-star": f"SELECT COUNT(*) FROM {T}.ORDERS WHERE order_date >= '2026-07-01' AND order_date < '2026-07-08'",
    "week-all-columns": f"SELECT COUNT(DISTINCT note), SUM(amount), MAX(customer_id), MAX(id) FROM {T}.ORDERS "
    f"WHERE order_date >= '2026-07-01' AND order_date < '2026-07-08'",
    "month-between": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-05-01' AND '2026-05-31'",
    "quarter-between": f"SELECT SUM(amount) FROM {T}.ORDERS WHERE order_date BETWEEN '2026-04-01' AND '2026-06-30'",
}


def _table_scans(ro, query_id: str) -> list[dict]:
    """Per-TableScan operator statistics for a finished query (partitions scanned and
    total, bytes scanned), from GET_QUERY_OPERATOR_STATS."""
    cols, rows = ro._query(
        "SELECT OPERATOR_TYPE, OPERATOR_STATISTICS, OPERATOR_ATTRIBUTES FROM TABLE(GET_QUERY_OPERATOR_STATS(%s))",
        (query_id,),
    )
    out = []
    for op_type, stats, attrs in rows:
        if str(op_type).lower() != "tablescan":
            continue
        s = json.loads(stats) if isinstance(stats, str) else (stats or {})
        a = json.loads(attrs) if isinstance(attrs, str) else (attrs or {})
        out.append(
            {
                "table": a.get("table_name"),
                "columns": a.get("columns"),
                "partitions_scanned": (s.get("pruning") or {}).get("partitions_scanned"),
                "partitions_total": (s.get("pruning") or {}).get("partitions_total"),
                "bytes_scanned": (s.get("io") or {}).get("bytes_scanned"),
                "cache_percent": (s.get("io") or {}).get("percentage_scanned_from_cache"),
            }
        )
    return out


def test_range_scan_probe(ro):
    """Diagnostic for the range-filter gap (live: a one-week range scanned 4x
    bytesAssigned). For each probe, records EXPLAIN's GlobalStats, the TableScan
    operator's own partitions and bytes, and QUERY_HISTORY's BYTES_SCANNED, to
    $STOPLOG_LIVE_REPORT_DIR/snowflake-range-probe.json. Asserts that each TableScan
    read no more partitions than EXPLAIN assigned and no more bytes than the
    estimate; QUERY_HISTORY's figure is recorded but not asserted (it over-reports
    range scans, up to above the whole table)."""
    ro._query("ALTER SESSION SET USE_CACHED_RESULT = FALSE")
    rows = []
    for name, sql in RANGE_PROBES.items():
        est = ro.estimate(sql)
        assert est.ok, (name, est.error)
        gs = json.loads(ro._query("EXPLAIN USING JSON " + sql)[1][0][0]).get("GlobalStats")
        r = ro.execute(sql, timeout_seconds=300, max_rows=10, tags={"probe": name})
        h = history(ro, r.query_id)
        time.sleep(1)
        scans = _table_scans(ro, r.query_id)
        rows.append(
            {
                "name": name,
                "global_stats": gs,
                "estimated_bytes": est.bytes,
                "history_bytes_scanned": int(h.get("BYTES_SCANNED") or 0),
                "table_scans": scans,
            }
        )
    out = Path(os.environ.get("STOPLOG_LIVE_REPORT_DIR", ".")) / "snowflake-range-probe.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2, default=str))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(
                "### Snowflake range-scan probe\n\n| probe | assigned parts | assigned MB | scan parts | scan MB (op) | history MB |\n|---|---|---|---|---|---|\n"
            )
            for x in rows:
                sc = x["table_scans"][0] if x["table_scans"] else {}
                f.write(
                    f"| {x['name']} | {x['global_stats'].get('partitionsAssigned')}/{x['global_stats'].get('partitionsTotal')} | "
                    f"{int(x['global_stats'].get('bytesAssigned', 0)) / 1e6:.1f} | {sc.get('partitions_scanned')}/{sc.get('partitions_total')} | "
                    f"{(sc.get('bytes_scanned') or 0) / 1e6:.1f} | {x['history_bytes_scanned'] / 1e6:.1f} |\n"
                )
    print(json.dumps(rows, indent=2, default=str))
    over = [
        x["name"]
        for x in rows
        if sum(int(s.get("bytes_scanned") or 0) for s in x["table_scans"]) > x["estimated_bytes"]
    ]
    assert not over, f"a table scan read more than the estimate: {over}"
    extra = [
        x["name"]
        for x in rows
        if sum(int(s.get("partitions_scanned") or 0) for s in x["table_scans"])
        > int(x["global_stats"].get("partitionsAssigned") or 0)
    ]
    assert not extra, f"a table scan read partitions that compile-time pruning did not assign: {extra}"
