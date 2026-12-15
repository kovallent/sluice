"""Adapter conformance suite, run against REAL local servers (see conftest.py).

Every self-hostable adapter must pass the same checks:
- preflight refuses admin and write-capable identities and accepts a read-only one;
- estimates come from the engine's planner, never execute, and turn errors into
  failed estimates instead of raising;
- execution caps rows, enforces the statement timeout on the server, and runs in a
  database-level read-only mode, so a write is refused even for an identity that may
  write and even if the AST guard were bypassed;
- the governed path (Guard) allows, rewrites, blocks and holds as it does on DuckDB.
"""

from __future__ import annotations

import json
import time

import pytest

from stoplog.adapters.base import AdapterError, PreflightError
from stoplog.engine import Guard
from tests.conftest import make_policy


def test_preflight_refuses_admin(engine):
    adapter = engine.make("admin")
    try:
        with pytest.raises(PreflightError) as e:
            adapter.preflight()
        # Refused for what the identity may do, not because the check itself failed.
        assert "fail-closed" not in str(e.value), str(e.value)
    finally:
        adapter.close()


def test_preflight_refuses_identity_with_write_access(engine):
    adapter = engine.make("rw")
    try:
        with pytest.raises(PreflightError) as e:
            adapter.preflight()
        # Dremio OSS makes every user an administrator, so its refusal names allow_admin.
        msg = str(e.value)
        assert ("allow_write_grants" in msg or "allow_admin" in msg) and "fail-closed" not in msg, msg
    finally:
        adapter.close()


def test_preflight_accepts_read_only_identity(engine):
    adapter = engine.make("ro")
    try:
        warnings = adapter.preflight()
        assert isinstance(warnings, list)
        assert not any("read_only is off" in w for w in warnings)
    finally:
        adapter.close()


def test_estimate_comes_from_the_planner(engine):
    adapter = engine.make("ro")
    try:
        big = adapter.estimate(engine.sql["big"])
        small = adapter.estimate(engine.sql["small"])
    finally:
        adapter.close()
    for e in (big, small):
        assert e.ok, e.error
        assert e.accuracy == "heuristic"
        assert e.source.startswith(engine.name if engine.name != "mariadb" else "mariadb")
        assert e.bytes is not None and e.bytes >= 0
        assert e.usd is not None and e.usd >= 0
        json.dumps(e.to_dict())  # audit-safe
    assert big.bytes > small.bytes > 0


def test_estimate_counts_repeated_scans(engine):
    """Reading a table twice must cost about twice as much: Trino's EXPLAIN (TYPE IO)
    lists a table once however often it is scanned, so the adapter scales it up."""
    adapter = engine.make("ro")
    try:
        once = adapter.estimate(engine.sql["many"])
        twice = adapter.estimate(f"{engine.sql['many']} UNION ALL {engine.sql['many']}")
    finally:
        adapter.close()
    assert once.ok and twice.ok, (once.error, twice.error)
    assert twice.bytes >= 1.8 * once.bytes, (once.bytes, twice.bytes)


def test_estimate_errors_are_returned_not_raised(engine):
    adapter = engine.make("ro")
    try:
        e = adapter.estimate(engine.sql["bad"])
    finally:
        adapter.close()
    assert not e.ok and e.error


def test_estimate_never_executes(engine):
    before = engine.scratch_count()
    adapter = engine.make("rw", allow_write_grants=True)
    try:
        adapter.estimate(engine.sql["write"])
    finally:
        adapter.close()
    assert engine.scratch_count() == before


def test_execute_caps_rows(engine):
    adapter = engine.make("ro")
    try:
        r = adapter.execute(engine.sql["many"], timeout_seconds=30, max_rows=10)
    finally:
        adapter.close()
    assert len(r.rows) == 10
    assert r.truncated is True
    assert len(r.columns) == 1
    json.dumps(r.rows)


def test_statement_timeout_is_enforced(engine):
    adapter = engine.make("ro")
    t0 = time.monotonic()
    try:
        with pytest.raises(AdapterError) as e:
            adapter.execute(engine.sql["slow"], timeout_seconds=2, max_rows=10)
    finally:
        adapter.close()
    elapsed = time.monotonic() - t0
    assert "timeout" in str(e.value).lower(), str(e.value)
    assert elapsed < 20, f"timeout took {elapsed:.1f}s"


def test_a_slow_query_does_not_hold_up_other_requests(engine):
    """Each thread gets its own connection, so estimates and schema calls keep working
    while a long query runs."""
    import threading

    adapter = engine.make("ro")
    errors: list[Exception] = []

    def slow():
        try:
            adapter.execute(engine.sql["slow"], timeout_seconds=4, max_rows=1)
        except Exception as e:  # the timeout is expected
            errors.append(e)

    th = threading.Thread(target=slow)
    try:
        th.start()
        time.sleep(1.0)
        t0 = time.monotonic()
        e = adapter.estimate(engine.sql["small"])
        elapsed = time.monotonic() - t0
        assert e.ok and elapsed < 3, (elapsed, e.error)
        assert th.is_alive(), "the slow query finished too early to prove anything"
    finally:
        th.join(30)
        adapter.close()
    assert errors and "timeout" in str(errors[0]).lower()


def test_database_refuses_writes_even_for_a_write_capable_identity(engine):
    """The second read-only layer: the AST guard is not involved here at all."""
    before = engine.scratch_count()
    adapter = engine.make("rw", allow_write_grants=True)
    try:
        with pytest.raises(AdapterError):
            adapter.execute(engine.sql["write"], timeout_seconds=30, max_rows=10)
        # The connection is still usable afterwards.
        r = adapter.execute(engine.sql["many"], timeout_seconds=30, max_rows=1)
        assert len(r.rows) == 1
    finally:
        adapter.close()
    assert engine.scratch_count() == before


def test_routing_is_not_supported(engine):
    adapter = engine.make("ro")
    try:
        assert adapter.supports_routing is False
        with pytest.raises(AdapterError):
            adapter.execute(engine.sql["many"], timeout_seconds=30, max_rows=1, warehouse="other")
    finally:
        adapter.close()


def test_list_and_describe_tables(engine):
    adapter = engine.make("ro")
    try:
        tables = adapter.list_tables()
        target = engine.sql["table"].split(".")
        assert any(t["name"].lower() == target[-1] and t["schema"].lower() == target[-2] for t in tables), tables[:20]
        cols = adapter.describe_table(engine.sql["table"])
    finally:
        adapter.close()
    names = [c["name"].lower() for c in cols]
    assert names and all(c["type"] for c in cols)
    assert any(n in names for n in ("id", "orderkey"))


def test_governed_path_end_to_end(engine, tmp_path):
    adapter = engine.make("ro")
    adapter.preflight()
    policy = make_policy(
        tmp_path,
        tables={"block": ["users_pii", "customer"]},
        limits={"max_rows": 5},
        cost={"approval_usd": 1.0, "max_usd": 10.0},
    )
    guard = Guard(policy, adapter)
    try:
        ok = guard.run(engine.sql["governed_ok"], agent_id="a", session_id="s")
        assert ok.status in ("allowed", "rewritten"), ok.reasons
        assert ok.executed and len(ok.result.rows) == 5
        assert ok.estimate and ok.estimate["accuracy"] == "heuristic"

        blocked = guard.run(engine.sql["governed_blocked"], agent_id="a", session_id="s")
        assert blocked.status == "blocked" and not blocked.executed
        assert any(r["rule"] == "table_blocked" for r in blocked.reasons)

        write = guard.run(engine.sql["write"], agent_id="a", session_id="s")
        assert write.status == "blocked" and not write.executed

        # A tiny approval threshold turns the same query into a hold with the estimate attached.
        hold_policy = make_policy(tmp_path / "hold", cost={"approval_usd": 0.0, "max_usd": 10.0})
        held = Guard(hold_policy, adapter).run(engine.sql["governed_ok"], agent_id="a", session_id="s")
        if held.status != "held" and engine.debug:
            print(held.estimate, "\n", engine.debug())
        assert held.status == "held" and not held.executed and held.approval_id, (
            held.status,
            held.sql,
            (held.estimate or {}).get("details"),
        )
    finally:
        adapter.close()
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert {r["decision"] for r in records} >= {"blocked"}
    assert all(r["adapter"] == adapter.name for r in records)
