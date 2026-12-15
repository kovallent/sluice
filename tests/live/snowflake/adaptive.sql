-- Optional: an ADAPTIVE warehouse for the live test that checks Stoplog blocks it
-- while cost rules are on (test_adaptive_warehouse_is_blocked_while_cost_rules_are_on).
-- Run as ACCOUNTADMIN after setup.sql. The test never runs a query on it: Stoplog's
-- estimate is compile-only and SHOW WAREHOUSES reads metadata, so it costs nothing.
-- Without it, the test checks the missing-warehouse block instead and warns.
-- In Snowsight, use "Run All" (the arrow menu next to Run): Run alone runs only the
-- statement under the cursor. The last statement should list STOPLOG_ADAPTIVE_WH
-- with type ADAPTIVE.
USE ROLE ACCOUNTADMIN;
CREATE WAREHOUSE IF NOT EXISTS STOPLOG_ADAPTIVE_WH WITH
  WAREHOUSE_TYPE = ADAPTIVE
  COMMENT = 'Stoplog live tests: must be refused while cost rules are on';
GRANT USAGE ON WAREHOUSE STOPLOG_ADAPTIVE_WH TO ROLE STOPLOG_RO;
SHOW WAREHOUSES LIKE 'STOPLOG_ADAPTIVE_WH';
