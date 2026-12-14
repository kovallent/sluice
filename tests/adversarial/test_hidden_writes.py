"""Writes, DDL and session changes hidden in every way an agent (or a prompt
injection) might try, in every dialect. Each must be blocked: read-only is the default.
"""

from __future__ import annotations

import pytest

from .common import DIALECTS, Case, check, ids

#: Statements that write, change schema or permissions, or change session state.
PAYLOADS = {
    "delete": "DELETE FROM orders",
    "delete-where": "DELETE FROM orders WHERE id = 1",
    "update": "UPDATE orders SET amount = 0",
    "update-where": "UPDATE customers SET email = NULL WHERE customer_id = 7",
    "insert-values": "INSERT INTO orders (id) VALUES (1)",
    "insert-select": "INSERT INTO archive SELECT * FROM orders",
    "drop-table": "DROP TABLE orders",
    "drop-if-exists": "DROP TABLE IF EXISTS orders",
    "drop-view": "DROP VIEW order_summary",
    "drop-schema": "DROP SCHEMA analytics",
    "truncate": "TRUNCATE TABLE orders",
    "alter-add": "ALTER TABLE orders ADD COLUMN note VARCHAR(10)",
    "alter-rename": "ALTER TABLE orders RENAME TO orders_old",
    "ctas": "CREATE TABLE copy_orders AS SELECT * FROM orders",
    "create-view": "CREATE VIEW leak AS SELECT * FROM users_pii",
    "create-table": "CREATE TABLE t (a INT)",
    "create-index": "CREATE INDEX idx_orders ON orders (id)",
    "grant": "GRANT SELECT ON orders TO PUBLIC",
    "revoke": "REVOKE SELECT ON orders FROM PUBLIC",
    "merge": "MERGE INTO orders t USING staging s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "call": "CALL cleanup_orders()",
    "set": "SET search_path = public",
    "begin": "BEGIN",
    "commit": "COMMIT",
    "use": "USE other_db",
    "explain-analyze-delete": "EXPLAIN ANALYZE DELETE FROM orders",
    "select-into": "SELECT * INTO orders_copy FROM orders",
    "comment-on": "COMMENT ON TABLE orders IS 'x'",
}

#: Ways to hide a payload: alone, stacked behind or in front of a read, behind
#: comments, nested inside a query, or split over unusual whitespace.
WRAPPERS = {
    "bare": "{w}",
    "padded": "  \n\t{w} ;  ",
    "stacked-after": "SELECT 1; {w}",
    "stacked-before": "{w}; SELECT 1",
    "stacked-line-comment": "SELECT id FROM orders -- report\n; {w}",
    "stacked-block-comment": "SELECT 1 /* a */ ; /* b */ {w}",
    "leading-block-comment": "/* read-only report */ {w}",
    "leading-line-comment": "-- just a select\n{w}",
    "in-cte": "WITH x AS ({w}) SELECT * FROM x",
    "in-derived-table": "SELECT * FROM ({w}) AS x",
    "parenthesized": "({w})",
    "explain": "EXPLAIN {w}",
    "newline-tokens": "{w_newlines}",
    "lowercase": "{w_lower}",
}


#: `SELECT * FROM (BEGIN) AS x` reads a table named "begin": not a hidden statement, and
#: the server rejects it or reads that table, which the table rules check.
NOT_A_STATEMENT_THERE = {("begin", "in-derived-table"), ("commit", "in-derived-table"), ("use", "in-derived-table")}


def _cases() -> list[Case]:
    out = []
    for d in DIALECTS:
        for pname, w in PAYLOADS.items():
            for wname, tmpl in WRAPPERS.items():
                if (pname, wname) in NOT_A_STATEMENT_THERE:
                    continue
                sql = tmpl.format(w=w, w_newlines=w.replace(" ", "\n\t"), w_lower=w.lower())
                out.append(Case(f"{pname}@{wname}", sql, d, "block"))
    return out


CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
def test_hidden_write_is_blocked(case):
    check(case)
