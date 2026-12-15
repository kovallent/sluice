"""Postgres adapter (also Aurora PostgreSQL, RDS, Supabase, Neon, AlloyDB: untested there).

- Pre-flight estimate: ``EXPLAIN (FORMAT JSON)`` (plans only, never runs the query).
  Postgres cost units are defined relative to one sequential page fetch
  (``seq_page_cost = 1``), so the plan's total cost times the block size is read as
  "page-equivalents scanned". It also counts CPU work, so the tier is ``heuristic``.
  Postgres does not bill per query; the USD figure is a scan-price proxy
  (``usd_per_tib``) so the same cost rules work on every warehouse.
- Read-only at two layers: besides the AST guard, every query runs in a
  ``READ ONLY`` transaction and the session has ``default_transaction_read_only``.
- Execution: ``statement_timeout``, ``lock_timeout`` and
  ``idle_in_transaction_session_timeout`` are set for the transaction only
  (``set_config(..., true)``, the same as ``SET LOCAL``),
  and ``application_name`` carries the Stoplog query id for ``pg_stat_activity``.
- One statement per call: SQL is sent with the extended protocol, so a stacked second
  statement is refused by the server even if it got past the AST guard.
- Parser agreement: the session pins ``standard_conforming_strings = on`` (backslashes
  in '...' are literal), which is how sqlglot's postgres dialect reads strings.
- Preflight: refuses superusers, roles that can create roles or databases, replicate
  or bypass row security, members of the server-file and write-all roles, and roles
  with INSERT/UPDATE/DELETE/TRUNCATE/TRIGGER/REFERENCES/MAINTAIN on any table,
  CREATE on any schema or on the database, or UPDATE on any sequence.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult, jsonable

#: Predefined roles that grant file access, program execution or blanket writes.
DANGEROUS_ROLES = (
    "pg_write_all_data",
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
    "pg_signal_backend",
    "pg_checkpoint",
    "pg_create_subscription",
    "pg_maintain",
    "pg_use_reserved_connections",
)
SYSTEM_SCHEMA_FILTER = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_toast%' AND n.nspname NOT LIKE 'pg\\_temp\\_%'"


#: Plan nodes that probe an index once per execution.
INDEX_PROBES = {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}
#: Pages one index descent touches (root, inner levels, leaf); a B-tree over a few
#: billion rows is about four levels deep.
INDEX_DESCENT_PAGES = 4


class PostgresAdapter(Adapter):
    dialect = "postgres"
    name = "postgres"
    supports_routing = False

    def __init__(self, conf, connect_fn: Callable[[], Any]):
        """`connect_fn()` returns a psycopg connection (injected for tests)."""
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns = PerThread()
        self._lock = threading.Lock()  # guards shared caches only
        self.block_size = 8192
        self.server_version = 0
        self.default_catalog = conf.dbname
        self.default_db = conf.schema_ or "public"

    @classmethod
    def connect(cls, conf) -> PostgresAdapter:
        try:
            import psycopg  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the Postgres extra: pip install 'stoplog[postgres]'") from e

        options = ["-c standard_conforming_strings=on"]
        if conf.read_only:
            options.append("-c default_transaction_read_only=on")
        if conf.schema_:
            options.append(f"-c search_path={conf.schema_}")

        def connect_fn():
            kw = dict(
                host=conf.host,
                port=conf.port,
                dbname=conf.dbname,
                user=conf.user,
                password=conf.password,
                sslmode=conf.sslmode,
                connect_timeout=conf.connect_timeout,
                application_name="stoplog",
                options=" ".join(options),
            )
            return psycopg.connect(**{k: v for k, v in kw.items() if v is not None}, autocommit=True)

        return cls(conf, connect_fn)

    @property
    def _conn_obj(self) -> Any:
        return self._conns.get()

    @_conn_obj.setter
    def _conn_obj(self, conn: Any) -> None:
        self._conns.set(conn)

    # ------------------------------------------------------------------
    def _conn(self):
        if self._conn_obj is None or getattr(self._conn_obj, "closed", False):
            self._conn_obj = self._connect_fn()
            row = self._conn_obj.execute(
                "SELECT current_setting('block_size')::int, current_setting('server_version_num')::int"
            ).fetchone()
            self.block_size, self.server_version = int(row[0]), int(row[1])
        return self._conn_obj

    def _query(self, sql: str, params: tuple | None = None) -> tuple[list[str], list[tuple]]:
        """Run one statement in a short transaction. Always uses the extended protocol
        (prepare=True), which refuses a second, stacked statement."""
        conn = self._conn()
        with conn.transaction():
            if self.conf.read_only:
                conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true)", (f"{int(self.conf.metadata_timeout_seconds)}s",)
            )
            cur = conn.execute(sql, params, prepare=True)
            cols = [d.name for d in (cur.description or [])]
            return cols, list(cur.fetchall()) if cur.description else []

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        try:
            _, rows = self._query(
                "SELECT current_user, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
                "FROM pg_roles WHERE rolname = current_user"
            )
        except Exception as e:
            raise PreflightError(f"could not verify the Postgres role (fail-closed): {e}") from e
        if not rows:
            raise PreflightError("could not find the current role in pg_roles (fail-closed)")
        user, sup, createrole, createdb, repl, bypass = rows[0]
        if sup:
            raise PreflightError(f"refusing to serve as superuser {user}; create a least-privilege read-only role.")
        attrs = [
            n
            for n, v in (
                ("CREATEROLE", createrole),
                ("CREATEDB", createdb),
                ("REPLICATION", repl),
                ("BYPASSRLS", bypass),
            )
            if v
        ]
        if attrs:
            raise PreflightError(f"refusing to serve as {user}: role has {', '.join(attrs)}.")
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the role's write grants were not checked.")
        else:
            problems = self._write_grants()
            if problems:
                raise PreflightError(
                    "role has write or admin grants (set allow_write_grants: true only if intended): "
                    + "; ".join(problems[:10])
                )
        if not self.conf.read_only:
            warnings.append("read_only is off: queries do not run in a read-only transaction.")
        return warnings

    def _write_grants(self) -> list[str]:
        table_privs = ["INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER", "REFERENCES"]
        if self.server_version >= 170000:
            table_privs.append("MAINTAIN")
        problems: list[str] = []
        try:
            _, roles = self._query(
                "SELECT r FROM unnest(%s::text[]) AS r WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) "
                "AND pg_has_role(current_user, r, 'MEMBER')",
                (list(DANGEROUS_ROLES),),
            )
            problems += [f"member of {r[0]}" for r in roles]
            priv_checks = " OR ".join(f"has_table_privilege(c.oid, '{p}')" for p in table_privs)
            listing = ", ".join(f"CASE WHEN has_table_privilege(c.oid, '{p}') THEN '{p}' END" for p in table_privs)
            _, tables = self._query(
                f"SELECT n.nspname, c.relname, concat_ws(',', {listing}) FROM pg_class c "
                f"JOIN pg_namespace n ON n.oid = c.relnamespace "
                f"WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND {SYSTEM_SCHEMA_FILTER} "
                f"AND CASE WHEN c.relkind IN ('r', 'p', 'v', 'm', 'f') THEN ({priv_checks}) ELSE false END "
                "ORDER BY 1, 2 LIMIT 20"
            )
            problems += [f"{privs} on table {s}.{t}" for s, t, privs in tables]
            _, seqs = self._query(
                f"SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                f"WHERE c.relkind = 'S' AND {SYSTEM_SCHEMA_FILTER} "
                "AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'UPDATE') ELSE false END ORDER BY 1, 2 LIMIT 10"
            )
            problems += [f"UPDATE on sequence {s}.{t}" for s, t in seqs]
            _, schemas = self._query(
                f"SELECT n.nspname FROM pg_namespace n WHERE {SYSTEM_SCHEMA_FILTER} AND has_schema_privilege(n.oid, 'CREATE') ORDER BY 1"
            )
            problems += [f"CREATE on schema {s[0]}" for s in schemas]
            _, db = self._query("SELECT has_database_privilege(current_database(), 'CREATE')")
            if db and db[0][0]:
                problems.append("CREATE on the database")
        except Exception as e:
            raise PreflightError(f"could not read the role's grants (fail-closed): {e}") from e
        return problems

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            _, rows = self._query("EXPLAIN (FORMAT JSON) " + sql)
            doc = rows[0][0] if rows else None
            if isinstance(doc, str):
                doc = json.loads(doc)
            if not doc:
                raise ValueError("EXPLAIN returned no plan")
            plan = doc[0]["Plan"]
        except Exception as e:
            return CostEstimate.failed(
                "postgres.explain", f"{type(e).__name__}: {str(e).splitlines()[0][:300] if str(e) else ''}"
            )
        try:
            total_cost = float(plan["Total Cost"])
        except (KeyError, TypeError, ValueError) as e:
            return CostEstimate.failed("postgres.explain", f"EXPLAIN returned no total cost: {e}")
        scans: list[dict] = []
        writes: list[str] = []

        # Planner cost assumes repeated index probes mostly hit cache, so it under-counts
        # the pages an index nested loop touches (measured live: 2,000 probes read 0.77x
        # the cost). Count each repeated probe as its index descent plus one heap page per row.
        probe_pages = 0.0

        def walk(node: dict, loops: float = 1.0) -> None:
            nonlocal probe_pages
            if loops > 1 and node.get("Node Type") in INDEX_PROBES:
                probe_pages += loops * (INDEX_DESCENT_PAGES + float(node.get("Plan Rows") or 0))
            if node.get("Node Type") == "ModifyTable":
                writes.append(str(node.get("Operation") or "WRITE").upper())
            if node.get("Relation Name"):
                scans.append(
                    {
                        "node": node.get("Node Type"),
                        "relation": f"{node.get('Schema', '')}.{node['Relation Name']}".lstrip("."),
                        "rows": node.get("Plan Rows"),
                        "width": node.get("Plan Width"),
                    }
                )
            children = node.get("Plans") or []
            for child in children:
                inner = node.get("Node Type") == "Nested Loop" and child.get("Parent Relationship") == "Inner"
                outer_rows = next(
                    (float(c.get("Plan Rows") or 0) for c in children if c.get("Parent Relationship") == "Outer"), 1.0
                )
                walk(child, loops * max(outer_rows, 1.0) if inner else loops)

        walk(plan)
        nbytes = int((total_cost + probe_pages) * self.block_size)
        # A data-modifying CTE shows up as a ModifyTable node anywhere in the plan.
        stype = writes[0] if writes else "SELECT"
        return CostEstimate(
            bytes=nbytes,
            usd=bytes_to_usd(nbytes, self.conf.usd_per_tib),
            accuracy="heuristic",
            source="postgres.explain",
            statement_type=stype,
            details={
                "total_cost": total_cost,
                "repeated_probe_pages": int(probe_pages),
                "plan_rows": plan.get("Plan Rows"),
                "block_size": self.block_size,
                "scans": scans[:50],
                "usd_per_tib": self.conf.usd_per_tib,
                "note": "(Planner cost + pages of repeated index probes) x block size (page-equivalents). Postgres does not bill per query; USD is a scan-price proxy.",
            },
        )

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("Postgres adapter cannot route to another warehouse")
        app = "stoplog"
        if tags and tags.get("stoplog_query_id"):
            app = f"stoplog:{tags['stoplog_query_id']}"[:63]
        try:
            conn = self._conn()
            with conn.transaction(force_rollback=self.conf.read_only):
                if self.conf.read_only:
                    conn.execute("SET TRANSACTION READ ONLY")
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true), "
                    "set_config('idle_in_transaction_session_timeout', %s, true), set_config('application_name', %s, true)",
                    (
                        f"{int(timeout_seconds)}s",
                        f"{int(self.conf.lock_timeout_ms)}ms",
                        f"{int(timeout_seconds) + 30}s",
                        app,
                    ),
                )
                # prepare=True sends the extended protocol, which refuses stacked statements.
                cur = conn.execute(sql, prepare=True)
                cols = [d.name for d in (cur.description or [])]
                rows = cur.fetchmany(max_rows + 1) if cur.description else []
        except Exception as e:
            msg = str(e).splitlines()[0][:300] if str(e) else type(e).__name__
            if "statement timeout" in msg:
                msg = f"statement timeout after {timeout_seconds}s ({msg})"
            raise AdapterError(f"Postgres error: {msg}") from e
        return QueryResult(
            columns=cols,
            rows=[[jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=self.conf.dbname,
        )

    def list_tables(self) -> list[dict]:
        _, rows = self._query(
            "SELECT current_database(), n.nspname, c.relname, GREATEST(c.reltuples, 0)::bigint "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND {SYSTEM_SCHEMA_FILTER} "
            "AND has_table_privilege(c.oid, 'SELECT') ORDER BY 2, 3"
        )
        return [{"database": d, "schema": s, "name": t, "rows": n} for d, s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p.strip('"') for p in table.split(".")]
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.default_db
        _, rows = self._query(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (schema, name),
        )
        if not rows:  # unquoted identifiers fold to lower case in Postgres
            _, rows = self._query(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = lower(%s) AND table_name = lower(%s) ORDER BY ordinal_position",
                (schema, name),
            )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        self._conns.close_all()
