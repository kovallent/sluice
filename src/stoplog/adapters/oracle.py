"""Oracle adapter (python-oracledb in thin mode: no Oracle client install). Tested
against Oracle Database Free (23ai/26ai) in Docker; Autonomous Database and older
releases are untested.

- Pre-flight estimate: ``EXPLAIN PLAN`` (plans only; rows go to the session's private
  PLAN_TABLE and are rolled back). A full scan reads the table's or index's blocks from
  the optimizer statistics; any other access is counted from its ``IO_COST`` (in
  single-block reads). The total is at least the plan's root ``IO_COST``, which counts
  repeated inner scans of nested loops. Block size defaults to 8 KiB (``block_size``).
  It is an optimizer guess, so the tier is ``heuristic``; Oracle does not bill per
  query, so USD is a scan-price proxy.
- Read-only at three layers besides the AST guard: the plan's root must be
  ``SELECT STATEMENT`` with no ``SEQUENCE`` step (``EXPLAIN PLAN`` also plans DDL, so a
  ``CREATE`` is caught here; Oracle's read-only transaction does not stop DDL, which
  commits first); the query runs in ``SET TRANSACTION READ ONLY``, which refuses
  INSERT/UPDATE/DELETE/MERGE and row locks; and the transaction is rolled back.
- Run-time backstop: the driver's ``call_timeout``. When it fires, the driver breaks
  the call and the server stops the query (ORA-01013); the session stays usable.
- One statement per call: the driver sends one statement; an anonymous PL/SQL block
  plans as nothing and is refused.
- Preflight: refuses any system privilege beyond CREATE SESSION and the read-only
  ANY privileges, any enabled role that carries more (DBA and friends), owning tables,
  sequences or PL/SQL, and any object privilege other than SELECT/READ on a table or
  view (EXECUTE on a non-Oracle function could write through an autonomous
  transaction; SELECT on a sequence allows NEXTVAL).
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from typing import Any

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult, jsonable

SAFE_SYSTEM_PRIVILEGES = {"CREATE SESSION", "READ ANY TABLE", "SELECT ANY TABLE", "SELECT ANY DICTIONARY"}
READ_OBJECT_PRIVILEGES = {"SELECT", "READ"}
READ_OBJECT_TYPES = {"TABLE", "VIEW", "MATERIALIZED VIEW"}
OWNED_TYPES = (
    "TABLE",
    "SEQUENCE",
    "PROCEDURE",
    "FUNCTION",
    "PACKAGE",
    "TRIGGER",
    "TYPE",
    "VIEW",
    "SYNONYM",
    "JAVA CLASS",
)
FULL_SCANS = {
    ("TABLE ACCESS", "FULL"),
    ("INDEX", "FAST FULL SCAN"),
    ("INDEX", "FULL SCAN"),
    ("MAT_VIEW ACCESS", "FULL"),
    ("TABLE ACCESS", "STORAGE FULL"),
    ("INDEX", "STORAGE FAST FULL SCAN"),
}


class OracleAdapter(Adapter):
    dialect = "oracle"
    name = "oracle"
    supports_routing = False

    def __init__(self, conf, connect_fn: Callable[[], Any]):
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns = PerThread()
        self._lock = threading.Lock()
        self.default_catalog = ""
        self.default_db = (conf.schema_ or conf.user).upper()

    @classmethod
    def connect(cls, conf) -> OracleAdapter:
        try:
            import oracledb  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the Oracle extra: pip install 'stoplog[oracle]'") from e

        def connect_fn():
            params = oracledb.ConnectParams(
                host=conf.host,
                port=conf.port,
                service_name=conf.service_name,
                tcp_connect_timeout=conf.connect_timeout,
                protocol="tcps" if conf.tcps else "tcp",
            )
            conn = oracledb.connect(user=conf.user, password=conf.password, params=params)
            conn.autocommit = False
            conn.module = "stoplog"
            if conf.schema_:
                cur = conn.cursor()
                cur.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{conf.schema_.upper().replace(chr(34), "")}"')
                cur.close()
            return conn

        return cls(conf, connect_fn)

    # ------------------------------------------------------------------
    def _conn(self):
        conn = self._conns.get()
        if conn is None or not conn.is_healthy():
            conn = self._connect_fn()
            self._conns.set(conn)
        return conn

    def _drop(self) -> None:
        conn = self._conns.get()
        self._conns.set(None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _query(self, sql: str, params: dict | None = None) -> tuple[list[str], list[tuple]]:
        conn = self._conn()
        conn.call_timeout = int(self.conf.metadata_timeout_seconds * 1000)
        cur = conn.cursor()
        try:
            cur.execute(sql, params or {})
            cols = [d[0] for d in (cur.description or [])]
            return cols, list(cur.fetchall()) if cur.description else []
        finally:
            cur.close()
            try:
                conn.rollback()
            except Exception:
                self._drop()

    def _plan(self, sql: str) -> list[dict]:
        """EXPLAIN PLAN rows for `sql`. Nothing is executed; the rows are rolled back."""
        sid = "stoplog-" + uuid.uuid4().hex[:20]
        conn = self._conn()
        conn.call_timeout = int(self.conf.metadata_timeout_seconds * 1000)
        cur = conn.cursor()
        try:
            cur.execute(f"EXPLAIN PLAN SET STATEMENT_ID = '{sid}' FOR {sql}")
            cur.execute(
                "SELECT id, parent_id, operation, options, object_owner, object_name, object_type, cardinality, bytes, cost, io_cost "
                "FROM plan_table WHERE statement_id = :sid ORDER BY id",
                {"sid": sid},
            )
            keys = (
                "id",
                "parent_id",
                "operation",
                "options",
                "owner",
                "object",
                "object_type",
                "rows",
                "bytes",
                "cost",
                "io_cost",
            )
            return [dict(zip(keys, r)) for r in cur.fetchall()]
        finally:
            cur.close()
            try:
                conn.rollback()
            except Exception:
                self._drop()

    @staticmethod
    def _plan_statement(rows: list[dict]) -> str:
        if not rows or rows[0]["id"] != 0:
            return "UNKNOWN"
        op = str(rows[0]["operation"] or "").upper()
        return op[: -len(" STATEMENT")] if op.endswith(" STATEMENT") else op

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        try:
            _, who = self._query("SELECT USER FROM dual")
            _, privs = self._query("SELECT privilege FROM session_privs")
            _, roles = self._query("SELECT role FROM session_roles")
        except Exception as e:
            raise PreflightError(f"could not verify the Oracle user (fail-closed): {e}") from e
        user = who[0][0]
        role_names = sorted(str(r[0]).upper() for r in roles)
        if user in ("SYS", "SYSTEM") or "DBA" in role_names:
            raise PreflightError(
                f"refusing to serve as {user}: an administrator. Create a user with CREATE SESSION and SELECT grants only."
            )
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the user's privileges were not checked.")
        else:
            problems = [
                f"system privilege {p}" for p in sorted({str(r[0]).upper() for r in privs} - SAFE_SYSTEM_PRIVILEGES)
            ]
            try:
                _, owned = self._query(
                    "SELECT object_type, count(*) FROM user_objects WHERE object_type IN ("
                    + ", ".join(f"'{t}'" for t in OWNED_TYPES)
                    + ") GROUP BY object_type ORDER BY 1"
                )
                _, objs = self._query(
                    "SELECT p.privilege, p.table_schema, p.table_name, p.type FROM all_tab_privs p "
                    "WHERE (p.grantee = USER OR p.grantee IN (SELECT role FROM session_roles)) "
                    "AND NOT (p.privilege IN ('SELECT', 'READ') AND p.type IN ('TABLE', 'VIEW', 'MATERIALIZED VIEW')) "
                    "AND p.table_schema NOT IN (SELECT username FROM all_users WHERE oracle_maintained = 'Y') "
                    "ORDER BY 2, 3, 1 FETCH FIRST 20 ROWS ONLY"
                )
            except Exception as e:
                raise PreflightError(f"could not read the user's grants (fail-closed): {e}") from e
            problems += [f"owns {n} {t.lower()}(s)" for t, n in owned]
            problems += [f"{p} on {(t or '').lower()} {s}.{n}" for p, s, n, t in objs]
            if problems:
                raise PreflightError(
                    f"user {user} has write or admin privileges (set allow_write_grants: true only if intended): "
                    + "; ".join(problems[:10])
                )
        if not self.conf.read_only:
            warnings.append("read_only is off: queries do not run in a read-only transaction.")
        warnings.append(
            "Oracle's read-only transaction does not stop DDL; Stoplog refuses any plan that is not a SELECT."
        )
        return warnings

    # ------------------------------------------------------------------
    def _block_counts(self, objects: set[tuple[str, str, str]]) -> dict[tuple[str, str], int | None]:
        out: dict[tuple[str, str], int | None] = {}
        tables = [(o, n) for o, n, t in objects if t.startswith("TABLE") or t.startswith("MAT")]
        indexes = [(o, n) for o, n, t in objects if t.startswith("INDEX")]
        for view, items, col in (("all_tables", tables, "table_name"), ("all_indexes", indexes, "index_name")):
            for owner, name in items:
                _, rows = self._query(
                    f"SELECT {'blocks' if view == 'all_tables' else 'leaf_blocks'} FROM {view} WHERE owner = :o AND {col} = :n",
                    {"o": owner, "n": name},
                )
                out[(owner, name)] = int(rows[0][0]) if rows and rows[0][0] is not None else None
        return out

    def estimate(self, sql: str) -> CostEstimate:
        try:
            rows = self._plan(sql)
        except Exception as e:
            return CostEstimate.failed(
                "oracle.explain_plan", f"{type(e).__name__}: {str(e).splitlines()[0][:300] if str(e) else ''}"
            )
        if not rows:
            return CostEstimate.failed("oracle.explain_plan", "EXPLAIN PLAN returned no rows")
        bs = int(self.conf.block_size)
        try:
            full = {
                (r["owner"], r["object"], str(r["object_type"] or "TABLE").upper())
                for r in rows
                if (str(r["operation"]).upper(), str(r["options"] or "").upper()) in FULL_SCANS
                and r["owner"]
                and r["object"]
            }
            blocks = self._block_counts(full)
        except Exception as e:
            return CostEstimate.failed("oracle.explain_plan", f"could not read table statistics: {e}")
        total = 0
        scans = []
        no_stats = []
        for r in rows:
            key = (str(r["operation"]).upper(), str(r["options"] or "").upper())
            if not r["object"] or r["operation"] in ("SELECT STATEMENT",):
                continue
            if key in FULL_SCANS and r["owner"]:
                n = blocks.get((r["owner"], r["object"]))
                if n is None:
                    no_stats.append(f"{r['owner']}.{r['object']}")
                    n = int(r["io_cost"] or 0)
                b = n * bs
            elif key[0] in ("TABLE ACCESS", "INDEX", "MAT_VIEW ACCESS"):
                b = int(r["io_cost"] or 0) * bs
            else:
                continue
            total += b
            scans.append(
                {
                    "op": " ".join(filter(None, key)),
                    "object": f"{r['owner']}.{r['object']}",
                    "rows": r["rows"],
                    "bytes": b,
                }
            )
        total = max(total, int(rows[0]["io_cost"] or 0) * bs)
        details = {
            "plan_cost": rows[0]["cost"],
            "io_cost": rows[0]["io_cost"],
            "scans": scans[:50],
            "block_size": bs,
            "usd_per_tib": self.conf.usd_per_tib,
            "note": "Full scans from optimizer block statistics, other access from IO_COST. Oracle does not bill per query; USD is a scan-price proxy.",
        }
        if no_stats:
            details["no_statistics"] = no_stats[:20]
        return CostEstimate(
            bytes=total,
            usd=bytes_to_usd(total, self.conf.usd_per_tib),
            accuracy="heuristic",
            source="oracle.explain_plan",
            statement_type=self._plan_statement(rows),
            details=details,
        )

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("Oracle adapter cannot route to another warehouse")
        if self.conf.read_only:
            try:
                rows = self._plan(sql)
            except Exception as e:
                raise AdapterError(
                    f"Oracle could not plan the query (fail-closed): {str(e).splitlines()[0][:300]}"
                ) from e
            kind = self._plan_statement(rows)
            if kind != "SELECT":
                raise AdapterError(f"read-only: Oracle plans this as {kind}, not SELECT; refused")
            if any(str(r["operation"]).upper() == "SEQUENCE" for r in rows):
                raise AdapterError("read-only: the plan advances a sequence (NEXTVAL); refused")
        try:
            conn = self._conn()
            conn.call_timeout = max(1, int(timeout_seconds)) * 1000
            if tags and tags.get("stoplog_query_id"):
                conn.action = f"stoplog:{tags['stoplog_query_id']}"[:64]
            cur = conn.cursor()
            try:
                if self.conf.read_only:
                    cur.execute("SET TRANSACTION READ ONLY")
                cur.arraysize = min(max_rows + 1, 1000)
                cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                out = cur.fetchmany(max_rows + 1) if cur.description else []
                out = [[v.read() if hasattr(v, "read") else v for v in r] for r in out]
            finally:
                try:
                    cur.close()
                    conn.rollback()
                except Exception:
                    self._drop()
        except Exception as e:
            msg = str(e).splitlines()[0][:300] if str(e) else type(e).__name__
            if "DPY-4024" in msg or "ORA-01013" in msg:
                msg = f"statement timeout after {timeout_seconds}s ({msg})"
            raise AdapterError(f"Oracle error: {msg}") from e
        return QueryResult(
            columns=cols,
            rows=[[jsonable(v) for v in r] for r in out[:max_rows]],
            truncated=len(out) > max_rows,
            warehouse=self.conf.service_name,
        )

    def list_tables(self) -> list[dict]:
        _, rows = self._query(
            "SELECT owner, table_name, NVL(num_rows, 0) FROM all_tables "
            "WHERE owner NOT IN (SELECT username FROM all_users WHERE oracle_maintained = 'Y') "
            "UNION ALL SELECT owner, view_name, 0 FROM all_views "
            "WHERE owner NOT IN (SELECT username FROM all_users WHERE oracle_maintained = 'Y') ORDER BY 1, 2"
        )
        return [{"database": "", "schema": s, "name": t, "rows": int(n)} for s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p for p in table.split(".")]
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.default_db

        def ident(p: str) -> str:  # unquoted names fold to upper case
            return p[1:-1] if p.startswith('"') and p.endswith('"') else p.upper()

        _, rows = self._query(
            "SELECT column_name, data_type FROM all_tab_columns WHERE owner = :o AND table_name = :t ORDER BY column_id",
            {"o": ident(schema), "t": ident(name)},
        )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        self._conns.close_all()
