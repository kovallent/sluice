# Changelog

All notable changes to Stoplog are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). Before 1.0, a minor version may change the policy schema; each release lists any migration it needs.

## [Unreleased]

### Added
- Adapters for Postgres, ClickHouse, Trino and MySQL/MariaDB (`stoplog[postgres]`, `[clickhouse]`, `[trino]`, `[mysql]`, all in `[all]`). Each estimates from the engine's planner, runs queries in a database-level read-only mode, sets server-side timeouts (and a row or scan cap on ClickHouse and Trino), and refuses admin or write-capable identities at startup.
- Live tests against real Postgres 17, ClickHouse 25.8, Trino 479, MySQL 8.4 and MariaDB 11.8 in Docker (`tests/live/`, `STOPLOG_LIVE=1`), including an adapter conformance suite. CI starts the servers and runs them on every pull request.
- 75 dialect cases in the dangerous-SQL corpus (Postgres, ClickHouse, Trino, MySQL): attacks that must block and valid queries that must pass for each dialect.

### Security
- MySQL and MariaDB run the text inside `/*! ... */` (and `/*M! ... */`) comments, which sqlglot treats as comments, so a `UNION` hidden there passed the guard. Such comments and `/*+ ... */` optimizer hints (which can lift `max_execution_time`) are now blocked for the MySQL family; `/*+` hints are blocked for Postgres too (pg_hint_plan's `Set`).
- ClickHouse query-level `SETTINGS` (which could override Stoplog's limits) and `FORMAT` clauses are blocked.
- MySQL `@var := ...` assignments are blocked as session-state changes.
- New default blocked functions: Postgres `query_to_xml` and the other `*_to_xml` functions (they run a query given as a string, bypassing table rules), `pg_notify`, advisory locks, `nextval`/`setval` and admin functions; ClickHouse `sleepEachRow` and scalar `file()`; MySQL `GET_LOCK`/`RELEASE_LOCK` and `sys_exec`/`sys_eval`.

### Changed
- ClickHouse `FROM t FINAL` and `ARRAY JOIN` are now understood (they were blocked as unknown sources).

## [0.1.0a1] - unreleased

First pre-release, published to reserve the `stoplog` name on PyPI. It is an alpha: the cloud adapters (Snowflake, BigQuery, Databricks) are tested with mocks only, and Stoplog has not launched.

### Added
- Deterministic SQL guard built on sqlglot: full-tree inspection, read-only by default, fail closed on any parse or estimate error.
- One YAML policy for statements, tables, columns, functions, joins, required filters and LIMIT rewrites.
- Pre-flight cost estimates with an accuracy tier (BigQuery dry run, Snowflake `EXPLAIN USING JSON`, Databricks `EXPLAIN COST`), cost caps, approval holds, routing to a capped warehouse, and per-session and per-agent budgets.
- Governed MCP server over stdio and streamable HTTP (bearer token required off loopback).
- JSON audit record for every request, written before execution.
- Adapters: DuckDB, Snowflake, BigQuery, Databricks. CLI: `stoplog serve`, `demo`, `bench`, `doctor`, `approvals`.

[Unreleased]: https://github.com/kovallent/stoplog/compare/v0.1.0a1...HEAD
[0.1.0a1]: https://github.com/kovallent/stoplog/releases/tag/v0.1.0a1
