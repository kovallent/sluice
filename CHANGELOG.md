# Changelog

All notable changes to Stoplog are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). Before 1.0, a minor version may change the policy schema; each release lists any migration it needs.

## [Unreleased]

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
