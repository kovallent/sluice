"""Estimate accuracy on the self-hosted engines, against what each engine says it read.

For every probe query (tests/live/conftest.py: accuracy_probes), the read-only adapter
estimates it, then the admin runs it and reads the engine's own counters (buffers,
query log, query stats or profile). Both go to
$STOPLOG_LIVE_REPORT_DIR/estimate-accuracy-<engine>.json (CI prints it).

The rule is the same as on the cloud warehouses: an estimate as tight as the planner
allows, but never below what the query reads, by the engine's own counter (see each
measure() in conftest.py). Trino's tpch connector generates data and reports no input
bytes, so Trino's rows are recorded only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.live.conftest import ACCURACY


def _plan_text(name: str, adapter, sql: str) -> str | None:
    """The raw plan, for engines whose scans are sized at the whole table: what it says
    about pruning is what a tighter bound would have to come from."""
    try:
        if name == "starrocks":
            return "\n".join(str(r[0]) for r in adapter._run("EXPLAIN COSTS " + sql)[1])
        if name == "dremio":
            return adapter._explain(sql)
    except Exception as e:  # recorded, not fatal: the estimate itself is what is asserted
        return f"{type(e).__name__}: {e}"
    return None


def test_estimate_accuracy_report(engine):
    measure, probes = ACCURACY[engine.name]
    adapter = engine.make("ro")
    rows = []
    try:
        for name, sql in probes.items():
            est = adapter.estimate(sql)
            row = {
                "name": name,
                "sql": sql,
                "estimate_ok": est.ok,
                "estimated_bytes": est.bytes,
                "estimate_error": est.error,
                "estimate_details": est.details,
            }
            plan = _plan_text(engine.name, adapter, sql)
            if plan:
                row["plan"] = plan[:6000]
            try:
                actual = measure(sql)
                row["actual"] = actual
                if est.ok and est.bytes is not None and actual.get("bytes"):
                    row["estimate_over_actual"] = round(est.bytes / actual["bytes"], 4)
            except Exception as e:  # recorded: the counters are what this probe is learning about
                row["measure_error"] = f"{type(e).__name__}: {str(e)[:300]}"
            rows.append(row)
    finally:
        adapter.close()

    ratios = [r["estimate_over_actual"] for r in rows if "estimate_over_actual" in r]
    report = {
        "engine": engine.name,
        "summary": {
            "probes": len(rows),
            "estimated": sum(r["estimate_ok"] for r in rows),
            "measured": sum("actual" in r for r in rows),
            "estimate_at_least_actual": sum(x >= 1 for x in ratios),
            "min_estimate_over_actual": min(ratios) if ratios else None,
            "max_estimate_over_actual": max(ratios) if ratios else None,
            "under": [r["name"] for r in rows if r.get("estimate_over_actual", 1) < 1],
        },
        "probes": rows,
    }
    out = Path(os.environ.get("STOPLOG_LIVE_REPORT_DIR", "live-report"))
    out.mkdir(parents=True, exist_ok=True)
    (out / f"estimate-accuracy-{engine.name}.json").write_text(json.dumps(report, indent=2, default=str))

    assert all(r["estimate_ok"] for r in rows), [(r["name"], r["estimate_error"]) for r in rows if not r["estimate_ok"]]
    assert all("actual" in r for r in rows), [(r["name"], r.get("measure_error")) for r in rows if "actual" not in r]
    under = [
        (r["name"], r["estimated_bytes"], r["actual"]["bytes"]) for r in rows if r.get("estimate_over_actual", 1) < 1
    ]
    assert not under, f"estimate below what {engine.name} read: {under}"


MYSQL_FAMILY = ["mysql", "mariadb"]


def _admin_cursor(engine):
    """A writable root session (the adapter's own sessions are read-only)."""
    import pymysql

    from tests.live.conftest import ADMIN_PASSWORD, HOST

    port = int(
        os.environ.get(f"STOPLOG_LIVE_{engine.name.upper()}_PORT", {"mysql": "13306", "mariadb": "13307"}[engine.name])
    )
    conn = pymysql.connect(host=HOST, port=port, user="root", password=ADMIN_PASSWORD, autocommit=True)
    return conn, conn.cursor()


@pytest.mark.parametrize("engine_name", MYSQL_FAMILY)
def test_mysql_estimate_covers_a_table_that_grew_since_its_statistics(request, engine_name):
    """Sizes come from InnoDB statistics, which are recalculated once 10% of the rows
    change. Grow a table by 9% with no ANALYZE: the estimate (+10% margin) must still
    cover the table's fresh size."""
    engine = request.getfixturevalue(f"{engine_name}_engine")
    _, cur = _admin_cursor(engine)
    cur.execute("DROP TABLE IF EXISTS stoplog_test.grown")
    cur.execute("CREATE TABLE stoplog_test.grown (id INT PRIMARY KEY, pad CHAR(200)) STATS_PERSISTENT = 1")
    cur.execute("INSERT INTO stoplog_test.grown SELECT id, 'x' FROM stoplog_test.orders WHERE id <= 20000")
    cur.execute("ANALYZE TABLE stoplog_test.grown")
    cur.fetchall()
    cur.execute("INSERT INTO stoplog_test.grown SELECT id + 20000, 'x' FROM stoplog_test.orders WHERE id <= 1800")
    ro = engine.make("ro")
    est = ro.estimate("SELECT * FROM stoplog_test.grown")
    assert est.ok, est.error
    cur.execute("ANALYZE TABLE stoplog_test.grown")
    cur.fetchall()
    cur.execute(
        "SELECT CEIL((data_length + index_length) / @@innodb_page_size) * @@innodb_page_size "
        "FROM information_schema.tables WHERE table_schema = 'stoplog_test' AND table_name = 'grown'"
    )
    fresh = int(cur.fetchone()[0])
    assert est.bytes >= fresh, (est.bytes, fresh, est.details)


@pytest.mark.parametrize("engine_name", MYSQL_FAMILY)
def test_mysql_estimate_fails_closed_without_automatic_statistics(request, engine_name):
    """With STATS_AUTO_RECALC = 0 a table's sizes can trail it without limit."""
    engine = request.getfixturevalue(f"{engine_name}_engine")
    _, cur = _admin_cursor(engine)
    cur.execute("DROP TABLE IF EXISTS stoplog_test.frozen")
    cur.execute("CREATE TABLE stoplog_test.frozen (id INT PRIMARY KEY) STATS_AUTO_RECALC = 0")
    cur.execute("INSERT INTO stoplog_test.frozen VALUES (1), (2), (3)")
    est = engine.make("ro").estimate("SELECT * FROM stoplog_test.frozen")
    assert not est.ok and "STATS_AUTO_RECALC" in est.error
    # A unique-key lookup is sized from the table's statistics too, so it fails as well.
    assert not engine.make("ro").estimate("SELECT * FROM stoplog_test.frozen WHERE id = 1").ok
