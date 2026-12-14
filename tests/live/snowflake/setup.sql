-- Stoplog live tests: one-time setup for a Snowflake (trial) account.
--
-- Run it in a Snowsight SQL worksheet as ACCOUNTADMIN ("Run all"). Before running,
-- replace PASTE_PUBLIC_KEY_HERE (near the end) with your public key: the lines of
-- stoplog_ci_key.pub between BEGIN and END, joined on one line.
-- It is safe to run again; it recreates everything it owns.
--
-- What it creates, and what each thing is for:
--   STOPLOG_MONITOR    resource monitor: 10 credits a month across both warehouses, then suspend
--   STOPLOG_WH         X-Small warehouse the tests run on (suspends after 60 s idle)
--   STOPLOG_CAPPED_WH  X-Small warehouse that routed ("heavy") queries run on
--   STOPLOG_TEST       a small test database (about 20 million generated rows, a few hundred MB)
--   STOPLOG_RO         SELECT only: the role Stoplog is meant to run as
--   STOPLOG_RW         can INSERT into one scratch table: Stoplog must refuse to serve it
--   STOPLOG_NESTED     gets STOPLOG_RW through a granted role: Stoplog must refuse it too
--   STOPLOG_CI         key-pair service user (no password) that GitHub Actions signs in as
--
-- Nothing here is ACCOUNTADMIN, SYSADMIN or any other admin role except this script's own session.

USE ROLE ACCOUNTADMIN;

-- 1. Spending cap ---------------------------------------------------------------
CREATE OR REPLACE RESOURCE MONITOR STOPLOG_MONITOR
  WITH CREDIT_QUOTA = 10
  FREQUENCY = MONTHLY
  START_TIMESTAMP = IMMEDIATELY
  TRIGGERS ON 75 PERCENT DO NOTIFY
           ON 100 PERCENT DO SUSPEND
           ON 110 PERCENT DO SUSPEND_IMMEDIATE;

-- 2. Warehouses -----------------------------------------------------------------
-- WAREHOUSE_TYPE = STANDARD on purpose: newer accounts create adaptive warehouses by
-- default, which have no size or auto-suspend and are billed per query. Stoplog's
-- credit estimate assumes a standard, sized warehouse.
CREATE OR REPLACE WAREHOUSE STOPLOG_WH WITH
  WAREHOUSE_TYPE = STANDARD WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE
  STATEMENT_TIMEOUT_IN_SECONDS = 600 RESOURCE_MONITOR = STOPLOG_MONITOR
  COMMENT = 'Stoplog live tests';
CREATE OR REPLACE WAREHOUSE STOPLOG_CAPPED_WH WITH
  WAREHOUSE_TYPE = STANDARD WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE
  STATEMENT_TIMEOUT_IN_SECONDS = 120 RESOURCE_MONITOR = STOPLOG_MONITOR
  COMMENT = 'Stoplog live tests: routed queries';

-- 3. Sample data (TPC-H, shared by Snowflake at no storage cost) -------------------
CREATE DATABASE IF NOT EXISTS SNOWFLAKE_SAMPLE_DATA FROM SHARE SFC_SAMPLES.SAMPLE_DATA;

-- 4. Test database ----------------------------------------------------------------
USE WAREHOUSE STOPLOG_WH;
CREATE OR REPLACE DATABASE STOPLOG_TEST COMMENT = 'Stoplog live tests';
CREATE SCHEMA STOPLOG_TEST.STOPLOG;
USE SCHEMA STOPLOG_TEST.STOPLOG;

-- Sorted by ORDER_DATE, so a date filter prunes micro-partitions.
CREATE TABLE ORDERS AS
  SELECT id, id % 100 AS customer_id, (id % 977)::NUMBER(10, 2) AS amount,
         DATEADD(day, (id * 7919) % 300, '2026-01-01'::DATE) AS order_date,
         RANDSTR(40, id) AS note
  FROM (SELECT SEQ8() + 1 AS id FROM TABLE(GENERATOR(ROWCOUNT => 20000000)))
  ORDER BY order_date, id;
CREATE TABLE CUSTOMERS AS
  SELECT id AS customer_id, 'name ' || id AS name, 'c' || id || '@example.com' AS email
  FROM (SELECT SEQ4() + 1 AS id FROM TABLE(GENERATOR(ROWCOUNT => 100)));
CREATE TABLE USERS_PII AS
  SELECT id AS customer_id, LPAD(id::VARCHAR, 9, '0') AS ssn
  FROM (SELECT SEQ4() + 1 AS id FROM TABLE(GENERATOR(ROWCOUNT => 100)));
CREATE TABLE SCRATCH (x INT);
-- STOPLOG_WH suspends itself after 60 idle seconds.

-- 5. Roles ------------------------------------------------------------------------
CREATE OR REPLACE ROLE STOPLOG_RO COMMENT = 'Stoplog: read only';
CREATE OR REPLACE ROLE STOPLOG_RW COMMENT = 'Stoplog tests: can write one scratch table (Stoplog must refuse it)';
CREATE OR REPLACE ROLE STOPLOG_NESTED COMMENT = 'Stoplog tests: inherits STOPLOG_RW (Stoplog must refuse it)';
GRANT ROLE STOPLOG_RO TO ROLE SYSADMIN;
GRANT ROLE STOPLOG_RW TO ROLE SYSADMIN;
GRANT ROLE STOPLOG_NESTED TO ROLE SYSADMIN;

GRANT USAGE ON WAREHOUSE STOPLOG_WH TO ROLE STOPLOG_RO;
GRANT USAGE ON WAREHOUSE STOPLOG_CAPPED_WH TO ROLE STOPLOG_RO;
GRANT USAGE ON DATABASE STOPLOG_TEST TO ROLE STOPLOG_RO;
GRANT USAGE ON SCHEMA STOPLOG_TEST.STOPLOG TO ROLE STOPLOG_RO;
GRANT SELECT ON ALL TABLES IN SCHEMA STOPLOG_TEST.STOPLOG TO ROLE STOPLOG_RO;
GRANT IMPORTED PRIVILEGES ON DATABASE SNOWFLAKE_SAMPLE_DATA TO ROLE STOPLOG_RO;

GRANT USAGE ON WAREHOUSE STOPLOG_WH TO ROLE STOPLOG_RW;
GRANT USAGE ON DATABASE STOPLOG_TEST TO ROLE STOPLOG_RW;
GRANT USAGE ON SCHEMA STOPLOG_TEST.STOPLOG TO ROLE STOPLOG_RW;
GRANT SELECT ON ALL TABLES IN SCHEMA STOPLOG_TEST.STOPLOG TO ROLE STOPLOG_RW;
GRANT INSERT ON TABLE STOPLOG_TEST.STOPLOG.SCRATCH TO ROLE STOPLOG_RW;

GRANT ROLE STOPLOG_RW TO ROLE STOPLOG_NESTED;

-- Trial accounts grant SNOWFLAKE_LEARNING_ROLE to PUBLIC, and with it CREATE SCHEMA on
-- SNOWFLAKE_LEARNING_DB. Every role inherits PUBLIC, so Stoplog refuses every role
-- until this grant is gone (found by the live tests, 2026-12-14).
EXECUTE IMMEDIATE $$
BEGIN
  REVOKE ROLE SNOWFLAKE_LEARNING_ROLE FROM ROLE PUBLIC;
  RETURN 'revoked SNOWFLAKE_LEARNING_ROLE from PUBLIC';
EXCEPTION
  WHEN OTHER THEN RETURN 'no SNOWFLAKE_LEARNING_ROLE grant on PUBLIC';
END;
$$;

-- 6. The CI service user (key pair only; a SERVICE user cannot have a password) ----
CREATE USER IF NOT EXISTS STOPLOG_CI TYPE = SERVICE COMMENT = 'Stoplog live tests (GitHub Actions)';
ALTER USER STOPLOG_CI SET
  TYPE = SERVICE
  DEFAULT_ROLE = STOPLOG_RO
  DEFAULT_WAREHOUSE = STOPLOG_WH
  RSA_PUBLIC_KEY = 'PASTE_PUBLIC_KEY_HERE';
-- Deliberately ('ALL'): the user also holds STOPLOG_RW, and the tests prove that
-- Stoplog turns secondary roles off, so a STOPLOG_RO session cannot use STOPLOG_RW's
-- INSERT. For a real deployment, give the Stoplog user only the read-only role and
-- set DEFAULT_SECONDARY_ROLES = ().
ALTER USER STOPLOG_CI SET DEFAULT_SECONDARY_ROLES = ('ALL');
GRANT ROLE STOPLOG_RO TO USER STOPLOG_CI;
GRANT ROLE STOPLOG_RW TO USER STOPLOG_CI;
GRANT ROLE STOPLOG_NESTED TO USER STOPLOG_CI;

-- 7. Result: the account identifier to save as the SNOWFLAKE_ACCOUNT secret.
-- "Run all" shows only this last result. If it is missing, the script stopped
-- earlier: look for the statement with the red error above.
SELECT CURRENT_ORGANIZATION_NAME() || '-' || CURRENT_ACCOUNT_NAME() AS snowflake_account,
       (SELECT COUNT(*) FROM STOPLOG_TEST.INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = 'STOPLOG') AS test_tables_created;
