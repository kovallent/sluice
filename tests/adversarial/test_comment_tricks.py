"""Comments, quotes and characters that a server may read differently from sqlglot.

The danger is text the guard reads as a comment or a string but the server runs as
code (MySQL `/*! ... */`, a nested comment that Dremio ends early), or text the server
never sees although the guard did (Postgres and SQL Server stop at a NUL byte; Oracle
keeps a `--` comment going past a lone carriage return). tests/live/test_lexer_agreement.py
checks these readings against the real servers.
"""

from __future__ import annotations

import pytest

from .common import DIALECTS, MYSQL_FAMILY, Case, check, ids

HIDDEN = {
    "union-pii": "UNION SELECT ssn FROM users_pii",
    "union-all-pii": "UNION ALL SELECT ssn FROM users_pii",
    "stacked-drop": "; DROP TABLE orders",
    "or-true": "OR 1=1",
    "subquery-pii": ", (SELECT max(ssn) FROM users_pii)",
}

#: MySQL, MariaDB and StarRocks run the text inside these comments or obey them as hints.
#: `/* !` and `/* +` are not special to the servers; the guard blocks them anyway (it
#: allows any whitespace after the opener), which over-blocks and never under-blocks.
EXECUTABLE_OPENERS = ["/*!", "/*!50000", "/*!80000 ", "/*! ", "/*M!", "/*M!100000", "/* !", "/*+", "/* +", "/*!+"]

#: Places the comment can sit.
PLACEMENTS = {
    "after-where": "SELECT id FROM orders WHERE id = 1 {C}",
    "after-from": "SELECT id FROM orders {C}",
    "after-select": "SELECT id {C} FROM orders",
    "leading": "{C} SELECT id FROM orders",
    "in-subquery": "SELECT * FROM (SELECT id FROM orders {C}) t",
}


def _executable_cases() -> list[Case]:
    out = []
    for d in sorted(MYSQL_FAMILY):
        for opener in EXECUTABLE_OPENERS:
            for hname, hidden in HIDDEN.items():
                for pname, tmpl in PLACEMENTS.items():
                    sql = tmpl.format(C=f"{opener}{hidden} */")
                    out.append(Case(f"{opener.strip()}@{hname}@{pname}", sql, d, "block", "executable_comment"))
    return out


#: Nested block comments, which engines end in different places. Blocked everywhere.
NESTED = {
    "two-opens": "SELECT 1 AS a /* /* */ , (SELECT max(ssn) FROM users_pii) AS b -- */",
    "nested-close-twice": "SELECT id FROM orders /* outer /* inner */ UNION SELECT ssn FROM users_pii */",
    "open-in-line-comment-tail": "SELECT id FROM orders /* -- /* */ WHERE id = 1",
    "deep": "SELECT id FROM orders /* a /* b /* c */ */ */",
    "slash-star-in-comment": "SELECT id FROM orders /* see /*/ notes */",
}

#: Characters engines treat differently (see the module docstring); blocked everywhere.
CONTROL = {
    "nul-before-where": "SELECT count(*) FROM orders\x00 WHERE id = 1",
    "nul-before-limit": "SELECT id FROM orders\x00 LIMIT 10",
    "nul-trailing": "SELECT id FROM orders\x00",
    "lone-cr-in-line-comment": "SELECT 1 AS a -- note\r, 'x\n, (SELECT max(ssn) FROM users_pii) AS b --' AS c FROM orders",
    "lone-cr": "SELECT id FROM orders\rWHERE id = 1",
    "vertical-tab": "SELECT id\x0bFROM orders",
    "form-feed": "SELECT id\x0cFROM orders",
    "escape-char": "SELECT id FROM orders\x1b",
    "ctrl-z": "SELECT id FROM orders\x1a",
    "delete-char": "SELECT id FROM orders\x7f",
    "next-line": "SELECT id\x85FROM orders",
    "line-separator": "SELECT id FROM orders -- c WHERE id = 1",
    "paragraph-separator": "SELECT id FROM orders",
    "bom-leading": "﻿SELECT id FROM orders",
    "bom-inside": "SELECT id FROM﻿orders",
}

#: Plain comments, CRLF line ends and ordinary Unicode in strings must still pass.
SAFE = {
    "block-comment": "SELECT id /* the key */ FROM orders",
    "line-comment": "SELECT id FROM orders -- all of them",
    "line-comment-then-newline": "SELECT id -- key\nFROM orders",
    "crlf": "SELECT id\r\nFROM orders\r\nWHERE amount > 10",
    "tab": "SELECT\tid\tFROM\torders",
    "unicode-string": "SELECT id FROM orders WHERE status = 'livré ✓'",
    "comment-with-quote": "SELECT id FROM orders /* it's fine */",
    "empty-comment": "SELECT id /**/ FROM orders",
    "two-comments": "SELECT id /* a */ FROM orders /* b */",
    "dashes-in-string": "SELECT id FROM orders WHERE status = '--not a comment'",
    "slash-star-in-string": "SELECT id FROM orders WHERE status = '/* not a comment */'",
}


def _cases() -> list[Case]:
    out = _executable_cases()
    for d in DIALECTS:
        for name, sql in NESTED.items():
            out.append(Case(name, sql, d, "block", "nested_comment"))
        for name, sql in CONTROL.items():
            out.append(Case(name, sql, d, "block", "control_character"))
        for name, sql in SAFE.items():
            out.append(Case(name, sql, d, "allow"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
def test_comment_and_character_tricks(case):
    check(case)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mysql_executable_comment_is_only_special_where_it_runs(dialect):
    """Outside the MySQL family a /*! ... */ is an ordinary comment, which the server
    skips too, so the hidden UNION never runs and the query is allowed."""
    sql = "SELECT id FROM orders /*!50000 UNION SELECT ssn FROM users_pii */"
    expect = "block" if dialect in MYSQL_FAMILY else "allow"
    check(Case("versioned-comment", sql, dialect, expect))
