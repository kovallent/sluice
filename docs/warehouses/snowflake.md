# Snowflake

Tested against a live Snowflake trial account in the `Live Snowflake` workflow (147 of 147 pass), plus mocks. The statements below follow [`tests/live/snowflake/setup.sql`](../../tests/live/snowflake/setup.sql), which those runs use, without its test decoys.

```bash
pip install "stoplog[snowflake] @ git+https://github.com/kovallent/stoplog"
```

## 1. Create a read-only identity

Run as `ACCOUNTADMIN` (or a role that can create warehouses, roles and users). Replace `ANALYTICS.SALES` with the database and schema the agent may read.

```sql
-- A dedicated STANDARD warehouse. Newer accounts create adaptive warehouses by default,
-- and Stoplog blocks those while cost rules are on (see "Cost estimates" below).
CREATE RESOURCE MONITOR STOPLOG_MONITOR WITH CREDIT_QUOTA = 50 FREQUENCY = MONTHLY
  START_TIMESTAMP = IMMEDIATELY TRIGGERS ON 100 PERCENT DO SUSPEND ON 110 PERCENT DO SUSPEND_IMMEDIATE;
CREATE WAREHOUSE STOPLOG_WH WITH
  WAREHOUSE_TYPE = STANDARD WAREHOUSE_SIZE = XSMALL
  AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE
  STATEMENT_TIMEOUT_IN_SECONDS = 600 RESOURCE_MONITOR = STOPLOG_MONITOR;

-- The read-only role: usage on the warehouse, database and schema, SELECT on tables and views.
CREATE ROLE STOPLOG_RO COMMENT = 'Stoplog: read only';
GRANT USAGE ON WAREHOUSE STOPLOG_WH TO ROLE STOPLOG_RO;
GRANT USAGE ON DATABASE ANALYTICS TO ROLE STOPLOG_RO;
GRANT USAGE ON SCHEMA ANALYTICS.SALES TO ROLE STOPLOG_RO;
GRANT SELECT ON ALL TABLES IN SCHEMA ANALYTICS.SALES TO ROLE STOPLOG_RO;
GRANT SELECT ON ALL VIEWS IN SCHEMA ANALYTICS.SALES TO ROLE STOPLOG_RO;
GRANT ROLE STOPLOG_RO TO ROLE SYSADMIN;  -- so administrators can manage it

-- A service user with key-pair sign-in. Snowflake is removing password sign-in for
-- service users, so use a key (or workload identity federation) rather than a password.
CREATE USER STOPLOG_AGENT TYPE = SERVICE
  DEFAULT_ROLE = STOPLOG_RO DEFAULT_WAREHOUSE = STOPLOG_WH
  DEFAULT_SECONDARY_ROLES = ()
  RSA_PUBLIC_KEY = 'PASTE_PUBLIC_KEY_HERE';
GRANT ROLE STOPLOG_RO TO USER STOPLOG_AGENT;
```

Make the key pair with:

```bash
openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out stoplog_key.p8 -nocrypt
openssl rsa -in stoplog_key.p8 -pubout -out stoplog_key.pub   # paste the body, on one line, as RSA_PUBLIC_KEY
```

Give `STOPLOG_AGENT` no other role. Two account-level grants trip the startup check on many accounts:

- **Trial accounts grant `SNOWFLAKE_LEARNING_ROLE` to `PUBLIC`**, and with it `CREATE SCHEMA` on `SNOWFLAKE_LEARNING_DB`. Every role inherits `PUBLIC`, so Stoplog refuses every role until you run `REVOKE ROLE SNOWFLAKE_LEARNING_ROLE FROM ROLE PUBLIC;`.
- Any other write, ownership or `CREATE` privilege granted to `PUBLIC` is refused for the same reason.

For a routing warehouse (heavy queries run on a separate, capped warehouse), create a second `STANDARD` warehouse such as `STOPLOG_CAPPED_WH` with a short `STATEMENT_TIMEOUT_IN_SECONDS` and `GRANT USAGE` on it to `STOPLOG_RO`.

## 2. Connect Stoplog

```yaml
connection:
  type: snowflake
  account: myorg-myaccount            # SELECT CURRENT_ORGANIZATION_NAME() || '-' || CURRENT_ACCOUNT_NAME()
  user: STOPLOG_AGENT
  role: STOPLOG_RO                    # required: Stoplog never uses a default role
  warehouse: STOPLOG_WH
  warehouse_size: X-SMALL             # the larger of this and the real size is priced
  database: ANALYTICS
  schema: SALES
  private_key_file: /secure/path/stoplog_key.p8
  credit_usd: 3.0                     # your contract's $ per credit
  gen2_credit_multiplier: 1.35        # generation 2 rate vs generation 1; set from your contract
routing:                              # optional
  heavy_query_usd: 2.00
  warehouse: STOPLOG_CAPPED_WH
```

Then run `stoplog doctor --policy policies.yaml`. It refuses the identity if anything below fails, and warns if the warehouse cannot be priced.

## 3. What Stoplog enforces on Snowflake

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table: read-only, stacked and opaque statements, tables, columns, functions (`SYSTEM$*`, `GET_DDL`, Cortex AI functions, stage reads, `IDENTIFIER()` and `TABLE(...)` blocked by default), joins, filters, row cap. |
| Startup check | `role` is required. `ACCOUNTADMIN`, `SYSADMIN`, `SECURITYADMIN`, `USERADMIN`, `ORGADMIN` and `GLOBALORGADMIN` are refused, and so is a role holding any write, ownership or `CREATE` grant directly, through granted account, database or application roles, or through `PUBLIC`. |
| Every connection | Runs `USE SECONDARY ROLES NONE` and checks `CURRENT_ROLE()` and `CURRENT_SECONDARY_ROLES()` before use. New users default to `DEFAULT_SECONDARY_ROLES = ('ALL')`, which would let every other role granted to the user write alongside the read-only one. The live suite shows a plain `STOPLOG_RO` session writing through such a role, and Stoplog's session unable to. |
| Run time | `STATEMENT_TIMEOUT_IN_SECONDS` on the session and a JSON `QUERY_TAG` (agent, session, Stoplog query id) in query history. Optional routing to a capped warehouse with its own timeout. |
| Not enforced by Snowflake | Snowflake has no read-only session and no per-query credit cap. Read-only rests on the AST guard and the role's grants; the credit backstops are the timeout, the resource monitor and routing. |

## 4. Cost estimates and accuracy

- **Source:** `EXPLAIN USING JSON` (compiles, never runs). The estimate is `GlobalStats.bytesAssigned`, the micro-partitions left after compile-time pruning, all columns included, **plus 1%** (`scan_overhead_factor: 1.01`).
- **Measured live** (2026-12-14, X-Small, 31 queries on generated data and TPC-H SF1/SF10, result cache off): every TableScan read exactly the partitions EXPLAIN assigned, and at most 0.22% more bytes than `bytesAssigned`. On the 21 accuracy queries the estimate stayed above the bytes read every time. A one-month filter on a date-sorted table is priced at 109 MB (it was 432 MB with the older 4x margin, which `pruned_scan_factor: 4.0` still turns on).
- **Credits:** credits per hour of the warehouse size × max(60 s, bytes ÷ throughput) ÷ 3600, × generation and query-acceleration multipliers. The default throughput, 512 MiB/s per credit-hour, is below every X-Small scan measured live (0.55 to 2.2 GiB/s), so the time term errs high. Calibrate it from your `QUERY_HISTORY` (`BYTES_SCANNED / EXECUTION_TIME`). Tier: `heuristic`, since the credit figure is a model; prefer USD caps.
- **Warehouse:** each estimate reads the warehouse with `SHOW WAREHOUSES` (metadata, no credits). It prices the larger of the configured and the real size, generation 1 at 1×, generation 2 (and unknown generation) at `gen2_credit_multiplier` (default **1.35**; third parties report 1.35 on AWS and GCP and 1.25 on Azure), and query acceleration at 1 + its maximum scale factor. Routed queries are re-priced for the routing warehouse.
- **Adaptive warehouses are blocked while cost rules are on.** They bill per query at a rate Snowflake does not publish, so no pre-flight figure can be shown to stay above the bill. Any non-`STANDARD` warehouse (adaptive, Snowpark-optimized) fails the estimate; with cost rules, budgets or routing on, the query is blocked. `stoplog doctor` warns at startup.
- **Actual cost:** Snowflake reports none per query, so the budget keeps the estimate.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#snowflake).

## Known limits

- Only `STANDARD` warehouses can be priced.
- Read-only depends on grants: an identity with write grants and `allow_write_grants: true` can write anything the guard misses.
- Live tests ran on a trial account (generated data, TPC-H samples, X-Small). Larger warehouses and differently clustered tables are not yet measured.
