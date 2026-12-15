"""Offline tests for the Postgres, ClickHouse, Trino and MySQL adapters: config,
grant parsing and estimate arithmetic. The same adapters run against real servers in
tests/live/ (STOPLOG_LIVE=1); these tests need no server.
"""

from __future__ import annotations

import json

import pytest

from stoplog.adapters.clickhouse import _grant_problems as ch_grant_problems
from stoplog.adapters.mysql import grant_problems as my_grant_problems
from stoplog.adapters.mysql import parse_size
from stoplog.adapters.trino import TrinoAdapter
from stoplog.config import (
    ClickHouseConnection,
    ConfigError,
    MySQLConnection,
    PostgresConnection,
    TrinoConnection,
    load_connection,
)

# ---------------------------------------------------------------- config


@pytest.mark.parametrize(
    "raw, model",
    [
        ({"type": "postgres", "dbname": "analytics", "user": "agent_ro", "password": "env:PG_PW"}, PostgresConnection),
        ({"type": "clickhouse", "username": "agent_ro", "password": "env:PG_PW"}, ClickHouseConnection),
        ({"type": "trino", "user": "agent_ro", "catalog": "hive", "schema": "sales"}, TrinoConnection),
        ({"type": "mysql", "user": "agent_ro", "database": "shop", "password": "env:PG_PW"}, MySQLConnection),
    ],
)
def test_connection_configs_load_with_strict_defaults(tmp_path, monkeypatch, raw, model):
    monkeypatch.setenv("PG_PW", "s3cret")
    f = tmp_path / "p.yaml"
    f.write_text(json.dumps({"connection": raw}))
    conn = load_connection(f)
    assert isinstance(conn, model)
    assert conn.read_only is True and conn.allow_write_grants is False
    if "password" in raw:
        assert conn.password == "s3cret"


@pytest.mark.parametrize("kind", ["postgres", "clickhouse", "trino", "mysql"])
def test_unknown_connection_keys_are_errors(kind):
    base = {
        "postgres": {"dbname": "d", "user": "u"},
        "clickhouse": {"username": "u"},
        "trino": {"user": "u", "catalog": "c"},
        "mysql": {"user": "u", "database": "d"},
    }[kind]
    with pytest.raises(ConfigError):
        load_connection(None, {"type": kind, **base, "readonly": False})


# ---------------------------------------------------------------- MySQL grants


@pytest.mark.parametrize(
    "line, bad",
    [
        ("GRANT USAGE ON *.* TO `agent`@`%`", False),
        ("GRANT SELECT, SHOW VIEW ON `shop`.* TO `agent`@`%`", False),
        ("GRANT SELECT (`id`, `amount`) ON `shop`.`orders` TO `agent`@`%`", False),
        ("GRANT SELECT, INSERT ON `shop`.* TO `agent`@`%`", True),
        ("GRANT ALL PRIVILEGES ON *.* TO `root`@`%` IDENTIFIED BY PASSWORD '*AB' WITH GRANT OPTION", True),
        ("GRANT SELECT ON `shop`.* TO `agent`@`%` WITH GRANT OPTION", True),
        ("GRANT PROXY ON ``@`%` TO `root`@`%` WITH GRANT OPTION", True),
        ("GRANT FILE ON *.* TO `agent`@`%`", True),
        ("GRANT EXECUTE ON `shop`.* TO `agent`@`%`", True),
        ("GRANT SYSTEM_VARIABLES_ADMIN,SESSION_VARIABLES_ADMIN ON *.* TO `agent`@`%`", True),
        ("REVOKE something odd", True),
    ],
)
def test_mysql_grant_parsing(line, bad):
    problems, roles = my_grant_problems([line])
    assert bool(problems) is bad, problems
    assert roles == []


def test_mysql_role_grants_are_followed():
    problems, roles = my_grant_problems(
        ["GRANT USAGE ON *.* TO `agent`@`%`", "GRANT `writer`@`%`,`reader`@`%` TO `agent`@`%`"]
    )
    assert problems == []
    assert roles == ["`writer`@`%`", "`reader`@`%`"]


@pytest.mark.parametrize(
    "v, n", [(123, 123), ("13K", 13 * 1024), ("1.5G", int(1.5 * 1024**3)), ("2M", 2 * 1024**2), (" 7 ", 7)]
)
def test_mysql_explain_sizes(v, n):
    assert parse_size(v) == n


def test_mysql_explain_size_garbage_fails():
    with pytest.raises(ValueError):
        parse_size("lots")


# ---------------------------------------------------------------- ClickHouse grants


@pytest.mark.parametrize(
    "line, bad",
    [
        ("GRANT SELECT ON stoplog_test.* TO stoplog_ro", False),
        ("GRANT SELECT(id, amount) ON db.orders TO ro", False),
        ("GRANT SHOW TABLES, SELECT ON db.* TO ro", False),
        ("GRANT SELECT, INSERT ON db.* TO rw", True),
        ("GRANT CREATE TABLE ON db.* TO rw", True),
        ("GRANT ALTER UPDATE ON db.orders TO rw", True),
        ("GRANT SYSTEM DROP CACHE ON *.* TO rw", True),
        ("GRANT KILL QUERY ON *.* TO rw", True),
        ("GRANT URL ON *.* TO rw", True),
        ("GRANT S3 ON *.* TO rw", True),
        ("GRANT ALL ON *.* TO default WITH GRANT OPTION", True),
        ("GRANT CREATE USER, ALTER USER ON * TO default", True),
        ("GRANT writer TO ro", False),  # a role line; SHOW GRANTS FINAL lists its privileges
        ("something else", True),
    ],
)
def test_clickhouse_grant_parsing(line, bad):
    assert bool(ch_grant_problems([line])) is bad


# ---------------------------------------------------------------- Trino estimates


def _io(tables: list[tuple[str, float | str]]) -> str:
    return json.dumps(
        {
            "inputTableColumnInfos": [
                {
                    "table": {"catalog": "hive", "schemaTable": {"schema": "sales", "table": t}},
                    "estimate": {"outputRowCount": 10.0, "outputSizeInBytes": b},
                }
                for t, b in tables
            ],
            "estimate": {"outputRowCount": 1.0},
        }
    )


def _trino(doc: str) -> TrinoAdapter:
    conf = TrinoConnection.model_validate({"type": "trino", "user": "u", "catalog": "hive", "schema": "sales"})
    sent: list[str] = []

    def run(sql, **kw):
        sent.append(sql)
        return ["Query Plan"], [[doc]], "q1"

    a = TrinoAdapter(conf, run)
    a.sent = sent  # type: ignore[attr-defined]
    return a


def test_trino_estimate_sums_inputs_and_never_runs_the_query():
    a = _trino(_io([("orders", 1000.0), ("customers", 50.0)]))
    e = a.estimate("SELECT * FROM orders o JOIN customers c ON c.id = o.customer_id")
    assert e.ok and e.bytes == 1050 and e.accuracy == "heuristic"
    assert all(s.startswith("EXPLAIN (TYPE IO, FORMAT JSON) ") for s in a.sent)


def test_trino_estimate_scales_repeated_scans():
    a = _trino(_io([("orders", 1000.0)]))
    e = a.estimate("SELECT id FROM orders UNION ALL SELECT id FROM orders UNION ALL SELECT id FROM sales.orders")
    assert e.bytes == 3000


def test_trino_estimate_without_statistics_fails_closed():
    a = _trino(_io([("orders", "NaN")]))
    e = a.estimate("SELECT * FROM orders")
    assert not e.ok and "NaN" in e.error


def test_trino_estimate_parse_errors_fail_closed():
    a = _trino("not json")
    assert not a.estimate("SELECT 1").ok
