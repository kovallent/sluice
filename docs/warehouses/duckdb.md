# DuckDB

DuckDB ships with Stoplog and runs the local demo (`stoplog demo`). Tested in CI against real DuckDB. No identity to create: Stoplog opens the database file itself.

```bash
pip install "git+https://github.com/kovallent/stoplog"
```

## Connect Stoplog

```yaml
connection:
  type: duckdb
  path: data/analytics.duckdb
  usd_per_tib: 6.25                   # simulated on-demand price
  scale_factor: 1.0                   # multiply estimated bytes, to rehearse a bigger warehouse
```

`stoplog init` writes this block pointing at the demo database.

## What Stoplog enforces on DuckDB

- The AST guard, with DuckDB's file and network readers (`read_*`, `query()`, `getenv`, `ATTACH`, `PRAGMA`) blocked by default.
- The database is opened **read-only** with external access disabled and the configuration locked.
- A query that passes the timeout is interrupted.

## Cost estimates and accuracy

`EXPLAIN (FORMAT JSON)` plus table statistics: for each scan, table rows × projected columns × 8 bytes, × `scale_factor`. DuckDB is free, so the USD figure **simulates** on-demand pricing to let you try the cost rules, holds and budgets locally. Tier: `heuristic`. Do not read it as a real cost.
