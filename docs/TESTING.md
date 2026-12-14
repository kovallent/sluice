# Testing

```bash
pip install -e ".[all,dev]"                          # all adapter extras, so no test is skipped
docker compose -f tests/live/compose.yaml up -d --wait   # Postgres, ClickHouse, Trino, MySQL, MariaDB
STOPLOG_LIVE=1 pytest -rs                            # 456 tests, about a minute; -rs lists any skips
stoplog bench -v                                     # the dangerous-SQL corpus on its own
docker compose -f tests/live/compose.yaml down
```

Without an extra (for example `google-cloud-bigquery`), the tests for that adapter are skipped, not failed. Without `STOPLOG_LIVE=1`, the 88 live tests in `tests/live/` are skipped. Check the skip count as well as the pass count.

## Live tests against local warehouses

`tests/live/` runs the Postgres, ClickHouse, Trino and MySQL adapters (MySQL and MariaDB) against real servers in Docker. No account or secret is needed; the compose file uses throwaway passwords and ports offset from the defaults (15432, 18123, 18080, 13306, 13307). Each fixture seeds a `stoplog_test` schema and three identities: the container admin, `stoplog_ro` (SELECT only) and `stoplog_rw` (can write; the MySQL writer gets its privileges through a role). Trino runs with file-based access control from `tests/live/trino/etc/`.

`tests/live/test_conformance.py` is the adapter conformance suite from the roadmap. Every adapter must:

- refuse the admin and the write-capable identity at preflight, for what they may do (not because the check failed), and accept the read-only one;
- estimate from the planner without running the query, return errors as failed estimates, grow with scan size, and count a table scanned twice as twice the bytes;
- cap rows, enforce the statement timeout on the server, keep serving estimates while a slow query runs (one connection per thread), refuse routing, and refuse a write in a database-level read-only mode even for the write-capable identity (the AST guard is not involved);
- list and describe tables, and allow, block and hold through the full `Guard` path with audit records.

`tests/live/test_engines.py` checks each engine's own defences: Postgres stops writes hidden in CTEs, `nextval` and temp tables, refuses stacked statements at the protocol, and agrees with sqlglot on backslashes; ClickHouse enforces `max_rows_to_read`, prunes partitions, fails closed on non-MergeTree tables, refuses in-query `SETTINGS` and tags `system.query_log`; Trino fails closed without statistics, enforces `query_max_scan_physical_bytes` and refuses DDL in the read-only transaction; MySQL and MariaDB really run `/*! ... */` comments (so the guard blocks them), and keep sqlglot's reading of quotes and backslashes even when the server's global `sql_mode` has `ANSI_QUOTES` and `NO_BACKSLASH_ESCAPES`.

## CI

`.github/workflows/ci.yml` runs on every pull request and every push to `main`:

- `pytest` on Python 3.11, 3.12 and 3.13 (Linux) with every adapter extra installed (`.[all,dev]`), and with the local warehouses from `tests/live/compose.yaml` running and `STOPLOG_LIVE=1`, so the live tests run on every pull request.
- `scripts/ci_test_report.py` reads the JUnit report, writes the totals to the run summary with progress toward the 10,000-case launch gate, and **fails the job if any test is skipped**, failed or errored, or if no tests ran.
- `stoplog bench` over the dangerous-SQL corpus.
- A wheel and sdist build, then `stoplog demo` from the wheel in a clean virtualenv.

Actions are pinned by commit SHA and the workflow has read-only `contents` permission. The Postgres, ClickHouse, Trino, MySQL and MariaDB tests run against real servers; the Snowflake, BigQuery and Databricks tests are still mocked.

| Area | File | Against |
|---|---|---|
| AST guard, rewrites, latency | `tests/test_ast_guard.py` | the corpus in `src/stoplog/data/dangerous_sql.yaml` plus focused cases |
| Policy schema and cost decisions | `tests/test_policy.py` | pure functions |
| Governed path: holds, approvals, budgets, routing, fail-closed, audit | `tests/test_engine.py` | a scripted fake adapter |
| DuckDB adapter, demo, CLI | `tests/test_duckdb_cli.py` | a real local DuckDB database |
| MCP server | `tests/test_mcp_e2e.py` | the official MCP client, in-process and over stdio |
| Postgres, ClickHouse, Trino, MySQL, MariaDB | `tests/live/` | **real** servers in Docker (`STOPLOG_LIVE=1`) |
| Same adapters: config, grant parsing, estimate arithmetic | `tests/test_self_hosted_adapters.py` | pure functions and a fake Trino client |
| Snowflake, BigQuery, Databricks | `tests/test_warehouse_adapters.py` | **mocked** connections and clients |

## What the warehouse mocks do and don't prove

They check the SQL each adapter sends (`EXPLAIN USING JSON`, `EXPLAIN COST`, `ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS`, `SET STATEMENT_TIMEOUT`), the BigQuery job configuration (`dry_run`, `use_query_cache`, `maximum_bytes_billed`, `job_timeout_ms`, labels) using the real `google-cloud-bigquery` `QueryJobConfig`, how dry-run output is parsed, and that admin roles, inherited write grants and workspace admins are refused.

They do not prove the adapters work against live accounts. Before calling an adapter supported, run these by hand:

- Snowflake: `stoplog doctor` with a read-only role and with `SYSADMIN` (must refuse); `EXPLAIN USING JSON` output shape on a clustered table; that `QUERY_TAG` and the timeout appear in `QUERY_HISTORY`; that a routed query runs on the capped warehouse; calibrate `scan_bytes_per_second_per_credit`.
- BigQuery: dry-run bytes match `total_bytes_billed` on a few real queries; a query over `maximum_bytes_billed` fails before billing; labels appear in `INFORMATION_SCHEMA.JOBS`.
- Databricks: `EXPLAIN COST` output on Unity Catalog tables with and without statistics; `is_member('admins')` on a service principal; the routing warehouse receives routed queries.
