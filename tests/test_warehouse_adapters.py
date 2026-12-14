"""Snowflake, BigQuery and Databricks adapters against MOCKED clients.

No real warehouse credentials are used here. These tests pin down the SQL each adapter
sends, how it reads dry-run output, and that unsafe identities are refused. They do
not prove behaviour against a live warehouse; see docs/TESTING.md.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from stoplog.adapters.base import AdapterError, PreflightError
from stoplog.adapters.bigquery import BigQueryAdapter
from stoplog.adapters.databricks import DatabricksAdapter, parse_explain_cost
from stoplog.adapters.snowflake import SnowflakeAdapter
from stoplog.config import BigQueryConnection, DatabricksConnection, SnowflakeConnection, load_connection
from stoplog.engine import Guard


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows: list = []
        self.sfqid = "01abc"
        self.query_id = "dbq-1"

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        for pattern, (cols, rows) in self.conn.responses.items():
            if sql.startswith(pattern):
                if isinstance(rows, Exception):
                    raise rows
                self.description = [(c,) for c in cols]
                self._rows = list(rows)
                return self
        self.description, self._rows = [], []
        return self

    def fetchall(self):
        return self._rows

    def fetchmany(self, n):
        return self._rows[:n]

    def close(self):
        pass


class FakeConn:
    def __init__(self, responses, name=None):
        self.responses = responses
        self.log: list = []
        self.name = name

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


# ---------------------------------------------------------------- Snowflake


def sf_conf(**kw):
    base = dict(type="snowflake", account="acme", user="agent", role="AGENT_RO", warehouse="AGENT_WH", warehouse_size="X-SMALL", credit_usd=3.0)
    base.update(kw)
    return SnowflakeConnection.model_validate(base)


SF_SESSION = "SELECT CURRENT_SECONDARY_ROLES()"
NO_SECONDARY = '{"roles":"","value":""}'


def sf_adapter(responses, session=(NO_SECONDARY, "AGENT_RO"), **kw):
    """A Snowflake adapter on fake connections. Each connection first answers the
    adapter's session check (secondary roles, current role) with `session`."""
    conns: dict = {}
    merged = {SF_SESSION: (["S", "R"], [session]), **responses}

    def connect(wh):
        conns[wh] = FakeConn(merged, wh)
        return conns[wh]

    return SnowflakeAdapter(sf_conf(**kw), connect), conns


def sf_log(conn):
    """The statements a fake connection received after its session check."""
    log = conn.log
    assert log[0] == ("USE SECONDARY ROLES NONE", None) and log[1][0].startswith(SF_SESSION), log[:2]
    return log[2:]


SF_OK = {
    "SELECT CURRENT_ROLE()": (["R", "W"], [("AGENT_RO", "AGENT_WH")]),
    'SHOW GRANTS TO ROLE "AGENT_RO"': (["created_on", "privilege", "granted_on", "name"], [("x", "USAGE", "WAREHOUSE", "AGENT_WH"), ("x", "SELECT", "TABLE", "DB.S.ORDERS"), ("x", "USAGE", "ROLE", "READER")]),
    'SHOW GRANTS TO ROLE "READER"': (["created_on", "privilege", "granted_on", "name"], [("x", "SELECT", "VIEW", "DB.S.V")]),
}


def test_snowflake_role_is_required():
    with pytest.raises(Exception):
        SnowflakeConnection.model_validate(dict(type="snowflake", account="a", user="u", warehouse="w"))


def test_snowflake_preflight_accepts_read_only_role():
    ad, _ = sf_adapter(SF_OK)
    assert ad.preflight() == []


@pytest.mark.parametrize("role", ["ACCOUNTADMIN", "SYSADMIN", "SECURITYADMIN", "accountadmin", '"ORGADMIN"'])
def test_snowflake_preflight_refuses_admin_roles_before_connecting(role):
    ad, conns = sf_adapter({}, role=role)
    with pytest.raises(PreflightError, match="admin"):
        ad.preflight()
    assert conns == {}  # refused by name: no sign-in with an admin role at all


def test_snowflake_preflight_refuses_admin_session_role():
    ad, _ = sf_adapter({"SELECT CURRENT_ROLE()": (["R", "W"], [("ACCOUNTADMIN", "W")])})
    with pytest.raises(PreflightError, match="admin"):
        ad.preflight()


def test_snowflake_every_connection_turns_secondary_roles_off():
    ad, conns = sf_adapter(SF_OK)
    ad.preflight()
    ad.execute("SELECT 1", timeout_seconds=5, max_rows=1, warehouse="CAPPED")
    for conn in conns.values():
        sf_log(conn)  # USE SECONDARY ROLES NONE, then the check, before anything else


@pytest.mark.parametrize("secondary", ['{"roles":"STOPLOG_RW","value":"STOPLOG_RW"}', '{"roles":"ALL","value":""}', "not json", None, "{}"])
def test_snowflake_active_secondary_roles_fail_closed(secondary):
    ad, _ = sf_adapter(SF_OK, session=(secondary, "AGENT_RO"))
    with pytest.raises(AdapterError, match="fail-closed"):
        ad.execute("SELECT 1", timeout_seconds=5, max_rows=1)
    e = ad.estimate("SELECT 1")
    assert not e.ok and "fail-closed" in e.error
    with pytest.raises(PreflightError, match="fail-closed"):
        ad.preflight()


def test_snowflake_session_on_another_role_fails_closed():
    ad, _ = sf_adapter(SF_OK, session=(NO_SECONDARY, "STOPLOG_RW"))
    with pytest.raises(AdapterError, match="not AGENT_RO"):
        ad.execute("SELECT 1", timeout_seconds=5, max_rows=1)


def test_snowflake_secondary_roles_command_error_fails_closed():
    ad, _ = sf_adapter({"USE SECONDARY ROLES": ([], RuntimeError("unsupported"))})
    with pytest.raises(AdapterError, match="secondary roles"):
        ad.execute("SELECT 1", timeout_seconds=5, max_rows=1)


def test_snowflake_refuses_write_grants_on_public():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "PUBLIC"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "INSERT", "TABLE", "DB.S.LOG")])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match="INSERT on TABLE DB.S.LOG"):
        ad.preflight()


def test_snowflake_refuses_write_grants_through_database_roles():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "READER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "USAGE", "DATABASE_ROLE", "DB.WRITER")])
    resp['SHOW GRANTS TO DATABASE ROLE "DB"."WRITER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "UPDATE", "TABLE", "DB.S.ORDERS")])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match="UPDATE"):
        ad.preflight()


@pytest.mark.parametrize("priv", ["CREATE TABLE", "APPLY TAG", "MANAGE WAREHOUSES", "EXECUTE ALERT", "WRITE", "IMPORT SHARE", "OWNERSHIP"])
def test_snowflake_refuses_other_write_privileges(priv):
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "READER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", priv, "SCHEMA", "DB.S")])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match=priv):
        ad.preflight()


@pytest.mark.parametrize("priv", ["SELECT", "USAGE", "IMPORTED PRIVILEGES", "MONITOR", "READ", "REFERENCE_USAGE"])
def test_snowflake_accepts_read_privileges(priv):
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "READER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", priv, "DATABASE", "DB")])
    ad, _ = sf_adapter(resp)
    assert ad.preflight() == []


def test_snowflake_connection_per_thread():
    import threading

    opened: list = []

    def connect(wh):
        c = FakeConn({SF_SESSION: (["S", "R"], [(NO_SECONDARY, "AGENT_RO")])}, wh)
        opened.append(c)
        return c

    ad = SnowflakeAdapter(sf_conf(), connect)
    ad.estimate("SELECT 1")
    ad.estimate("SELECT 2")
    t = threading.Thread(target=lambda: ad.estimate("SELECT 3"))
    t.start()
    t.join()
    assert len(opened) == 2  # one for this thread (reused), one for the other thread


def test_snowflake_preflight_refuses_inherited_write_grants():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "READER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "DELETE", "TABLE", "DB.S.ORDERS")])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match="DELETE"):
        ad.preflight()


def test_snowflake_preflight_refuses_inherited_admin_role():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "READER"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "USAGE", "ROLE", "SYSADMIN")])
    resp['SHOW GRANTS TO ROLE "SYSADMIN"'] = (["created_on", "privilege", "granted_on", "name"], [])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match="SYSADMIN"):
        ad.preflight()


def test_snowflake_preflight_fails_closed_on_error():
    ad, _ = sf_adapter({"SELECT CURRENT_ROLE()": ([], RuntimeError("network"))})
    with pytest.raises(PreflightError, match="fail-closed"):
        ad.preflight()


def test_snowflake_estimate_from_explain_json():
    plan = {"GlobalStats": {"partitionsTotal": 1000, "partitionsAssigned": 40, "bytesAssigned": 200 * 1024**3}, "Operations": []}
    ad, conns = sf_adapter({"EXPLAIN USING JSON": (["plan"], [(json.dumps(plan),)])})
    e = ad.estimate("SELECT id FROM orders")
    assert e.ok and e.source == "snowflake.explain" and e.accuracy == "heuristic"
    # 40 of 1000 partitions assigned: pruning happened, so bytes are widened 4x.
    assert e.bytes == 800 * 1024**3 and e.details["bytes_assigned"] == 200 * 1024**3 and e.details["pruned_scan_factor"] == 4.0
    assert e.details["partitions_assigned"] == 40 and e.details["bytes_accuracy"] == "planner_estimate"
    # 800 GiB at 512 MiB/s per credit-hour on X-SMALL (1 credit/h): 1600 s ≈ 0.444 credits ≈ $1.33
    assert e.usd == pytest.approx(1.3333, rel=0.01)
    assert sf_log(conns[None])[0][0] == "EXPLAIN USING JSON SELECT id FROM orders"


@pytest.mark.parametrize("assigned, p_assigned, p_total, factor, expected", [
    (100, 10, 10, 4.0, 100),     # no pruning: bytesAssigned as is
    (100, 1, 24, 4.0, 400),      # pruned: widened 4x
    (100, 20, 24, 4.0, 120),     # capped at the whole table (24/20 of assigned)
    (100, 1, 24, 1.0, 100),      # factor 1 turns widening off
    (0, 0, 24, 4.0, 0),          # everything pruned
    (100, 0, 0, 4.0, 100),       # no partition stats
])
def test_snowflake_pruned_scan_bytes(assigned, p_assigned, p_total, factor, expected):
    from stoplog.adapters.snowflake import _pruned_scan_bytes
    assert _pruned_scan_bytes(assigned, p_assigned, p_total, factor)[0] == expected


@pytest.mark.parametrize("gs", [{"bytesAssigned": -1}, {"bytesAssigned": 10, "partitionsTotal": -3, "partitionsAssigned": 1},
                                {"bytesAssigned": "lots"}])
def test_snowflake_malformed_explain_stats_fail_the_estimate(gs):
    ad, _ = sf_adapter({"EXPLAIN USING JSON": (["plan"], [(json.dumps({"GlobalStats": gs}),)])})
    assert not ad.estimate("SELECT 1").ok


def test_snowflake_estimate_errors_are_failed_estimates():
    ad, _ = sf_adapter({"EXPLAIN USING JSON": ([], RuntimeError("SQL compilation error: Object 'X' does not exist"))})
    e = ad.estimate("SELECT * FROM x")
    assert not e.ok and "does not exist" in e.error


def test_snowflake_execute_sets_timeout_tag_and_routes():
    ad, conns = sf_adapter({"SELECT id": (["ID"], [(1,), (2,), (3,)])})
    r = ad.execute("SELECT id FROM t LIMIT 2", timeout_seconds=45, max_rows=2, tags={"agent_id": "a1"})
    log = sf_log(conns[None])
    assert log[0] == ("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = %s", (45,))
    assert log[1][0] == "ALTER SESSION SET QUERY_TAG = %s" and json.loads(log[1][1][0])["agent_id"] == "a1"
    assert r.rows == [[1], [2]] and r.truncated and r.query_id == "01abc"
    ad.execute("SELECT id FROM t", timeout_seconds=120, max_rows=10, warehouse="AGENT_CAPPED_XS")
    assert "AGENT_CAPPED_XS" in conns  # separate connection bound to the capped warehouse


def test_snowflake_guard_routes_heavy_query(policy_factory):
    plan = {"GlobalStats": {"partitionsTotal": 10, "partitionsAssigned": 10, "bytesAssigned": 2000 * 1024**3}}
    ad, conns = sf_adapter({"EXPLAIN USING JSON": (["plan"], [(json.dumps(plan),)]), "SELECT": (["N"], [(1,)])})
    p = policy_factory(routing={"heavy_query_usd": 1.0, "warehouse": "AGENT_CAPPED_XS"}, cost={"approval_usd": 5, "max_usd": 10})
    o = Guard(p, ad).run("SELECT count(*) AS n FROM orders", agent_id="a", session_id="s")
    assert o.status == "routed" and "AGENT_CAPPED_XS" in conns


# ----------------------------------------------------------------- BigQuery


def _tref(table_id, dataset="sales", project="proj"):
    return SimpleNamespace(project=project, dataset_id=dataset, table_id=table_id)


class FakeBQJob:
    def __init__(self, bytes_processed=0, statement_type="SELECT", rows=None, billed=None, tables=None, routines=None,
                 raise_on_result=None):
        self.total_bytes_processed = bytes_processed
        self.statement_type = statement_type
        self.total_bytes_billed = billed
        self.referenced_tables = [_tref(t) for t in (tables or [])]
        self._properties = {"statistics": {"query": {"referencedRoutines": routines or []}}}
        self.job_id = "job_1"
        self.cache_hit = False
        self.location = "US"
        self.cancelled = False
        self._rows = rows or []
        self._raise = raise_on_result

    def result(self, max_results=None, timeout=None):
        if self._raise:
            raise self._raise
        return _Iter(self._rows[:max_results])

    def cancel(self):
        self.cancelled = True


class _Iter(list):
    schema = [SimpleNamespace(name="n")]


class FakeBQClient:
    def __init__(self, dry=None, real=None, raise_on_dry=None, tables=None, routines=None, datasets=None, table_perms=None):
        self.calls: list = []
        self.dry, self.real, self.raise_on_dry = dry, real, raise_on_dry or None
        self.tables = tables or {}  # "proj.sales.t" -> SimpleNamespace(table_type, clustering_fields, schema)
        self.routines = routines or {}
        self.datasets = datasets or {}  # "proj.sales" -> list of access entries
        self.table_perms = table_perms or {}  # "proj.sales.t" -> granted permissions

    def query(self, sql, job_config=None):
        self.calls.append((sql, job_config))
        if job_config.dry_run:
            if self.raise_on_dry:
                raise self.raise_on_dry
            return self.dry
        return self.real

    def get_table(self, key):
        return self.tables.get(key) or SimpleNamespace(table_type="TABLE", clustering_fields=None, schema=[])

    def get_routine(self, key):
        return self.routines[key]

    def get_dataset(self, key):
        return SimpleNamespace(access_entries=self.datasets.get(key, []))

    def list_tables(self, ds, max_results=None):
        p, d = ds.split(".")
        return [_tref(k.split(".")[-1], d, p) for k in self.table_perms if k.startswith(ds + ".")] or [_tref("orders", d, p)]

    def test_iam_permissions(self, table, permissions):
        return {"permissions": [x for x in self.table_perms.get(table, []) if x in permissions]}


class FakeHTTP:
    def __init__(self, granted=(), status=200):
        self.granted, self.status, self.calls = list(granted), status, []

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        granted = [p for p in self.granted if p in json["permissions"]]
        return SimpleNamespace(status_code=self.status, text="denied", json=lambda: {"permissions": granted})


def bq_adapter(client, http=None, identity="stoplog-ro@proj.iam.gserviceaccount.com", **kw):
    # Skip per test, not per module: a module-level importorskip here used to skip
    # the Snowflake and Databricks tests below it too.
    bigquery = pytest.importorskip("google.cloud.bigquery")
    conf = BigQueryConnection.model_validate({"type": "bigquery", "project": "proj", "default_dataset": "sales",
                                              "credentials_file": "/dev/null", **kw})
    return BigQueryAdapter(conf, client, bigquery, http=http, identity=identity)


def test_bigquery_dry_run_estimate_is_exact():
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=2 * 1024**4, tables=["events"]))
    e = bq_adapter(client).estimate("SELECT * FROM events")
    assert e.accuracy == "exact" and e.bytes == 2 * 1024**4 and e.usd == pytest.approx(12.5, rel=1e-4)
    cfg = client.calls[0][1]
    assert cfg.dry_run is True and cfg.use_query_cache is False
    assert cfg.default_dataset.dataset_id == "sales"


def test_bigquery_minimum_billing_is_per_referenced_table():
    one = bq_adapter(FakeBQClient(dry=FakeBQJob(bytes_processed=1, tables=["a"]))).estimate("SELECT 1 FROM a")
    three = bq_adapter(FakeBQClient(dry=FakeBQJob(bytes_processed=3, tables=["a", "b", "c"]))).estimate("SELECT 1 FROM a, b, c")
    assert one.details["billed_bytes_upper"] >= 10 * 1024**2
    assert three.details["billed_bytes_upper"] >= 30 * 1024**2
    assert three.usd > 2.5 * one.usd


def test_bigquery_backstop_covers_the_per_table_minimum(policy_factory):
    """Three tiny tables bill at least 30 MB; a backstop of estimate + 10 MiB would fail
    the job, so the ceiling starts from the billed upper bound."""
    real = FakeBQJob(billed=30 * 1024**2, rows=[SimpleNamespace(values=lambda: [1])])
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=3000, tables=["orders", "customers", "regions"]), real=real)
    o = Guard(policy_factory(), bq_adapter(client)).run(
        "SELECT count(*) AS n FROM orders o JOIN customers c ON o.customer_id = c.customer_id JOIN regions r ON r.id = c.region_id",
        agent_id="a", session_id="s")
    assert o.executed, o.reasons
    assert client.calls[-1][1].maximum_bytes_billed >= 30 * 1024**2


def test_bigquery_clustered_and_external_tables_are_not_exact():
    tables = {"proj.sales.events": SimpleNamespace(table_type="TABLE", clustering_fields=["user_id"], schema=[]),
              "proj.sales.ext": SimpleNamespace(table_type="EXTERNAL", clustering_fields=None, schema=[])}
    c = bq_adapter(FakeBQClient(dry=FakeBQJob(bytes_processed=10**9, tables=["events"]), tables=tables)).estimate("SELECT 1 FROM events")
    assert c.accuracy == "upper_bound" and c.details["clustered_tables"] == ["sales.events"]
    x = bq_adapter(FakeBQClient(dry=FakeBQJob(bytes_processed=10**9, tables=["ext"]), tables=tables)).estimate("SELECT 1 FROM ext")
    assert x.accuracy == "heuristic"


def test_bigquery_information_schema_and_unreadable_tables_lower_the_tier():
    """Found live: dry runs list INFORMATION_SCHEMA views as referenced tables, and
    get_table on them is a 404. That must not fail the estimate."""
    class NoMeta(FakeBQClient):
        def get_table(self, key):
            raise RuntimeError("404 Not found: Dataset proj:sales.INFORMATION_SCHEMA")
    meta = FakeBQJob(bytes_processed=0, tables=[])
    meta.referenced_tables = [_tref("TABLES", "sales.INFORMATION_SCHEMA")]
    e = bq_adapter(NoMeta(dry=meta)).estimate("SELECT table_name FROM sales.INFORMATION_SCHEMA.TABLES")
    assert e.ok and e.accuracy == "upper_bound" and e.details["billed_bytes_upper"] >= 10 * 1024**2
    e = bq_adapter(NoMeta(dry=FakeBQJob(bytes_processed=10, tables=["orders"]))).estimate("SELECT 1 FROM orders")
    assert e.ok and e.accuracy == "heuristic"


def test_bigquery_upper_bound_estimates_keep_the_byte_backstop(policy_factory):
    tables = {"proj.sales.events": SimpleNamespace(table_type="TABLE", clustering_fields=["user_id"], schema=[])}
    real = FakeBQJob(billed=10 * 1024**2, rows=[SimpleNamespace(values=lambda: [7])])
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=1024**3, tables=["events"]), real=real, tables=tables)
    o = Guard(policy_factory(), bq_adapter(client)).run("SELECT count(*) AS n FROM events", agent_id="a", session_id="s")
    assert o.executed and client.calls[-1][1].maximum_bytes_billed is not None


@pytest.mark.parametrize("routine, why", [
    (SimpleNamespace(remote_function_options=object(), language="SQL"), "remote function"),
    (SimpleNamespace(remote_function_options=None, language="PYTHON"), "PYTHON routine"),
])
def test_bigquery_remote_and_python_routines_fail_the_estimate(routine, why, policy_factory):
    ref = {"projectId": "proj", "datasetId": "sales", "routineId": "enrich"}
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=100, tables=["orders"], routines=[ref]),
                          routines={"proj.sales.enrich": routine})
    e = bq_adapter(client).estimate("SELECT sales.enrich(note) AS x FROM orders")
    assert not e.ok and why in e.error
    o = Guard(policy_factory(), bq_adapter(client)).run("SELECT sales.enrich(note) AS x FROM orders", agent_id="a", session_id="s")
    assert o.status == "blocked" and not o.executed


def test_bigquery_sql_and_javascript_udfs_are_allowed():
    refs = [{"projectId": "proj", "datasetId": "sales", "routineId": "f"}, {"projectId": "proj", "datasetId": "sales", "routineId": "g"}]
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=100, tables=["orders"], routines=refs),
                          routines={"proj.sales.f": SimpleNamespace(remote_function_options=None, language="SQL"),
                                    "proj.sales.g": SimpleNamespace(remote_function_options=None, language="JAVASCRIPT")})
    e = bq_adapter(client).estimate("SELECT sales.f(id), sales.g(id) FROM orders")
    assert e.ok and e.details["routines"] == 2


def test_bigquery_dry_run_error_fails():
    e = bq_adapter(FakeBQClient(raise_on_dry=RuntimeError("Not found: Table proj:sales.x"))).estimate("SELECT 1 FROM x")
    assert not e.ok and "Not found" in e.error


def test_bigquery_execute_sets_byte_cap_timeout_and_labels():
    real = FakeBQJob(billed=20 * 1024**2)
    real._rows = _Iter([SimpleNamespace(values=lambda: [1]), SimpleNamespace(values=lambda: [2])])
    client = FakeBQClient(dry=FakeBQJob(), real=real)
    r = bq_adapter(client).execute("SELECT n FROM t", timeout_seconds=30, max_rows=1, tags={"agent_id": "Claude Desktop"}, max_bytes_billed=12345)
    assert client.calls[0][1].dry_run is True  # the statement type is checked first
    cfg = client.calls[1][1]
    assert int(cfg.maximum_bytes_billed) == 12345 and int(cfg.job_timeout_ms) == 30000
    assert cfg.labels["agent_id"] == "claude_desktop"
    assert r.rows == [[1]] and r.truncated and r.actual_bytes == 20 * 1024**2 and r.actual_usd is not None


def test_bigquery_execute_reuses_the_estimate_statement_type():
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=100, tables=["t"]), real=FakeBQJob(billed=0))
    ad = bq_adapter(client)
    ad.estimate("SELECT n FROM t")
    ad.execute("SELECT n FROM t", timeout_seconds=30, max_rows=1)
    assert [bool(c[1].dry_run) for c in client.calls] == [True, False]


@pytest.mark.parametrize("stype", ["SCRIPT", "DROP_TABLE", "CREATE_TABLE_AS_SELECT", "INSERT", None])
def test_bigquery_execute_refuses_anything_but_select(stype):
    """BigQuery runs `SELECT 1; DROP TABLE t` as a script, so the adapter refuses any
    non-SELECT statement type itself, under the AST guard."""
    client = FakeBQClient(dry=FakeBQJob(statement_type=stype), real=FakeBQJob())
    with pytest.raises(AdapterError, match="not SELECT"):
        bq_adapter(client).execute("SELECT 1; DROP TABLE t", timeout_seconds=30, max_rows=1)
    assert all(c[1].dry_run for c in client.calls)


def test_bigquery_execute_allows_writes_only_with_allow_write_grants():
    client = FakeBQClient(dry=FakeBQJob(statement_type="INSERT"), real=FakeBQJob(billed=0))
    bq_adapter(client, allow_write_grants=True).execute("INSERT INTO t VALUES (1)", timeout_seconds=30, max_rows=1)
    assert [bool(c[1].dry_run) for c in client.calls] == [False]


def test_bigquery_client_timeout_cancels_the_job():
    from concurrent.futures import TimeoutError as FutureTimeout
    real = FakeBQJob(raise_on_result=FutureTimeout())
    client = FakeBQClient(dry=FakeBQJob(), real=real)
    with pytest.raises(AdapterError, match="timeout"):
        bq_adapter(client).execute("SELECT n FROM t", timeout_seconds=1, max_rows=1)
    assert real.cancelled


def test_bigquery_guard_blocks_non_select_statement_type(policy_factory):
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=100, statement_type="SCRIPT"))
    ad = bq_adapter(client)
    o = Guard(policy_factory(), ad).run("SELECT 1 AS a", agent_id="a", session_id="s")
    assert o.status == "blocked" and len(client.calls) == 1  # only the dry run


def test_bigquery_guard_end_to_end_with_backstop(policy_factory):
    real = FakeBQJob(billed=10 * 1024**2)
    real._rows = _Iter([SimpleNamespace(values=lambda: [7])])
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=1024**3, tables=["orders"]), real=real)
    o = Guard(policy_factory(), bq_adapter(client)).run("SELECT count(*) AS n FROM `proj.sales.orders`", agent_id="a", session_id="s")
    assert o.status == "rewritten" and o.result.rows == [[7]]
    real_cfg = client.calls[1][1]
    billed = 1024**3 + 11 * 1024**2
    assert real_cfg.maximum_bytes_billed == int(billed * 1.2) + 10 * 1024**2


def test_bigquery_cannot_route(policy_factory):
    client = FakeBQClient(dry=FakeBQJob(bytes_processed=1024**4))
    p = policy_factory(routing={"heavy_query_usd": 1, "warehouse": "x"}, cost={"approval_usd": 9, "max_usd": 10})
    assert Guard(p, bq_adapter(client)).run("SELECT 1 AS a", agent_id="a", session_id="s").status == "blocked"


# BigQuery preflight: real IAM checks (mocked here, live in tests/live/test_bigquery.py)


def test_bigquery_preflight_accepts_a_read_only_identity():
    http = FakeHTTP(granted=["bigquery.jobs.create"])
    warnings = bq_adapter(FakeBQClient(), http=http).preflight()
    assert http.calls and "proj:testIamPermissions" in http.calls[0][0]
    assert all("can write" not in w for w in warnings)


@pytest.mark.parametrize("perm", ["bigquery.tables.updateData", "bigquery.datasets.create", "bigquery.tables.delete"])
def test_bigquery_preflight_refuses_project_write_permissions(perm):
    with pytest.raises(PreflightError, match=perm.replace(".", r"\.")):
        bq_adapter(FakeBQClient(), http=FakeHTTP(granted=["bigquery.jobs.create", perm])).preflight()


def test_bigquery_preflight_write_permissions_allowed_explicitly():
    w = bq_adapter(FakeBQClient(), http=FakeHTTP(granted=["bigquery.jobs.create", "bigquery.tables.create"]),
                   allow_write_grants=True).preflight()
    assert any("allow_write_grants is on" in x for x in w)


@pytest.mark.parametrize("perm", ["resourcemanager.projects.setIamPolicy", "iam.serviceAccounts.actAs"])
def test_bigquery_preflight_refuses_admin_permissions_even_with_allow_write_grants(perm):
    with pytest.raises(PreflightError, match="admin"):
        bq_adapter(FakeBQClient(), http=FakeHTTP(granted=["bigquery.jobs.create", perm]), allow_write_grants=True).preflight()


def test_bigquery_preflight_refuses_table_write_permissions():
    client = FakeBQClient(table_perms={"proj.sales.orders": ["bigquery.tables.updateData"]})
    with pytest.raises(PreflightError, match=r"table sales\.orders: bigquery\.tables\.updateData"):
        bq_adapter(client, http=FakeHTTP(granted=["bigquery.jobs.create"])).preflight()


@pytest.mark.parametrize("entry", [
    SimpleNamespace(role="WRITER", entity_type="userByEmail", entity_id="stoplog-ro@proj.iam.gserviceaccount.com"),
    SimpleNamespace(role="roles/bigquery.dataEditor", entity_type="iamMember", entity_id="serviceAccount:stoplog-ro@proj.iam.gserviceaccount.com"),
    SimpleNamespace(role="OWNER", entity_type="specialGroup", entity_id="allAuthenticatedUsers"),
])
def test_bigquery_preflight_refuses_dataset_acl_writes(entry):
    """An empty dataset has no table to test, so its access list is read too."""
    client = FakeBQClient(datasets={"proj.sales": [entry]})
    with pytest.raises(PreflightError, match="dataset proj.sales"):
        bq_adapter(client, http=FakeHTTP(granted=["bigquery.jobs.create"])).preflight()


def test_bigquery_preflight_warns_on_group_writers():
    client = FakeBQClient(datasets={"proj.sales": [SimpleNamespace(role="WRITER", entity_type="groupByEmail", entity_id="eng@example.com")]})
    w = bq_adapter(client, http=FakeHTTP(granted=["bigquery.jobs.create"])).preflight()
    assert any("eng@example.com" in x for x in w)


def test_bigquery_preflight_fails_closed_when_iam_cannot_be_tested():
    with pytest.raises(PreflightError, match="fail-closed"):
        bq_adapter(FakeBQClient(), http=FakeHTTP(status=403)).preflight()
    with pytest.raises(PreflightError, match="fail-closed"):
        bq_adapter(FakeBQClient(), http=None).preflight()


def test_bigquery_preflight_needs_job_create():
    with pytest.raises(PreflightError, match="jobUser"):
        bq_adapter(FakeBQClient(), http=FakeHTTP(granted=[])).preflight()


# --------------------------------------------------------------- Databricks

EXPLAIN_COST = """== Optimized Logical Plan ==
Aggregate [status#1], [status#1, count(1) AS n#2L], Statistics(sizeInBytes=1.2 KiB, rowCount=3)
+- Project [status#1], Statistics(sizeInBytes=1.5 GiB)
   +- Relation main.sales.orders[order_id#0L,status#1] parquet, Statistics(sizeInBytes=12.0 GiB, rowCount=9.1E+8)

== Physical Plan ==
AdaptiveSparkPlan isFinalPlan=false
"""


def test_parse_explain_cost_sums_leaf_relations():
    total, leaves = parse_explain_cost(EXPLAIN_COST)
    assert leaves == [12 * 1024**3] and total == 12 * 1024**3
    join = EXPLAIN_COST.replace(
        "   +- Relation main.sales.orders",
        "   +- Relation main.sales.customers[c#3] parquet, Statistics(sizeInBytes=2.0 GiB)\n   +- Relation main.sales.orders",
    )
    assert parse_explain_cost(join)[0] == 14 * 1024**3


def db_adapter(responses, **kw):
    conns: dict = {}

    def connect(path):
        conns[path] = FakeConn(responses, path)
        return conns[path]

    conf = DatabricksConnection.model_validate({"type": "databricks", "server_hostname": "h", "http_path": "/main", "access_token": "t", "routing_http_path": "/capped", **kw})
    return DatabricksAdapter(conf, connect), conns


def test_databricks_estimate():
    ad, conns = db_adapter({"EXPLAIN COST": (["plan"], [(EXPLAIN_COST,)])})
    e = ad.estimate("SELECT status, count(*) FROM orders GROUP BY status")
    assert e.ok and e.accuracy == "heuristic" and e.bytes == 12 * 1024**3
    # 12 GiB / 500 MiB/s = 24.6 s at 12 DBU/h × $0.70 ≈ $0.057
    assert e.usd == pytest.approx(0.0573, rel=0.02)
    assert conns["/main"].log[0][0].startswith("EXPLAIN COST SELECT")


def test_databricks_missing_stats_fail_closed():
    plan = EXPLAIN_COST.replace("12.0 GiB, rowCount=9.1E+8", "8.0 EiB")
    ad, _ = db_adapter({"EXPLAIN COST": (["plan"], [(plan,)])})
    e = ad.estimate("SELECT 1 FROM orders")
    assert not e.ok and "ANALYZE TABLE" in e.error


def test_databricks_planning_error_fails():
    ad, _ = db_adapter({"EXPLAIN COST": (["plan"], [("Error occurred during query planning: \n[TABLE_OR_VIEW_NOT_FOUND] x",)])})
    assert not ad.estimate("SELECT 1 FROM x").ok


def test_databricks_preflight_refuses_admins():
    ad, _ = db_adapter({"SELECT current_user()": (["u", "a"], [("me@corp.com", True)])})
    with pytest.raises(PreflightError, match="admin"):
        ad.preflight()
    ad2, _ = db_adapter({"SELECT current_user()": (["u", "a"], [("sp-agent", False)])})
    assert ad2.preflight() == []


def test_databricks_execute_sets_timeout_and_routes():
    ad, conns = db_adapter({"SELECT": (["n"], [(1,)])})
    ad.execute("SELECT 1 AS n", timeout_seconds=30, max_rows=10)
    assert conns["/main"].log[0] == ("SET STATEMENT_TIMEOUT = 30", None)
    ad.execute("SELECT 1 AS n", timeout_seconds=90, max_rows=10, warehouse="capped")
    assert conns["/capped"].log[0] == ("SET STATEMENT_TIMEOUT = 90", None)


# ------------------------------------------------------------------- config


def test_env_secrets_and_strict_connection_config(tmp_path, monkeypatch):
    f = tmp_path / "p.yaml"
    f.write_text("connection:\n  type: databricks\n  server_hostname: h\n  http_path: /p\n  access_token: env:DBX_TOKEN\n")
    monkeypatch.setenv("DBX_TOKEN", "secret")
    assert load_connection(f).access_token == "secret"
    monkeypatch.delenv("DBX_TOKEN")
    with pytest.raises(Exception, match="DBX_TOKEN"):
        load_connection(f)
    f.write_text("connection:\n  type: duckdb\n  pth: x\n")
    with pytest.raises(Exception):
        load_connection(f)


def test_snowflake_preflight_warns_on_adaptive_warehouse():
    resp = dict(SF_OK)
    resp["SHOW WAREHOUSES LIKE"] = (["name", "state", "type", "size"], [("AGENT_WH", "SUSPENDED", "ADAPTIVE", None)])
    ad, _ = sf_adapter(resp)
    warnings = ad.preflight()
    assert any("ADAPTIVE" in w and "STANDARD" in w for w in warnings), warnings


def test_snowflake_public_feature_privileges_are_warnings_not_refusals():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "PUBLIC"'] = (["created_on", "privilege", "granted_on", "name"], [
        ("x", "EXECUTE AGENT TASK", "ACCOUNT", "AC1"), ("x", "MANAGE ACCESS ON CHART ARTIFACTS", "ACCOUNT", "AC1"),
        ("x", "USAGE", "DATABASE_ROLE", "SNOWFLAKE.PUBLIC")])
    resp['SHOW GRANTS TO DATABASE ROLE "SNOWFLAKE"."PUBLIC"'] = (["created_on", "privilege", "granted_on", "name"], [
        ("x", "EXECUTE DATA METRIC FUNCTION", "ACCOUNT", "AC1")])
    ad, _ = sf_adapter(resp)
    warnings = ad.preflight()
    assert len(warnings) == 1 and "EXECUTE AGENT TASK" in warnings[0] and "EXECUTE DATA METRIC FUNCTION" in warnings[0]


def test_snowflake_trial_learning_role_on_public_is_refused_with_a_hint():
    resp = dict(SF_OK)
    resp['SHOW GRANTS TO ROLE "PUBLIC"'] = (["created_on", "privilege", "granted_on", "name"], [("x", "USAGE", "ROLE", "SNOWFLAKE_LEARNING_ROLE")])
    resp['SHOW GRANTS TO ROLE "SNOWFLAKE_LEARNING_ROLE"'] = (["created_on", "privilege", "granted_on", "name"], [
        ("x", "CREATE SCHEMA", "DATABASE", "SNOWFLAKE_LEARNING_DB")])
    ad, _ = sf_adapter(resp)
    with pytest.raises(PreflightError, match="REVOKE ROLE SNOWFLAKE_LEARNING_ROLE FROM ROLE PUBLIC"):
        ad.preflight()
