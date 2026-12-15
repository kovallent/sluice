# Postgres

Tested against a real Postgres 17 server in CI (Docker, [`tests/live/compose.yaml`](../../tests/live/compose.yaml)). Aurora PostgreSQL, RDS, Supabase, Neon and AlloyDB use the same adapter but are untested.

```bash
pip install "stoplog[postgres] @ git+https://github.com/kovallent/stoplog"
```

## 1. Create a read-only identity

As the database owner or an admin, in the database the agent reads (`analytics` and schema `sales` here):

```sql
CREATE ROLE stoplog_ro LOGIN PASSWORD 'change-me';   -- NOSUPERUSER NOCREATEDB NOCREATEROLE by default
GRANT CONNECT ON DATABASE analytics TO stoplog_ro;
GRANT USAGE ON SCHEMA sales TO stoplog_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA sales TO stoplog_ro;

-- Optional: tables the owner creates later are readable too.
ALTER DEFAULT PRIVILEGES FOR ROLE table_owner IN SCHEMA sales GRANT SELECT ON TABLES TO stoplog_ro;
```

The CI setup uses the same `CREATE ROLE`, `USAGE` and `SELECT` grants.

**On Postgres 14 and older,** every role can create tables in the `public` schema through `PUBLIC`, and Stoplog refuses any role with `CREATE` on a schema. Run `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` first (Postgres 15 made this the default).

Do not give the role membership in `pg_write_all_data`, `pg_write_server_files`, `pg_read_server_files` or `pg_execute_server_program`.

## 2. Connect Stoplog

```yaml
connection:
  type: postgres
  host: db.internal
  port: 5432
  dbname: analytics
  user: stoplog_ro
  password: env:PGPASSWORD
  schema: sales                       # default schema for unqualified table names
  sslmode: verify-full
  usd_per_tib: 6.25                   # scan-price proxy; or use byte caps
```

Then run `stoplog doctor --policy policies.yaml`.

## 3. What Stoplog enforces on Postgres

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table, plus Postgres hazards: `pg_sleep`, `pg_read_file`, `dblink`, `query_to_xml`, `COPY ... PROGRAM`, and `pg_stats` (sampled column values) blocked by default. |
| Startup check | Refuses superusers, roles with `CREATEROLE`, `CREATEDB`, `REPLICATION` or `BYPASSRLS`, members of `pg_write_all_data` and the server-file and program roles, and any role with `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `TRIGGER`, `REFERENCES` or `MAINTAIN` on a table, `UPDATE` on a sequence, or `CREATE` on a schema or the database (including through `PUBLIC`). |
| Database read-only | Every query runs in a `READ ONLY` transaction and the session has `default_transaction_read_only`, so Postgres itself refuses writes. SQL is sent with the extended protocol, so the server refuses a stacked second statement. |
| Run time | `statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout` for the transaction; `application_name` carries the Stoplog query id into `pg_stat_activity`. |
| Not available | Postgres has no per-query byte cap. |

## 4. Cost estimates and accuracy

- **Source:** `EXPLAIN (FORMAT JSON)` (plans, never runs). Postgres cost units are relative to one sequential page read, so bytes = total cost × block size ("page-equivalents"). Index scans on the inner side of a nested loop add the descent and rows for each outer row, since the planner assumes they hit cache.
- **Measured live** (`tests/live/test_estimate_accuracy.py`, seven query shapes against Postgres's own buffer counts): no estimate is below what Postgres read; the closest ratio is 2.1x to 3.3x, because the cost includes CPU work. The live test fails on any under-estimate.
- **Tier:** `heuristic`. Postgres does not bill per query, so USD is a scan-price proxy (`usd_per_tib`); `cost.approval_bytes` and `cost.max_bytes` work too.
- Estimates follow the planner's statistics, so run `ANALYZE` on large tables.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#postgres).
