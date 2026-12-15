"""DuckDB adapter: zero-setup local demo and CI target.

Defence in depth beyond the AST guard: the database is opened read-only with external
(file/network) access disabled and the configuration locked, so even SQL that slipped
past the guard could not write or read local files.

Cost: DuckDB is free, so the estimate is a *simulation* of on-demand warehouse pricing
(bytes scanned × $/TiB) built from EXPLAIN (FORMAT JSON) and table statistics. Set
``scale_factor`` to make a small local table behave like a warehouse-sized one in
demos. The accuracy tier is always ``heuristic``.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, QueryResult

BYTES_PER_VALUE = 8  # heuristic width of one column value


class DuckDBAdapter(Adapter):
    dialect = "duckdb"
    name = "duckdb"
    supports_routing = False

    def __init__(self, path: str, *, usd_per_tib: float = 6.25, scale_factor: float = 1.0, read_only: bool = True):
        import duckdb

        if not Path(path).exists():
            raise AdapterError(f"DuckDB database {path} does not exist (run `stoplog demo` to create one)")
        self.path = path
        self.usd_per_tib = usd_per_tib
        self.scale_factor = scale_factor
        self._conn = duckdb.connect(
            path,
            read_only=read_only,
            config={"enable_external_access": False, "lock_configuration": True},
        )
        self._lock = threading.Lock()
        row = self._conn.execute("SELECT current_database(), current_schema()").fetchone()
        if row is None:
            raise AdapterError("DuckDB returned no current database")
        self.default_catalog, self.default_db = row[0], row[1]
        self._stats = {
            f"{d}.{s}.{t}".lower(): (int(rows or 0), int(cols or 0))
            for d, s, t, rows, cols in self._conn.execute(
                "SELECT database_name, schema_name, table_name, estimated_size, column_count FROM duckdb_tables()"
            ).fetchall()
        }

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            with self._lock:
                plan = json.loads(self._conn.cursor().execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchall()[0][1])
        except Exception as e:
            return CostEstimate.failed("duckdb.explain", f"{type(e).__name__}: {str(e).splitlines()[0][:300]}")

        scans: list[dict] = []

        def walk(node):
            if isinstance(node, list):
                for n in node:
                    walk(n)
                return
            info = node.get("extra_info") or {}
            if "SCAN" in node.get("name", "") and info.get("Table"):
                table = str(info["Table"]).lower()
                rows, ncols = self._stats.get(table, (int(info.get("Estimated Cardinality", 0) or 0), 1))
                proj = info.get("Projections") or []
                proj = [p for p in (proj if isinstance(proj, list) else str(proj).split("\n")) if p.strip()]
                width = max(1, len(proj) or ncols)
                scans.append({"table": table, "rows": rows, "columns": width, "bytes": rows * width * BYTES_PER_VALUE})
            for c in node.get("children", []):
                walk(c)

        walk(plan)
        nbytes = int(sum(s["bytes"] for s in scans) * self.scale_factor)
        return CostEstimate(
            bytes=nbytes,
            usd=bytes_to_usd(nbytes, self.usd_per_tib),
            accuracy="heuristic",
            source="duckdb.explain",
            details={
                "scans": scans,
                "scale_factor": self.scale_factor,
                "usd_per_tib": self.usd_per_tib,
                "note": "Simulated on-demand pricing; DuckDB itself is free.",
            },
        )

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("DuckDB adapter cannot route to another warehouse")
        cur = self._conn.cursor()
        box: dict = {}

        def run():
            try:
                cur.execute(sql)
                box["columns"] = [d[0] for d in cur.description or []]
                rows = cur.fetchmany(max_rows + 1)
                box["rows"] = rows
            except Exception as e:  # surfaced below
                box["error"] = e

        th = threading.Thread(target=run, daemon=True)
        th.start()
        th.join(timeout_seconds)
        if th.is_alive():
            cur.interrupt()
            th.join(5)
            raise AdapterError(f"statement timeout after {timeout_seconds}s")
        if "error" in box:
            raise AdapterError(str(box["error"]).splitlines()[0][:300])
        rows = box.get("rows", [])
        truncated = len(rows) > max_rows
        return QueryResult(
            columns=box.get("columns", []),
            rows=[[_jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=truncated,
        )

    def list_tables(self) -> list[dict]:
        rows = (
            self._conn.cursor()
            .execute(
                "SELECT database_name, schema_name, table_name, estimated_size FROM duckdb_tables() ORDER BY 1, 2, 3"
            )
            .fetchall()
        )
        return [{"database": d, "schema": s, "name": t, "rows": n} for d, s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = table.split(".")
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.default_db
        rows = (
            self._conn.cursor()
            .execute(
                "SELECT column_name, data_type FROM duckdb_columns() WHERE lower(schema_name)=lower(?) AND lower(table_name)=lower(?) ORDER BY column_index",
                [schema, name],
            )
            .fetchall()
        )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        self._conn.close()


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
