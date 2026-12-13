"""Databricks SQL warehouse adapter.

- Pre-flight estimate: ``EXPLAIN COST`` returns the optimized plan with
  ``Statistics(sizeInBytes=...)`` per node. Sluice sums the leaf relation sizes and
  converts to DBUs with a throughput heuristic, so the tier is ``heuristic``. Spark
  reports ~8 EiB when it has no statistics; that is treated as "no estimate" and
  blocked when cost rules are on (fail-closed). Run ``ANALYZE TABLE ... COMPUTE
  STATISTICS`` on large tables to get usable estimates.
- Execution: ``SET STATEMENT_TIMEOUT`` per query.
- Routing: heavy queries run on ``routing_http_path`` (a capped warehouse).
- Preflight: refuses workspace admins (``is_member('admins')``) unless ``allow_admin``.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable

from ..cost import CostEstimate, dbu_usd
from .base import Adapter, AdapterError, PreflightError, QueryResult

_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4, "PiB": 1024**5, "EiB": 1024**6}
_SIZE = re.compile(r"sizeInBytes=([0-9.]+)\s*(B|KiB|MiB|GiB|TiB|PiB|EiB)?")
UNKNOWN_STATS_BYTES = 1024**6  # Spark's "no stats" default is Long.MaxValue ≈ 8 EiB


def parse_explain_cost(plan: str) -> tuple[int | None, list[int]]:
    """Return (total leaf bytes, per-leaf sizes) from EXPLAIN COST text, or (None, [])."""
    section = plan
    m = re.search(r"== Optimized Logical Plan ==(.*?)(== Physical Plan ==|$)", plan, re.S)
    if m:
        section = m.group(1)
    leaves: list[int] = []
    for line in section.splitlines():
        if not re.search(r"\b(Relation|FileScan|Scan|LocalRelation|HiveTableRelation)\b", line):
            continue
        sm = _SIZE.search(line)
        if sm:
            leaves.append(int(float(sm.group(1)) * _UNITS[sm.group(2) or "B"]))
    if not leaves:
        sizes = [int(float(a) * _UNITS[b or "B"]) for a, b in _SIZE.findall(section)]
        if not sizes:
            return None, []
        leaves = [max(sizes)]
    return sum(leaves), leaves


class DatabricksAdapter(Adapter):
    dialect = "databricks"
    name = "databricks"
    supports_routing = True

    def __init__(self, conf, connect_fn: Callable[[str], Any]):
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.default_catalog = conf.catalog or ""
        self.default_db = conf.schema_ or ""

    @classmethod
    def connect(cls, conf) -> "DatabricksAdapter":
        try:
            from databricks import sql as dbsql  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the Databricks extra: pip install 'sluice-gateway[databricks]'") from e

        def connect_fn(http_path: str):
            kw = dict(server_hostname=conf.server_hostname, http_path=http_path, access_token=conf.access_token,
                      catalog=conf.catalog, schema=conf.schema_, user_agent_entry="sluice")
            return dbsql.connect(**{k: v for k, v in kw.items() if v is not None})

        return cls(conf, connect_fn)

    def _conn(self, warehouse: str | None):
        path = self.conf.http_path
        if warehouse:
            if not self.conf.routing_http_path:
                raise AdapterError("routing requested but routing_http_path is not configured")
            path = self.conf.routing_http_path
        with self._guard:
            if path not in self._conns:
                self._conns[path] = self._connect_fn(path)
                self._locks[path] = threading.Lock()
            return self._conns[path], self._locks[path]

    def _query(self, sql: str, params: dict | None = None, warehouse: str | None = None):
        conn, lock = self._conn(warehouse)
        with lock:
            cur = conn.cursor()
            try:
                cur.execute(sql, params) if params else cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                return cols, list(cur.fetchall())
            finally:
                cur.close()

    def preflight(self) -> list[str]:
        try:
            _, rows = self._query("SELECT current_user(), is_member('admins')")
        except Exception as e:
            raise PreflightError(f"could not verify the Databricks identity (fail-closed): {e}") from e
        user, is_admin = (rows[0][0], bool(rows[0][1])) if rows else ("?", True)
        if is_admin and not self.conf.allow_admin:
            raise PreflightError(f"refusing to serve as workspace admin {user}; use a service principal with SELECT-only grants.")
        return ["allow_admin is on: serving as a workspace admin."] if is_admin else []

    def estimate(self, sql: str) -> CostEstimate:
        try:
            _, rows = self._query("EXPLAIN COST " + sql)
            plan = "\n".join(str(r[0]) for r in rows)
        except Exception as e:
            return CostEstimate.failed("databricks.explain_cost", f"{type(e).__name__}: {str(e)[:300]}")
        if "Error occurred during query planning" in plan or "AnalysisException" in plan:
            return CostEstimate.failed("databricks.explain_cost", plan.strip().splitlines()[-1][:300])
        total, leaves = parse_explain_cost(plan)
        if total is None:
            return CostEstimate.failed("databricks.explain_cost", "EXPLAIN COST returned no size statistics")
        if any(b >= UNKNOWN_STATS_BYTES for b in leaves):
            return CostEstimate.failed("databricks.explain_cost", "table statistics are missing (Spark reported ~8 EiB); run ANALYZE TABLE ... COMPUTE STATISTICS")
        usd, details = dbu_usd(total, dbu_per_hour=self.conf.dbu_per_hour, dbu_usd=self.conf.dbu_usd,
                               scan_bytes_per_second=self.conf.scan_bytes_per_second)
        details.update(leaf_bytes=leaves, note="Heuristic from EXPLAIN COST sizeInBytes and an assumed scan throughput.")
        return CostEstimate(bytes=total, usd=usd, accuracy="heuristic", source="databricks.explain_cost", details=details)

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None) -> QueryResult:
        conn, lock = self._conn(warehouse)
        with lock:
            cur = conn.cursor()
            try:
                cur.execute(f"SET STATEMENT_TIMEOUT = {int(timeout_seconds)}")
                cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                rows = cur.fetchmany(max_rows + 1)
                qid = getattr(cur, "query_id", None)
            except Exception as e:
                raise AdapterError(f"Databricks error: {str(e)[:300]}") from e
            finally:
                cur.close()
        return QueryResult(
            columns=cols,
            rows=[[_jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=warehouse or self.conf.http_path,
            query_id=qid,
        )

    def list_tables(self) -> list[dict]:
        prefix = f"`{self.conf.catalog}`." if self.conf.catalog else ""
        _, rows = self._query(
            f"SELECT table_catalog, table_schema, table_name FROM {prefix}information_schema.tables "
            "WHERE table_schema <> 'information_schema' ORDER BY 1, 2, 3"
        )
        return [{"database": c, "schema": s, "name": t} for c, s, t in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p.strip("`") for p in table.split(".")]
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.default_db
        prefix = f"`{self.conf.catalog}`." if self.conf.catalog else ""
        _, rows = self._query(
            f"SELECT column_name, data_type FROM {prefix}information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :name ORDER BY ordinal_position",
            {"schema": schema, "name": name},
        )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        for c in self._conns.values():
            try:
                c.close()
            except Exception:
                pass


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
