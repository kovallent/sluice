# Databricks live tests

`tests/live/test_databricks.py` and the lexer probes in `tests/live/test_lexer_agreement.py` run against a real Databricks workspace. They run only when `STOPLOG_LIVE=1` and `STOPLOG_LIVE_ENGINES` names `databricks`; otherwise they are deselected, not skipped. [Databricks Free Edition](https://www.databricks.com/learn/free-edition) is enough and costs nothing: it has one serverless SQL warehouse (2X-Small) and no billing.

## One-time workspace setup

1. Sign up for Databricks Free Edition. You get one workspace and you are its admin.
2. Make two service principals: open your user menu (top right) > **Settings** > **Identity and access** > **Service principals** > **Manage** > **Add service principal** > **Add new**. Name the first `stoplog-ro` and the second `stoplog-rw`.
3. For each one, open it and go to the **Secrets** tab > **Generate secret**. Set **Lifetime (days)** to `90`, pick **Scope** > **Other APIs** > **Add scope** > `sql` (only that one: it covers the SQL warehouse connection and the Query History API the tests read), and click **Generate**. The dialog then shows a **Client ID** and a **Secret**; the secret is shown once. Put both straight into GitHub (step 6), not into a file or chat.
4. Give both service principals use of the warehouse: **SQL Warehouses** > **Serverless Starter Warehouse** > **Permissions** > add `stoplog-ro` and `stoplog-rw` with **Can use**. On Free Edition the starter warehouse has no owner, and saving fails with "PUT requests for endpoint … with no existing owner must provide a new owner"; in the same dialog, also add yourself with **Is owner**, then save. Never make a service principal the owner: an owner can manage the warehouse. On the warehouse's **Connection details** tab, note the **Server hostname** and **HTTP path**.
5. Open **SQL Editor**, paste [`setup.sql`](setup.sql), replace the two `PASTE-...` values at the top with the service principals' Application IDs (the same as their Client IDs), pick the Serverless Starter Warehouse and click **Run all**. It takes one to three minutes. The last result shows `orders` and `orders_clustered` with 5,000,000 rows, `customers` 10,000, `regions` 5, `users_pii` 100, and two `grants to ...` rows (3 privileges for `stoplog-ro`, 5 for `stoplog-rw`).
6. In GitHub, **Settings** > **Environments** > **New environment** `databricks-live`, then add:
   - variables `DATABRICKS_HOST` (the server hostname, without `https://`), `DATABRICKS_HTTP_PATH`, `DATABRICKS_RO_CLIENT_ID`, `DATABRICKS_RW_CLIENT_ID`;
   - secrets `DATABRICKS_RO_CLIENT_SECRET` and `DATABRICKS_RW_CLIENT_SECRET`.

The `Live Databricks` workflow (`.github/workflows/live-databricks.yml`) runs on pull requests that touch the Databricks adapter or these tests, and on demand.

## Why setup.sql changes workspace.default

Every Unity Catalog workspace grants all workspace users `CREATE TABLE`, `CREATE VOLUME`, `CREATE MODEL`, `CREATE FUNCTION` and `CREATE MATERIALIZED VIEW` on the `default` schema of the workspace catalog. Any new service principal inherits them, so a "read-only" identity can still create tables. Stoplog's preflight refuses such an identity, as it refuses any write privilege. The script removes those defaults from everyone but you; in a real deployment, revoke them or use a catalog without them.

## Running locally

```bash
export DATABRICKS_HOST=dbc-xxxxxxxx-xxxx.cloud.databricks.com DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/xxxxxxxxxxxx
export DATABRICKS_RO_CLIENT_ID=... DATABRICKS_RO_CLIENT_SECRET=... DATABRICKS_RW_CLIENT_ID=... DATABRICKS_RW_CLIENT_SECRET=...
STOPLOG_LIVE=1 STOPLOG_LIVE_ENGINES=databricks STOPLOG_LIVE_REPORT_DIR=live-report pytest tests/live -rs
```

`DATABRICKS_CATALOG` (default `workspace`) and `DATABRICKS_CAPPED_HTTP_PATH` (default: the same warehouse, since Free Edition allows one) override the defaults.

## What the accuracy test writes

`test_cost_estimate_accuracy` runs a fixed set of queries with the result cache off, and compares each `EXPLAIN COST` estimate with the statement's metrics from the Query History API (`read_bytes`, `execution_time_ms`, files read and pruned). It writes `databricks-accuracy.json` (with each plan) and a table in the CI run summary.
