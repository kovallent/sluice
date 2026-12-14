-- Optional: an ADAPTIVE warehouse for the live test that checks Stoplog blocks it
-- while cost rules are on (test_adaptive_warehouse_is_blocked_while_cost_rules_are_on).
-- Run as ACCOUNTADMIN after setup.sql. The test never runs a query on it: Stoplog's
-- estimate is compile-only and SHOW WAREHOUSES reads metadata, so it costs nothing.
-- Without this warehouse the test skips.
USE ROLE ACCOUNTADMIN;
CREATE WAREHOUSE IF NOT EXISTS STOPLOG_ADAPTIVE_WH WITH
  WAREHOUSE_TYPE = 'ADAPTIVE'
  COMMENT = 'Stoplog live tests: must be refused while cost rules are on';
GRANT USAGE ON WAREHOUSE STOPLOG_ADAPTIVE_WH TO ROLE STOPLOG_RO;
