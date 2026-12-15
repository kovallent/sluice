# SQL Server

Tested against a real SQL Server 2022 (Developer edition) server in CI (Docker, [`tests/live/compose.yaml`](../../tests/live/compose.yaml), `heavy` profile). Azure SQL, Fabric Warehouse and Synapse dedicated SQL pools use the same T-SQL path but are untested.

```bash
pip install "stoplog[sqlserver] @ git+https://github.com/kovallent/stoplog"
```

The extra installs `mssql-python`, Microsoft's driver, which bundles its ODBC driver.

## 1. Create a read-only identity

As `sysadmin` or the database owner (database `dw`, schema `sales`):

```sql
CREATE LOGIN stoplog_ro WITH PASSWORD = 'Change-me-1';
GO
USE dw;
CREATE USER stoplog_ro FOR LOGIN stoplog_ro WITH DEFAULT_SCHEMA = sales;
ALTER ROLE db_datareader ADD MEMBER stoplog_ro;
GRANT SHOWPLAN TO stoplog_ro;   -- required: estimates read the server's plan
```

These are the statements the CI setup uses. `db_datareader` reads every table in the database; to limit the agent to one schema, use `GRANT SELECT ON SCHEMA::sales TO stoplog_ro;` instead (the startup check accepts it, but CI does not test this variant).

Do not add the user to `db_owner`, `db_datawriter`, `db_ddladmin` or any server role, and grant no `EXECUTE` on user procedures. The connection's `schema` must match the user's `DEFAULT_SCHEMA`.

## 2. Connect Stoplog

```yaml
connection:
  type: sqlserver
  host: sql.internal
  port: 1433
  database: dw
  schema: sales                       # must be the user's DEFAULT_SCHEMA
  user: stoplog_ro
  password: env:MSSQL_PASSWORD
  encrypt: true
  usd_per_tib: 6.25                   # scan-price proxy; or use byte caps
```

Then run `stoplog doctor --policy policies.yaml`.

## 3. What Stoplog enforces on SQL Server

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table, plus `EXEC`, `xp_cmdshell`, `OPENROWSET`, `OPENQUERY`, `BULK INSERT`, `WAITFOR` and lock hints. |
| Startup check | Refuses `sysadmin`, `db_owner`, any server permission beyond `CONNECT SQL` and `VIEW ANY DATABASE`, any database permission beyond `CONNECT`, `SELECT`, `SHOWPLAN` and the `VIEW ...` family, write or `CONTROL` access to any table or view, and `EXECUTE` on any user procedure. Requires `SHOWPLAN`. |
| Before every query | SQL Server has no read-only session, so the server's own plan must show exactly one `SELECT` (no write, stacked batch, `SELECT INTO`, `EXEC`, `WAITFOR` or `NEXT VALUE FOR`), and the query runs in a transaction that is always rolled back. |
| Run time | The driver's query timeout (the server cancels on the TDS attention), `LOCK_TIMEOUT`, and **`QUERY_GOVERNOR_COST_LIMIT` at twice the plan cost checked just before** (`hard_cost_cap: true`, the default), so the server refuses a plan that got much costlier. `QUOTED_IDENTIFIER ON`, as the parser reads it. |

## 4. Cost estimates and accuracy

- **Source:** `SET SHOWPLAN_XML ON` returns the estimated plan instead of running the batch. Each operator's `EstimateIO` is turned back into pages (a scan of N pages costs 0.003125 + 0.000740741 × (N − 1)), and bytes = (pages × 1.01 + 4) × 8 KiB × the operator's executions. The 4 pages cover the index levels above the leaves and the IAM page.
- **Measured live** (seven query shapes against the server's logical reads): no estimate is below what SQL Server read; the closest ratio is 1.01.
- A batch that plans as more than one statement fails the estimate. Estimates follow the optimizer's statistics, so keep them current (`UPDATE STATISTICS`).
- **Tier:** `heuristic`. SQL Server does not bill per query, so USD is a scan-price proxy.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#sql-server).
