"""Fault injection on the governed path (roadmap Phase 4, P0).

At every step of ``Guard.run()`` the adapter, the audit log, the budget store, the
approval store and the guard's own analysis steps are made to raise, time out or
return malformed data. Whatever fails, these must hold:

1. ``run()`` returns an Outcome; it never raises.
2. Nothing executes after a fault that fired before execution, unless the fault is a
   return value the engine is documented to ignore (listed in BENIGN below).
3. A refused outcome carries no rows.
4. Every request leaves an audit record, or its outcome says the audit failed.
5. A query that never ran costs nothing: its budget reservation is released.
6. Every concurrency slot is released.

The expected outcomes come from the invariants in CLAUDE.md and engine.py's
docstring, not from the code under test.
"""

from __future__ import annotations

import io
import json
import math
import sys

import pytest

import stoplog.engine as engine_mod
from stoplog.adapters.base import QueryResult
from stoplog.approvals import ApprovalStore
from stoplog.audit import AuditError, AuditLog
from stoplog.engine import Guard

from .conftest import FakeAdapter

A, S = "agent-fault", "session-fault"
SQL = "SELECT id FROM orders"
SUCCESS = {"allowed", "rewritten", "routed"}


class Fault(Exception):
    pass


GARBAGE = object()

#: How a step misbehaves.
MODES = {
    "raises": lambda: Fault("injected"),
    "raises-oserror": lambda: OSError(28, "No space left on device"),
    "times-out": lambda: TimeoutError("injected timeout"),
    "returns-none": None,
    "returns-garbage": GARBAGE,
}
RAISING = {"raises", "raises-oserror", "times-out"}

#: Steps on the governed path: (kind, owner, name). kind "attr" patches an attribute
#: of the Guard's collaborator; "module" patches a function engine.py imported; "audit"
#: fails only the audit record for one event.
SITES = {
    "analyze": ("module", None, "analyze"),
    "static_decision": ("module", None, "static_decision"),
    "enforce_limit": ("module", None, "enforce_limit"),
    "cost_decision": ("module", None, "cost_decision"),
    "adapter.estimate": ("attr", "adapter", "estimate"),
    "adapter.estimate_on_warehouse": ("attr", "adapter", "estimate_on_warehouse"),
    "adapter.execute": ("attr", "adapter", "execute"),
    "budgets.check": ("attr", "budgets", "check"),
    "budgets.snapshot": ("attr", "budgets", "snapshot"),
    "budgets.reserve": ("attr", "budgets", "reserve"),
    "budgets.settle": ("attr", "budgets", "settle"),
    "approvals.consume": ("attr", "approvals", "consume"),
    "approvals.create": ("attr", "approvals", "create"),
    "approvals.notify": ("attr", "approvals", "notify"),
    "audit[query]": ("audit", None, "query"),
    "audit[decision]": ("audit", None, "decision"),
    "audit[result]": ("audit", None, "result"),
}

#: Return values the engine ignores or reads as "nothing to report", so a query may
#: still succeed. Everything else must refuse.
BENIGN = {
    ("static_decision", "returns-none"),  # None means "no static block"
    ("budgets.check", "returns-none"),  # None means "within budget"
    ("budgets.snapshot", "returns-none"),
    ("budgets.snapshot", "returns-garbage"),  # display only
    ("budgets.settle", "returns-none"),
    ("budgets.settle", "returns-garbage"),  # return value unused
    ("approvals.notify", "returns-none"),
    ("approvals.notify", "returns-garbage"),  # a hold stays a hold either way
    ("audit[query]", "returns-none"),
    ("audit[query]", "returns-garbage"),
    ("audit[decision]", "returns-none"),
    ("audit[decision]", "returns-garbage"),
    ("audit[result]", "returns-none"),
    ("audit[result]", "returns-garbage"),
}
#: A stub consume() that returns without raising skips validation entirely, which no
#: real store can do; only its raising modes are meaningful.
SKIP = {("approvals.consume", "returns-none"), ("approvals.consume", "returns-garbage")}

#: name -> (estimated usd, execute, pre-approved, routed to the capped warehouse)
SCENARIOS = {
    "cheap-read": (0.01, True, False, False),
    "held": (4.0, True, False, False),
    "approved-resend": (4.0, True, True, False),
    "explain-only": (0.01, False, False, False),
    "routed": (0.5, True, False, True),
}
ROUTING = {"heavy_query_usd": 0.1, "warehouse": "CAPPED_WH"}


class Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []

    def fired_before_execute(self) -> bool:
        return "fault" in self.events and (
            "execute" not in self.events or self.events.index("fault") < self.events.index("execute")
        )


def _inject(monkeypatch, g: Guard, site: str, mode: str, rec: Recorder) -> None:
    kind, owner, name = SITES[site]
    made = MODES[mode]

    def misbehave():
        rec.events.append("fault")
        if mode in RAISING:
            raise made()
        return made

    if kind == "module":
        monkeypatch.setattr(engine_mod, name, lambda *a, **k: misbehave())
    elif kind == "attr":
        monkeypatch.setattr(getattr(g, owner), name, lambda *a, **k: misbehave())
    else:
        real = g.audit.write

        def write(event, **fields):
            if event == name:
                return misbehave()
            return real(event, **fields)

        monkeypatch.setattr(g.audit, "write", write)


def _audit_records(policy) -> list[dict]:
    with open(policy.audit.path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _build(policy_factory, usd: float, approved: bool, routed: bool = False):
    p = policy_factory(routing=ROUTING) if routed else policy_factory()
    ad = FakeAdapter(usd=usd, routing=routed)
    g = Guard(p, ad)
    approval_id = None
    if approved:
        held = g.run(SQL, agent_id=A, session_id="setup")
        assert held.status == "held"
        ApprovalStore(p.approvals).decide(held.approval_id, True)
        approval_id = held.approval_id
    return p, ad, g, approval_id


def _slots_free(g: Guard) -> bool:
    n = g.policy.limits.max_concurrent_queries
    got = 0
    while got < n and g._slots.acquire(blocking=False):
        got += 1
    for _ in range(got):
        g._slots.release()
    return got == n


@pytest.mark.parametrize("scenario", list(SCENARIOS))
@pytest.mark.parametrize("site,mode", [(s, m) for s in SITES for m in MODES if (s, m) not in SKIP])
def test_fault_at_every_step(policy_factory, monkeypatch, site, mode, scenario):
    usd, execute, approved, routed = SCENARIOS[scenario]
    p, ad, g, approval_id = _build(policy_factory, usd, approved, routed)
    rec = Recorder()
    real_execute = ad.execute

    def execute_recorded(*a, **k):
        rec.events.append("execute")
        return real_execute(*a, **k)

    ad.execute = execute_recorded
    _inject(monkeypatch, g, site, mode, rec)
    session_before = g.budgets._session.get(S, 0.0)

    o = g.run(SQL, agent_id=A, session_id=S, approval_id=approval_id, execute=execute)  # 1. never raises

    fired = "fault" in rec.events
    ran = "execute" in rec.events and site != "adapter.execute"
    benign = (site, mode) in BENIGN

    if not fired:
        # The step is not on this path: the scenario's normal outcome.
        want = {
            "cheap-read": "rewritten",
            "held": "held",
            "approved-resend": "rewritten",
            "explain-only": "rewritten",
            "routed": "routed",
        }[scenario]
        assert o.status == want
    elif not benign:
        assert o.status not in SUCCESS, f"{site} {mode}: refused step still produced {o.status}"

    # 2. A fault before execution stops execution.
    if fired and not benign and rec.fired_before_execute():
        assert not ran, f"{site} {mode} fired before execution, but the query ran"
        assert ad.executed == [] or site == "adapter.execute"

    # 3. A refusal carries no rows.
    if o.status not in SUCCESS:
        assert o.result is None and "rows" not in o.to_dict()

    # 4. An audit record exists for the request, or the outcome says auditing failed.
    if not site.startswith("audit["):
        ids = {r.get("query_id") for r in _audit_records(p)}
        assert o.query_id in ids, f"{site} {mode}: no audit record for the request"
    elif fired and mode in RAISING:
        assert o.status in ("error", "blocked")
        ids = {r.get("query_id") for r in _audit_records(p)}
        said = any(r["rule"] == "audit" for r in o.reasons)
        assert said or o.query_id in ids, f"{site} {mode}: request neither audited nor reported as unaudited"

    # 5. A query that never started costs nothing. One that started keeps its
    # estimate even if it failed, because the warehouse bills it.
    started = ran or (site == "adapter.execute" and fired)
    if not started and site not in ("budgets.reserve", "budgets.settle"):
        assert g.budgets._session.get(S, 0.0) == pytest.approx(session_before)

    # 6. Slots are released.
    assert _slots_free(g)


# --- malformed results from the warehouse ---------------------------------------------


@pytest.mark.parametrize(
    "result",
    [
        None,
        "rows",
        42,
        {"rows": [[1]]},
        QueryResult(columns=["x"], rows=None),  # type: ignore[arg-type]
        QueryResult(columns=["x"], rows=((1,), (2,))),  # type: ignore[arg-type]
        QueryResult(columns=None, rows=[[1]]),  # type: ignore[arg-type]
    ],
    ids=["none", "string", "int", "dict", "rows-none", "rows-tuple", "columns-none"],
)
def test_malformed_result_is_not_returned(policy_factory, result):
    p = policy_factory()
    ad = FakeAdapter(usd=0.01)
    ad.execute = lambda *a, **k: result
    o = Guard(p, ad).run(SQL, agent_id=A, session_id=S)
    assert o.status == "error" and o.result is None and "rows" not in o.to_dict()
    assert any(r["event"] == "result" and r["decision"] == "error" for r in _audit_records(p))


def test_adapter_ignoring_max_rows_is_capped_by_the_engine(policy_factory):
    p = policy_factory(limits={"max_rows": 5})
    ad = FakeAdapter(usd=0.01)
    ad.execute = lambda *a, **k: QueryResult(columns=["x"], rows=[[i] for i in range(500)])
    o = Guard(p, ad).run(SQL, agent_id=A, session_id=S)
    assert o.status == "rewritten" and len(o.result.rows) == 5 and o.result.truncated


@pytest.mark.parametrize(
    "actual",
    [math.nan, math.inf, -math.inf, -1e9, -0.01, "0", True, [0]],
    ids=["nan", "inf", "-inf", "huge-negative", "negative", "string", "bool", "list"],
)
def test_malformed_actual_cost_cannot_erase_spend(policy_factory, actual):
    """Found 2026-12-14: settling a reservation to a NaN or negative actual cost reset
    the session's spend (max(0, nan) is 0) and lowered the agent's rolling spend, so a
    misbehaving adapter could let an agent past its budget. The estimate now stays."""
    p = policy_factory(cost={"approval_usd": None})
    ad = FakeAdapter(usd=6.0, actual_usd=actual)
    g = Guard(p, ad)
    for _ in range(4):
        g.run(SQL, agent_id=A, session_id=S)
    snap = g.budgets.snapshot(A, S)
    assert snap["session_spent_usd"] == pytest.approx(24.0)
    assert snap["agent_spent_usd"] == pytest.approx(24.0)
    # A fifth $6 query would pass $25.
    assert g.run(SQL, agent_id=A, session_id=S).status == "blocked"
    assert len(ad.executed) == 4


def test_real_actual_cost_still_settles(policy_factory):
    p = policy_factory(cost={"approval_usd": None})
    g = Guard(p, FakeAdapter(usd=6.0, actual_usd=0.5))
    g.run(SQL, agent_id=A, session_id=S)
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(0.5)


def test_execute_timeout_keeps_the_estimate_and_returns_nothing(policy_factory):
    p = policy_factory()
    ad = FakeAdapter(usd=0.5)

    def slow(*a, **k):
        ad.executed.append(k)
        raise TimeoutError("statement timeout")

    ad.execute = slow
    g = Guard(p, ad)
    o = g.run(SQL, agent_id=A, session_id=S)
    assert o.status == "error" and o.result is None
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(0.5)  # the warehouse bills it
    recs = [r for r in _audit_records(p) if r.get("query_id") == o.query_id]
    assert [r["event"] for r in recs] == ["decision", "result"] and recs[-1]["decision"] == "error"


# --- the budget store ---------------------------------------------------------------


def test_budget_save_failure_blocks_and_leaves_no_phantom_spend(policy_factory, tmp_path, monkeypatch):
    p = policy_factory(budgets={"state_file": str(tmp_path / "budget.json")})
    ad = FakeAdapter(usd=1.0)
    g = Guard(p, ad)
    real = g.budgets._save
    monkeypatch.setattr(g.budgets, "_save", lambda: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    o = g.run(SQL, agent_id=A, session_id=S)
    assert o.status == "blocked" and ad.executed == []
    snap = g.budgets.snapshot(A, S)
    assert snap["session_spent_usd"] == 0 and snap["agent_spent_usd"] == 0
    monkeypatch.setattr(g.budgets, "_save", real)
    assert g.run(SQL, agent_id=A, session_id=S).status == "rewritten"
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", '{"agents": 5}', '{"agents": {"a": [1]}}', "\x00\x01"],
    ids=["empty", "truncated", "list", "agents-int", "entry-not-list", "binary"],
)
def test_corrupt_budget_state_refuses_to_start(policy_factory, tmp_path, content):
    """A budget file that cannot be read must not silently reset spend to zero."""
    path = tmp_path / "budget.json"
    path.write_text(content)
    p = policy_factory(budgets={"state_file": str(path)})
    with pytest.raises(Exception):
        Guard(p, FakeAdapter())


# --- the audit log ------------------------------------------------------------------


def test_closed_stderr_audit_blocks_without_raising(policy_factory, monkeypatch):
    """Found 2026-12-14: writing to a closed stderr raises ValueError, not OSError, so
    the audit failure escaped run() as an exception instead of a refusal."""
    p = policy_factory(audit={"stderr": True})
    ad = FakeAdapter(usd=0.01)
    g = Guard(p, ad)
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", closed)
    o = g.run(SQL, agent_id=A, session_id=S)
    assert o.status == "error" and ad.executed == [] and o.result is None


def test_unserializable_audit_field_is_an_audit_failure(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    loop: dict = {}
    loop["self"] = loop
    with pytest.raises(AuditError):
        log.write("query", reasons=loop)


def test_unwritable_audit_path_refuses_to_start(policy_factory, tmp_path):
    (tmp_path / "dir").mkdir()
    p = policy_factory(audit={"path": str(tmp_path / "dir")})  # a directory, not a file
    with pytest.raises(Exception):
        Guard(p, FakeAdapter())


# --- the approval store -------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", '{"id": "x"}', "null", '{"unexpected": 1}'],
    ids=["empty", "truncated", "list", "missing-fields", "null", "unknown-field"],
)
def test_corrupt_approval_file_blocks(policy_factory, content):
    p = policy_factory()
    ad = FakeAdapter(usd=4.0)
    g = Guard(p, ad)
    held = g.run(SQL, agent_id=A, session_id=S)
    ApprovalStore(p.approvals).decide(held.approval_id, True)
    (g.approvals.dir / f"{held.approval_id}.json").write_text(content)
    o = g.run(SQL, agent_id=A, session_id=S, approval_id=held.approval_id)
    assert o.status == "blocked" and ad.executed == []


def test_used_marker_failure_blocks(policy_factory, monkeypatch):
    """If the single-use claim cannot be recorded, the approval is not honoured."""
    import stoplog.approvals as approvals_mod

    p = policy_factory()
    ad = FakeAdapter(usd=4.0)
    g = Guard(p, ad)
    held = g.run(SQL, agent_id=A, session_id=S)
    ApprovalStore(p.approvals).decide(held.approval_id, True)

    def no_space(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(approvals_mod.os, "open", no_space)
    o = g.run(SQL, agent_id=A, session_id=S, approval_id=held.approval_id)
    assert o.status == "blocked" and ad.executed == []
    assert g.budgets.snapshot(A, S)["session_spent_usd"] == 0


# --- inputs that are not SQL text ----------------------------------------------------


@pytest.mark.parametrize("sql", [None, b"SELECT 1", 42, ["SELECT 1"], "", " ", "\x00"], ids=repr)
def test_non_text_sql_blocks_without_raising(policy_factory, sql):
    ad = FakeAdapter(usd=0.01)
    o = Guard(policy_factory(), ad).run(sql, agent_id=A, session_id=S)  # type: ignore[arg-type]
    assert o.status == "blocked" and ad.executed == []


# --- schema calls ---------------------------------------------------------------------


@pytest.mark.parametrize("call", ["list_tables", "describe_table"])
def test_schema_call_failure_is_audited(policy_factory, call):
    p = policy_factory()
    ad = FakeAdapter()

    def boom(*a, **k):
        raise Fault("warehouse down")

    setattr(ad, call, boom)
    g = Guard(p, ad)
    with pytest.raises(Fault):
        if call == "list_tables":
            g.list_tables(agent_id=A, session_id=S)
        else:
            g.describe_table("orders", agent_id=A, session_id=S)
    recs = [r for r in _audit_records(p) if r["event"] == call]
    assert recs and recs[-1]["decision"] == "error"


def test_mcp_tools_refuse_instead_of_crashing(policy_factory):
    pytest.importorskip("mcp")
    import asyncio

    from mcp import Client

    from stoplog.mcp_server import build_server

    p = policy_factory()
    ad = FakeAdapter()

    def boom(*a, **k):
        raise Fault("warehouse down")

    ad.list_tables = boom
    ad.describe_table = boom
    g = Guard(p, ad)
    (g.approvals.dir).mkdir(parents=True, exist_ok=True)
    (g.approvals.dir / "abc123.json").write_text("{")
    srv = build_server(g, agent_id=A)

    async def go():
        async with Client(srv) as c:
            out = {}
            for tool, args in [
                ("list_tables", {}),
                ("describe_table", {"table": "orders"}),
                ("check_approval", {"approval_id": "abc123"}),
                ("check_approval", {"approval_id": "../etc"}),
            ]:
                r = await c.call_tool(tool, args)
                out[(tool, json.dumps(args))] = json.loads(r.content[0].text)
            return out

    for key, answer in asyncio.run(go()).items():
        assert "error" in answer, key
    events = [r["event"] for r in _audit_records(p)]
    assert events.count("check_approval") == 2 and "list_tables" in events and "describe_table" in events


def test_approval_files_are_owner_only(policy_factory):
    import os
    import stat

    p = policy_factory()
    g = Guard(p, FakeAdapter(usd=4.0))
    held = g.run(SQL, agent_id=A, session_id=S)
    record = g.approvals.dir / f"{held.approval_id}.json"
    assert record.is_file()
    if os.name == "nt":
        # Windows has no POSIX mode bits: os.stat reports 0o777 / 0o666 whatever the ACL
        # says, and access comes from the directory's inherited ACL (docs/THREAT_MODEL.md).
        # What can be checked is that Stoplog wrote the record and can read it back.
        assert g.approvals.get(held.approval_id) is not None
        return
    assert stat.S_IMODE(os.stat(g.approvals.dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(record).st_mode) == 0o600
