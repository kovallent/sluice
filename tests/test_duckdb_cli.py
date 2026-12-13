"""DuckDB adapter, the demo and the CLI, against a real local database."""

from __future__ import annotations

import json

import pytest

from stoplog.adapters.base import AdapterError
from stoplog.adapters.duckdb import DuckDBAdapter
from stoplog.cli import main
from stoplog.demo import create_demo_db, run_demo
from stoplog.engine import Guard


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory):
    return create_demo_db(tmp_path_factory.mktemp("db") / "demo.duckdb")


def test_estimate_scales_with_columns_and_tables(demo_db):
    ad = DuckDBAdapter(str(demo_db))
    one = ad.estimate("SELECT amount FROM orders")
    two = ad.estimate("SELECT amount, status FROM orders")
    join = ad.estimate("SELECT o.amount FROM orders o JOIN customers c ON c.customer_id = o.customer_id")
    assert one.ok and one.accuracy == "heuristic"
    assert two.bytes > one.bytes
    assert join.bytes > one.bytes
    assert ad.estimate("SELECT * FROM no_such_table").error


def test_connection_is_read_only_and_sandboxed(demo_db):
    """Defence in depth: even SQL that skipped the guard cannot write or read files."""
    ad = DuckDBAdapter(str(demo_db))
    with pytest.raises(AdapterError):
        ad.execute("DELETE FROM orders", timeout_seconds=5, max_rows=10)
    with pytest.raises(AdapterError):
        ad.execute("SELECT * FROM read_csv('/etc/passwd')", timeout_seconds=5, max_rows=10)
    with pytest.raises(AdapterError):
        ad.execute("SET enable_external_access = true", timeout_seconds=5, max_rows=10)


def test_statement_timeout_interrupts(demo_db):
    ad = DuckDBAdapter(str(demo_db))
    with pytest.raises(AdapterError, match="timeout"):
        ad.execute("SELECT count(*) FROM range(100000000000) a", timeout_seconds=1, max_rows=10)


def test_max_rows_truncates(demo_db):
    res = DuckDBAdapter(str(demo_db)).execute("SELECT * FROM range(50)", timeout_seconds=5, max_rows=10)
    assert len(res.rows) == 10 and res.truncated


def test_guard_on_duckdb(demo_db, policy_factory):
    p = policy_factory(tables={"block": ["users_pii"]})
    g = Guard(p, DuckDBAdapter(str(demo_db)))
    o = g.run("SELECT status, count(*) AS n FROM orders GROUP BY status ORDER BY status", agent_id="a", session_id="s")
    assert o.status == "rewritten" and o.result.columns == ["status", "n"] and len(o.result.rows) == 3
    assert g.run("SELECT * FROM users_pii", agent_id="a", session_id="s").status == "blocked"


def test_demo_runs_and_shows_every_decision(tmp_path):
    lines: list[str] = []
    assert run_demo(tmp_path / "demo", out=lines.append) == 0
    text = "\n".join(lines)
    for word in ("REWRITE", "BLOCK", "HOLD"):
        assert f"decision: {word}" in text
    assert "per-query cap" in text and "Session budget exceeded" in text
    assert "Audit:" in text


def test_cli_check_and_run(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_demo(tmp_path / ".stoplog" / "demo", out=lambda *_: None)
    pol = str(tmp_path / ".stoplog" / "demo" / "policy.yaml")
    assert main(["check", "SELECT count(*) FROM orders", "--policy", pol]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "rewritten" and "rows" not in out
    assert main(["run", "DROP TABLE orders", "--policy", pol]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert main(["run", "SELECT count(*) AS n FROM orders", "--policy", pol]) == 0
    assert json.loads(capsys.readouterr().out)["rows"] == [[20000]]


def test_cli_rejects_bad_policy(tmp_path, capsys):
    bad = tmp_path / "p.yaml"
    bad.write_text("version: 1\nlimts: {}\n")
    assert main(["doctor", "--policy", str(bad)]) == 1
    assert "invalid policy" in capsys.readouterr().err


def test_cli_approve_requires_a_terminal(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_demo(tmp_path / ".stoplog" / "demo", out=lambda *_: None, auto_approve=False)
    pol = str(tmp_path / ".stoplog" / "demo" / "policy.yaml")
    assert main(["approvals", "list", "--policy", pol]) == 0
    listing = capsys.readouterr().out
    approval_id = listing.split()[0]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert main(["approvals", "approve", approval_id, "--policy", pol]) == 1
    assert "interactive terminal" in capsys.readouterr().err


def test_cli_init_and_bench(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert (tmp_path / "policies.yaml").exists()
    assert main(["init"]) == 1  # no silent overwrite
    assert main(["bench"]) == 0
    assert "cases pass" in capsys.readouterr().out
