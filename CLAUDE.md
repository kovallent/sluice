# Stoplog: rules for Claude Code

Stoplog is an open-source (Apache 2.0) MCP gateway that governs SQL from AI agents to data warehouses. The product spec and decisions live in the separate `kovallent/stoplog-claude-brain` repository.

## Security invariants (never violate)
1. **Fail closed.** If sqlglot cannot parse the SQL, a dry run errors, an estimate is missing while a cost rule is on, a policy is ambiguous, or anything raises, block. Never fall back to a text check that can pass.
2. **Deterministic only.** No LLM call anywhere in the execution path. Inspection, estimation, rewriting and decisions are pure functions of the SQL, the policy and warehouse responses.
3. **Read-only by default.** DDL/DML, opaque commands and session changes are blocked unless allowlisted; allowlisted writes still need approval by default.
4. **Inspect the whole tree.** Checks walk every node and every scope: CTEs, subqueries, set operations, joins.
5. **Audit everything.** Every request gets a JSON record before returning; allowed queries get a decision record before execution. If the audit write fails, nothing runs.
6. **Nothing off by default.** Defaults are the strict setting. Unknown policy keys are errors.
7. **No admin identities.** Adapters refuse admin roles and write grants at startup.

## Workflow
- Run `pytest` after every change to `ast_guard.py`, `policy.py` or `engine.py`.
- Every new AST rule needs a positive case (blocks/rewrites) and a negative case (a valid complex SELECT passes), preferably in `src/stoplog/data/dangerous_sql.yaml`.
- Keep AST + policy overhead under 30 ms (`tests/test_ast_guard.py::test_latency_budget_under_30ms`).
- Cloud adapters (Snowflake, BigQuery, Databricks) are tested with mocks; say so in PRs and docs until live tests exist. Self-hosted adapters are tested against real servers in `tests/live/`.
- Never put paid-tier pricing or packaging in this repository.

## Layout
- `src/stoplog/ast_guard.py`: sqlglot analysis and LIMIT rewrite
- `src/stoplog/policy.py`: pydantic policy schema and cost decisions
- `src/stoplog/engine.py`: the governed path (inspect, estimate, decide, audit, execute)
- `src/stoplog/budget.py`, `approvals.py`, `audit.py`, `cost.py`
- `src/stoplog/adapters/`: duckdb, snowflake, bigquery, databricks, postgres, clickhouse, trino, mysql (MySQL and MariaDB), sqlserver, oracle, starrocks, dremio
- `tests/live/`: real local warehouses in Docker (`STOPLOG_LIVE=1`); CI runs them, so a new self-hosted adapter needs a service in `tests/live/compose.yaml` (large images go in the `heavy` profile, run by the `live-heavy` job)
- `src/stoplog/mcp_server.py`, `cli.py`, `demo.py`, `bench.py`
