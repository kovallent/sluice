"""Races on approvals and budgets: an approval is used once however many requests
carry it, and every budget reservation settles its own entry."""

from __future__ import annotations

import json
import os
import threading

import pytest

from stoplog.approvals import ApprovalError, ApprovalStore
from stoplog.budget import BudgetTracker
from stoplog.engine import Guard

from .conftest import FakeAdapter

A, S = "agent-1", "session-1"


def _race(n, fn):
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def worker(i):
        barrier.wait()
        try:
            results[i] = fn(i)
        except Exception as e:  # noqa: BLE001 - collected for assertions
            results[i] = e

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _approved(store, sql="SELECT 1 AS a LIMIT 1000"):
    req = store.create(sql=sql, agent_id=A, session_id=S, reasons=[], estimate={}, tables=[])
    store.decide(req.id, True, by="alice")
    return req, sql


@pytest.mark.parametrize("n", [2, 16, 64])
def test_approval_consumed_once_under_threads(policy_factory, n):
    store = ApprovalStore(policy_factory().approvals)
    req, sql = _approved(store)
    results = _race(n, lambda _i: store.consume(req.id, sql=sql, agent_id=A))
    wins = [r for r in results if not isinstance(r, Exception)]
    losses = [r for r in results if isinstance(r, Exception)]
    assert len(wins) == 1
    assert all(isinstance(e, ApprovalError) for e in losses) and len(losses) == n - 1
    assert store.get(req.id).status == "used"


def test_approval_consumed_once_across_store_instances(policy_factory):
    # Two server processes share one store directory; each has its own ApprovalStore.
    p = policy_factory()
    stores = [ApprovalStore(p.approvals) for _ in range(8)]
    req, sql = _approved(stores[0])
    results = _race(8, lambda i: stores[i].consume(req.id, sql=sql, agent_id=A))
    assert sum(not isinstance(r, Exception) for r in results) == 1


def test_used_marker_wins_over_a_stale_json_status(policy_factory):
    # A crash between the claim and the JSON rewrite leaves status "approved" in the
    # file. The marker still makes the approval used: it fails closed.
    store = ApprovalStore(policy_factory().approvals)
    req, sql = _approved(store)
    (store.dir / f"{req.id}.used").touch()
    assert json.loads((store.dir / f"{req.id}.json").read_text())["status"] == "approved"
    assert store.get(req.id).status == "used"
    assert [r.id for r in store.list("used")] == [req.id]
    with pytest.raises(ApprovalError):
        store.consume(req.id, sql=sql, agent_id=A)
    with pytest.raises(ApprovalError):
        store.decide(req.id, True)


def test_validation_without_use_does_not_claim(policy_factory):
    store = ApprovalStore(policy_factory().approvals)
    req, sql = _approved(store)
    store.consume(req.id, sql=sql, agent_id=A, mark_used=False)
    store.consume(req.id, sql=sql, agent_id=A, mark_used=False)
    assert store.get(req.id).status == "approved"
    store.consume(req.id, sql=sql, agent_id=A)
    assert store.get(req.id).status == "used"


def test_guard_runs_an_approved_query_once_under_concurrent_requests(policy_factory):
    n = 8
    p = policy_factory(limits={"max_concurrent_queries": n})
    ad = FakeAdapter(usd=4.0)  # above the $1 hold threshold
    g = Guard(p, ad)
    sql = "SELECT id FROM big"
    held = g.run(sql, agent_id=A, session_id=S)
    assert held.status == "held"
    ApprovalStore(p.approvals).decide(held.approval_id, True)
    outcomes = _race(n, lambda _i: g.run(sql, agent_id=A, session_id=S, approval_id=held.approval_id))
    statuses = sorted(o.status for o in outcomes)
    assert len(ad.executed) == 1
    assert statuses.count("rewritten") == 1 and statuses.count("blocked") == n - 1
    # Refused requests were refunded, so the session is charged once.
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(4.0)


def test_fifty_threads_reserve_and_settle_their_own_entries(policy_factory):
    p = policy_factory(budgets={"per_session_usd": 1000.0, "per_agent_usd": 1000.0})
    b = BudgetTracker(p.budgets, clock=lambda: 1000.0)  # every reservation has the same timestamp

    def reserve_and_settle(i):
        res, over = b.reserve(A, S, 1.0)  # every reservation has the same amount too
        assert over is None
        actual = i / 100
        b.settle(res, actual)
        return res.id, actual

    results = _race(50, reserve_and_settle)
    assert not any(isinstance(r, Exception) for r in results)
    expected = sum(actual for _id, actual in results)
    snap = b.snapshot(A, S)
    assert snap["session_spent_usd"] == pytest.approx(expected)
    assert snap["agent_spent_usd"] == pytest.approx(expected)
    by_id = {e[2]: e[1] for e in b._agent[A]}
    assert len(by_id) == 50
    assert by_id == pytest.approx(dict(results))


def test_settle_twice_changes_nothing(policy_factory):
    b = BudgetTracker(policy_factory().budgets)
    res, _ = b.reserve(A, S, 2.0)
    b.settle(res, 0.5)
    b.settle(res, 0.0)
    assert b.snapshot(A, S)["session_spent_usd"] == pytest.approx(0.5)


def test_settle_with_equal_timestamps_and_amounts_hits_the_right_entry(policy_factory):
    # v0.1 matched by (timestamp, amount) and could settle a different reservation's entry.
    b = BudgetTracker(policy_factory().budgets, clock=lambda: 5.0)
    r1, _ = b.reserve(A, S, 0.3)
    r2, _ = b.reserve(A, S, 0.3)
    b.settle(r2, 0.0)
    assert [(e[1], e[2]) for e in b._agent[A]] == [(0.3, r1.id), (0.0, r2.id)]


def test_budget_state_without_reservation_ids_still_counts(policy_factory, tmp_path):
    state = tmp_path / "budgets.json"
    state.write_text(json.dumps({"agents": {A: [[1e12, 0.75]]}}))
    p = policy_factory(budgets={"state_file": str(state)})
    b = BudgetTracker(p.budgets, clock=lambda: 1e12)
    assert b.snapshot(A, "s")["agent_spent_usd"] == pytest.approx(0.75)
    res, _ = b.reserve(A, "s", 0.25)
    b.settle(res, 0.05)
    assert b.snapshot(A, "s")["agent_spent_usd"] == pytest.approx(0.8)
    saved = json.loads(state.read_text())["agents"][A]
    assert saved[0] == [1e12, 0.75] and saved[1][2] == res.id


def test_sharing_violation_on_replace_is_retried(policy_factory, monkeypatch):
    # Windows: os.replace raises PermissionError while another thread holds the target open.
    import stoplog.approvals as approvals_mod

    store = ApprovalStore(policy_factory().approvals)
    req, sql = _approved(store)
    real_replace, calls = os.replace, {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise PermissionError(13, "The process cannot access the file")
        return real_replace(src, dst)

    monkeypatch.setattr(approvals_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(approvals_mod, "_SHARING_DELAY_S", 0)
    assert store.consume(req.id, sql=sql, agent_id=A).status == "used"
    assert calls["n"] == 4
    assert json.loads((store.dir / f"{req.id}.json").read_text())["status"] == "used"


def test_failed_status_rewrite_after_claim_keeps_single_use(policy_factory, monkeypatch):
    # The claim succeeded but the JSON rewrite keeps failing: the caller that claimed
    # gets its approval, and the marker still refuses every later use.
    import stoplog.approvals as approvals_mod

    store = ApprovalStore(policy_factory().approvals)
    req, sql = _approved(store)

    def always_locked(src, dst):
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(approvals_mod.os, "replace", always_locked)
    monkeypatch.setattr(approvals_mod, "_SHARING_DELAY_S", 0)
    assert store.consume(req.id, sql=sql, agent_id=A).status == "used"
    assert json.loads((store.dir / f"{req.id}.json").read_text())["status"] == "approved"
    assert store.get(req.id).status == "used"
    with pytest.raises(ApprovalError):
        store.consume(req.id, sql=sql, agent_id=A)
