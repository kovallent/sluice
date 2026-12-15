# StarRocks

Tested against a real StarRocks 3.5 server (the all-in-one image) in CI (Docker, [`tests/live/compose.yaml`](../../tests/live/compose.yaml), `heavy` profile). CelerData and shared-data clusters are untested.

```bash
pip install "stoplog[starrocks] @ git+https://github.com/kovallent/stoplog"
```

## 1. Create a read-only identity

As `root` or a user with `user_admin` (database `shop`):

```sql
CREATE USER stoplog_ro IDENTIFIED BY 'change-me';
GRANT SELECT ON ALL TABLES IN DATABASE shop TO USER stoplog_ro;
```

These are the statements the CI setup uses. Give the user no privilege other than `SELECT` or `USAGE`, directly or through roles, and none of the built-in admin roles (`root`, `cluster_admin`, `db_admin`, `user_admin`, `security_admin`).

**Collect statistics** after loading data: `ANALYZE TABLE shop.orders;`. A table with no statistics yet is planned as one row whatever it holds, so Stoplog fails its estimate and cost rules block queries on it until `ANALYZE` has run.

## 2. Connect Stoplog

```yaml
connection:
  type: starrocks
  host: starrocks-fe.internal
  port: 9030                          # the frontend's MySQL-protocol port
  user: stoplog_ro
  password: env:STARROCKS_PASSWORD
  database: shop
  usd_per_tib: 6.25                   # scan-price proxy; or use byte caps
```

Then run `stoplog doctor --policy policies.yaml`.

## 3. What Stoplog enforces on StarRocks

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table, plus `/*! */` comments, nested comments, `/*+ SET_VAR(...) */` hints (which could lift the time limit) and the `_statistics_` column-statistics tables. |
| Startup check | Refuses `root`, the built-in admin roles and any privilege other than `SELECT` or `USAGE`, directly or through roles (expanded recursively). |
| Before every query | StarRocks accepts `SET transaction_read_only` but ignores it, so the server's plan may only have a `RESULT SINK`: an `INSERT` (`OLAP TABLE SINK`), `INSERT INTO FILES` (a table-function sink) and DDL (which cannot be explained) are refused. |
| Run time | `query_timeout` and `sql_select_limit` (the row cap + 1), both enforced by the server. |
| Not available | No per-query byte cap. |

## 4. Cost estimates and accuracy

- **Source:** `EXPLAIN COSTS` lists every scan node with its rows and the width of the columns it reads. The rows are after predicates, but StarRocks reads the predicate columns of every row (a one-day filter read 75x its row estimate), so each scan is sized at the table's **unfiltered** rows × (width + one null-flag byte per column) + 1%.
- **Measured live** (seven query shapes against StarRocks's `BytesRead`): no whole-table estimate is below what StarRocks read; the closest ratio is 1.01.
- **Tighter bound on pruned scans: unverified.** When the plan prunes partitions or tablets (`partitionsRatio`, `tabletsRatio`), the rows are bounded by the largest that many partitions or tablets (`SHOW PARTITIONS`, `SHOW TABLET`), since the plan says how many survive but not which. **This bound has not been verified on a real cluster:** the all-in-one CI image reported every partition and tablet row count as 0, so the live suite exercised only the fallback. Counts that add up to less than the table, or a listing the user may not read, fall back to the whole table, so a stale or missing count can only make the estimate larger.
- Statistics go stale after loads too: the estimate is only as good as the last `ANALYZE`.
- **Tier:** `heuristic`. StarRocks does not bill per query, so USD is a scan-price proxy.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#starrocks).

## Known limits

- The pruned-scan bound above needs a multi-node or shared-nothing cluster that reports row counts before it can be called verified.
- External catalogs (Hive, Iceberg through StarRocks) are untested; the `catalog` setting exists but CI uses the default catalog.
