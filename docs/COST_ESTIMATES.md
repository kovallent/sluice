# Cost estimates

Stoplog estimates cost before execution with the warehouse's own planner, then applies deterministic formulas. No query runs to produce an estimate.

| Tier | Meaning |
|---|---|
| `exact` | The warehouse reports the bytes it will bill (BigQuery on-demand). |
| `upper_bound` | A scan size after compile-time pruning; the real scan is usually smaller. |
| `heuristic` | A model with stated assumptions. |

`cost.min_accuracy` makes Stoplog treat lower tiers as "no estimate" (and so block when cost rules are on).

## BigQuery
- Dry-run job with `use_query_cache=False`; `total_bytes_processed` and `statement_type`.
- USD = max(bytes, 10 MiB) / TiB × `usd_per_tib` (default 6.25, the on-demand list price; set yours). Under capacity (editions) pricing the bytes are still exact but the USD figure is not your marginal cost; use byte caps instead.
- At run time `maximum_bytes_billed` is set to the estimate + 20% + 10 MiB, so BigQuery itself fails the job if it would bill more.

## Snowflake
- `EXPLAIN USING JSON <sql>` compiles without running. `GlobalStats.bytesAssigned` is the bytes left after compile-time pruning (an upper bound on the scan).
- Credits ≈ credits/hour(size) × max(60 s, bytes / (`scan_bytes_per_second_per_credit` × credits/hour)) / 3600. Because larger warehouses scan proportionally faster, scan-bound credits are roughly size-independent; the 60 s term models the resume minimum.
- USD = credits × `credit_usd` (default 3.0; set yours). The default throughput (200 MiB/s per credit/hour) is a placeholder: calibrate it from `QUERY_HISTORY` (`BYTES_SCANNED / EXECUTION_TIME`).
- There is no per-query credit cap in Snowflake, so the run-time backstops are the statement timeout and, for heavy queries, routing to a small warehouse with its own resource monitor.

## Databricks
- `EXPLAIN COST <sql>` returns `Statistics(sizeInBytes=…)`. Stoplog sums leaf relation sizes in the optimized logical plan.
- Spark reports about 8 EiB when it has no statistics. Stoplog treats that as no estimate (blocked when cost rules are on). Run `ANALYZE TABLE … COMPUTE STATISTICS`.
- USD = `dbu_per_hour` × (bytes / `scan_bytes_per_second`) / 3600 × `dbu_usd`.

## Self-hosted engines: Postgres, ClickHouse, Trino, MySQL, MariaDB

None of these bills per query. Each estimate is a byte figure from the engine's planner; USD = bytes / TiB × `usd_per_tib`, a scan-price proxy so the same `cost.*` and budget rules apply on every warehouse. Set `usd_per_tib` to what a scan is worth to you, or use `cost.approval_bytes` and `cost.max_bytes`. All five are `heuristic`.

### Postgres
- `EXPLAIN (FORMAT JSON) <sql>` plans without running. Postgres cost units are defined relative to one sequential page read (`seq_page_cost = 1`), so bytes = total cost × `block_size` ("page-equivalents"). This includes CPU cost and reflects `LIMIT`, index scans and joins as the planner sees them.
- `statement_type` is the operation of any `ModifyTable` node, so a data-modifying CTE reports `DELETE`, `UPDATE` or `INSERT`. `EXPLAIN` also checks privileges, so a read-only role gets a failed estimate for a write.
- Run-time: `statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout` for the transaction. No byte cap exists in Postgres.

### ClickHouse
- `EXPLAIN ESTIMATE <sql>` returns, per MergeTree table, the rows in the granules left after primary-key and partition pruning (an upper bound on rows read). Bytes = rows × the table's average stored bytes per row (`system.tables.total_bytes / total_rows`), so all columns are counted.
- A referenced table whose engine is not MergeTree (or a view over one) has no estimate, and the estimate fails (blocked when cost rules are on).
- Run-time: `max_execution_time`, and `max_rows_to_read` = estimated rows × 1.2 + 100,000 with `read_overflow_mode = 'throw'`, a real server-side cap (`hard_row_cap`).

### Trino
- `EXPLAIN (TYPE IO, FORMAT JSON) <sql>` reports, per input table, the estimated rows and bytes the scan outputs after predicate pushdown and column pruning. A connector without statistics reports `NaN`; the estimate then fails.
- EXPLAIN IO lists a table once however often the query scans it, so Stoplog counts the table's references in the SQL and uses the larger of the listed sum and the largest entry × references.
- Run-time: `query_max_execution_time`, `query_max_run_time`, and `query_max_scan_physical_bytes` = estimate × 1.2 + 16 MiB (`hard_scan_cap`). Trino checks the scan limit periodically, so a query shorter than about a second can overshoot it, and connectors that report no physical input bytes (such as the `tpch` generator) are never capped by it.

### MySQL and MariaDB
- `EXPLAIN FORMAT=JSON <sql>`. MySQL reports `data_read_per_join` for each table access (bytes over the whole join); Stoplog sums them. MariaDB has no byte figure, so bytes = rows × loops × the table's `AVG_ROW_LENGTH`.
- Run-time: `max_execution_time` (MySQL, SELECT only) or `max_statement_time` (MariaDB). Note that MariaDB stops `BENCHMARK()` at the limit but reports success; the AST guard blocks `BENCHMARK` anyway.

## DuckDB (demo)
- `EXPLAIN (FORMAT JSON)`; for each scan, table rows × projected columns × 8 bytes, × `scale_factor`.
- USD uses `usd_per_tib` to simulate on-demand pricing. DuckDB itself is free.
