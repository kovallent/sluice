"""Adapter interface. An adapter knows how to estimate, execute and describe for one
warehouse. It never decides policy; the engine does."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..cost import CostEstimate


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool = False
    #: Actual cost, when the warehouse reports it (e.g. BigQuery bytes billed).
    actual_bytes: int | None = None
    actual_usd: float | None = None
    warehouse: str | None = None
    query_id: str | None = None
    details: dict = field(default_factory=dict)


class PreflightError(RuntimeError):
    """The connection is unsafe to serve (for example an admin role). Refuse to start."""


class AdapterError(RuntimeError):
    pass


class Adapter(ABC):
    #: sqlglot dialect name
    dialect: str = ""
    name: str = ""
    #: Whether execute(warehouse=...) can run on a different, capped warehouse.
    supports_routing: bool = False

    default_catalog: str = ""
    default_db: str = ""

    def preflight(self) -> list[str]:
        """Check the connection is safe to serve. Return warnings; raise PreflightError
        to refuse. Default: nothing to check."""
        return []

    @abstractmethod
    def estimate(self, sql: str) -> CostEstimate:
        """Pre-flight cost estimate. Must not execute the query. Errors go into
        CostEstimate.error, never raise."""

    @abstractmethod
    def execute(
        self,
        sql: str,
        *,
        timeout_seconds: int,
        max_rows: int,
        warehouse: str | None = None,
        tags: dict | None = None,
        max_bytes_billed: int | None = None,
    ) -> QueryResult:
        """Run an already-approved query. `max_bytes_billed` is a hard backstop for
        warehouses that support one (BigQuery)."""

    @abstractmethod
    def list_tables(self) -> list[dict]:
        ...

    @abstractmethod
    def describe_table(self, table: str) -> list[dict]:
        ...

    def close(self) -> None:  # pragma: no cover - optional
        pass
