"""End-to-end governed execution with a scripted adapter: decisions, approvals,
budgets, routing, fail-closed paths and the audit trail."""

from __future__ import annotations

import json
import threading

import pytest

from stoplog.approvals import ApprovalStore
from stoplog.audit import AuditError, AuditLog
from stoplog.budget import BudgetTracker
from stoplog.engine import Guard

from .conftest import FakeAdapter

A, S = "agent-1", "session-1"


def audit_records(policy):
    with open(policy.audit.path) as f:
        return [json.loads(line) for line in f]


def test_allowed_query_executes_with_limit_and_is_audited_before_and_after(policy_factory):
    p = policy_factory()
    ad = FakeAdapter(usd=0.05)
    o = Guard(p, ad).run("SELECT id FROM orders", agent_id=A, session_id=S)
    assert o.status == "rewritten"
    assert ad.executed[0]["sql"] == "SELECT id FROM orders LIMIT 1000"
    assert ad.executed[0]["timeout"] == 60
    recs = audit_records(p)
    assert [r["event"] for r in recs] == ["decision", "result"]
    assert recs[0]["query_id"] == recs[1]["query_id"] == o.query_id
    assert recs[0]["raw_sql"] == "SELECT id FROM orders"
    assert recs[0]["rewritten_sql"].endswith("LIMIT 1000")
    assert recs[0]["agent_id"] == A and recs[0]["estimate"]["usd"] == 0.05


def test_blocked_query_never_reaches_adapter_and_is_audited(policy_factory):
    p = policy_factory()
    ad = FakeAdapter()
    o = Guard(p, ad).run("DROP TABLE orders", agent_id=A, session_id=S)
    assert o.status == "blocked"
    assert ad.executed == [] and ad.estimated == []
    (rec,) = audit_records(p)
    assert rec["decision"] == "blocked" and rec["reasons"][0]["rule"] == "statement_type"


def test_every_path_writes_exactly_one_pre_return_record(policy_factory):
    p = policy_factory()
    g = Guard(p, FakeAdapter(usd=5))
    for sql in ["SELEC", "SELECT 1; SELECT 2", "SELECT * FROM a CROSS JOIN b", "SELECT id FROM t"]:
        g.run(sql, agent_id=A, session_id=S)
    events = [r["decision"] for r in audit_records(p)]
    assert events == ["blocked", "blocked", "blocked", "held"]


def test_dry_run_error_blocks(policy_factory):
    p = policy_factory()
    ad = FakeAdapter(error="Table not found: secret")
    o = Guard(p, ad).run("SELECT id FROM t", agent_id=A, session_id=S)
    assert o.status == "blocked" and o.reasons[0]["rule"] == "dry_run_error"
    assert ad.executed == []


def test_adapter_exception_in_estimate_blocks(policy_factory):
    class Boom(FakeAdapter):
        def estimate(self, sql):
            raise ConnectionError("network down")

    ad = Boom()
    o = Guard(policy_factory(), ad).run("SELECT id FROM t", agent_id=A, session_id=S)
    assert o.status == "blocked" and ad.executed == []


def test_warehouse_statement_type_must_match(policy_factory):
    ad = FakeAdapter(statement_type="DELETE")
    o = Guard(policy_factory(), ad).run("SELECT id FROM t", agent_id=A, session_id=S)
    assert o.status == "blocked" and ad.executed == []


def test_hold_then_approve_then_single_use(policy_factory):
    p = policy_factory()
    ad = FakeAdapter(usd=4.0)
    g = Guard(p, ad)
    sql = "SELECT id FROM big"
    held = g.run(sql, agent_id=A, session_id=S)
    assert held.status == "held" and held.approval_id and ad.executed == []

    # The agent cannot just retry with a pending approval.
    assert g.run(sql, agent_id=A, session_id=S, approval_id=held.approval_id).status == "blocked"

    store = ApprovalStore(p.approvals)
    req = store.get(held.approval_id)
    assert req.estimate["usd"] == 4.0 and req.sql.endswith("LIMIT 1000")
    store.decide(held.approval_id, True, by="alice")

    ok = g.run(sql, agent_id=A, session_id=S, approval_id=held.approval_id)
    assert ok.status == "rewritten" and len(ad.executed) == 1
    # single use
    again = g.run(sql, agent_id=A, session_id=S, approval_id=held.approval_id)
    assert again.status == "blocked" and len(ad.executed) == 1


def test_approval_is_bound_to_sql_and_agent(policy_factory):
    p = policy_factory()
    g = Guard(p, FakeAdapter(usd=4.0))
    held = g.run("SELECT id FROM big", agent_id=A, session_id=S)
    ApprovalStore(p.approvals).decide(held.approval_id, True)
    assert (
        g.run("SELECT id, secret FROM big", agent_id=A, session_id=S, approval_id=held.approval_id).status == "blocked"
    )
    assert (
        g.run("SELECT id FROM big", agent_id="other-agent", session_id=S, approval_id=held.approval_id).status
        == "blocked"
    )
    assert g.run("SELECT id FROM big", agent_id=A, session_id=S, approval_id=held.approval_id).status == "rewritten"


def test_denied_and_expired_approvals_block(policy_factory):
    p = policy_factory()
    clock = [1000.0]
    store = ApprovalStore(p.approvals, clock=lambda: clock[0])
    g = Guard(p, FakeAdapter(usd=4.0), approvals=store)
    h1 = g.run("SELECT 1 AS a", agent_id=A, session_id=S)
    store.decide(h1.approval_id, False)
    assert g.run("SELECT 1 AS a", agent_id=A, session_id=S, approval_id=h1.approval_id).status == "blocked"
    h2 = g.run("SELECT 2 AS a", agent_id=A, session_id=S)
    store.decide(h2.approval_id, True)
    clock[0] += 3600 * 2
    assert g.run("SELECT 2 AS a", agent_id=A, session_id=S, approval_id=h2.approval_id).status == "blocked"


def test_malformed_approval_id_blocks(policy_factory):
    o = Guard(policy_factory(), FakeAdapter()).run("SELECT 1", agent_id=A, session_id=S, approval_id="../../etc/passwd")
    assert o.status == "blocked"


def test_over_cap_blocked_even_with_approval_flow(policy_factory):
    ad = FakeAdapter(usd=50)
    o = Guard(policy_factory(), ad).run("SELECT id FROM huge", agent_id=A, session_id=S)
    assert o.status == "blocked" and o.reasons[0]["rule"] == "max_usd" and o.approval_id is None


def test_session_budget_accumulates(policy_factory):
    p = policy_factory(budgets={"per_session_usd": 1.0, "per_agent_usd": 100})
    ad = FakeAdapter(usd=0.4)
    g = Guard(p, ad)
    assert g.run("SELECT 1", agent_id=A, session_id=S).status == "rewritten"
    assert g.run("SELECT 1", agent_id=A, session_id=S).status == "rewritten"
    third = g.run("SELECT 1", agent_id=A, session_id=S)
    assert third.status == "blocked" and third.reasons[0]["rule"] == "session_budget"
    assert len(ad.executed) == 2
    # a new session has its own budget
    assert g.run("SELECT 1", agent_id=A, session_id="session-2").status == "rewritten"


def test_agent_budget_spans_sessions_and_persists(policy_factory, tmp_path):
    state = tmp_path / "budgets.json"
    p = policy_factory(budgets={"per_session_usd": None, "per_agent_usd": 1.0, "state_file": str(state)})
    g = Guard(p, FakeAdapter(usd=0.6))
    assert g.run("SELECT 1", agent_id=A, session_id="s1").status == "rewritten"
    # restart: a new tracker reads the same state
    g2 = Guard(p, FakeAdapter(usd=0.6), budgets=BudgetTracker(p.budgets))
    o = g2.run("SELECT 1", agent_id=A, session_id="s2")
    assert o.status == "blocked" and o.reasons[0]["rule"] == "agent_budget"


def test_agent_budget_window_rolls(policy_factory):
    p = policy_factory(budgets={"per_session_usd": None, "per_agent_usd": 1.0, "agent_window_hours": 1})
    clock = [0.0]
    b = BudgetTracker(p.budgets, clock=lambda: clock[0])
    g = Guard(p, FakeAdapter(usd=0.6), budgets=b)
    assert g.run("SELECT 1", agent_id=A, session_id="s1").status == "rewritten"
    assert g.run("SELECT 1", agent_id=A, session_id="s2").status == "blocked"
    clock[0] += 3601
    assert g.run("SELECT 1", agent_id=A, session_id="s3").status == "rewritten"


def test_budget_settles_to_actual_cost(policy_factory):
    p = policy_factory(budgets={"per_session_usd": 1.0})
    g = Guard(p, FakeAdapter(usd=0.9, actual_usd=0.1))
    g.run("SELECT 1", agent_id=A, session_id=S)
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(0.1)


def test_hold_skipped_when_budget_would_refuse(policy_factory):
    p = policy_factory(budgets={"per_session_usd": 2.0})
    o = Guard(p, FakeAdapter(usd=4.0)).run("SELECT 1", agent_id=A, session_id=S)
    assert o.status == "blocked" and o.reasons[0]["rule"] == "session_budget" and o.approval_id is None


def test_corrupt_budget_state_refuses_to_start(policy_factory, tmp_path):
    state = tmp_path / "b.json"
    state.write_text("{not json")
    p = policy_factory(budgets={"state_file": str(state)})
    with pytest.raises(RuntimeError):
        BudgetTracker(p.budgets)


def test_routing_to_capped_warehouse(policy_factory):
    p = policy_factory(
        routing={"heavy_query_usd": 0.5, "warehouse": "AGENT_CAPPED_XS", "statement_timeout_seconds": 90}
    )
    ad = FakeAdapter(usd=0.8, routing=True)
    o = Guard(p, ad).run("SELECT id FROM t", agent_id=A, session_id=S)
    assert o.status == "routed" and o.warehouse == "AGENT_CAPPED_XS"
    assert ad.executed[0]["warehouse"] == "AGENT_CAPPED_XS" and ad.executed[0]["timeout"] == 90


def test_routing_on_adapter_that_cannot_route_blocks(policy_factory):
    p = policy_factory(routing={"heavy_query_usd": 0.5, "warehouse": "X"})
    ad = FakeAdapter(usd=0.8, routing=False)
    assert Guard(p, ad).run("SELECT id FROM t", agent_id=A, session_id=S).status == "blocked"
    assert ad.executed == []


def test_bigquery_style_byte_backstop_passed_for_exact_estimates(policy_factory):
    ad = FakeAdapter(usd=0.01, nbytes=100 * 1024**2, accuracy="exact")
    Guard(policy_factory(), ad).run("SELECT 1", agent_id=A, session_id=S)
    assert ad.executed[0]["max_bytes_billed"] == int(100 * 1024**2 * 1.2) + 10 * 1024**2
    ad2 = FakeAdapter(usd=0.01, accuracy="heuristic")
    Guard(policy_factory(), ad2).run("SELECT 1", agent_id=A, session_id=S)
    assert ad2.executed[0]["max_bytes_billed"] is None


def test_audit_failure_prevents_execution(policy_factory):
    class BrokenAudit(AuditLog):
        def __init__(self):
            self.path, self.stderr, self._lock = None, False, threading.Lock()

        def write(self, event, **fields):
            raise AuditError("disk full")

    ad = FakeAdapter(usd=0.01)
    o = Guard(policy_factory(), ad, audit=BrokenAudit()).run("SELECT 1", agent_id=A, session_id=S)
    assert o.status == "error" and o.result is None and ad.executed == []


def test_audit_cannot_be_disabled():
    with pytest.raises(AuditError):
        AuditLog(None, stderr=False)


def test_execution_error_is_reported_and_audited(policy_factory):
    p = policy_factory(budgets={"per_session_usd": 1.0})
    ad = FakeAdapter(usd=0.3, fail_execute=True)
    g = Guard(p, ad)
    o = g.run("SELECT 1", agent_id=A, session_id=S)
    assert o.status == "error" and o.result is None
    assert audit_records(p)[-1]["decision"] == "error"
    # a query that started keeps its estimated spend (the warehouse bills it)
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(0.3)


def test_explain_does_not_execute(policy_factory):
    ad = FakeAdapter(usd=0.01)
    o = Guard(policy_factory(), ad).run("SELECT 1", agent_id=A, session_id=S, execute=False)
    assert o.status == "rewritten" and ad.executed == [] and o.estimate["usd"] == 0.01


def test_explain_of_expensive_query_does_not_create_approval(policy_factory):
    p = policy_factory()
    o = Guard(p, FakeAdapter(usd=4)).run("SELECT 1", agent_id=A, session_id=S, execute=False)
    assert o.status == "held" and o.approval_id is None
    assert ApprovalStore(p.approvals).list() == []


def test_concurrency_cap(policy_factory):
    p = policy_factory(limits={"max_concurrent_queries": 1})
    gate = threading.Event()
    started = threading.Event()

    class Slow(FakeAdapter):
        def execute(self, sql, **kw):
            started.set()
            gate.wait(5)
            return super().execute(sql, **kw)

    g = Guard(p, Slow(usd=0.01))
    results = []
    t = threading.Thread(target=lambda: results.append(g.run("SELECT 1", agent_id=A, session_id=S)))
    t.start()
    started.wait(5)
    second = g.run("SELECT 2", agent_id=A, session_id=S)
    gate.set()
    t.join()
    assert second.status == "blocked" and second.reasons[0]["rule"] == "concurrency"
    assert results[0].status == "rewritten"


def test_result_truncated_to_byte_budget(policy_factory):
    from stoplog.adapters.base import QueryResult

    class Wide(FakeAdapter):
        def execute(self, sql, **kw):
            return QueryResult(columns=["x"], rows=[["y" * 1000] for _ in range(5000)])

    p = policy_factory(limits={"max_result_bytes": 10_000})
    o = Guard(p, Wide(usd=0.01)).run("SELECT 1", agent_id=A, session_id=S)
    assert o.result.truncated and len(o.result.rows) < 11


def test_list_and_describe_respect_policy(policy_factory):
    p = policy_factory(tables={"block": ["users_pii"]}, columns={"block": ["customers.email"]})
    g = Guard(p, FakeAdapter())
    names = [t["name"] for t in g.list_tables(agent_id=A, session_id=S)]
    assert "users_pii" not in names and "orders" in names
    assert isinstance(g.describe_table("users_pii", agent_id=A, session_id=S), str)
    cols = g.describe_table("customers", agent_id=A, session_id=S)
    assert [c["name"] for c in cols] == ["id"]
    assert isinstance(g.describe_table("x; DROP TABLE y", agent_id=A, session_id=S), str)
    events = [r["event"] for r in audit_records(p)]
    assert events.count("list_tables") == 1 and events.count("describe_table") == 3
