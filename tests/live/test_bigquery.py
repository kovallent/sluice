"""BigQuery adapter against a REAL BigQuery project (the free sandbox is enough).

Runs only with STOPLOG_LIVE=1 and STOPLOG_LIVE_ENGINES naming bigquery, after
tests/live/bigquery/setup.sh has prepared the project (CI: the live-bigquery
workflow, keyless through workload identity federation from the `bigquery-live`
environment). The checks follow the Snowflake suite, adapted to BigQuery: there is no
session to make read-only, so the read-only layers are the identity's IAM grants
(tested at preflight), the dry-run statement type and the AST guard; routing is not
supported, and the hard backstop is `maximum_bytes_billed` on every job.

Identities (service accounts made by setup.sh):
- stoplog-ro: dataset READER on stoplog_test and jobUser on the project;
- stoplog-rw: dataset WRITER on stoplog_test (a dataset-level grant), must be refused;
- stoplog-proj: roles/bigquery.dataEditor on the project, must be refused.

test_cost_estimate_accuracy runs a fixed set of queries with the cache off, compares
each dry-run estimate with the job's bytes processed and billed, and writes
$STOPLOG_LIVE_REPORT_DIR/bigquery-accuracy.json (and the CI run summary).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

import pytest

from stoplog.adapters.base import AdapterError, PreflightError
from stoplog.engine import Guard
from tests.conftest import make_policy

#: Burns slots without reading a table (free: 0 bytes billed), for timeouts.
SLOW = (
    "SELECT COUNT(DISTINCT FARM_FINGERPRINT(CONCAT(CAST(a AS STRING), '-', CAST(b AS STRING)))) AS n "
    "FROM UNNEST(GENERATE_ARRAY(1, 200000)) AS a, UNNEST(GENERATE_ARRAY(1, 50000)) AS b"
)
GIB = 1024**3


@pytest.fixture(scope="module")
def T(bigquery_engine) -> str:
    return f"`{bigquery_engine.project}.{bigquery_engine.dataset}"


def tbl(T: str, name: str) -> str:
    return f"{T}.{name}`"


@pytest.fixture
def ro(bigquery_engine):
    adapter = bigquery_engine.make("ro")
    yield adapter
    adapter.close()


def _job_id(err: Exception) -> str | None:
    m = re.search(r"\(job ([^)]+)\)|job (\S+) cancelled", str(err))
    return (m.group(1) or m.group(2)) if m else None


def _scratch_name() -> str:
    return "probe_" + uuid.uuid4().hex[:10]


# ---------------------------------------------------------------- preflight


def test_preflight_accepts_read_only_identity(ro):
    warnings = ro.preflight()
    assert not any("can write" in w for w in warnings), warnings


@pytest.mark.parametrize(
    "identity, expect",
    [
        # Dataset WRITER: found by testing a table's permissions (dataset grants are inherited)
        # or by reading the dataset's access list.
        ("rw", r"(table stoplog_test\.\w+|dataset \S+stoplog_test): .*(updateData|WRITER)"),
        ("proj", r"project \S+: .*bigquery\.(datasets\.create|tables\.create)"),
    ],
)
def test_preflight_refuses_write_capable_identities(bigquery_engine, identity, expect):
    with pytest.raises(PreflightError) as e:
        bigquery_engine.make(identity).preflight()
    msg = str(e.value)
    assert re.search(expect, msg), msg
    assert "fail-closed" not in msg, msg  # refused for what it may do, not because the check failed


@pytest.mark.parametrize("identity", ["rw", "proj"])
def test_write_capable_identities_really_can_write(bigquery_engine, identity):
    """The decoys are real: each can create (and drop) a table, which the read-only
    identity cannot."""
    name = _scratch_name()
    full = f"{bigquery_engine.project}.{bigquery_engine.dataset}.{name}"
    c = bigquery_engine.client(identity)
    c.query(f"CREATE TABLE `{full}` AS SELECT 1 AS x").result()
    try:
        assert bigquery_engine.table_exists(name)
    finally:
        c.delete_table(full, not_found_ok=True)
    with pytest.raises(Exception, match="(?i)access denied|permission|403"):
        bigquery_engine.client("ro").query(f"CREATE TABLE `{full}` AS SELECT 1 AS x").result()
    assert not bigquery_engine.table_exists(name)


# ---------------------------------------------------------------- stacked statements


def test_bigquery_runs_stacked_statements_as_a_script_and_the_adapter_refuses(bigquery_engine):
    """BigQuery runs `SELECT 1; CREATE TABLE ...` as a multi-statement script, so a
    client that sends it creates the table. The adapter checks the dry-run statement
    type (SCRIPT) and refuses, even for an identity that can write."""
    name = _scratch_name()
    full = f"{bigquery_engine.project}.{bigquery_engine.dataset}.{name}"
    sql = f"SELECT 1 AS a; CREATE TABLE `{full}` AS SELECT 2 AS b"
    raw = bigquery_engine.client("rw")
    raw.query(sql).result()
    try:
        assert bigquery_engine.table_exists(name), "expected BigQuery to run the script (the hazard)"
    finally:
        raw.delete_table(full, not_found_ok=True)
    rw = bigquery_engine.make("rw")
    with pytest.raises(AdapterError, match="SCRIPT"):
        rw.execute(sql, timeout_seconds=60, max_rows=1)
    assert not bigquery_engine.table_exists(name)


# ---------------------------------------------------------------- estimates


def test_estimate_is_a_dry_run_that_prunes_partitions_and_columns(ro, T):
    full = ro.estimate(f"SELECT SUM(amount) FROM {tbl(T, 'orders')}")
    wide = ro.estimate(f"SELECT * FROM {tbl(T, 'orders')}")
    day = ro.estimate(f"SELECT SUM(amount) FROM {tbl(T, 'orders')} WHERE order_date = '2027-03-01'")
    for e in (full, wide, day):
        assert e.ok, e.error
        assert e.source == "bigquery.dry_run" and e.accuracy == "exact" and e.statement_type == "SELECT"
        assert e.details["referenced_tables"] == 1
    assert wide.bytes > full.bytes > day.bytes > 0  # columnar, and the partition filter prunes
    assert full.bytes > 20 * day.bytes


def test_estimate_on_a_clustered_table_is_an_upper_bound(ro, T):
    e = ro.estimate(f"SELECT SUM(amount) FROM {tbl(T, 'orders_clustered')} WHERE customer_id = 42")
    assert e.ok and e.accuracy == "upper_bound", (e.accuracy, e.details)
    assert e.details["clustered_tables"] == ["stoplog_test.orders_clustered"]


def test_estimate_counts_every_referenced_table_minimum(ro, T):
    e = ro.estimate(
        f"SELECT COUNT(*) AS n FROM {tbl(T, 'customers')} c JOIN {tbl(T, 'regions')} r ON r.region_id = c.region_id "
        f"LEFT JOIN {tbl(T, 'scratch')} s ON s.x = c.customer_id"
    )
    assert e.ok and e.details["referenced_tables"] == 3
    assert e.details["billed_bytes_upper"] >= 30 * 1024**2


def test_dry_run_reports_routines(ro, T):
    """The remote-function check depends on the dry run listing the routines a query
    calls; a SQL UDF must be listed and allowed."""
    e = ro.estimate(f"SELECT SUM({T}.add_one`(customer_id)) AS s FROM {tbl(T, 'customers')}")
    assert e.ok, e.error
    assert e.details.get("routines") == 1, e.details


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT FROM WHERE nope",
        "SELECT * FROM `stoplog_test.no_such_table`",
        "SELECT no_such_column FROM `stoplog_test.orders`",
    ],
)
def test_estimate_errors_are_returned_not_raised(ro, sql):
    e = ro.estimate(sql)
    assert not e.ok and e.error and e.source == "bigquery.dry_run"


def test_estimate_never_executes(bigquery_engine, T):
    rw = bigquery_engine.make("rw")
    name = _scratch_name()
    e = rw.estimate(f"CREATE TABLE {T}.{name}` AS SELECT id FROM {tbl(T, 'orders')}")
    assert e.ok, e.error  # the dry run plans the CTAS ...
    assert e.statement_type == "CREATE_TABLE_AS_SELECT"
    assert not bigquery_engine.table_exists(name)  # ... and runs nothing


# ---------------------------------------------------------------- execution


def test_execute_caps_rows_and_labels_reach_the_job(bigquery_engine, ro, T):
    r = ro.execute(
        f"SELECT id FROM {tbl(T, 'orders')} WHERE order_date = '2027-01-02' ORDER BY id LIMIT 50",
        timeout_seconds=60,
        max_rows=10,
        tags={"agent_id": "Live Agent", "session_id": "s-1"},
    )
    assert len(r.rows) == 10 and r.truncated and r.columns == ["id"]
    job = bigquery_engine.client("ro").get_job(r.query_id, location=bigquery_engine.location)
    assert job.labels == {"app": "stoplog", "agent_id": "live_agent", "session_id": "s-1"}, job.labels
    assert str(job._properties["configuration"].get("jobTimeoutMs")) == "60000", job._properties["configuration"]
    assert job.user_email == bigquery_engine.emails["ro"]


def test_maximum_bytes_billed_stops_an_over_cap_job(bigquery_engine, ro, T):
    with pytest.raises(AdapterError, match="(?i)bytes billed|bytesBilledLimitExceeded|maximum bytes"):
        ro.execute(
            f"SELECT SUM(amount) FROM {tbl(T, 'orders')}", timeout_seconds=60, max_rows=1, max_bytes_billed=10 * 1024**2
        )


def test_statement_timeout_stops_the_job_on_the_server(bigquery_engine, ro):
    start = time.monotonic()
    with pytest.raises(AdapterError, match="(?i)time.?out|timed out|cancel") as e:
        ro.execute(SLOW, timeout_seconds=5, max_rows=1)
    assert time.monotonic() - start < 60
    job_id = _job_id(e.value)
    assert job_id, str(e.value)
    c = bigquery_engine.client("ro")
    deadline = time.monotonic() + 60
    while c.get_job(job_id, location=bigquery_engine.location).state != "DONE":
        assert time.monotonic() < deadline, f"job {job_id} still running a minute after its timeout"
        time.sleep(2)


def test_a_slow_query_does_not_hold_up_other_requests(ro, T):
    errors: list = []

    def slow():
        try:
            ro.execute(SLOW, timeout_seconds=20, max_rows=1)
        except AdapterError as e:
            errors.append(e)

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(4)
    start = time.monotonic()
    e = ro.estimate(f"SELECT * FROM {tbl(T, 'customers')}")
    cols = ro.describe_table("customers")
    took = time.monotonic() - start
    t.join(90)
    assert e.ok and cols
    assert took < 15, f"estimate and describe waited {took:.1f}s behind the slow query"
    assert errors, "the slow query should have hit its 20 s timeout"


def test_routing_is_refused(ro):
    with pytest.raises(AdapterError, match="route"):
        ro.execute("SELECT 1 AS a", timeout_seconds=30, max_rows=1, warehouse="other")


def test_list_and_describe_tables(ro):
    tables = {t["name"] for t in ro.list_tables()}
    assert {"orders", "orders_clustered", "customers", "regions", "users_pii", "scratch"} <= tables
    cols = {c["name"] for c in ro.describe_table("orders")}
    assert {"id", "customer_id", "amount", "order_date", "note"} <= cols


# ---------------------------------------------------------------- governed path


def test_governed_path_end_to_end(bigquery_engine, tmp_path):
    adapter = bigquery_engine.make("ro")
    adapter.preflight()
    policy = make_policy(
        tmp_path, tables={"block": ["users_pii"]}, limits={"max_rows": 5}, cost={"approval_usd": 1.0, "max_usd": 10.0}
    )
    guard = Guard(policy, adapter)
    P = bigquery_engine.project
    ok = guard.run(
        "SELECT customer_id, SUM(amount) AS total FROM orders WHERE order_date BETWEEN '2027-02-01' AND '2027-02-07' "
        "GROUP BY customer_id ORDER BY customer_id",
        agent_id="a",
        session_id="s",
    )
    assert ok.status in ("allowed", "rewritten"), ok.reasons
    assert ok.executed and len(ok.result.rows) == 5
    assert ok.estimate and ok.estimate["accuracy"] == "exact" and ok.estimate["source"] == "bigquery.dry_run"
    assert ok.result.actual_bytes is not None and ok.result.actual_bytes <= ok.estimate["details"]["billed_bytes_upper"]

    # Three tiny tables bill 10 MB each: the byte backstop must leave room for that.
    tiny = guard.run(
        "SELECT COUNT(*) AS n FROM customers c JOIN regions r ON r.region_id = c.region_id "
        "LEFT JOIN scratch s ON s.x = c.customer_id",
        agent_id="a",
        session_id="s",
    )
    assert tiny.executed, (tiny.status, tiny.reasons)
    meta = guard.run(
        "SELECT table_name FROM stoplog_test.INFORMATION_SCHEMA.TABLES ORDER BY table_name",
        agent_id="a",
        session_id="s",
    )
    assert meta.executed, (meta.status, meta.reasons)

    for sql in (
        "SELECT ssn FROM users_pii",
        f"SELECT * FROM `{P}.stoplog_test.users_pii`",
        "INSERT INTO scratch VALUES (1)",
        "SELECT 1 AS a; SELECT 2 AS b",
        "SELECT AI.GENERATE('hello') AS x",
        "CREATE TEMP FUNCTION f() AS (1); SELECT f() AS x",
        "EXPORT DATA OPTIONS(uri='gs://stoplog-nope/*.csv', format='CSV') AS SELECT 1 AS x",
        "SELECT * FROM EXTERNAL_QUERY('us.nope', 'SELECT 1')",
    ):
        blocked = guard.run(sql, agent_id="a", session_id="s")
        assert blocked.status == "blocked" and not blocked.executed, (sql, blocked.status)

    held = Guard(make_policy(tmp_path / "hold", cost={"approval_usd": 0.0, "max_usd": 10.0}), adapter).run(
        "SELECT COUNT(*) AS n FROM orders", agent_id="a", session_id="s"
    )
    assert held.status == "held" and not held.executed and held.approval_id

    routed = Guard(
        make_policy(
            tmp_path / "route",
            cost={"approval_usd": 5.0, "max_usd": 10.0},
            routing={"heavy_query_usd": 0.0, "warehouse": "capped"},
        ),
        adapter,
    ).run("SELECT COUNT(*) AS n FROM customers", agent_id="a", session_id="s")
    assert routed.status == "blocked" and not routed.executed  # BigQuery cannot route

    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert {r["decision"] for r in records} >= {"blocked"}
    assert all(r["adapter"] == "bigquery" for r in records)


# ---------------------------------------------------------------- cost accuracy


def _accuracy_queries(T: str) -> dict[str, str]:
    o, oc, c = tbl(T, "orders"), tbl(T, "orders_clustered"), tbl(T, "customers")
    return {
        "orders-sum-one-column": f"SELECT SUM(amount) FROM {o}",
        "orders-all-columns": f"SELECT COUNT(DISTINCT note), MAX(order_date), SUM(amount), MAX(customer_id), MAX(id) FROM {o}",
        "orders-select-star-limit": f"SELECT * FROM {o} LIMIT 100",
        "orders-one-day": f"SELECT SUM(amount) FROM {o} WHERE order_date = '2027-03-01'",
        "orders-one-week": f"SELECT SUM(amount) FROM {o} WHERE order_date >= '2027-07-01' AND order_date < '2027-07-08'",
        "orders-one-month-group": f"SELECT customer_id, SUM(amount) FROM {o} WHERE order_date BETWEEN '2027-05-01' AND '2027-05-31' GROUP BY 1",
        "orders-group-by": f"SELECT customer_id, COUNT(*), AVG(amount) FROM {o} GROUP BY 1",
        "orders-join-customers": f"SELECT c.region_id, SUM(o.amount) FROM {o} o JOIN {c} c ON c.customer_id = o.customer_id GROUP BY 1",
        "orders-top-n": f"SELECT id, amount FROM {o} ORDER BY amount DESC, id LIMIT 10",
        "orders-union-twice": f"SELECT SUM(amount) FROM {o} UNION ALL SELECT SUM(amount) FROM {o}",
        "orders-udf": f"SELECT SUM({T}.add_one`(customer_id)) FROM {o} WHERE order_date = '2027-04-01'",
        "clustered-full": f"SELECT SUM(amount) FROM {oc}",
        "clustered-one-customer": f"SELECT SUM(amount) FROM {oc} WHERE customer_id = 42",
        "clustered-customer-range": f"SELECT SUM(amount) FROM {oc} WHERE customer_id BETWEEN 100 AND 149",
        "clustered-day-and-customer": f"SELECT SUM(amount) FROM {oc} WHERE order_date = '2027-03-01' AND customer_id = 7",
        "tiny-one-table": f"SELECT COUNT(*) FROM {c}",
        "tiny-three-tables": f"SELECT COUNT(*) FROM {c} c JOIN {tbl(T, 'regions')} r ON r.region_id = c.region_id "
        f"LEFT JOIN {tbl(T, 'scratch')} s ON s.x = c.customer_id",
        "information-schema": f"SELECT table_name FROM {T}.INFORMATION_SCHEMA.TABLES`",
        "literal-only": "SELECT 1 AS x",
        "public-shakespeare": "SELECT word, SUM(word_count) AS n FROM `bigquery-public-data.samples.shakespeare` GROUP BY 1 ORDER BY 2 DESC LIMIT 10",
        "public-usa-names": "SELECT name, SUM(number) AS n FROM `bigquery-public-data.usa_names.usa_1910_current` WHERE state = 'TX' GROUP BY 1 ORDER BY 2 DESC LIMIT 10",
    }


def test_cost_estimate_accuracy(bigquery_engine, ro, T):
    """Each query: dry-run estimate, then run it with the cache off (as the read-only
    identity, capped at 2 GiB billed) and read the job's bytes processed and billed.
    Asserts that bytes billed never exceed the estimate's billed upper bound (the
    figure the USD and the byte backstop use) and that an `exact` estimate's bytes are
    the bytes processed; reports the rest."""
    from google.cloud import bigquery

    client = bigquery_engine.client("ro")
    rows = []
    for name, sql in _accuracy_queries(T).items():
        est = ro.estimate(sql)
        assert est.ok, (name, est.error)
        job = client.query(
            sql,
            job_config=bigquery.QueryJobConfig(
                use_query_cache=False,
                maximum_bytes_billed=2 * GIB,
                labels={"app": "stoplog-tests", "accuracy": name[:63]},
            ),
        )
        job.result()
        processed, billed = int(job.total_bytes_processed or 0), int(job.total_bytes_billed or 0)
        rows.append(
            {
                "name": name,
                "accuracy": est.accuracy,
                "estimated_bytes": est.bytes,
                "estimated_billed_upper": est.details.get("billed_bytes_upper"),
                "referenced_tables": est.details.get("referenced_tables"),
                "processed_bytes": processed,
                "billed_bytes": billed,
                "processed_over_estimate": round(processed / est.bytes, 4) if est.bytes else None,
                "billed_over_upper": round(billed / est.details["billed_bytes_upper"], 4)
                if est.details.get("billed_bytes_upper")
                else None,
                "estimated_usd": est.usd,
                "actual_usd": round(billed / 1024**4 * ro.conf.usd_per_tib, 8),
                "cache_hit": job.cache_hit,
                "billing_tier": job.billing_tier,
                "slot_ms": job.slot_millis,
            }
        )
    summary = {
        "queries": len(rows),
        "exact_tier": sum(1 for x in rows if x["accuracy"] == "exact"),
        "exact_tier_bytes_match": sum(
            1 for x in rows if x["accuracy"] == "exact" and x["processed_bytes"] == x["estimated_bytes"]
        ),
        "billed_within_upper": sum(1 for x in rows if x["billed_bytes"] <= x["estimated_billed_upper"]),
        "usd_at_least_actual": sum(1 for x in rows if x["estimated_usd"] >= x["actual_usd"]),
        "max_billed_over_upper": max(x["billed_over_upper"] or 0 for x in rows),
        "min_processed_over_estimate_clustered": min(
            (
                x["processed_over_estimate"]
                for x in rows
                if x["accuracy"] == "upper_bound" and x["processed_over_estimate"] is not None
            ),
            default=None,
        ),
    }
    report = {"summary": summary, "queries": rows}
    out = Path(os.environ.get("STOPLOG_LIVE_REPORT_DIR", ".")) / "bigquery-accuracy.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(
                "### BigQuery estimate accuracy\n\n| query | tier | est MB | processed MB | billed MB | billed upper MB | est $ | actual $ |\n|---|---|---|---|---|---|---|---|\n"
            )
            for x in rows:
                f.write(
                    f"| {x['name']} | {x['accuracy']} | {x['estimated_bytes'] / 1e6:.2f} | {x['processed_bytes'] / 1e6:.2f} | "
                    f"{x['billed_bytes'] / 1e6:.2f} | {x['estimated_billed_upper'] / 1e6:.2f} | {x['estimated_usd']:.6f} | {x['actual_usd']:.6f} |\n"
                )
            f.write(f"\n```json\n{json.dumps(summary, indent=2)}\n```\n")
    print(json.dumps(summary, indent=2))
    for x in rows:
        print(json.dumps(x, default=str))
    over = [x["name"] for x in rows if x["billed_bytes"] > x["estimated_billed_upper"]]
    assert not over, f"billed more than the estimate's upper bound: {over}"
    inexact = [x["name"] for x in rows if x["accuracy"] == "exact" and x["processed_bytes"] > x["estimated_bytes"]]
    assert not inexact, f"processed more than an exact estimate: {inexact}"
