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

## DuckDB (demo)
- `EXPLAIN (FORMAT JSON)`; for each scan, table rows × projected columns × 8 bytes, × `scale_factor`.
- USD uses `usd_per_tib` to simulate on-demand pricing. DuckDB itself is free.
