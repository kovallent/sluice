"""Snowflake adapter.

- Pre-flight estimate: ``EXPLAIN USING JSON`` (compile only, no warehouse credits).
  ``GlobalStats.bytesAssigned`` is the scan size after compile-time partition pruning,
  an upper bound on bytes read. Credits and USD are then a heuristic from warehouse
  size and a tunable scan throughput, so the estimate's tier is ``heuristic``.
- Execution: ``STATEMENT_TIMEOUT_IN_SECONDS`` and a JSON ``QUERY_TAG`` (agent, session,
  Stoplog query id) are set on the session before every query.
- Routing: heavy queries run on a separate connection bound to the capped warehouse.
- Preflight: refuses admin roles and roles holding write grants (directly, through
  granted account, database or application roles, or through PUBLIC, which every role
  inherits). There is no default role: ``role`` is required in the config.
- Secondary roles: since Snowflake's 2024_08 behavior change a new user's
  ``DEFAULT_SECONDARY_ROLES`` is ``('ALL')``, so every role granted to the user is
  active alongside the primary role, and a read-only primary role can still write.
  Every connection runs ``USE SECONDARY ROLES NONE`` and checks ``CURRENT_ROLE()`` and
  ``CURRENT_SECONDARY_ROLES()`` before it is used; if either check fails, nothing runs.
- Connections: one per thread and warehouse, so a slow query does not hold up
  estimates or schema calls from other requests, and the per-session timeout and
  query tag of one query cannot leak into another.
"""

from __future__ import annotations

import json
import math
import re
import threading
from typing import Any, Callable

from ..cost import CostEstimate, snowflake_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult

ADMIN_ROLES = {"ACCOUNTADMIN", "SYSADMIN", "SECURITYADMIN", "USERADMIN", "ORGADMIN", "GLOBALORGADMIN"}
WRITE_PRIVILEGES = {
    "INSERT", "UPDATE", "DELETE", "TRUNCATE", "OWNERSHIP", "ALL", "ALL PRIVILEGES", "REFERENCES",
    "MANAGE GRANTS", "APPLY MASKING POLICY", "APPLY ROW ACCESS POLICY", "EXECUTE TASK",
    "MODIFY", "APPLYBUDGET",
    "WRITE", "REBUILD", "EVOLVE SCHEMA", "ADD SEARCH OPTIMIZATION",
}
WRITE_PREFIXES = ("CREATE ", "APPLY ", "MANAGE ", "EXECUTE ", "IMPORT ", "ATTACH ", "OVERRIDE ")
#: Account features Snowflake grants to PUBLIC in every account (Snowsight artifact
#: sharing, agent tasks, data metric functions). They do not let a role change data,
#: so preflight reports them as warnings. Anything else unknown-but-write-like refuses.
FEATURE_PRIVILEGES = re.compile(r"^(EXECUTE AGENT TASK|EXECUTE DATA METRIC FUNCTION|MANAGE ACCESS ON [A-Z ]+ ARTIFACTS)$")
#: Grants of these kinds pass on every privilege of the named role.
ROLE_KINDS = {"ROLE": "ROLE", "DATABASE_ROLE": "DATABASE ROLE", "APPLICATION_ROLE": "APPLICATION ROLE"}


def _is_write_privilege(priv: str) -> bool:
    p = priv.upper().strip()
    return p in WRITE_PRIVILEGES or p.startswith(WRITE_PREFIXES)


def _quote_name(name: str) -> str:
    """Quote a possibly qualified role name part by part (DB.ROLE -> "DB"."ROLE")."""
    parts = [p.strip().strip('"').replace('"', "") for p in name.split(".")]
    return ".".join(f'"{p}"' for p in parts if p)


def _pruned_scan_bytes(assigned: int, p_assigned: int, p_total: int, factor: float) -> tuple[int, float]:
    """bytesAssigned, widened when compile-time pruning skipped partitions. Never more
    than the bytes of every partition (at the assigned partitions' average size)."""
    if assigned < 0 or p_assigned < 0 or p_total < 0:
        raise ValueError("negative EXPLAIN statistics")
    if p_total <= 0 or p_assigned >= p_total or assigned == 0:
        return assigned, 1.0
    if p_assigned == 0:
        return assigned, 1.0
    full = assigned * p_total / p_assigned
    widened = min(assigned * factor, full)
    return int(widened), round(widened / assigned, 4)


def _no_secondary_roles(value) -> bool:
    """CURRENT_SECONDARY_ROLES() returns JSON such as {"roles":"","value":""}."""
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and not str(data.get("roles", "x")).strip() and not str(data.get("value", "x")).strip()


class SnowflakeAdapter(Adapter):
    dialect = "snowflake"
    name = "snowflake"
    supports_routing = True

    def __init__(self, conf, connect_fn: Callable[[str | None], Any]):
        """`connect_fn(warehouse)` returns a DB-API connection (injected for tests)."""
        self.conf = conf
        self._connect_fn = connect_fn
        self._pools: dict[str, PerThread] = {}
        self._guard = threading.Lock()
        self.default_catalog = conf.database or ""
        self.default_db = conf.schema_ or ""

    @classmethod
    def connect(cls, conf) -> "SnowflakeAdapter":
        try:
            import snowflake.connector  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the Snowflake extra: pip install 'stoplog[snowflake]'") from e

        def connect_fn(warehouse: str | None):
            kw = dict(account=conf.account, user=conf.user, role=conf.role, warehouse=warehouse or conf.warehouse,
                      database=conf.database, schema=conf.schema_, application="stoplog")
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
        """This thread's connection to `warehouse`, opened and checked on first use."""
        key = (warehouse or self.conf.warehouse).upper()
        with self._guard:
            pool = self._pools.setdefault(key, PerThread())
        conn = pool.get()
        if conn is None:
            conn = self._connect_fn(None if key == self.conf.warehouse.upper() else key)
            try:
                self._lock_session(conn)
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            pool.set(conn)
        return conn

    def _lock_session(self, conn) -> None:
        """Turn secondary roles off and prove the session runs as the configured role
        alone. Raises AdapterError (fail-closed) if it cannot."""
        cur = conn.cursor()
        try:
            cur.execute("USE SECONDARY ROLES NONE")
            cur.execute("SELECT CURRENT_SECONDARY_ROLES(), CURRENT_ROLE()")
            rows = cur.fetchall()
        except Exception as e:
            raise AdapterError(f"could not turn off Snowflake secondary roles (fail-closed): {str(e)[:300]}") from e
        finally:
            cur.close()
        if not rows:
            raise AdapterError("could not read the Snowflake session's roles (fail-closed)")
        secondary, current = rows[0][0], str(rows[0][1] or "").upper()
        if not _no_secondary_roles(secondary):
            raise AdapterError(f"Snowflake secondary roles are still active ({secondary}); refusing to run (fail-closed)")
        if current != self.conf.role.upper().strip('"'):
            raise AdapterError(f"Snowflake session runs as role {current or '(none)'}, not {self.conf.role} (fail-closed)")

    def _query(self, sql: str, params: tuple | None = None, warehouse: str | None = None) -> tuple[list[str], list[tuple]]:
        conn = self._conn(warehouse)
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
        role = (self.conf.role or "").upper().strip('"')
        if not role:
            raise PreflightError("Snowflake role is required; Stoplog never uses a default role.")
        if role in ADMIN_ROLES:
            raise PreflightError(f"refusing to serve with admin role {role}; create a least-privilege read-only role.")
        try:
            _, rows = self._query("SELECT CURRENT_ROLE(), CURRENT_WAREHOUSE()")
        except Exception as e:
            raise PreflightError(f"could not verify the Snowflake session (fail-closed): {e}") from e
        current = str(rows[0][0] or "").upper() if rows else ""
        if current in ADMIN_ROLES:
            raise PreflightError(f"refusing to serve with admin role {current}; create a least-privilege read-only role.")
        warnings.extend(self._warehouse_type_warnings())
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the role's write grants were not checked.")
            return warnings
        seen: set[str] = set()
        features: list[str] = []
        problems = self._write_grants("ROLE", current or role, seen, features=features)
        # Every role inherits PUBLIC, and SHOW GRANTS TO ROLE does not list it.
        problems += self._write_grants("ROLE", "PUBLIC", seen, features=features)
        if problems:
            hint = ""
            if any("PUBLIC" in p or "LEARNING" in p for p in problems):
                hint = (" Every role inherits PUBLIC: revoke the grant from PUBLIC (on trial accounts, "
                        "REVOKE ROLE SNOWFLAKE_LEARNING_ROLE FROM ROLE PUBLIC).")
            raise PreflightError(
                "role has write or admin grants (set allow_write_grants: true only if intended): "
                + "; ".join(problems[:10]) + (f" (and {len(problems) - 10} more)" if len(problems) > 10 else "") + "." + hint
            )
        if features:
            warnings.append("account feature privileges (not data writes): " + "; ".join(sorted(set(features))[:10]))
        return warnings

    def _warehouse_type_warnings(self) -> list[str]:
        """The credit estimate models a standard, sized warehouse. Adaptive warehouses
        (the default in newer accounts) have no size and bill per query."""
        out = []
        for wh in {self.conf.warehouse.upper()}:
            try:
                cols, rows = self._query("SHOW WAREHOUSES LIKE %s", (wh.strip('"'),))
            except Exception as e:
                out.append(f"could not read the type of warehouse {wh}: {str(e)[:200]}")
                continue
            idx = {c.lower(): i for i, c in enumerate(cols)}
            for r in rows:
                kind = str(r[idx["type"]]).upper() if "type" in idx else ""
                if kind and kind != "STANDARD":
                    out.append(f"warehouse {wh} is {kind}: Stoplog's credit estimate assumes a STANDARD warehouse of "
                               f"size {self.conf.warehouse_size}, so USD estimates and cost rules may not match billing.")
        return out

    def _write_grants(self, kind: str, role: str, seen: set[str], depth: int = 0, features: list[str] | None = None) -> list[str]:
        key = f"{kind}:{role.upper()}"
        if key in seen or depth > 10:
            return []
        seen.add(key)
        try:
            cols, rows = self._query(f"SHOW GRANTS TO {kind} {_quote_name(role)}")
        except Exception as e:
            raise PreflightError(f"could not read grants for {kind.lower()} {role} (fail-closed): {e}") from e
        idx = {c.lower(): i for i, c in enumerate(cols)}
        problems = []
        for r in rows:
            priv = str(r[idx.get("privilege", 1)])
            granted_on = str(r[idx.get("granted_on", 2)]).upper()
            name = str(r[idx.get("name", 3)])
            if granted_on in ROLE_KINDS and priv.upper() == "USAGE":
                child = name.strip().upper() if granted_on != "ROLE" else name.split(".")[-1].strip('"').upper()
                if granted_on == "ROLE" and child in ADMIN_ROLES:
                    problems.append(f"inherits admin role {child}")
                problems.extend(self._write_grants(ROLE_KINDS[granted_on], child, seen, depth + 1, features))
            elif FEATURE_PRIVILEGES.match(priv.upper().strip()):
                if features is not None:
                    features.append(f"{priv} (via {role})")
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
            assigned = int(gs.get("bytesAssigned", 0))
            p_total = int(gs.get("partitionsTotal") or 0)
            p_assigned = int(gs.get("partitionsAssigned") or 0)
            nbytes, factor = _pruned_scan_bytes(assigned, p_assigned, p_total, self.conf.pruned_scan_factor)
            nbytes = math.ceil(nbytes * self.conf.scan_overhead_factor)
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
            bytes_assigned=assigned,
            pruned_scan_factor=factor,
            scan_overhead_factor=self.conf.scan_overhead_factor,
            bytes_accuracy="planner_estimate",
            note=("bytes = bytesAssigned (micro-partitions left after compile-time pruning, all columns) times "
                  "scan_overhead_factor (and pruned_scan_factor, default 1, when pruning skipped partitions); live, "
                  "every TableScan read only assigned partitions and at most 0.22% over bytesAssigned. "
                  "Credits are a heuristic from warehouse size."),
        )
        return CostEstimate(bytes=nbytes, usd=usd, accuracy="heuristic", source="snowflake.explain", details=details)

    def estimate_for_warehouse(self, nbytes: int, size: str) -> float:
        usd, _ = snowflake_usd(nbytes, warehouse_size=size, credit_usd=self.conf.credit_usd,
                               scan_bytes_per_second_per_credit=self.conf.scan_bytes_per_second_per_credit)
        return usd

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None) -> QueryResult:
        try:
            conn = self._conn(warehouse)
        except AdapterError:
            raise
        except Exception as e:
            raise AdapterError(f"Snowflake connection failed: {str(e)[:300]}") from e
        cur = conn.cursor()
        try:
            cur.execute("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = %s", (int(timeout_seconds),))
            cur.execute("ALTER SESSION SET QUERY_TAG = %s", (json.dumps({"app": "stoplog", **(tags or {})})[:2000],))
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
        with self._guard:
            pools = list(self._pools.values())
        for pool in pools:
            pool.close_all()


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
