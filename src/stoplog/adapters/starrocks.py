"""StarRocks adapter (MySQL protocol, PyMySQL). Tested against StarRocks 3.5 in Docker
(the all-in-one image); CelerData and shared-data clusters are untested.

- Pre-flight estimate: ``EXPLAIN COSTS`` (plans only). Every scan node reports the
  width of the columns it reads (``avgRowSize``); Stoplog sizes it at the table's
  unfiltered rows (``EXPLAIN COSTS SELECT * FROM t``) x (width + one null-flag byte per
  column), because the cardinality is after predicates and under-counts what is read. A scan node without both fails closed.
  It is an optimizer estimate, so the tier is ``heuristic``; StarRocks does not bill
  per query, so USD is a scan-price proxy.
- Read-only. StarRocks has no read-only session or transaction (``SET
  transaction_read_only`` is accepted and ignored). So before anything runs, the
  server's own plan must end in a ``RESULT SINK`` only: an ``INSERT`` plans an ``OLAP
  TABLE SINK``, ``INSERT INTO FILES`` a table-function sink, and DDL cannot be
  explained at all, so all of them are refused. Preflight refuses identities that may
  write.
- Run-time backstops, enforced by the server: ``query_timeout`` (seconds) and
  ``sql_select_limit`` (the row cap plus one), set on the session before each query.
- Parser agreement: StarRocks reads ``"..."`` as a string, backslash escapes in
  strings, and ``--x`` as a comment, as sqlglot's starrocks dialect does. It does not
  run ``/*! */`` comments and does not nest block comments; the guard blocks both, and
  ``/*+ SET_VAR(...) */`` hints, which could lift the time limit.
- Preflight: refuses root and the built-in admin roles, and any privilege other than
  SELECT or USAGE, granted directly or through roles (expanded recursively).
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable
from typing import Any

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult, jsonable
from .mysql import grant_problems

SAFE_PRIVILEGES = {"SELECT", "USAGE"}
ADMIN_ROLES = {"root", "cluster_admin", "db_admin", "user_admin", "security_admin"}
SYSTEM_DATABASES = ("information_schema", "_statistics_", "sys", "starrocks_monitor")
_SCAN = re.compile(r"^\s*\|?\s*(\d+):(\w*SCAN\w*|\w*ScanNode)\b", re.I)
_SINK = re.compile(r"^\s*([A-Z][A-Z _]*SINK)\b")


def parse_explain_costs(text: str) -> dict:
    """Scan nodes and sinks from EXPLAIN COSTS text."""
    lines = text.splitlines()
    scans: list[dict] = []
    sinks: list[str] = []
    cur: dict | None = None
    for line in lines:
        m = _SINK.match(line)
        if m:
            sinks.append(m.group(1).strip())
        m = _SCAN.match(line)
        if m:
            cur = {"node": f"{m.group(1)}:{m.group(2)}", "table": None, "rows": None, "width": None, "_stats": []}
            scans.append(cur)
            continue
        if cur is None:
            continue
        if re.match(r"^\s*\|?\s*\d+:\w+", line) or line.startswith("PLAN FRAGMENT"):
            cur = None
            continue
        t = re.search(r"\btable:\s*([^,\s]+)", line)
        if t and cur["table"] is None:
            cur["table"] = t.group(1)
        w = re.search(r"avgRowSize=([0-9.]+)", line)
        if w:
            cur["width"] = float(w.group(1))
        r = re.search(r"partitionsRatio=(\d+)/(\d+),\s*tabletsRatio=(\d+)/(\d+)", line)
        if r:
            cur["partitions"] = (int(r.group(1)), int(r.group(2)))
            cur["tablets"] = (int(r.group(3)), int(r.group(4)))
        c = re.search(r"\bcardinality:\s*([0-9.]+)", line)
        if c and cur["rows"] is None:
            cur["rows"] = float(c.group(1))
        st = re.match(r"^\s*\*\s*\S+-->\[.*\]\s*(\w+)\s*$", line)
        if st:
            cur["_stats"].append(st.group(1))
    for sc in scans:
        kinds = sc.pop("_stats")
        sc["columns"] = len(kinds)
        # A native table with no statistics yet (just created or loaded, ANALYZE not run or
        # failed) is planned as one row with UNKNOWN columns, whatever it holds. Treat that
        # as no row estimate so a cost rule fails closed instead of pricing a full scan at ~0.
        sc["no_stats"] = (
            sc["node"].endswith("OlapScanNode")
            and bool(kinds)
            and all(k == "UNKNOWN" for k in kinds)
            and (sc["rows"] or 0) <= 1
        )
    return {"scans": scans, "sinks": sinks}


class StarRocksAdapter(Adapter):
    dialect = "starrocks"
    name = "starrocks"
    supports_routing = False

    def __init__(self, conf, connect_fn: Callable[[], Any]):
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns = PerThread()
        self._lock = threading.Lock()
        self.default_catalog = conf.catalog or "default_catalog"
        self.default_db = conf.database

    @classmethod
    def connect(cls, conf) -> StarRocksAdapter:
        try:
            import pymysql  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the StarRocks extra: pip install 'stoplog[starrocks]'") from e

        def connect_fn():
            kw: dict = dict(
                host=conf.host,
                port=conf.port,
                user=conf.user,
                password=conf.password or "",
                database=conf.database,
                connect_timeout=conf.connect_timeout,
                autocommit=True,
                charset="utf8mb4",
                program_name="stoplog",
            )
            if conf.ssl_ca:
                kw["ssl"] = {"ca": conf.ssl_ca}
            conn = pymysql.connect(**kw)
            if conf.catalog:
                cur = conn.cursor()
                cur.execute(f"SET CATALOG `{conf.catalog.replace('`', '')}`")
                cur.execute(f"USE `{conf.database.replace('`', '')}`")
                cur.close()
            return conn

        return cls(conf, connect_fn)

    # ------------------------------------------------------------------
    def _conn(self):
        conn = self._conns.get()
        if conn is None or not getattr(conn, "open", True):
            conn = self._connect_fn()
            self._conns.set(conn)
        return conn

    def _run(
        self, sql: str, params: tuple | None = None, *, timeout: float | None = None, max_rows: int | None = None
    ) -> tuple[list[str], list[tuple]]:
        import pymysql  # type: ignore

        conn = self._conn()
        try:
            conn.ping(reconnect=False)
        except Exception:
            self._conns.set(None)
            conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute("SET query_timeout = %s", (max(1, int(timeout or self.conf.metadata_timeout_seconds)),))
            cur.execute(
                "SET sql_select_limit = %s", (int(max_rows + 1) if max_rows is not None else 9223372036854775807,)
            )
            cur.execute(sql, params) if params else cur.execute(sql)
            cols = [d[0] for d in (cur.description or [])]
            if not cur.description:
                rows: list = []
            elif max_rows is not None:
                rows = list(cur.fetchmany(max_rows + 1))
            else:
                rows = list(cur.fetchall())
            return cols, rows
        except pymysql.err.OperationalError:
            self._conns.set(None)
            raise
        finally:
            try:
                cur.close()
            except Exception:
                self._conns.set(None)

    def _explain(self, sql: str) -> dict:
        _, rows = self._run("EXPLAIN COSTS " + sql)
        return parse_explain_costs("\n".join(str(r[0]) for r in rows))

    def _table_rows(self, sql: str) -> tuple[dict[str, float], dict[str, list[str]]]:
        """Unfiltered row count of every table the query names, keyed by bare table name
        (EXPLAIN COSTS names a scan's table without its database). A scan's cardinality
        is counted after its predicates, but StarRocks reads the predicate columns of
        every row in the pruned tablets (measured live: a one-day filter read 75x its
        cardinality), so each scan is sized at the whole table. Two tables with the same
        bare name in different databases take the larger count."""
        from ..ast_guard import analyze

        out: dict[str, float] = {}
        refs: dict[str, list[str]] = {}
        for t in analyze(sql, self.dialect).tables:
            if t.is_function or t.is_path:
                continue
            parts = [p for p in (t.catalog, t.db or self.default_db, t.name) if p]
            ref = ".".join("`" + p.replace("`", "``") + "`" for p in parts)
            plan = self._explain(f"SELECT * FROM {ref}")
            rows = [sc["rows"] for sc in plan["scans"] if sc["rows"] is not None]
            if not rows:
                raise ValueError(f"no row estimate for {'.'.join(parts)} (fail-closed)")
            key = t.name.lower()
            out[key] = max(out.get(key, 0.0), max(rows))
            refs.setdefault(key, []).append(ref)
        return out, refs

    def _unit_rows(self, ref: str, what: str) -> list[float]:
        """Row counts of a table's partitions (``SHOW PARTITIONS``) or tablets (``SHOW
        TABLET``, one per tablet across replicas). Raises when the listing is not
        readable or has no row counts."""
        cols, rows = self._run(f"SHOW {'PARTITIONS' if what == 'partitions' else 'TABLET'} FROM {ref}")
        names = [str(c).lower() for c in cols]
        if "rowcount" not in names:
            raise ValueError(f"SHOW {what} has no RowCount")
        rc = names.index("rowcount")
        if what == "partitions":
            return [float(r[rc] or 0) for r in rows]
        tid = names.index("tabletid")
        per: dict[str, float] = {}
        for r in rows:
            per[str(r[tid])] = max(per.get(str(r[tid]), 0.0), float(r[rc] or 0))
        return list(per.values())

    def _pruned_rows(self, refs: list[str], scan: dict, full: float) -> tuple[float, str]:
        """An upper bound on the rows a scan reads after partition and tablet pruning.

        The plan says how many partitions and tablets survive (``partitionsRatio``,
        ``tabletsRatio``) but not which, so the bound is the sum of the largest that many
        partitions (or tablets). Counts that add up to less than the table's row count
        are stale (backends report them after a load), so the whole table is used then.
        """
        best, how = full, "table"
        notes = []
        for what in ("tablets", "partitions"):
            ratio = scan.get(what)
            if not ratio or ratio[0] >= ratio[1]:
                continue
            try:
                counts: list[float] = []
                for ref in refs:  # same bare name in two databases: take the larger listing
                    c = self._unit_rows(ref, what)
                    if not counts or sum(c) > sum(counts):
                        counts = c
            except Exception as e:
                notes.append(f"{what}: {type(e).__name__}: {str(e)[:120]}")
                continue
            if len(counts) != ratio[1] or sum(counts) < full * 0.99:
                notes.append(f"{what}: {len(counts)} listed for {ratio[1]}, {int(sum(counts))} rows for {int(full)}")
                continue  # not the listing the plan counted, or stale counts
            bound = sum(sorted(counts, reverse=True)[: ratio[0]])
            if bound < best:
                best, how = bound, f"largest {ratio[0]} of {ratio[1]} {what}"
        return best, how if how != "table" or not notes else "table (" + "; ".join(notes) + ")"

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        try:
            _, who = self._run("SELECT current_user()")
            _, grants = self._run("SHOW GRANTS")
        except Exception as e:
            raise PreflightError(f"could not verify the StarRocks user (fail-closed): {e}") from e
        user = str(who[0][0]) if who else "?"
        if user.strip("'").split("'@")[0] == "root":
            raise PreflightError("refusing to serve as root; create a user with SELECT grants only.")
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the user's grants were not checked.")
        else:
            problems, roles = grant_problems([str(g[-1]) for g in grants], SAFE_PRIVILEGES)
            seen: set[str] = set()
            while roles:
                role = roles.pop().strip("'`")
                if role in seen or len(seen) > 50:
                    continue
                seen.add(role)
                if role in ADMIN_ROLES:
                    problems.append(f"role {role}")
                    continue
                try:
                    _, rg = self._run(f"SHOW GRANTS FOR ROLE `{role.replace('`', '')}`")
                except Exception as e:
                    raise PreflightError(f"could not read the grants of role {role} (fail-closed): {e}") from e
                p2, r2 = grant_problems([str(g[-1]) for g in rg], SAFE_PRIVILEGES)
                problems += [f"{p} (via role {role})" for p in p2]
                roles += r2
            if problems:
                raise PreflightError(
                    f"user {user} has write or admin privileges (set allow_write_grants: true only if intended): "
                    + "; ".join(problems[:10])
                )
        if not self.conf.read_only:
            warnings.append("read_only is off: queries are run without checking the plan's sinks.")
        warnings.append(
            "StarRocks has no read-only session: Stoplog refuses any plan that writes, and the public role's grants are not visible to this user."
        )
        return warnings

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            plan = self._explain(sql)
        except Exception as e:
            return CostEstimate.failed("starrocks.explain_costs", f"{type(e).__name__}: {str(e)[:300]}")
        try:
            table_rows, table_refs = self._table_rows(sql) if plan["scans"] else ({}, {})
        except Exception as e:
            return CostEstimate.failed(
                "starrocks.explain_costs", f"could not size the scanned tables: {type(e).__name__}: {str(e)[:300]}"
            )
        total = 0
        scans = []
        for s in plan["scans"]:
            if s["rows"] is None or s["width"] is None:
                return CostEstimate.failed(
                    "starrocks.explain_costs",
                    f"scan {s['node']} on {s['table']} has no row or width estimate (fail-closed)",
                )
            if s["no_stats"]:
                return CostEstimate.failed(
                    "starrocks.explain_costs",
                    f"scan {s['node']} on {s['table']} has no statistics yet, so StarRocks plans it as one row "
                    f"whatever it holds (fail-closed); run ANALYZE TABLE {s['table']}",
                )
            name = (s["table"] or "").split(".")[-1].strip("`").lower()
            full = table_rows.get(name)
            if full is None and s["node"].endswith("OlapScanNode"):
                return CostEstimate.failed(
                    "starrocks.explain_costs",
                    f"scan {s['node']} on {s['table']} is not a table the query names (fail-closed)",
                )
            pruned, bound = (full, "table") if full is None else self._pruned_rows(table_refs.get(name, []), s, full)
            rows = max(s["rows"], pruned or 0.0)
            # Plus one null-flag byte per column read (measured live: BytesRead counts them).
            width = max(s["width"], 1.0) + (s["columns"] or max(1, int(s["width"])))
            b = math.ceil(rows * width * 1.01)  # + page and header bytes (measured: +0.01%)
            total += b
            scans.append({**s, "table_rows": full, "rows_bound": bound, "bytes": b})
        writes = [k for k in plan["sinks"] if k != "RESULT SINK"]
        return CostEstimate(
            bytes=total,
            usd=bytes_to_usd(total, self.conf.usd_per_tib),
            accuracy="heuristic",
            source="starrocks.explain_costs",
            statement_type="INSERT" if writes else "SELECT",
            details={
                "scans": scans[:50],
                "sinks": plan["sinks"][:10],
                "usd_per_tib": self.conf.usd_per_tib,
                "note": "Whole-table rows x (column width + a null flag per column) per scan. StarRocks does not bill per query; USD is a scan-price proxy.",
            },
        )

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("StarRocks adapter cannot route to another warehouse")
        if self.conf.read_only:
            try:
                plan = self._explain(sql)
            except Exception as e:
                raise AdapterError(f"StarRocks could not plan the query (fail-closed): {str(e)[:300]}") from e
            sinks = plan["sinks"]
            if not sinks or any(k != "RESULT SINK" for k in sinks):
                raise AdapterError(
                    f"read-only: StarRocks plans this with {', '.join(sinks) or 'no result sink'}, not only a RESULT SINK; refused"
                )
        try:
            cols, rows = self._run(sql, timeout=timeout_seconds, max_rows=max_rows)
        except Exception as e:
            msg = str(e)[:300]
            if "reached its timeout" in msg or "timeout" in msg.lower() and "query" in msg.lower():
                msg = f"statement timeout after {timeout_seconds}s ({msg})"
            raise AdapterError(f"StarRocks error: {msg}") from e
        return QueryResult(
            columns=cols,
            rows=[[jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=self.conf.database,
        )

    def list_tables(self) -> list[dict]:
        marks = ", ".join(["%s"] * len(SYSTEM_DATABASES))
        _, rows = self._run(
            "SELECT table_schema, table_name, COALESCE(table_rows, 0) FROM information_schema.tables "
            f"WHERE table_schema NOT IN ({marks}) ORDER BY 1, 2",
            SYSTEM_DATABASES,
        )
        return [{"database": self.default_catalog, "schema": s, "name": t, "rows": int(n or 0)} for s, t, n in rows]

    def describe_table(self, table: str) -> list[dict]:
        parts = [p.strip("`") for p in table.split(".")]
        name = parts[-1]
        schema = parts[-2] if len(parts) >= 2 else self.conf.database
        _, rows = self._run(
            "SELECT column_name, column_type FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (schema, name),
        )
        return [{"name": c, "type": t} for c, t in rows]

    def close(self) -> None:
        self._conns.close_all()
