"""The MCP server, driven in-process by the official MCP client."""

from __future__ import annotations

import asyncio
import json

import pytest

from stoplog.adapters.duckdb import DuckDBAdapter
from stoplog.approvals import ApprovalStore
from stoplog.demo import create_demo_db
from stoplog.engine import Guard
from stoplog.mcp_server import build_server

mcp = pytest.importorskip("mcp")
from mcp import Client  # noqa: E402


@pytest.fixture
def server(tmp_path, policy_factory):
    db = create_demo_db(tmp_path / "demo.duckdb")
    p = policy_factory(
        tables={"block": ["users_pii"]},
        columns={"block": ["customers.email"]},
        cost={"approval_usd": 1e-9, "max_usd": 10},
    )
    guard = Guard(p, DuckDBAdapter(str(db), scale_factor=1.0))
    return build_server(guard, agent_id="claude-test"), guard


def call(srv, tool, args):
    async def go():
        async with Client(srv) as c:
            r = await c.call_tool(tool, args)
            return json.loads(r.content[0].text)

    return asyncio.run(go())


def test_tools_listed(server):
    srv, _ = server

    async def go():
        async with Client(srv) as c:
            return sorted(t.name for t in (await c.list_tools()).tools)

    assert asyncio.run(go()) == ["check_approval", "describe_table", "explain_query", "list_tables", "query_warehouse"]


def test_query_allowed_and_blocked(server):
    srv, _ = server
    ok = call(srv, "query_warehouse", {"sql": "SELECT 1 AS x"})  # scans no table: $0
    assert ok["status"] == "rewritten" and ok["rows"] == [[1]]
    bad = call(srv, "query_warehouse", {"sql": "DROP TABLE orders"})
    assert bad["status"] == "blocked" and "rows" not in bad


def test_hold_approve_cycle_over_mcp(server):
    srv, guard = server
    sql = "SELECT status, count(*) AS n FROM orders GROUP BY status"
    held = call(srv, "query_warehouse", {"sql": sql})
    assert held["status"] == "held" and held["approval_id"]
    st = call(srv, "check_approval", {"approval_id": held["approval_id"]})
    assert st["status"] == "pending"
    ApprovalStore(guard.policy.approvals).decide(held["approval_id"], True, by="human")
    done = call(srv, "query_warehouse", {"sql": sql, "approval_id": held["approval_id"]})
    assert done["status"] == "rewritten" and len(done["rows"]) == 3


def test_explain_and_schema_tools(server):
    srv, guard = server
    ex = call(srv, "explain_query", {"sql": "SELECT amount FROM orders"})
    assert ex["estimate"]["accuracy"] == "heuristic" and "rows" not in ex and "budget" in ex
    tables = [t["name"] for t in call(srv, "list_tables", {})]
    assert "users_pii" not in tables and "orders" in tables
    cols = [c["name"] for c in call(srv, "describe_table", {"table": "customers"})]
    assert "email" not in cols and "name" in cols
    recs = [json.loads(line) for line in open(guard.policy.audit.path)]
    assert all(r["agent_id"] == "claude-test" for r in recs)


def test_stdio_server_subprocess(tmp_path):
    """`stoplog serve` over stdio, as Claude Desktop / Claude Code would launch it."""
    import os
    import sys
    from pathlib import Path

    from mcp.client.stdio import StdioServerParameters

    from stoplog.demo import DEMO_POLICY

    db = create_demo_db(tmp_path / "demo.duckdb")
    pol = tmp_path / "policy.yaml"
    pol.write_text(DEMO_POLICY.format(db=db, scale=1, dir=tmp_path))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "stoplog.cli", "serve", "--policy", str(pol), "--agent", "stdio-test"],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
    )

    async def go():
        async with Client(params) as c:
            r = await c.call_tool("query_warehouse", {"sql": "SELECT count(*) AS n FROM orders"})
            return json.loads(r.content[0].text)

    out = asyncio.run(asyncio.wait_for(go(), 60))
    assert out["status"] == "rewritten" and out["rows"] == [[20000]]
