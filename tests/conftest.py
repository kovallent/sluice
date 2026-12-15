from __future__ import annotations

import pytest

from stoplog.adapters.base import Adapter, QueryResult
from stoplog.cost import CostEstimate
from stoplog.policy import Policy


class FakeAdapter(Adapter):
    """In-memory adapter with a scripted cost estimate. Records every execution."""

    dialect = "duckdb"
    name = "fake"

    def __init__(
        self,
        usd=0.01,
        nbytes=1000,
        accuracy="exact",
        error=None,
        statement_type=None,
        routing=False,
        actual_usd=None,
        fail_execute=False,
    ):
        self.usd, self.nbytes, self.accuracy, self.error = usd, nbytes, accuracy, error
        self.statement_type = statement_type
        self.supports_routing = routing
        self.actual_usd = actual_usd
        self.fail_execute = fail_execute
        self.executed: list[dict] = []
        self.estimated: list[str] = []

    def estimate(self, sql):
        self.estimated.append(sql)
        if self.error:
            return CostEstimate.failed("fake", self.error)
        return CostEstimate(
            bytes=self.nbytes, usd=self.usd, accuracy=self.accuracy, source="fake", statement_type=self.statement_type
        )

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None):
        self.executed.append(
            dict(sql=sql, timeout=timeout_seconds, warehouse=warehouse, tags=tags, max_bytes_billed=max_bytes_billed)
        )
        if self.fail_execute:
            raise RuntimeError("warehouse exploded")
        return QueryResult(columns=["x"], rows=[[1], [2]], actual_usd=self.actual_usd)

    def list_tables(self):
        return [{"database": "db", "schema": "main", "name": n} for n in ("orders", "users_pii", "customers")]

    def describe_table(self, table):
        return [{"name": "id", "type": "INT"}, {"name": "email", "type": "TEXT"}]


def make_policy(tmp_path, **sections) -> Policy:
    base = {
        "audit": {"path": str(tmp_path / "audit.jsonl")},
        "approvals": {"store_dir": str(tmp_path / "approvals")},
        "budgets": {"state_file": None},
    }
    for k, v in sections.items():
        base[k] = {**base.get(k, {}), **v}
    return Policy.model_validate(base)


@pytest.fixture
def policy_factory(tmp_path):
    return lambda **s: make_policy(tmp_path, **s)
