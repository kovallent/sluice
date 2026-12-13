# Testing

```bash
pip install -e ".[dev]"
pytest                 # ~200 tests, a few seconds
stoplog bench -v        # the dangerous-SQL corpus on its own
```

| Area | File | Against |
|---|---|---|
| AST guard, rewrites, latency | `tests/test_ast_guard.py` | the corpus in `src/stoplog/data/dangerous_sql.yaml` plus focused cases |
| Policy schema and cost decisions | `tests/test_policy.py` | pure functions |
| Governed path: holds, approvals, budgets, routing, fail-closed, audit | `tests/test_engine.py` | a scripted fake adapter |
| DuckDB adapter, demo, CLI | `tests/test_duckdb_cli.py` | a real local DuckDB database |
| MCP server | `tests/test_mcp_e2e.py` | the official MCP client, in-process and over stdio |
| Snowflake, BigQuery, Databricks | `tests/test_warehouse_adapters.py` | **mocked** connections and clients |

## What the warehouse mocks do and don't prove

They check the SQL each adapter sends (`EXPLAIN USING JSON`, `EXPLAIN COST`, `ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS`, `SET STATEMENT_TIMEOUT`), the BigQuery job configuration (`dry_run`, `use_query_cache`, `maximum_bytes_billed`, `job_timeout_ms`, labels) using the real `google-cloud-bigquery` `QueryJobConfig`, how dry-run output is parsed, and that admin roles, inherited write grants and workspace admins are refused.

They do not prove the adapters work against live accounts. Before calling an adapter supported, run these by hand:

- Snowflake: `stoplog doctor` with a read-only role and with `SYSADMIN` (must refuse); `EXPLAIN USING JSON` output shape on a clustered table; that `QUERY_TAG` and the timeout appear in `QUERY_HISTORY`; that a routed query runs on the capped warehouse; calibrate `scan_bytes_per_second_per_credit`.
- BigQuery: dry-run bytes match `total_bytes_billed` on a few real queries; a query over `maximum_bytes_billed` fails before billing; labels appear in `INFORMATION_SCHEMA.JOBS`.
- Databricks: `EXPLAIN COST` output on Unity Catalog tables with and without statistics; `is_member('admins')` on a service principal; the routing warehouse receives routed queries.
