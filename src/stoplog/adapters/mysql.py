"""MySQL and MariaDB adapter (PyMySQL). The flavor is read from ``VERSION()``.

- Pre-flight estimate: ``EXPLAIN FORMAT=JSON`` (plans only). On MySQL, every table
  access reports ``data_read_per_join``, the bytes the optimizer expects to read for
  that table across the join; Stoplog sums them. MariaDB has no byte figure, so it uses
  rows x loops x the table's ``AVG_ROW_LENGTH``. Both are optimizer guesses, so the
  tier is ``heuristic``. Neither engine bills per query; USD is a scan-price proxy.
- Read-only at two layers: every query runs in ``START TRANSACTION READ ONLY`` and is
  rolled back afterwards.
- Run-time backstops: ``max_execution_time`` (MySQL, milliseconds, SELECT only) or
  ``max_statement_time`` (MariaDB, seconds), set on the session before each query.
- Parser agreement: the session pins ``sql_mode`` without ``ANSI_QUOTES`` and
  ``NO_BACKSLASH_ESCAPES``, which is how sqlglot's mysql dialect reads quotes and
  backslashes. The AST guard also blocks ``/*! ... */`` comments (MySQL runs them) and
  ``/*+ ... */`` hints (which can lift the time limit).
- Preflight: refuses users holding anything other than SELECT, SHOW VIEW, SHOW
  DATABASES or USAGE, directly or through granted roles, unless ``allow_write_grants``.
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any, Callable

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PerThread, PreflightError, QueryResult, jsonable

SAFE_PRIVILEGES = {"SELECT", "SHOW VIEW", "SHOW DATABASES", "USAGE"}
#: Strict, predictable parsing: no ANSI_QUOTES ("..." stays a string) and backslash
#: escapes on, matching sqlglot's mysql dialect.
SQL_MODE = "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION"
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}


def parse_size(v: Any) -> int:
    """MySQL EXPLAIN sizes: 123, "13K", "1.5G"."""
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*([0-9.]+)\s*([KMGTP]?)i?B?\s*", str(v))
    if not m:
        raise ValueError(f"unrecognised size {v!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def _split_privileges(text: str) -> list[str]:
    text = re.sub(r"\([^)]*\)", "", text)  # column lists: SELECT (a, b)
    return [p.strip().upper() for p in text.split(",") if p.strip()]


def grant_problems(lines: list[str], safe: set[str] | None = None) -> tuple[list[str], list[str]]:
    """Return (problems, granted roles) from SHOW GRANTS output (MySQL, MariaDB and
    StarRocks share the format). `safe` is the set of privileges that are not problems."""
    safe = SAFE_PRIVILEGES if safe is None else safe
    problems, roles = [], []
    for line in lines:
        m = re.match(r"\s*GRANT\s+(.*?)\s+ON\s+(.+?)\s+TO\s", line, re.I | re.S)
        if m:
            privs, target = m.group(1), m.group(2)
            if privs.upper().startswith("PROXY"):
                problems.append(f"PROXY on {target}")
                continue
            for p in _split_privileges(privs):
                if p not in safe:
                    problems.append(f"{p} on {target}")
            if re.search(r"WITH\s+GRANT\s+OPTION", line, re.I):
                problems.append(f"GRANT OPTION on {target}")
            continue
        m = re.match(r"\s*GRANT\s+(.+?)\s+TO\s", line, re.I | re.S)
        if m:  # role grant: GRANT `r`@`%` TO `u`@`%`  (MariaDB: GRANT `r` TO `u`@`%`)
            roles += [r.strip() for r in m.group(1).split(",")]
            continue
        problems.append(f"unrecognised grant line: {line[:120]}")
    return problems, roles


class MySQLAdapter(Adapter):
    dialect = "mysql"
    name = "mysql"
    supports_routing = False

    def __init__(self, conf, connect_fn: Callable[[], Any]):
        self.conf = conf
        self._connect_fn = connect_fn
        self._conns = PerThread()
        self._lock = threading.Lock()  # guards shared caches only
        self.flavor = "mysql"
        self.version = ""
        self.default_catalog = ""
        self.default_db = conf.database

    @classmethod
    def connect(cls, conf) -> "MySQLAdapter":
        try:
            import pymysql  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the MySQL extra: pip install 'stoplog[mysql]'") from e

        def connect_fn():
            kw: dict = dict(host=conf.host, port=conf.port, user=conf.user, password=conf.password or "",
                            database=conf.database, connect_timeout=conf.connect_timeout, autocommit=True,
                            charset="utf8mb4", program_name="stoplog")
            if conf.ssl_ca:
                kw["ssl"] = {"ca": conf.ssl_ca}
            return pymysql.connect(**kw)

        return cls(conf, connect_fn)

    @property
    def _conn_obj(self) -> Any:
        return self._conns.get()

    @_conn_obj.setter
    def _conn_obj(self, conn: Any) -> None:
        self._conns.set(conn)

    # ------------------------------------------------------------------
    def _conn(self):
        if self._conn_obj is None or not getattr(self._conn_obj, "open", True):
            conn = self._connect_fn()
            cur = conn.cursor()
            cur.execute("SELECT VERSION()")
            self.version = str(cur.fetchone()[0])
            self.flavor = "mariadb" if "mariadb" in self.version.lower() else "mysql"
            cur.execute("SET SESSION sql_mode = %s", (SQL_MODE,))
            if self.conf.read_only:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.close()
            self._conn_obj = conn
        return self._conn_obj

    def _set_timeout(self, cur, seconds: float) -> None:
        if self.flavor == "mariadb":
            cur.execute("SET SESSION max_statement_time = %s", (float(seconds),))
        else:
            cur.execute("SET SESSION max_execution_time = %s", (int(seconds * 1000),))

    def _run(self, sql: str, params: tuple | None = None, *, timeout: float = 30, max_rows: int | None = None,
             read_only: bool | None = None) -> tuple[list[str], list[tuple]]:
        import pymysql  # type: ignore

        read_only = self.conf.read_only if read_only is None else read_only
        conn = self._conn()
        try:
            conn.ping(reconnect=False)
        except Exception:
            self._conn_obj = None
            conn = self._conn()
        cur = conn.cursor(pymysql.cursors.SSCursor) if max_rows is not None else conn.cursor()
        try:
            self._set_timeout(cur, timeout)
            cur.execute("START TRANSACTION READ ONLY" if read_only else "START TRANSACTION")
            try:
                cur.execute(sql, params) if params else cur.execute(sql)
                cols = [d[0] for d in (cur.description or [])]
                if not cur.description:
                    rows: list = []
                elif max_rows is not None:
                    rows = list(cur.fetchmany(max_rows + 1))
                else:
                    rows = list(cur.fetchall())
            finally:
                try:
                    cur.close()  # drains an unbuffered result
                except Exception:
                    self._conn_obj = None
                if self._conn_obj is not None:
                    c2 = conn.cursor()
                    c2.execute("ROLLBACK")
                    c2.close()
            return cols, rows
        except Exception:
            try:
                conn.rollback()
            except Exception:
                self._conn_obj = None
            raise

    # ------------------------------------------------------------------
    def preflight(self) -> list[str]:
        warnings: list[str] = []
        try:
            _, who = self._run("SELECT CURRENT_USER()")
            _, grants = self._run("SHOW GRANTS")
        except Exception as e:
            raise PreflightError(f"could not verify the {self.flavor} user (fail-closed): {e}") from e
        user = who[0][0] if who else "?"
        lines = [str(g[0]) for g in grants]
        if self.conf.allow_write_grants:
            warnings.append("allow_write_grants is on: the user's grants were not checked.")
        else:
            problems, roles = grant_problems(lines)
            if roles and self.flavor == "mysql":
                # A user may read its own roles' privileges only through USING.
                try:
                    _, rg = self._run("SHOW GRANTS FOR CURRENT_USER() USING " + ", ".join(roles))
                except Exception as e:
                    raise PreflightError(f"could not read the privileges of roles {roles} (fail-closed): {e}") from e
                p2, _r2 = grant_problems([str(g[0]) for g in rg])
                problems += [f"{p} (via roles)" for p in p2 if p not in problems]
            seen: set[str] = set()
            while roles and self.flavor == "mariadb":
                role = roles.pop()
                if role in seen or len(seen) > 50:
                    continue
                seen.add(role)
                try:
                    _, rg = self._run(f"SHOW GRANTS FOR {role}")
                except Exception as e:
                    raise PreflightError(f"could not read grants of role {role} (fail-closed): {e}") from e
                p2, r2 = grant_problems([str(g[0]) for g in rg])
                problems += [f"{p} (via role {role})" for p in p2]
                roles += r2
            if problems:
                raise PreflightError(
                    f"user {user} has write or admin privileges (set allow_write_grants: true only if intended): "
                    + "; ".join(problems[:10])
                )
        if not self.conf.read_only:
            warnings.append("read_only is off: queries do not run in a read-only transaction.")
        if self.flavor == "mysql":
            warnings.append("max_execution_time applies to SELECT statements only on MySQL.")
        return warnings

    # ------------------------------------------------------------------
    def estimate(self, sql: str) -> CostEstimate:
        try:
            _, rows = self._run("EXPLAIN FORMAT=JSON " + sql)
            plan = json.loads(rows[0][0])
        except Exception as e:
            return CostEstimate.failed(f"{self.flavor}.explain", f"{type(e).__name__}: {str(e)[:300]}")
        tables: list[dict] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                t = node.get("table")
                if isinstance(t, dict) and "table_name" in t:
                    tables.append(t)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(plan)
        scans = []
        total = 0
        try:
            if self.flavor == "mysql":
                for t in tables:
                    ci = t.get("cost_info") or {}
                    if "data_read_per_join" not in ci:
                        if t.get("message") or t.get("access_type") is None:
                            continue  # e.g. "no matching row", impossible WHERE
                        raise ValueError(f"no data_read_per_join for {t.get('table_name')}")
                    b = parse_size(ci["data_read_per_join"])
                    total += b
                    scans.append({"table": t.get("table_name"), "rows": t.get("rows_examined_per_scan"), "bytes": b})
                cost = float((plan.get("query_block", {}).get("cost_info") or {}).get("query_cost", 0) or 0)
            else:
                widths = self._row_widths()
                for t in tables:
                    name = str(t.get("table_name"))
                    rows_ = float(t.get("rows") or 0) * float(t.get("loops") or 1)
                    width = widths.get(name.lower(), 0)
                    if name.startswith("<") or "materialized" in name:  # derived tables: inner tables are counted
                        continue
                    b = int(rows_ * max(width, 1))
                    total += b
                    scans.append({"table": name, "rows": rows_, "bytes": b})
                cost = float(plan.get("query_block", {}).get("cost") or 0)
        except (TypeError, ValueError) as e:
            return CostEstimate.failed(f"{self.flavor}.explain", f"could not read EXPLAIN output: {e}")
        return CostEstimate(
            bytes=total,
            usd=bytes_to_usd(total, self.conf.usd_per_tib),
            accuracy="heuristic",
            source=f"{self.flavor}.explain",
            details={
                "query_cost": cost,
                "scans": scans[:50],
                "usd_per_tib": self.conf.usd_per_tib,
                "note": f"Optimizer estimate of bytes read. {'MySQL' if self.flavor == 'mysql' else 'MariaDB'} does not bill per query; USD is a scan-price proxy.",
            },
        )

    def _row_widths(self) -> dict[str, int]:
        _, rows = self._run(
            "SELECT table_name, COALESCE(avg_row_length, 0) FROM information_schema.tables WHERE table_schema = DATABASE()"
        )
        return {str(n).lower(): int(w or 0) for n, w in rows}

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None) -> QueryResult:
        if warehouse:
            raise AdapterError(f"{self.flavor} adapter cannot route to another warehouse")
        try:
            cols, rows = self._run(sql, timeout=timeout_seconds, max_rows=max_rows)
        except Exception as e:
            msg = str(e)[:300]
            if any(s in msg for s in ("3024", "maximum statement execution time exceeded", "1969", "Query execution was interrupted")):
                msg = f"statement timeout after {timeout_seconds}s ({msg})"
            raise AdapterError(f"{self.flavor} error: {msg}") from e
        return QueryResult(
            columns=cols,
            rows=[[jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            warehouse=self.conf.database,
        )

    def list_tables(self) -> list[dict]:
        _, rows = self._run(
            "SELECT table_schema, table_name, COALESCE(table_rows, 0) FROM information_schema.tables "
            "WHERE table_schema NOT IN ('mysql', 'sys', 'performance_schema', 'information_schema') ORDER BY 1, 2"
        )
        return [{"database": "", "schema": s, "name": t, "rows": int(n)} for s, t, n in rows]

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
