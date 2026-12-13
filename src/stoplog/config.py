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


Connection = DuckDBConnection | SnowflakeConnection | BigQueryConnection | DatabricksConnection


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
    model = {"duckdb": DuckDBConnection, "snowflake": SnowflakeConnection, "bigquery": BigQueryConnection, "databricks": DatabricksConnection}.get(kind)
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
    raise ConfigError(f"unsupported connection {conn!r}")
