# Oracle

Tested against a real Oracle Database Free (23ai/26ai) server in CI (Docker, [`tests/live/compose.yaml`](../../tests/live/compose.yaml), `heavy` profile). Autonomous Database and older releases are untested.

```bash
pip install "stoplog[oracle] @ git+https://github.com/kovallent/stoplog"
```

The extra installs `python-oracledb`, which runs in thin mode: no Oracle client libraries needed.

## 1. Create a read-only identity

As an administrator, in the pluggable database the agent reads (schema `SALES` here):

```sql
CREATE USER stoplog_ro IDENTIFIED BY "Change-me-1";
GRANT CREATE SESSION TO stoplog_ro;
GRANT SELECT ON sales.orders TO stoplog_ro;
GRANT SELECT ON sales.customers TO stoplog_ro;
-- one GRANT per table or view the agent may read
```

These are the statements the CI setup uses. `READ` instead of `SELECT` also passes the startup check, and stops `SELECT ... FOR UPDATE` row locks at the grant level (CI tests `SELECT`).

Give the user no other system privilege (the read-only `SELECT ANY TABLE`, `READ ANY TABLE` and `SELECT ANY DICTIONARY` are accepted, but are broader than most agents need), no role such as `DBA` or `RESOURCE`, no objects of its own, no `SELECT` on sequences (it allows `NEXTVAL`), and no `EXECUTE` on PL/SQL.

**Gather optimizer statistics** (`DBMS_STATS.GATHER_SCHEMA_STATS('SALES')`). Full scans are sized from them; a table without statistics falls back to the plan's `IO_COST` and is listed under `no_statistics` in the estimate.

## 2. Connect Stoplog

```yaml
connection:
  type: oracle
  host: oracle.internal
  port: 1521
  service_name: ORCLPDB1
  user: stoplog_ro
  password: env:ORACLE_PASSWORD
  schema: sales                       # default schema for unqualified table names
  tcps: true
  block_size: 8192                    # your DB_BLOCK_SIZE
  usd_per_tib: 6.25                   # scan-price proxy; or use byte caps
```

Then run `stoplog doctor --policy policies.yaml`.

## 3. What Stoplog enforces on Oracle

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table, plus `DBMS_XMLGEN`, XQuery collections, database links and the column statistics views (`*_TAB_COL_STATISTICS`, histograms). |
| Startup check | Refuses administrators (`DBA`, `SYS`, `SYSTEM`), any system privilege beyond `CREATE SESSION` and the read-only `ANY` privileges, any enabled role that carries more, owning objects, and any object privilege other than `SELECT` or `READ` on a table or view. |
| Before every query | Oracle's read-only transaction does not stop DDL (DDL commits first), so the plan's root must be `SELECT STATEMENT` with no sequence step. The query then runs in `SET TRANSACTION READ ONLY` and is rolled back. The driver sends one statement; an anonymous PL/SQL block plans as nothing and is refused. |
| Run time | The driver's `call_timeout`; when it fires, the server stops the query (ORA-01013). |
| Not available | No per-query byte cap. |

## 4. Cost estimates and accuracy

- **Source:** `EXPLAIN PLAN` writes the plan to the session's `PLAN_TABLE`, which is read and rolled back. Full table and index scans count the object's blocks from optimizer statistics (`ALL_TABLES.BLOCKS`, `ALL_INDEXES.LEAF_BLOCKS`); other access paths count `IO_COST` blocks. The total is at least the root's `IO_COST`, which includes repeated inner scans of nested loops. Bytes = blocks × `block_size`.
- **Measured live** (seven query shapes against logical reads): no estimate is below what Oracle read; the closest ratio is 1.00.
- **Tier:** `heuristic`. Oracle does not bill per query, so USD is a scan-price proxy.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#oracle).
