"""Snowflake adapter.

- Pre-flight estimate: ``EXPLAIN USING JSON`` (compile only, no warehouse credits).
  ``GlobalStats.bytesAssigned`` is the scan size after compile-time partition pruning,
  an upper bound on bytes read. Credits and USD are then a heuristic from warehouse
  size and a tunable scan throughput, so the estimate's tier is ``heuristic``.
- Execution: ``STATEMENT_TIMEOUT_IN_SECONDS`` and a JSON ``QUERY_TAG`` (agent, session,
  Sluice query id) are set on the session before every query.
- Routing: heavy queries run on a separate connection bound to the capped warehouse.
- Preflight: refuses admin roles and roles holding write grants (directly or through
  granted roles). There is no default role: ``role`` is required in the config.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from ..cost import CostEstimate, snowflake_usd
from .base import Adapter, AdapterError, PreflightError, QueryResult

ADMIN_ROLES = {"ACCOUNTADMIN", "SYSADMIN", "SECURITYADMIN", "USERADMIN", "ORGADMIN", "GLOBALORGADMIN"}
WRITE_PRIVILEGES = {
    "INSERT", "UPDATE", "DELETE", "TRUNCATE", "OWNERSHIP", "ALL", "ALL PRIVILEGES", "REFERENCES",
    "MANAGE GRANTS", "APPLY MASKING POLICY", "APPLY ROW ACCESS POLICY", "EXECUTE TASK",
    "MODIFY", "APPLYBUDGET",
}


def _is_write_privilege(priv: str) -> bool:
    p = priv.upper().strip()
    return p in WRITE_PRIVILEGES or p.startswith("CREATE ")


class SnowflakeAdapter(Adapter):
    dialect = "snowflake"
    name = "snowflake"
    supports_routing = True

    def __init__(self, conf, connect_fn: Callable[[str | None], Any]):
        """`connect_fn(warehouse)` returns a DB-API connection (injected for tests)."""
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.default_catalog = conf.database or ""
        self.default_db = conf.schema_ or ""

    @classmethod
    def connect(cls, conf) -> "SnowflakeAdapter":
        try:
            import snowflake.connector  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the Snowflake extra: pip install 'sluice-gateway[snowflake]'") from e

        def connect_fn(warehouse: str | None):
            kw = dict(account=conf.account, user=conf.user, role=conf.role, warehouse=warehouse or conf.warehouse,
                      database=conf.database, schema=conf.schema_, application="sluice")
            if conf.password:
                kw["password"] = conf.password
            if conf.private_key_file:
                kw["private_key_file"] = conf.private_key_file
            if conf.authenticator:
                kw["authenticator"] = conf.authenticator
            return snowflake.connector.connect(**{k: v for k, v in kw.items() if v is not None})

        return cls(conf, connect_fn)

    # ------------------------------------------------------------------
    def _conn(self, warehouse: str | None = None):
        key = (warehouse or self.conf.warehouse).upper()
        with self._guard:
            if key not in self._conns:
                self._conns[key] = self._connect_fn(None if key == self.conf.warehouse.upper() else key)
                self._locks[key] = threading.Lock()
            return self._conns[key], self._locks[key]

    def _query(self, sql: str, params: tuple | None = None, warehouse: str | None = None) -> tuple[list[str], list[tuple]]:
        conn, lock = self._conn(warehouse)
        with lock:
            cur = conn.cursor()
            try:
                cur.execute(sql, params) if params else cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                return cols, list(cur.fetchall())
            finally:
                cur.close()

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        role = (self.conf.role or "").upper()
        if not role:
            raise PreflightError("Snowflake role is required; Sluice never uses a default role.")
        try:
            _, rows = self._query("SELECT CURRENT_ROLE(), CURRENT_WAREHOUSE()")
        except Exception as e:
            raise PreflightError(f"could not verify the Snowflake session (fail-closed): {e}") from e
        current = str(rows[0][0] or "").upper() if rows else ""
        if current in ADMIN_ROLES or role in ADMIN_ROLES:
            raise PreflightError(f"refusing to serve with admin role {current or role}; create a least-privilege read-only role.")
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the role's write grants were not checked.")
            return warnings
        problems = self._write_grants(current or role)
        if problems:
            raise PreflightError(
                "role has write or admin grants (set allow_write_grants: true only if intended): " + "; ".join(problems[:10])
            )
        return warnings

    def _write_grants(self, role: str, seen: set[str] | None = None, depth: int = 0) -> list[str]:
        seen = seen if seen is not None else set()
        if role in seen or depth > 10:
            return []
        seen.add(role)
        try:
            cols, rows = self._query(f'SHOW GRANTS TO ROLE "{role.replace(chr(34), "")}"')
        except Exception as e:
            raise PreflightError(f"could not read grants for role {role} (fail-closed): {e}") from e
        idx = {c.lower(): i for i, c in enumerate(cols)}
        problems = []
        for r in rows:
            priv = str(r[idx.get("privilege", 1)])
            granted_on = str(r[idx.get("granted_on", 2)]).upper()
            name = str(r[idx.get("name", 3)])
            if granted_on == "ROLE" and priv.upper() == "USAGE":
                child = name.split(".")[-1].strip('"').upper()
                if child in ADMIN_ROLES:
                    problems.append(f"inherits admin role {child}")
                problems.extend(self._write_grants(child, seen, depth + 1))
            elif _is_write_privilege(priv):
                problems.append(f"{priv} on {granted_on} {name} (via {role})")
        return problems

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            _, rows = self._query("EXPLAIN USING JSON " + sql)
            plan = json.loads(rows[0][0]) if rows else None
        except Exception as e:
            return CostEstimate.failed("snowflake.explain", f"{type(e).__name__}: {str(e)[:300]}")
        if not isinstance(plan, dict) or "GlobalStats" not in plan:
            return CostEstimate.failed("snowflake.explain", "EXPLAIN returned no GlobalStats")
        gs = plan["GlobalStats"]
        try:
            nbytes = int(gs.get("bytesAssigned", 0))
            usd, details = snowflake_usd(
                nbytes,
                warehouse_size=self.conf.warehouse_size,
                credit_usd=self.conf.credit_usd,
                scan_bytes_per_second_per_credit=self.conf.scan_bytes_per_second_per_credit,
            )
        except (TypeError, ValueError) as e:
            return CostEstimate.failed("snowflake.explain", str(e))
        details.update(
            partitions_total=gs.get("partitionsTotal"),
            partitions_assigned=gs.get("partitionsAssigned"),
            bytes_accuracy="upper_bound",
            note="bytesAssigned is after compile-time pruning; credits are a heuristic from warehouse size.",
        )
        return CostEstimate(bytes=nbytes, usd=usd, accuracy="heuristic", source="snowflake.explain", details=details)

    def estimate_for_warehouse(self, nbytes: int, size: str) -> float:
        usd, _ = snowflake_usd(nbytes, warehouse_size=size, credit_usd=self.conf.credit_usd,
                               scan_bytes_per_second_per_credit=self.conf.scan_bytes_per_second_per_credit)
        return usd

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None) -> QueryResult:
        conn, lock = self._conn(warehouse)
        with lock:
            cur = conn.cursor()
            try:
                cur.execute("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = %s", (int(timeout_seconds),))
                cur.execute("ALTER SESSION SET QUERY_TAG = %s", (json.dumps({"app": "sluice", **(tags or {})})[:2000],))
                cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                rows = cur.fetchmany(max_rows + 1)
                qid = getattr(cur, "sfqid", None)
            except Exception as e:
                raise AdapterError(f"Snowflake error: {str(e)[:300]}") from e
            finally:
                cur.close()
        return QueryResult(
            columns=cols,
            rows=[[_jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=(warehouse or self.conf.warehouse),
            query_id=qid,
        )

    def list_tables(self) -> list[dict]:
        _, rows = self._query(
            "SELECT table_catalog, table_schema, table_name, row_count FROM information_schema.tables "
            "WHERE table_schema <> 'INFORMATION_SCHEMA' ORDER BY 1, 2, 3"
        )
        return [{"database": d, "schema": s, "name": t, "rows": n} for d, s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p.strip('"') for p in table.split(".")]
        name = parts[-1].upper()
        schema = (parts[-2] if len(parts) >= 2 else self.default_db).upper()
        _, rows = self._query(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (schema, name),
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
