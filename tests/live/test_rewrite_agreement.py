"""Rewrite agreement: does the SQL Stoplog generates mean the same thing to the server?

Stoplog runs the agent's text verbatim unless it must add or lower the row cap. Then
it runs sqlglot's regenerated SQL (comments dropped, re-checked by the guard; see
`ast_guard._render`). These probes run both on each real server and compare:

- quote, comment and literal forms that sqlglot re-spells: whenever the server runs the
  original and the guard allows it, the rewrite must run and return the same columns
  and values;
- LIMIT forms that do not cap total rows (WITH TIES, PERCENT, LIMIT BY): the rewrite
  must run and return at most the cap.
"""

from __future__ import annotations

import pytest

from stoplog.ast_guard import analyze, enforce_limit
from stoplog.policy import Policy

from .conftest import CLOUD, ENGINES

RULES = Policy.model_validate({}).guard_rules()
DIALECT = {"mariadb": "mysql", "sqlserver": "tsql"}
FROM = {"oracle": " FROM dual"}

#: Select lists whose text sqlglot re-spells on output. Each runs where the server takes it.
SPELLINGS = {
    "backslash-quote": "SELECT 'a\\'b' AS a, 2 AS b",
    "doubled-quote": "SELECT 'a''b' AS a, 2 AS b",
    "backslash-backslash": "SELECT 'a\\\\b' AS a, 2 AS b",
    "backslash-n": "SELECT 'a\\nb' AS a, 2 AS b",
    "dollar": "SELECT $$a'b$$ AS a, 2 AS b",
    "tagged-dollar": "SELECT $x$a'b$x$ AS a, 2 AS b",
    "e-string": "SELECT E'a\\'b' AS a, 2 AS b",
    "raw-string": "SELECT r'a\\b' AS a, 2 AS b",
    "triple-quoted": "SELECT '''a'b''' AS a, 2 AS b",
    "oracle-q": "SELECT q'[a'b]' AS a, 2 AS b",
    "double-quoted-string": 'SELECT "a" AS a, 2 AS b',
    "n-string": "SELECT N'a' AS a, 2 AS b",
    "hex": "SELECT 0x41 AS a, 2 AS b",
    "underscore-number": "SELECT 1_000 AS a, 2 AS b",
    "adjacent-strings": "SELECT 'a' 'b' AS a, 2 AS b",
    "dash-comment-star-slash": "SELECT 1 AS a, 2 AS b -- */ , 3 AS c",
    "dash-comment-crlf": "SELECT 1 AS a, 2 AS b -- c\r\n",
    "hash-comment": "SELECT 1 AS a, 2 AS b # , 3 AS c",
    "block-comment": "SELECT 1 AS a /* , 3 AS c */, 2 AS b",
    "cast-shorthand": "SELECT '1'::int AS a, 2 AS b",
    "unicode-escape": "SELECT U&'\\0041' AS a, 2 AS b",
}

#: (engine, spelling) whose rewrite meant something else on the server; the guard now
#: refuses the rewrite (ast_guard._REWRITE_HAZARDS).
REWRITE_REFUSED = {
    ("trino", "hex"),  # 0x41 is the integer 65; sqlglot wrote X'41', a varbinary
}

#: engine -> queries over three tied rows that return all three (or more than the cap).
_THREE = "(SELECT 1 AS a UNION ALL SELECT 1 UNION ALL SELECT 1) t"
_THREE_ORACLE = "(SELECT 1 AS a FROM dual UNION ALL SELECT 1 FROM dual UNION ALL SELECT 1 FROM dual) t"
UNCAPPED = {
    "postgres": [f"SELECT a FROM {_THREE} ORDER BY a FETCH FIRST 1 ROWS WITH TIES"],
    "trino": [f"SELECT a FROM {_THREE} ORDER BY a FETCH FIRST 1 ROWS WITH TIES"],
    "oracle": [
        f"SELECT a FROM {_THREE_ORACLE} ORDER BY a FETCH FIRST 1 ROWS WITH TIES",
        f"SELECT a FROM {_THREE_ORACLE} FETCH FIRST 100 PERCENT ROWS ONLY",
    ],
    "sqlserver": [f"SELECT TOP 1 WITH TIES a FROM {_THREE} ORDER BY a", f"SELECT TOP 100 PERCENT a FROM {_THREE}"],
    "clickhouse": [
        f"SELECT a FROM {_THREE} ORDER BY a LIMIT 1 WITH TIES",
        "SELECT a FROM (SELECT 1 AS a UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 2"
        " UNION ALL SELECT 3 UNION ALL SELECT 3) t LIMIT 1 BY a",
    ],
}
CAP = 2

_adapters: dict[str, object] = {}


@pytest.fixture
def adapter_for(request):
    def get(name: str):
        if name not in _adapters:
            adapter = request.getfixturevalue(f"{name}_engine").make("ro")
            assert adapter.execute("SELECT 1 AS a" + FROM.get(name, ""), timeout_seconds=60, max_rows=1).columns, name
            _adapters[name] = adapter
        return _adapters[name]

    yield get


def _norm(rows):
    return [[v.decode() if isinstance(v, (bytes, bytearray)) else v for v in r] for r in rows]


@pytest.mark.parametrize("spelling", list(SPELLINGS), ids=list(SPELLINGS))
@pytest.mark.parametrize("engine_name", ENGINES + CLOUD)
def test_rewrite_returns_what_the_original_returns(adapter_for, engine_name, spelling):
    sql = SPELLINGS[spelling] + FROM.get(engine_name, "")
    dialect = DIALECT.get(engine_name, engine_name)
    a = analyze(sql, dialect, RULES)
    if a.blocked or not a.is_read_only:
        return  # the guard refuses it: nothing runs
    rw = enforce_limit(a, 1000)
    adapter = adapter_for(engine_name)
    try:
        original = adapter.execute(sql, timeout_seconds=30, max_rows=10)
    except Exception:
        return  # the server does not take this spelling
    if (engine_name, spelling) in REWRITE_REFUSED:
        assert rw.error and "re-spelled" in rw.error, rw
        return
    assert rw.error is None, f"{engine_name}: the server runs {sql!r} but the rewrite failed: {rw.error}"
    rewritten = adapter.execute(rw.sql, timeout_seconds=30, max_rows=10)
    assert len(rewritten.columns) == len(original.columns), (engine_name, sql, rw.sql)
    assert _norm(rewritten.rows) == _norm(original.rows), (
        f"{engine_name} reads the rewrite differently: {sql!r} -> {rw.sql!r}"
    )


def _uncapped():
    out = []
    for e in ENGINES + CLOUD:
        for i, sql in enumerate(UNCAPPED.get(e, [])):
            out.append(pytest.param(e, sql, id=f"{e}-{i}"))
    return out


@pytest.mark.parametrize("engine_name,sql", _uncapped())
def test_limit_that_does_not_cap_rows_is_capped_on_the_server(adapter_for, engine_name, sql):
    dialect = DIALECT.get(engine_name, engine_name)
    a = analyze(sql, dialect, RULES)
    assert not a.blocked, [f.rule for f in a.findings if f.severity == "block"]
    adapter = adapter_for(engine_name)
    original = adapter.execute(sql, timeout_seconds=30, max_rows=100)
    assert len(original.rows) > CAP, f"{engine_name}: the probe itself should return more than {CAP} rows"
    rw = enforce_limit(a, CAP)
    assert rw.error is None and rw.changed, rw.error
    rewritten = adapter.execute(rw.sql, timeout_seconds=30, max_rows=100)
    assert 0 < len(rewritten.rows) <= CAP, (engine_name, rw.sql, len(rewritten.rows))


@pytest.mark.parametrize("engine_name", ENGINES + CLOUD)
def test_unicode_escape_names_are_blocked_where_the_server_decodes_them(adapter_for, engine_name):
    """`U&"\\0061"` is the name `a` on servers that decode Unicode escapes, while sqlglot
    (outside Postgres) reads a column `U` AND-ed with a column `\\0061`, so a blocked column
    could be spelled past the column rules. Whenever the server runs it, the guard must block."""
    inner = "(SELECT 1 AS a" + FROM.get(engine_name, "") + ") t"
    sql = f'SELECT U&"\\0061" FROM {inner}'
    dialect = DIALECT.get(engine_name, engine_name)
    blocked = analyze(sql, dialect, RULES).blocked
    adapter = adapter_for(engine_name)
    try:
        result = adapter.execute(sql, timeout_seconds=30, max_rows=10)
    except Exception:
        return  # the server does not accept the form
    print(f'{engine_name} decodes U&"..." names: returned {result.columns}')
    assert blocked or dialect == "postgres", f"{engine_name} ran {sql!r} and the guard allows it"
