"""Every benchmark corpus case, rewritten in ways that do not change its meaning, must
reach the same decision (and the same rule). The rewrites work on sqlglot's tokens, so
they only touch the whitespace between tokens and the case of keywords; comments and
strings are left exactly as written.
"""

from __future__ import annotations

import pytest
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import TokenType

from .common import CORPUS, Case, check

_WORDLIKE = {TokenType.VAR, TokenType.IDENTIFIER, TokenType.STRING, TokenType.NUMBER, TokenType.NATIONAL_STRING}


def _tokens(sql: str, dialect: str):
    try:
        return Dialect.get_or_raise(dialect).tokenize(sql)
    except Exception:
        return None


def _rewrite_gaps(sql: str, tokens, replace) -> str:
    """Rebuild `sql`, passing every whitespace-only gap between tokens through `replace`."""
    out, pos = [], 0
    for tok in tokens:
        gap = sql[pos : tok.start]
        out.append(replace(gap) if gap and gap.isspace() else gap)
        out.append(sql[tok.start : tok.end + 1])
        pos = tok.end + 1
    out.append(sql[pos:])
    return "".join(out)


def _swap_keyword_case(sql: str, tokens) -> str:
    chars = list(sql)
    for tok in tokens:
        text = sql[tok.start : tok.end + 1]
        if tok.token_type not in _WORDLIKE and text.isalpha():
            chars[tok.start : tok.end + 1] = list(text.swapcase())
    return "".join(chars)


MUTATIONS = {
    "newlines": lambda sql, t: _rewrite_gaps(sql, t, lambda g: "\n"),
    "tabs-and-spaces": lambda sql, t: _rewrite_gaps(sql, t, lambda g: " \t  "),
    "crlf": lambda sql, t: _rewrite_gaps(sql, t, lambda g: "\r\n"),
    "block-comments": lambda sql, t: _rewrite_gaps(sql, t, lambda g: " /* x */ "),
    "keyword-case": lambda sql, t: _swap_keyword_case(sql, t),
    "leading-comment": lambda sql, t: "-- agent query\n" + sql,
    "trailing-comment": lambda sql, t: sql + "\n-- end of query",
    "trailing-semicolon": lambda sql, t: sql.rstrip() + ";",
    "surrounding-whitespace": lambda sql, t: "\n\n  " + sql + "  \n",
}


def _cases() -> list[tuple[str, Case]]:
    out = []
    for c in CORPUS:
        dialect = c.get("dialect", "duckdb")
        tokens = _tokens(c["sql"], dialect)
        if tokens is None or not c["sql"].strip():
            continue  # parse-error cases: nothing to mutate
        for name, fn in MUTATIONS.items():
            if name == "trailing-semicolon" and c["sql"].rstrip().endswith(";"):
                continue
            if name in ("newlines", "crlf", "tabs-and-spaces", "block-comments") and not any(
                c["sql"][a.end + 1 : b.start].isspace() for a, b in zip(tokens, tokens[1:])
            ):
                continue
            mutated = fn(c["sql"], tokens)
            if mutated == c["sql"]:
                continue
            out.append((f"{c['id']}@{name}", Case(c["id"], mutated, dialect, c["expect"], c.get("rule"))))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", [c for _, c in CASES], ids=[i for i, _ in CASES])
def test_mutated_corpus_case_keeps_its_decision(case):
    check(case)
