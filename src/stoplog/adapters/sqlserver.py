"""SQL Server adapter (mssql-python, Microsoft's driver). Tested against SQL Server
2022 in Docker; Azure SQL, Fabric Warehouse and Synapse use the same T-SQL path but are
untested (they need an account).

- Pre-flight estimate: ``SET SHOWPLAN_XML ON`` returns the estimated plan instead of
  running the batch. Each operator carries ``EstimateIO`` in the optimizer's I/O units,
  where a scan of N pages costs 0.003125 + 0.000740741 x (N - 1); Stoplog turns that back
  into pages x 8 KiB, times the operator's executions (rebinds + rewinds + 1). It is
  an optimizer guess, so the tier is ``heuristic``. SQL Server does not bill per query;
  USD is a scan-price proxy.
- Read-only. SQL Server has no read-only session or transaction, so there are two
  layers instead: the server's own plan must show exactly one ``SELECT`` statement
  before anything runs (a write, a stacked statement, ``SELECT INTO``, ``EXEC``,
  ``WAITFOR`` or ``NEXT VALUE FOR`` is refused), and the query runs inside a transaction that is always
  rolled back. Preflight refuses identities that may write, so the rollback is a
  backstop, not the defence.
- Run-time backstops: the driver's query timeout (the server cancels the query when the
  client sends the TDS attention), ``SET LOCK_TIMEOUT``, and with ``hard_cost_cap``
  ``SET QUERY_GOVERNOR_COST_LIMIT``, which makes the server refuse a plan that costs
  more than twice what was checked just before.
- Parser agreement: ``QUOTED_IDENTIFIER ON`` (``"x"`` is a name), as sqlglot's tsql
  dialect reads it. SQL Server nests block comments, as sqlglot does; the guard blocks
  nested comments anyway.
- Preflight: refuses sysadmin and any server permission beyond CONNECT SQL / VIEW ANY
  DATABASE, db_owner, any database permission beyond CONNECT, SELECT, SHOWPLAN and the
  VIEW ... DEFINITION/STATE family, and INSERT/UPDATE/DELETE/ALTER/CONTROL on any
  table or view, or EXECUTE on any user procedure. Also requires SHOWPLAN, without
  which nothing can be estimated.
"""

from __future__ import annotations

import math
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult, jsonable

NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"
PAGE = 8192
#: Optimizer I/O cost of the first page of a scan, and of each further sequential page.
IO_FIRST_PAGE = 0.003125
IO_NEXT_PAGE = 0.000740741
#: Pages each scan or seek reads above the leaf level: B-tree root and intermediate
#: levels and the IAM page (a depth-5 index has four above its leaves).
INDEX_OVERHEAD_PAGES = 4
#: Statement types a read may plan as.
READ_STATEMENTS = {"SELECT", "SELECT WITHOUT QUERY"}
SAFE_SERVER_PERMISSIONS = {"CONNECT SQL", "VIEW ANY DATABASE"}
SAFE_DATABASE_PERMISSIONS = {
    "CONNECT",
    "SELECT",
    "SHOWPLAN",
    "VIEW DEFINITION",
    "VIEW DATABASE STATE",
    "VIEW DATABASE PERFORMANCE STATE",
    "VIEW DATABASE SECURITY STATE",
    "VIEW SECURITY DEFINITION",
    "VIEW PERFORMANCE DEFINITION",
    "VIEW CRYPTOGRAPHICALLY SECURED DEFINITION",
    "VIEW ANY COLUMN ENCRYPTION KEY DEFINITION",
    "VIEW ANY COLUMN MASTER KEY DEFINITION",
}
OBJECT_WRITE_PERMISSIONS = ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "TAKE OWNERSHIP")


def parse_showplan(xml_docs: list[str]) -> list[dict]:
    """Statements in SHOWPLAN_XML documents: type, subtree cost and estimated bytes read."""
    out: list[dict] = []
    for doc in xml_docs:
        root = ET.fromstring(doc)
        for el in root.iter():
            if not el.tag.startswith(NS + "Stmt") or "StatementType" not in el.attrib:
                continue
            nbytes = 0
            scans = []
            for op in el.iter(NS + "RelOp"):
                io = float(op.get("EstimateIO", "0") or 0)
                if io <= 0:
                    continue
                pages = max(1, round((io - IO_FIRST_PAGE) / IO_NEXT_PAGE + 1)) if io > IO_FIRST_PAGE else 1
                runs = 1 + float(op.get("EstimateRebinds", "0") or 0) + float(op.get("EstimateRewinds", "0") or 0)
                # The I/O cost counts leaf pages only; a scan or seek also reads the index's
                # upper levels and allocation pages (measured live: a 717-page scan read 721).
                pages = math.ceil(pages * 1.01) + INDEX_OVERHEAD_PAGES
                b = int(pages * PAGE * runs)
                nbytes += b
                obj = op.find(f".//{NS}Object")
                scans.append(
                    {
                        "op": op.get("PhysicalOp"),
                        "object": ".".join(
                            obj.get(k, "").strip("[]") for k in ("Schema", "Table") if obj is not None and obj.get(k)
                        )
                        or None,
                        "rows": float(op.get("EstimateRows", "0") or 0),
                        "bytes": b,
                    }
                )
            seq = any(i.get("FunctionName", "").lower() == "getsequencenext" for i in el.iter(NS + "Intrinsic"))
            out.append(
                {
                    "sequence": seq,
                    "type": el.get("StatementType", "").upper(),
                    "cost": float(el.get("StatementSubTreeCost", "0") or 0),
                    "bytes": nbytes,
                    "scans": scans,
                }
            )
    return out


class SQLServerAdapter(Adapter):
    dialect = "tsql"
    name = "sqlserver"
    supports_routing = False

    def __init__(self, conf, connect_fn: Callable[[], Any]):
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns = PerThread()
        self._lock = threading.Lock()
        self.default_catalog = conf.database
        self.default_db = conf.schema_ or "dbo"

    @classmethod
    def connect(cls, conf) -> SQLServerAdapter:
        try:
            import mssql_python  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the SQL Server extra: pip install 'stoplog[sqlserver]'") from e

        def q(v: str) -> str:  # ODBC connection-string value
            return "{" + str(v).replace("}", "}}") + "}"

        parts = [
            f"Server={q(f'{conf.host},{conf.port}')}",
            f"Database={q(conf.database)}",
            f"Encrypt={'yes' if conf.encrypt else 'no'}",
            f"TrustServerCertificate={'yes' if conf.trust_server_certificate else 'no'}",
            "APP=stoplog",
        ]
        if conf.authentication:
            parts.append(f"Authentication={q(conf.authentication)}")
        if conf.user:
            parts.append(f"UID={q(conf.user)}")
        if conf.password:
            parts.append(f"PWD={q(conf.password)}")
        cs = ";".join(parts)

        def connect_fn():
            return mssql_python.connect(cs, autocommit=True, timeout=conf.connect_timeout)

        return cls(conf, connect_fn)

    # ------------------------------------------------------------------
    def _conn(self):
        conn = self._conns.get()
        if conn is None or getattr(conn, "closed", False):
            conn = self._connect_fn()
            cur = conn.cursor()
            # One batch: settings Stoplog relies on, whatever the login's defaults are.
            cur.execute(
                "SET QUOTED_IDENTIFIER ON; SET ANSI_NULLS ON; SET IMPLICIT_TRANSACTIONS OFF; "
                "SET XACT_ABORT ON; SET NOCOUNT ON; SET DEADLOCK_PRIORITY LOW; "
                f"SET LOCK_TIMEOUT {int(self.conf.lock_timeout_ms)}; SET QUERY_GOVERNOR_COST_LIMIT 0"
            )
            cur.close()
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

    def _query(self, sql: str, params: tuple = ()) -> tuple[list[str], list[tuple]]:
        conn = self._conn()
        conn.timeout = int(self.conf.metadata_timeout_seconds)
        cur = conn.cursor()
        try:
            cur.execute(sql, *params) if params else cur.execute(sql)
            cols = [d[0] for d in (cur.description or [])]
            return cols, list(cur.fetchall()) if cur.description else []
        finally:
            cur.close()

    def _plan(self, sql: str) -> list[dict]:
        """The server's estimated plan for `sql`. The batch is compiled, never run."""
        conn = self._conn()
        conn.timeout = int(self.conf.metadata_timeout_seconds)
        cur = conn.cursor()
        docs: list[str] = []
        try:
            cur.execute("SET SHOWPLAN_XML ON")
            try:
                cur.execute(sql)
                while True:
                    if cur.description:
                        if not str(cur.description[0][0]).startswith("Microsoft SQL Server") or "Showplan" not in str(
                            cur.description[0][0]
                        ):
                            raise AdapterError(
                                f"expected a showplan, got column {cur.description[0][0]!r} (fail-closed)"
                            )
                        docs += [str(r[0]) for r in cur.fetchall()]
                    if not cur.nextset():
                        break
            finally:
                try:
                    cur.execute("SET SHOWPLAN_XML OFF")
                except Exception:
                    self._drop()  # never reuse a connection whose showplan state is unknown
                    raise
        except Exception:
            try:
                cur.close()
            except Exception:
                pass
            raise
        cur.close()
        if not docs:
            raise AdapterError("SHOWPLAN_XML returned no plan (fail-closed)")
        return parse_showplan(docs)

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        try:
            _, who = self._query(
                "SELECT SUSER_SNAME(), USER_NAME(), IS_SRVROLEMEMBER('sysadmin'), IS_MEMBER('db_owner')"
            )
            _, server = self._query("SELECT permission_name FROM sys.fn_my_permissions(NULL, 'SERVER')")
            _, db = self._query("SELECT permission_name FROM sys.fn_my_permissions(NULL, 'DATABASE')")
        except Exception as e:
            raise PreflightError(f"could not verify the SQL Server login (fail-closed): {e}") from e
        login, user, sysadmin, dbo = who[0]
        try:
            _, sch = self._query("SELECT SCHEMA_NAME()")
        except Exception as e:
            raise PreflightError(f"could not read the default schema (fail-closed): {e}") from e
        if str(sch[0][0]).lower() != self.default_db.lower():
            # The guard resolves unqualified names in `schema`; the server uses the user's
            # default schema. If they differ, a block list could miss the table that runs.
            raise PreflightError(
                f"{user}'s default schema is {sch[0][0]}, but the connection's schema is {self.default_db}: "
                f"set schema: {sch[0][0]}, or ALTER USER {user} WITH DEFAULT_SCHEMA = {self.default_db}."
            )
        if sysadmin == 1:
            raise PreflightError(
                f"refusing to serve as {login}: member of sysadmin. Use a login with db_datareader and SHOWPLAN only."
            )
        if dbo == 1 or str(user).lower() == "dbo":
            raise PreflightError(
                f"refusing to serve as {login}: database owner (db_owner). Use a login with db_datareader and SHOWPLAN only."
            )
        db_perms = {str(r[0]).upper() for r in db}
        if "SHOWPLAN" not in db_perms:
            raise PreflightError(f"{login} lacks SHOWPLAN, so no query can be estimated: GRANT SHOWPLAN TO {user}.")
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the login's write permissions were not checked.")
        else:
            problems = [
                f"server permission {p}" for p in sorted({str(r[0]).upper() for r in server} - SAFE_SERVER_PERMISSIONS)
            ]
            problems += [f"database permission {p}" for p in sorted(db_perms - SAFE_DATABASE_PERMISSIONS)]
            try:
                checks = " OR ".join(
                    f"HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', '{p}') = 1"
                    for p in OBJECT_WRITE_PERMISSIONS
                )
                _, objs = self._query(
                    "SELECT TOP 20 s.name, o.name, o.type FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
                    f"WHERE o.is_ms_shipped = 0 AND ((o.type IN ('U', 'V') AND ({checks})) "
                    "OR (o.type IN ('P', 'PC', 'X') AND HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'EXECUTE') = 1)) "
                    "ORDER BY 1, 2"
                )
            except Exception as e:
                raise PreflightError(f"could not read object permissions (fail-closed): {e}") from e
            problems += [
                f"{'EXECUTE on procedure' if str(t).strip() in ('P', 'PC', 'X') else 'write access to'} {s}.{n}"
                for s, n, t in objs
            ]
            if problems:
                raise PreflightError(
                    f"login {login} has write or admin permissions (set allow_write_grants: true only if intended): "
                    + "; ".join(problems[:10])
                )
        if not self.conf.read_only:
            warnings.append("read_only is off: the plan check and the rollback are skipped.")
        warnings.append(
            "SQL Server has no read-only session: Stoplog checks the server's plan and rolls every query back."
        )
        return warnings

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            stmts = self._plan(sql)
        except Exception as e:
            return CostEstimate.failed("sqlserver.showplan", f"{type(e).__name__}: {str(e)[:300]}")
        if len(stmts) != 1:
            return CostEstimate.failed(
                "sqlserver.showplan", f"the batch plans as {len(stmts)} statements; send one statement"
            )
        st = stmts[0]
        return CostEstimate(
            bytes=st["bytes"],
            usd=bytes_to_usd(st["bytes"], self.conf.usd_per_tib),
            accuracy="heuristic",
            source="sqlserver.showplan",
            statement_type="SELECT" if st["type"] in READ_STATEMENTS else st["type"],
            details={
                "plan_cost": st["cost"],
                "scans": st["scans"][:50],
                "usd_per_tib": self.conf.usd_per_tib,
                "note": "Optimizer I/O estimate turned into 8 KiB pages. SQL Server does not bill per query; USD is a scan-price proxy.",
            },
        )

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("SQL Server adapter cannot route to another warehouse")
        cap = None
        if self.conf.read_only or self.conf.hard_cost_cap:
            try:
                stmts = self._plan(sql)
            except Exception as e:
                raise AdapterError(f"SQL Server could not plan the query (fail-closed): {str(e)[:300]}") from e
            if self.conf.read_only:
                types = [s["type"] for s in stmts]
                if len(stmts) != 1 or types[0] not in READ_STATEMENTS:
                    raise AdapterError(
                        f"read-only: SQL Server plans this batch as {', '.join(types) or 'nothing'}, not one SELECT; refused"
                    )
                if stmts[0]["sequence"]:
                    raise AdapterError(
                        "read-only: the plan advances a sequence (NEXT VALUE FOR), which no rollback undoes; refused"
                    )
            if max_bytes_billed is not None and sum(s["bytes"] for s in stmts) > max_bytes_billed:
                raise AdapterError("the plan now reads more than the checked estimate; refused")
            if self.conf.hard_cost_cap:
                cap = max(1, math.ceil(2 * sum(s["cost"] for s in stmts)))
        rows: list = []
        cols: list[str] = []
        try:
            conn = self._conn()
            # The driver applies the connection's timeout to cursors created after it is set.
            conn.timeout = max(1, int(timeout_seconds))
            cur = conn.cursor()
            cur.execute(f"SET QUERY_GOVERNOR_COST_LIMIT {int(cap or 0)}")
            if self.conf.read_only:
                cur.execute("BEGIN TRANSACTION")
            try:
                cur.execute(sql)
                if cur.description:
                    cols = [d[0] for d in cur.description]
                    rows = list(cur.fetchmany(max_rows + 1))
            finally:
                try:
                    cur.close()
                    c2 = conn.cursor()
                    c2.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION; SET QUERY_GOVERNOR_COST_LIMIT 0")
                    c2.close()
                except Exception:
                    self._drop()  # a connection that could not roll back is never reused
        except Exception as e:
            msg = str(e)[:300]
            if "timeout expired" in msg.lower() or "HYT00" in msg:
                msg = f"statement timeout after {timeout_seconds}s ({msg})"
            raise AdapterError(f"SQL Server error: {msg}") from e
        return QueryResult(
            columns=cols,
            rows=[[jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=self.conf.database,
            details={"query_governor_cost_limit": cap} if cap else {},
        )

    def list_tables(self) -> list[dict]:
        _, rows = self._query(
            "SELECT DB_NAME(), s.name, o.name, COALESCE(SUM(CASE WHEN p.index_id IN (0, 1) THEN p.rows END), 0) "
            "FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
            "LEFT JOIN sys.partitions p ON p.object_id = o.object_id "
            "WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0 "
            "AND HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'SELECT') = 1 "
            "GROUP BY s.name, o.name ORDER BY 2, 3"
        )
        return [{"database": d, "schema": s, "name": t, "rows": int(n or 0)} for d, s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p.strip('"[]') for p in table.split(".")]
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.default_db
        _, rows = self._query(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
            (schema, name),
        )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        self._conns.close_all()
