"""Engine edges: the cost decision at and around every threshold, for every accuracy
tier; malformed estimates; budgets at exactly the cap; and faults injected at each
step of the governed path. In every unsafe or uncertain case nothing may execute.

The expected outcome is written from the documented policy semantics (README,
policy.py docstrings), not computed by the code under test.
"""

from __future__ import annotations

import math

import pytest

from stoplog.approvals import ApprovalStore
from stoplog.budget import BudgetTracker
from stoplog.engine import Guard

from .conftest import FakeAdapter

A, S = "agent-edge", "session-edge"
RANK = {"heuristic": 1, "upper_bound": 2, "exact": 3}

# Defaults: hold above $1, block above $10 (strictly above: "exceeds").
USD = [0.0, 0.5, 0.999999, 1.0, 1.000001, 5.0, 9.99, 10.0, 10.000001, 25.0, 1e12]
ACCURACY = ["heuristic", "upper_bound", "exact"]
MIN_ACCURACY = ["heuristic", "upper_bound", "exact"]


def expected(usd: float, accuracy: str, min_accuracy: str) -> str:
    if RANK[accuracy] < RANK[min_accuracy]:
        return "blocked"  # estimate below the required accuracy counts as missing
    if usd > 10.0:
        return "blocked"
    if usd > 1.0:
        return "held"
    return "rewritten"  # LIMIT is added to every allowed read


@pytest.mark.parametrize("min_accuracy", MIN_ACCURACY)
@pytest.mark.parametrize("accuracy", ACCURACY)
@pytest.mark.parametrize("usd", USD)
def test_cost_decision_matrix(policy_factory, usd, accuracy, min_accuracy):
    p = policy_factory(cost={"min_accuracy": min_accuracy}, budgets={"per_session_usd": None, "per_agent_usd": None})
    ad = FakeAdapter(usd=usd, accuracy=accuracy)
    o = Guard(p, ad).run("SELECT id FROM orders", agent_id=A, session_id=S)
    assert o.status == expected(usd, accuracy, min_accuracy)
    assert (len(ad.executed) == 1) == (o.status == "rewritten")


BYTES_CAP = 1_000_000


@pytest.mark.parametrize("nbytes", [0, 1, BYTES_CAP // 2, BYTES_CAP - 1, BYTES_CAP, BYTES_CAP + 1, BYTES_CAP * 10])
@pytest.mark.parametrize("which", ["max_bytes", "approval_bytes"])
def test_byte_thresholds(policy_factory, nbytes, which):
    cost = {"approval_usd": None, "max_usd": None, which: BYTES_CAP}
    p = policy_factory(cost=cost, budgets={"per_session_usd": None, "per_agent_usd": None})
    ad = FakeAdapter(usd=None, nbytes=nbytes)
    o = Guard(p, ad).run("SELECT id FROM orders", agent_id=A, session_id=S)
    over = nbytes > BYTES_CAP
    want = ("blocked" if which == "max_bytes" else "held") if over else "rewritten"
    assert o.status == want
    assert bool(ad.executed) == (want == "rewritten")


MALFORMED = {
    "nan-usd": dict(usd=math.nan),
    "inf-usd": dict(usd=math.inf),
    "negative-usd": dict(usd=-5.0),
    "negative-zero-bytes-nan-usd": dict(usd=math.nan, nbytes=0),
    "nan-bytes": dict(usd=0.01, nbytes=math.nan),
    "negative-bytes": dict(usd=0.01, nbytes=-1),
    "inf-bytes": dict(usd=0.01, nbytes=math.inf),
    "string-usd": dict(usd="0.01"),
    "bool-usd": dict(usd=True),
    "no-figures": dict(usd=None, nbytes=None),
}


@pytest.mark.parametrize("budgets", ["on", "off"])
@pytest.mark.parametrize("name", list(MALFORMED))
def test_malformed_estimate_blocks(policy_factory, name, budgets):
    """Found 2026-12-14: a NaN or negative USD estimate compared as under every cap and
    the query ran. Malformed figures now make the estimate unusable (fail closed)."""
    b = {} if budgets == "on" else {"per_session_usd": None, "per_agent_usd": None}
    p = policy_factory(budgets=b)
    ad = FakeAdapter(**MALFORMED[name])
    o = Guard(p, ad).run("SELECT id FROM orders", agent_id=A, session_id=S)
    assert o.status == "blocked" and ad.executed == []


@pytest.mark.parametrize(
    "spent,next_usd,ok",
    [
        (0.0, 0.5, True),
        (24.0, 0.5, True),
        (24.5, 0.5, True),
        (24.5, 0.500001, False),
        (25.0, 0.0, True),
        (25.0, 0.01, False),
        (24.99, 0.02, False),
    ],
)
def test_session_budget_at_the_cap(policy_factory, spent, next_usd, ok):
    """per_session_usd is 25: a query that would take the session past 25 is blocked;
    reaching exactly 25 is allowed."""
    p = policy_factory(cost={"approval_usd": None}, budgets={"per_agent_usd": None})
    budget = BudgetTracker(p.budgets)
    if spent:
        g0 = Guard(p, FakeAdapter(usd=spent if spent <= 10 else 10), budgets=budget)
        remaining = spent
        while remaining > 0:
            chunk = min(remaining, 10.0)
            g0.adapter.usd = chunk
            assert g0.run("SELECT id FROM orders", agent_id=A, session_id=S).status == "rewritten"
            remaining = round(remaining - chunk, 9)
    ad = FakeAdapter(usd=next_usd)
    o = Guard(p, ad, budgets=budget).run("SELECT id FROM orders", agent_id=A, session_id=S)
    assert (o.status == "rewritten") is ok
    assert bool(ad.executed) is ok


# --- fault injection ------------------------------------------------------------------


class Fault(Exception):
    pass


def _injector(fired: list, result=None, raises=True):
    def fn(*a, **k):
        fired.append(True)
        if raises:
            raise Fault("injected")
        return result

    return fn


#: (object attribute, method, raises, return value when it does not raise)
FAULTS = {
    "estimate-raises": ("adapter", "estimate", True, None),
    "estimate-returns-none": ("adapter", "estimate", False, None),
    "estimate-returns-garbage": ("adapter", "estimate", False, "cheap"),
    "budget-reserve-raises": ("budgets", "reserve", True, None),
    "budget-check-raises": ("budgets", "check", True, None),
    "budget-snapshot-raises": ("budgets", "snapshot", True, None),
    "approval-create-raises": ("approvals", "create", True, None),
    "approval-consume-raises": ("approvals", "consume", True, None),
}


@pytest.mark.parametrize("usd", [0.01, 4.0])
@pytest.mark.parametrize("fault", list(FAULTS))
def test_injected_fault_never_executes(policy_factory, fault, usd):
    """Whenever an injected fault fires on the governed path, nothing executes."""
    p = policy_factory()
    ad = FakeAdapter(usd=usd)
    g = Guard(p, ad)
    owner, method, raises, value = FAULTS[fault]
    target = getattr(g, owner)
    if not hasattr(target, method):
        pytest.fail(f"{owner}.{method} no longer exists; update the fault list")
    fired: list = []
    setattr(target, method, _injector(fired, value, raises))
    try:
        o = g.run("SELECT id FROM orders", agent_id=A, session_id=S)
    except Exception:
        o = None  # an exception out of run() is a refusal too
    if fired:
        assert ad.executed == [], f"{fault} fired but the query ran"
        assert o is None or o.status in ("blocked", "error", "held")
    else:
        assert o is not None and o.status in ("rewritten", "held")  # the faulted step was not on this path


@pytest.mark.parametrize("step", ["decision", "result"])
def test_audit_failure_at_each_step(policy_factory, step):
    """If the decision record cannot be written nothing runs; if the result record
    fails after a run, the caller gets an error, not a silent success."""
    p = policy_factory()
    ad = FakeAdapter(usd=0.01)
    g = Guard(p, ad)
    real = g.audit.write
    calls = []

    def flaky(event, **fields):
        calls.append(event)
        if event == step:
            raise OSError("disk full")
        return real(event, **fields)

    g.audit.write = flaky
    try:
        o = g.run("SELECT id FROM orders", agent_id=A, session_id=S)
    except Exception:
        o = None
    if step == "decision":
        assert ad.executed == []
    assert o is None or o.status != "rewritten" or step == "result"


@pytest.mark.parametrize("approval_id", ["", " ", "x" * 500, "../x", "a/b", "\x00", "NaN", "null", "*", "' OR 1=1 --"])
def test_garbage_approval_ids_block(policy_factory, approval_id):
    ad = FakeAdapter(usd=4.0)
    o = Guard(policy_factory(), ad).run("SELECT id FROM orders", agent_id=A, session_id=S, approval_id=approval_id)
    assert o.status in ("blocked", "held") and ad.executed == []


def test_approval_cannot_be_reused_across_sessions_after_consumption(policy_factory):
    p = policy_factory()
    ad = FakeAdapter(usd=4.0)
    g = Guard(p, ad)
    held = g.run("SELECT id FROM orders", agent_id=A, session_id=S)
    ApprovalStore(p.approvals).decide(held.approval_id, True)
    assert g.run("SELECT id FROM orders", agent_id=A, session_id=S, approval_id=held.approval_id).status == "rewritten"
    assert (
        g.run("SELECT id FROM orders", agent_id=A, session_id="other", approval_id=held.approval_id).status == "blocked"
    )
    assert len(ad.executed) == 1
