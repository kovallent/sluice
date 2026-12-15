from __future__ import annotations

from pathlib import Path

import pytest

from stoplog.ast_guard import analyze
from stoplog.cost import CostEstimate
from stoplog.policy import Action, Policy, PolicyError, cost_decision, load_policy

ROOT = Path(__file__).resolve().parents[1]


def test_defaults_are_strict():
    p = Policy()
    assert p.statements.allow == ["select"]
    assert p.limits.block_cartesian_joins
    assert p.limits.max_rows == 1000
    assert p.cost.active and p.cost.require_estimate
    assert p.budgets.active
    assert p.audit.path
    assert "read_*" in p.functions.block and "system$*" in p.functions.block


def test_missing_policy_file_means_defaults_not_nothing():
    assert load_policy(None) == Policy()


def test_unknown_key_is_rejected(tmp_path):
    f = tmp_path / "p.yaml"
    f.write_text("version: 1\nlimits:\n  max_row: 10\n")  # typo
    with pytest.raises(PolicyError):
        load_policy(f)


def test_unknown_statement_kind_rejected():
    with pytest.raises(ValueError):
        Policy.model_validate({"statements": {"allow": ["select", "nuke"]}})


def test_contradictory_thresholds_rejected():
    with pytest.raises(ValueError):
        Policy.model_validate({"cost": {"approval_usd": 20, "max_usd": 10}})


def test_routing_needs_a_target():
    with pytest.raises(ValueError):
        Policy.model_validate({"routing": {"heavy_query_usd": 2}})


def test_column_rules_must_be_qualified():
    with pytest.raises(ValueError):
        Policy.model_validate({"columns": {"block": ["email"]}})


def test_bad_yaml_rejected(tmp_path):
    f = tmp_path / "p.yaml"
    f.write_text("limits: [unclosed")
    with pytest.raises(PolicyError):
        load_policy(f)


def test_example_policy_loads_and_copies_match():
    root = ROOT / "policies.example.yaml"
    pkg = ROOT / "src" / "stoplog" / "policies.example.yaml"
    assert root.read_text() == pkg.read_text()
    p = load_policy(root)
    assert p.tables.block == ["users_pii"]


def test_fingerprint_changes_with_policy():
    assert Policy().fingerprint() != Policy.model_validate({"limits": {"max_rows": 5}}).fingerprint()


# --- cost decisions ---------------------------------------------------------


def _decide(
    policy, usd=None, nbytes=None, accuracy="exact", sql="SELECT 1", approved=False, can_route=True, error=None
):
    a = analyze(sql, "duckdb")
    est = CostEstimate(bytes=nbytes, usd=usd, accuracy=accuracy, error=error)
    return cost_decision(policy, a, est, sql=sql, rewritten=False, approved=approved, can_route=can_route)


def test_cost_tiers():
    p = Policy()
    assert _decide(p, usd=0.5).action == Action.ALLOW
    assert _decide(p, usd=5).action == Action.HOLD
    assert _decide(p, usd=5, approved=True).action == Action.ALLOW
    assert _decide(p, usd=50).action == Action.BLOCK
    assert _decide(p, usd=50, approved=True).action == Action.BLOCK  # approval never overrides the cap


def test_byte_caps():
    p = Policy.model_validate(
        {"cost": {"approval_usd": None, "max_usd": None, "approval_bytes": 100, "max_bytes": 1000}}
    )
    assert _decide(p, nbytes=50).action == Action.ALLOW
    assert _decide(p, nbytes=500).action == Action.HOLD
    assert _decide(p, nbytes=5000).action == Action.BLOCK


def test_missing_estimate_blocks_when_cost_rules_on():
    d = _decide(Policy(), usd=None, nbytes=None)
    assert d.action == Action.BLOCK and d.reasons[0].rule == "no_estimate"


def test_estimate_below_min_accuracy_counts_as_missing():
    p = Policy.model_validate({"cost": {"min_accuracy": "exact"}})
    assert _decide(p, usd=0.1, accuracy="heuristic").action == Action.BLOCK
    assert _decide(p, usd=0.1, accuracy="exact").action == Action.ALLOW


def test_no_cost_rules_no_estimate_needed():
    p = Policy.model_validate(
        {
            "cost": {"approval_usd": None, "max_usd": None},
            "budgets": {"per_session_usd": None, "per_agent_usd": None},
        }
    )
    a = analyze("SELECT 1", "duckdb")
    assert cost_decision(p, a, None, sql="SELECT 1", rewritten=False).action == Action.ALLOW


def test_routing_and_unsupported_routing():
    p = Policy.model_validate(
        {"routing": {"heavy_query_usd": 0.5, "warehouse": "CAPPED_XS", "statement_timeout_seconds": 90}}
    )
    d = _decide(p, usd=0.8)
    assert d.action == Action.ROUTE and d.warehouse == "CAPPED_XS" and d.timeout_seconds == 90
    assert _decide(p, usd=0.8, can_route=False).action == Action.BLOCK
    assert _decide(p, usd=0.1).action == Action.ALLOW


def test_writes_need_approval_even_when_allowlisted():
    p = Policy.model_validate({"statements": {"allow": ["select", "insert"]}})
    d = _decide(p, usd=0.01, sql="INSERT INTO t SELECT 1")
    assert d.action == Action.HOLD and d.reasons[0].rule == "write_approval"
