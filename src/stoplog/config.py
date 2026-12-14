"""Connection config (the `connection:` block of the policy file) and adapter factory.

Secrets are never read from the YAML file itself: values written as ``env:NAME`` are
read from the environment, so the policy file can be committed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .adapters.base import Adapter


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DuckDBConnection(_Strict):
    type: Literal["duckdb"]
    path: str = ".stoplog/demo.duckdb"
    usd_per_tib: float = 6.25
    scale_factor: float = 1.0


class SnowflakeConnection(_Strict):
    type: Literal["snowflake"]
    account: str
    user: str
    #: Required, no default: Stoplog never falls back to a default (often admin) role.
    role: str
    warehouse: str
    database: str | None = None
    schema_: str | None = Field(default=None, alias="schema")
    password: str | None = None  # use env:SNOWFLAKE_PASSWORD
    private_key_file: str | None = None
    authenticator: str | None = None
    #: Size of `warehouse`, used for the credit heuristic (X-SMALL ... 6X-LARGE).
    warehouse_size: str = "X-SMALL"
    #: Size of the routing warehouse, if different.
    routing_warehouse_size: str = "X-SMALL"
    credit_usd: float = 3.0  # set to your contract's $/credit
    #: Heuristic scan throughput, bytes per second per credit/hour. Tune from QUERY_HISTORY.
    scan_bytes_per_second_per_credit: float = 200 * 1024**2
    allow_write_grants: bool = False


class BigQueryConnection(_Strict):
    type: Literal["bigquery"]
    project: str
    location: str | None = None
    default_dataset: str | None = None
    credentials_file: str | None = None
    usd_per_tib: float = 6.25  # on-demand list price; set to your rate


class DatabricksConnection(_Strict):
    type: Literal["databricks"]
    server_hostname: str
    http_path: str
    access_token: str  # use env:DATABRICKS_TOKEN
    catalog: str | None = None
    schema_: str | None = Field(default=None, alias="schema")
    #: http_path of the capped warehouse used for routed queries.
    routing_http_path: str | None = None
    dbu_per_hour: float = 12.0  # e.g. Small serverless SQL warehouse; set to yours
    dbu_usd: float = 0.70
    scan_bytes_per_second: float = 500 * 1024**2
    allow_admin: bool = False


class PostgresConnection(_Strict):
    type: Literal["postgres"]
    host: str = "localhost"
    port: int = 5432
    dbname: str
    user: str
    password: str | None = None  # use env:PGPASSWORD
    #: Schema used for unqualified names (and search_path), default "public".
    schema_: str | None = Field(default=None, alias="schema")
    sslmode: str | None = None  # disable | prefer | require | verify-ca | verify-full
    connect_timeout: int = Field(default=10, ge=1)
    lock_timeout_ms: int = Field(default=5000, ge=1)
    metadata_timeout_seconds: int = Field(default=30, ge=1)
    #: Run every query in a READ ONLY transaction. Turn off only if the policy allowlists writes.
    read_only: bool = True
    #: Postgres does not bill per query. This $/TiB turns planner page-equivalents into a
    #: USD proxy so the same cost rules apply on every warehouse.
    usd_per_tib: float = 6.25
    allow_write_grants: bool = False


class ClickHouseConnection(_Strict):
    type: Literal["clickhouse"]
    host: str = "localhost"
    port: int = 8123
    username: str
    password: str | None = None  # use env:CLICKHOUSE_PASSWORD
    database: str = "default"
    secure: bool = False
    #: Send readonly=1 with every query. Turn off only if the policy allowlists writes.
    read_only: bool = True
    #: Set max_rows_to_read from the estimate, so the server stops a query that reads
    #: far more than EXPLAIN ESTIMATE predicted.
    hard_row_cap: bool = True
    usd_per_tib: float = 6.25  # scan-price proxy; set to your rate
    allow_write_grants: bool = False


class TrinoConnection(_Strict):
    type: Literal["trino"]
    host: str = "localhost"
    port: int = 8080
    user: str
    catalog: str
    schema_: str | None = Field(default=None, alias="schema")
    http_scheme: Literal["http", "https"] = "http"
    password: str | None = None  # basic auth (needs https); use env:TRINO_PASSWORD
    verify: bool = True
    #: Run every query in a READ ONLY transaction. Turn off only if the policy allowlists writes.
    read_only: bool = True
    #: Set query_max_scan_physical_bytes from the estimate as a server-side backstop.
    hard_scan_cap: bool = True
    usd_per_tib: float = 5.0  # scan-price proxy; set to your rate
    allow_write_grants: bool = False
    #: How many tables per catalog the startup write-access probe checks.
    preflight_max_tables: int = Field(default=20, ge=1)


class MySQLConnection(_Strict):
    """MySQL 8.0+ and MariaDB 10.6+ (detected from the server version)."""

    type: Literal["mysql"]
    host: str = "localhost"
    port: int = 3306
    user: str
    password: str | None = None  # use env:MYSQL_PASSWORD
    database: str
    ssl_ca: str | None = None
    connect_timeout: int = Field(default=10, ge=1)
    #: Run every query in a READ ONLY transaction. Turn off only if the policy allowlists writes.
    read_only: bool = True
    usd_per_tib: float = 6.25  # scan-price proxy; set to your rate
    allow_write_grants: bool = False


Connection = (
    DuckDBConnection | SnowflakeConnection | BigQueryConnection | DatabricksConnection
    | PostgresConnection | ClickHouseConnection | TrinoConnection | MySQLConnection
)

#: connection `type` -> config model
CONNECTION_TYPES: dict[str, type[_Strict]] = {
    "duckdb": DuckDBConnection,
    "snowflake": SnowflakeConnection,
    "bigquery": BigQueryConnection,
    "databricks": DatabricksConnection,
    "postgres": PostgresConnection,
    "clickhouse": ClickHouseConnection,
    "trino": TrinoConnection,
    "mysql": MySQLConnection,
}


class ConfigError(ValueError):
    pass


def _resolve_env(value):
    if isinstance(value, str) and value.startswith("env:"):
        name = value[4:]
        if name not in os.environ:
            raise ConfigError(f"environment variable {name} is not set")
        return os.environ[name]
    if isinstance(value, dict):
        return {k: _resolve_env(v) for k, v in value.items()}
    return value


def load_connection(path: str | Path | None, override: dict | None = None) -> Connection:
    raw: dict = {}
    if path is not None:
        data = yaml.safe_load(Path(path).read_text()) or {}
        raw = data.get("connection") or {}
    if override:
        raw = {**raw, **override}
    if not raw:
        raw = {"type": "duckdb"}
    raw = _resolve_env(raw)
    kind = raw.get("type")
    model = CONNECTION_TYPES.get(kind)
    if model is None:
        raise ConfigError(f"unknown connection type {kind!r}")
    try:
        return model.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"invalid connection config:\n{e}") from e


def build_adapter(conn: Connection) -> Adapter:
    if isinstance(conn, DuckDBConnection):
        from .adapters.duckdb import DuckDBAdapter

        return DuckDBAdapter(conn.path, usd_per_tib=conn.usd_per_tib, scale_factor=conn.scale_factor)
    if isinstance(conn, SnowflakeConnection):
        from .adapters.snowflake import SnowflakeAdapter

        return SnowflakeAdapter.connect(conn)
    if isinstance(conn, BigQueryConnection):
        from .adapters.bigquery import BigQueryAdapter

        return BigQueryAdapter.connect(conn)
    if isinstance(conn, DatabricksConnection):
        from .adapters.databricks import DatabricksAdapter

        return DatabricksAdapter.connect(conn)
    if isinstance(conn, PostgresConnection):
        from .adapters.postgres import PostgresAdapter

        return PostgresAdapter.connect(conn)
    if isinstance(conn, ClickHouseConnection):
        from .adapters.clickhouse import ClickHouseAdapter

        return ClickHouseAdapter.connect(conn)
    if isinstance(conn, TrinoConnection):
        from .adapters.trino import TrinoAdapter

        return TrinoAdapter.connect(conn)
    if isinstance(conn, MySQLConnection):
        from .adapters.mysql import MySQLAdapter

        return MySQLAdapter.connect(conn)
    raise ConfigError(f"unsupported connection {conn!r}")
