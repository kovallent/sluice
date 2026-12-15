"""Cost estimates and the deterministic formulas that turn warehouse signals into USD.

Every estimate carries an accuracy tier so the agent, the approver and the audit log
know how far to trust it:

- ``exact``: the warehouse reports bytes that will be billed (BigQuery dry run).
- ``upper_bound``: a scan size after compile-time pruning, before runtime pruning
  (Snowflake EXPLAIN ``bytesAssigned``). Real cost is usually lower.
- ``heuristic``: a model with assumptions (DuckDB demo, Databricks EXPLAIN COST,
  Snowflake credits derived from bytes and warehouse size).

USD figures use the rates in the connection config, which should be the customer's
own contract rates. The defaults are public list prices, for illustration only.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Literal

Accuracy = Literal["exact", "upper_bound", "heuristic"]

TIB = 1024**4
GIB = 1024**3

#: Snowflake standard warehouse credits per hour by size (public documentation).
SNOWFLAKE_CREDITS_PER_HOUR = {
    "X-SMALL": 1,
    "XSMALL": 1,
    "SMALL": 2,
    "MEDIUM": 4,
    "LARGE": 8,
    "X-LARGE": 16,
    "XLARGE": 16,
    "2X-LARGE": 32,
    "XXLARGE": 32,
    "3X-LARGE": 64,
    "XXXLARGE": 64,
    "4X-LARGE": 128,
    "X4LARGE": 128,
    "5X-LARGE": 256,
    "X5LARGE": 256,
    "6X-LARGE": 512,
    "X6LARGE": 512,
}


@dataclass
class CostEstimate:
    bytes: int | None = None
    usd: float | None = None
    accuracy: Accuracy = "heuristic"
    source: str = ""  # e.g. "bigquery.dry_run", "snowflake.explain"
    details: dict = field(default_factory=dict)
    error: str | None = None
    statement_type: str | None = None  # as reported by the warehouse, when available

    @property
    def ok(self) -> bool:
        """A usable estimate: no error, at least one figure, and every figure a finite,
        non-negative number. A NaN, infinite or negative figure (a malformed plan or an
        adapter bug) compares as "not over" every cap, so it must never count."""
        if self.error is not None or (self.usd is None and self.bytes is None):
            return False
        return all(_sane(v) for v in (self.usd, self.bytes) if v is not None)

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, {}, "")}

    @classmethod
    def failed(cls, source: str, error: str) -> CostEstimate:
        return cls(source=source, error=error)


def _sane(v: object) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    return math.isfinite(v) and v >= 0


def bytes_to_usd(nbytes: int, usd_per_tib: float) -> float:
    """On-demand byte pricing (BigQuery-style)."""
    return round(nbytes / TIB * usd_per_tib, 6)


def snowflake_usd(
    nbytes: int,
    *,
    warehouse_size: str,
    credit_usd: float,
    scan_bytes_per_second_per_credit: float,
    min_seconds: float = 60.0,
) -> tuple[float, dict]:
    """Heuristic credit cost for a Snowflake query.

    seconds ≈ bytes / (throughput per credit-hour-rate × credits/hour); a larger
    warehouse scans faster but burns more credits per second, so credits are roughly
    size-independent for scan-bound queries. Snowflake bills a 60-second minimum when
    a warehouse resumes, which `min_seconds` models.
    """
    size = warehouse_size.upper().replace("_", "-")
    cph = SNOWFLAKE_CREDITS_PER_HOUR.get(size) or SNOWFLAKE_CREDITS_PER_HOUR.get(size.replace("-", ""))
    if cph is None:
        raise ValueError(f"unknown Snowflake warehouse size '{warehouse_size}'")
    seconds = max(min_seconds, nbytes / (scan_bytes_per_second_per_credit * cph))
    credits = cph * seconds / 3600.0
    return round(credits * credit_usd, 6), {
        "warehouse_size": size,
        "credits_per_hour": cph,
        "estimated_seconds": round(seconds, 1),
        "estimated_credits": round(credits, 6),
    }


def dbu_usd(
    nbytes: int,
    *,
    dbu_per_hour: float,
    dbu_usd: float,
    scan_bytes_per_second: float,
    min_seconds: float = 1.0,
) -> tuple[float, dict]:
    """Heuristic DBU cost for a Databricks SQL warehouse query."""
    seconds = max(min_seconds, nbytes / scan_bytes_per_second)
    dbus = dbu_per_hour * seconds / 3600.0
    return round(dbus * dbu_usd, 6), {"estimated_seconds": round(seconds, 1), "estimated_dbus": round(dbus, 6)}
