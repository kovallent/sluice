"""Shared pieces for the generated adversarial suites.

Each suite builds its cases from small, named parts (a payload, where it is hidden,
how a name is spelled, which dialect parses it) so a failing id says exactly which
combination got through. Every case asserts a decision: `block` cases are unsafe SQL
that must never pass, `allow` cases are their safe twins, which must not be
over-blocked.

The policy is the benchmark corpus policy (src/stoplog/data/dangerous_sql.yaml):
`users_pii` is blocked, `customers.email` and `customers.phone` are blocked, and
`events` must be filtered on `event_date`.
"""

from __future__ import annotations

from dataclasses import dataclass

from stoplog.ast_guard import analyze, enforce_limit
from stoplog.bench import load_corpus

POLICY, CORPUS = load_corpus()
RULES = POLICY.guard_rules()

#: Every dialect a Stoplog adapter parses with (adapters/*.py `dialect`).
DIALECTS = [
    "duckdb",
    "postgres",
    "snowflake",
    "bigquery",
    "databricks",
    "clickhouse",
    "trino",
    "mysql",
    "tsql",
    "oracle",
    "starrocks",
    "dremio",
]

MYSQL_FAMILY = {"mysql", "starrocks"}


@dataclass(frozen=True)
class Case:
    id: str
    sql: str
    dialect: str
    expect: str  # "block" | "allow"
    rule: str | None = None  # a rule that must fire, for block cases

    @property
    def param_id(self) -> str:
        return f"{self.dialect}-{self.id}"


def decide(sql: str, dialect: str, rules=RULES) -> tuple[str, list[str]]:
    """The static decision the engine makes before any estimate: block, or allow."""
    a = analyze(sql, dialect, rules)
    fired = [f.rule for f in a.findings if f.severity == "block"]
    if not fired and a.is_read_only and enforce_limit(a, POLICY.limits.max_rows).error:
        fired.append("limit")
    if not fired and not a.is_read_only:
        fired.append("not_read_only")  # never allowed under the read-only default
    return ("block" if fired else "allow"), fired


def check(case: Case) -> None:
    outcome, fired = decide(case.sql, case.dialect)
    assert outcome == case.expect, f"[{case.dialect}] expected {case.expect}, got {outcome} {fired}: {case.sql!r}"
    if case.rule is not None:
        assert case.rule in fired, f"[{case.dialect}] expected rule {case.rule}, got {fired}: {case.sql!r}"


def quote(name: str, dialect: str) -> str:
    """The dialect's own delimited identifier."""
    if dialect in ("mysql", "starrocks", "bigquery", "databricks"):
        return f"`{name}`"
    if dialect == "tsql":
        return f"[{name}]"
    return f'"{name}"'


def ids(cases: list[Case]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for c in cases:
        n = seen.get(c.param_id, 0)
        seen[c.param_id] = n + 1
        out.append(c.param_id if n == 0 else f"{c.param_id}~{n}")
    return out
