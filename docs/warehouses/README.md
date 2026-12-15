# Warehouse setup guides

One page per warehouse: the exact statements for a read-only identity, the `connection:` block, what Stoplog enforces there, and how accurate its cost estimates are. Start with the [quickstart](../QUICKSTART.md) if Stoplog is not installed yet.

| Warehouse | Tested against | Estimate source | Estimate accuracy, in short |
|---|---|---|---|
| [Snowflake](snowflake.md) | live trial account, plus mocks | `EXPLAIN USING JSON` `bytesAssigned` + 1% | Never below bytes read on 21 of 21 live queries; credits are a model. Adaptive warehouses blocked while cost rules are on; generation 2 at ×1.35 by default. |
| [BigQuery](bigquery.md) | live sandbox project, plus mocks | dry run | Exact to the byte on plain tables; upper bound on clustered tables and views; billed bytes capped by BigQuery itself. |
| [Databricks](databricks.md) | live Free Edition workspace, plus mocks | `EXPLAIN COST` | Whole-table sizes: never low, but partition filters read 0.04% to 1.4% of the estimate. |
| [Postgres](postgres.md) | Postgres 17 in Docker | `EXPLAIN` cost × block size | Never low; 2.1x to 3.3x at the closest (cost includes CPU). |
| [ClickHouse](clickhouse.md) | ClickHouse 25.8 in Docker | `EXPLAIN ESTIMATE` | Never low; 1.0005x at the closest. Server-side row cap. |
| [Trino and Starburst](trino.md) | Trino 479 in Docker | `EXPLAIN (TYPE IO)` | Not yet measured (CI's `tpch` catalog reports no bytes read). Server-side scan cap. |
| [MySQL and MariaDB](mysql.md) | MySQL 8.4, MariaDB 11.8 in Docker | `EXPLAIN FORMAT=JSON` + table sizes | Every table read at full size + 10%; unique-key lookups exact. Never low on 12 probes. |
| [SQL Server](sqlserver.md) | SQL Server 2022 in Docker | `SHOWPLAN_XML` | Never low; 1.01x at the closest. Server-side cost limit. |
| [Oracle](oracle.md) | Oracle Database Free in Docker | `EXPLAIN PLAN` | Never low; 1.00x at the closest. |
| [StarRocks](starrocks.md) | StarRocks 3.5 in Docker | `EXPLAIN COSTS` | Whole-table: never low, 1.01x at the closest. The tighter bound for pruned scans is unverified. |
| [Dremio](dremio.md) | Dremio OSS 26 in Docker | `EXPLAIN PLAN` | Whole-table: never low, 1.015x at the closest. OSS has no access control. |
| [DuckDB](duckdb.md) | DuckDB in CI | `EXPLAIN` + table stats | Simulated pricing for the demo. |

"Never low" means the live suite runs each query and fails if the estimate is below what the engine's own counter says it read; "at the closest" is the smallest estimate-to-read ratio across those queries. Self-hosted engines do not bill per query, so their USD figure is a scan-price proxy (`usd_per_tib`); byte caps (`cost.approval_bytes`, `cost.max_bytes`) work everywhere. Full formulas: [`COST_ESTIMATES.md`](../COST_ESTIMATES.md).

## The same three steps everywhere

1. **Give Stoplog its own read-only identity**, using the statements on the warehouse's page, and give the agent no other credentials. Stoplog governs only the queries that go through it.
2. **Put the identity in `policies.yaml`** under `connection:`. Secrets are never read from YAML: write `password: env:NAME` and set the variable.
3. **Run `stoplog doctor --policy policies.yaml`.** It refuses an over-privileged identity before any agent connects, and prints what it found. If it refuses, the message names the grant to remove.

Managed versions (RDS, Aurora, Supabase, Neon, ClickHouse Cloud, Starburst Galaxy, PlanetScale, Azure SQL, Fabric, Synapse, Autonomous Database, CelerData, Dremio Cloud) use the same adapters but have not been tested. Each page says what its live tests ran on.
