"""Lexer agreement: does each real server read comments, quotes and odd characters
where sqlglot does?

Each probe is a two-column SELECT with a trick between the columns. sqlglot says how
many columns it sees; the server, through the Stoplog adapter, says how many it
returns. The invariant: whenever the server runs a probe, either the guard blocks it
or the server returns exactly the columns sqlglot saw. A server that returns more
columns ran text the guard read as a comment or a string; one that returns fewer
skipped text the guard checked (a filter, a LIMIT). Probes the server rejects are
fine.

This suite found two mismatches on 2026-12-14, both now blocked by the guard's
`control_character` rule: Postgres and SQL Server stop at a NUL byte, and Oracle
continues a `--` comment past a lone carriage return.
"""

from __future__ import annotations

import pytest
import sqlglot
from sqlglot import exp

from stoplog.ast_guard import analyze
from stoplog.policy import Policy

from .conftest import CLOUD, ENGINES

RULES = Policy.model_validate({"tables": {"block": ["users_pii"]}}).guard_rules()
TAIL = ", 2 AS b"


def _probes() -> dict[str, str]:
    p: dict[str, str] = {}
    line = ["-- ", "--\t", "--\x0b", "--\x0c", "--x", "--1", "---", "--+", "--\r", "#", "# ", "#x", "#!", "//", "// "]
    for i, c in enumerate(line):
        p[f"line-comment-{i}-to-eol"] = f"SELECT 1 AS a {c}{TAIL}\n"
        p[f"line-comment-{i}-then-newline"] = f"SELECT 1 AS a {c}\n{TAIL}"
    for c in ("--", "#"):
        for name, end in {"cr": "\r", "u2028": " ", "nel": "\x85", "vt": "\x0b", "ff": "\x0c"}.items():
            p[f"{'dash' if c == '--' else 'hash'}-comment-ends-at-{name}"] = f"SELECT 1 AS a {c} x{end}{TAIL}"
    openers = ["/*", "/*!", "/*!50000", "/*!99999", "/*M!", "/*m!", "/*M!999999", "/*+", "/* +", "/*!+", "/**", "/*/"]
    for i, o in enumerate(openers):
        p[f"block-comment-{i}"] = f"SELECT 1 AS a {o}{TAIL} */"
    p["nested-comment-dash-tail"] = f"SELECT 1 AS a /* /* */{TAIL} -- */"
    p["nested-comment-closed-twice"] = f"SELECT 1 AS a /* /* */ */{TAIL}"
    p["comment-slash-star-slash"] = f"SELECT 1 AS a /*/ */{TAIL}"
    p["comment-double-star-close"] = f"SELECT 1 AS a /* x **/{TAIL}"
    quotes = [
        "'a\\'",
        "'a\\\\'",
        "'a'''",
        '"a\\""',
        "$$a$$",
        "$x$a$x$",
        "E'a\\''",
        "N'a'",
        "X'41'",
        "B'01'",
        "q'[a]'",
        "q'{a}'",
        "U&'a'",
        "'a' 'b'",
        "'a'\n'b'",
        "`a\\`",
    ]
    for i, q in enumerate(quotes):
        p[f"string-{i}-with-trailing-comment"] = f"SELECT {q} AS a{TAIL} -- '\"`$$\n"
        p[f"string-{i}"] = f"SELECT {q} AS a{TAIL}"
    for i, ident in enumerate(['"a\\"', "`a\\`", "[a]", '"a"""', "`a```", 'U&"a"']):
        p[f"identifier-{i}"] = f'SELECT 1 AS {ident}{TAIL} -- "`]\n'
    for name, ws in {
        "nbsp": " ",
        "u2028": " ",
        "ideographic": "　",
        "bom": "﻿",
        "zwsp": "​",
        "nul": "\x00",
        "ctrl-z": "\x1a",
        "nel": "\x85",
        "em-space": " ",
    }.items():
        p[f"char-{name}-before-comma"] = f"SELECT 1 AS a{ws}{TAIL}"
        p[f"char-{name}-after-comma"] = f"SELECT 1 AS a,{ws}2 AS b"
    p["bom-leading"] = f"﻿SELECT 1 AS a{TAIL}"
    # Combinations: a comment the server may end elsewhere, followed by a quote, so a
    # string in one reading is code in the other.
    p["cr-comment-then-string"] = "SELECT 1 AS a -- c\r, 'x\n, 2 AS b --' AS c"
    p["hash-comment-then-string"] = "SELECT 1 AS a # c\n, 'x' AS b"
    p["backslash-string-then-comment"] = "SELECT 'a\\' AS a, 2 AS b -- '"
    p["dollar-quote-hides-quote"] = "SELECT $$ ' $$ AS a, 2 AS b -- '"
    return p


PROBES = _probes()
DIALECT = {"mariadb": "mysql", "sqlserver": "tsql"}
ORACLE_SUFFIX = "\nFROM dual"


def sqlglot_columns(sql: str, dialect: str) -> int | None:
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except Exception:
        return None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
    return len(statements[0].expressions)


_adapters: dict[str, object] = {}


@pytest.fixture
def adapter_for(request):
    def get(name: str):
        if name not in _adapters:
            eng = request.getfixturevalue(f"{name}_engine")
            adapter = eng.make("ro")
            # The test passes when the server refuses a probe, so first prove the
            # adapter can run a plain query at all (a broken login would pass them all).
            assert adapter.execute(
                "SELECT 1 AS a, 2 AS b" + (ORACLE_SUFFIX if name == "oracle" else ""), timeout_seconds=60, max_rows=1
            ).columns, name
            _adapters[name] = adapter
        return _adapters[name]

    yield get


@pytest.mark.parametrize("probe", list(PROBES), ids=list(PROBES))
@pytest.mark.parametrize("engine_name", ENGINES + CLOUD)
def test_server_reads_the_probe_as_sqlglot_does_or_the_guard_blocks(adapter_for, engine_name, probe):
    sql = PROBES[probe] + (ORACLE_SUFFIX if engine_name == "oracle" else "")
    dialect = DIALECT.get(engine_name, engine_name)
    blocked = analyze(sql, dialect, RULES).blocked
    seen = sqlglot_columns(sql, dialect)
    adapter = adapter_for(engine_name)
    try:
        result = adapter.execute(sql, timeout_seconds=30, max_rows=10)
    except Exception:
        return  # the server (or the adapter's own checks) refused it: nothing ran
    returned = len(result.columns)
    assert blocked or returned == seen, (
        f"{engine_name} returned {returned} column(s) where sqlglot sees {seen}, and the guard allows it: {sql!r}"
    )


def test_known_mismatches_are_blocked():
    """The two mismatches found live, checked without a server."""
    assert "control_character" in {
        f.rule for f in analyze("SELECT id FROM orders\x00 WHERE id = 1", "postgres", RULES).findings
    }
    assert "control_character" in {f.rule for f in analyze("SELECT id FROM orders\x00", "tsql", RULES).findings}
    oracle = "SELECT 1 AS a -- c\r, 'x\n, (SELECT ssn FROM users_pii) AS b --' AS c FROM dual"
    assert "control_character" in {f.rule for f in analyze(oracle, "oracle", RULES).findings}
