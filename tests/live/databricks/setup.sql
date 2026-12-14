-- Stoplog live-test setup for Databricks Free Edition (or any Unity Catalog workspace).
--
-- Run it once in the SQL editor as yourself (the workspace admin), on the
-- "Serverless Starter Warehouse", with "Run all". Before running, paste the
-- Application IDs of the two service principals into the two lines below.
-- Rerunning it is safe: it replaces the test tables and repeats the grants.
--
-- It creates the schema workspace.stoplog_test with a 5M-row partitioned `orders`
-- table, a liquid-clustered copy, a view, four small tables and three functions, and
-- grants:
--   stoplog-ro: USE CATALOG, USE SCHEMA, SELECT, EXECUTE (read only; Stoplog must accept it)
--   stoplog-rw: the same plus MODIFY and CREATE TABLE (Stoplog must refuse it)
-- Last, it removes the write privileges that every workspace user gets by default on
-- workspace.default (CREATE TABLE and others), which would let any identity,
-- including stoplog-ro, create tables there. See tests/live/databricks/README.md.

DECLARE OR REPLACE VARIABLE ro_app_id STRING DEFAULT 'PASTE-stoplog-ro-APPLICATION-ID';
DECLARE OR REPLACE VARIABLE rw_app_id STRING DEFAULT 'PASTE-stoplog-rw-APPLICATION-ID';

CREATE SCHEMA IF NOT EXISTS workspace.stoplog_test COMMENT 'Stoplog live tests';
USE CATALOG workspace;
USE SCHEMA stoplog_test;

-- 5,000,000 orders over 365 days of 2026, one partition per day (about 13,700 rows each).
CREATE OR REPLACE TABLE orders PARTITIONED BY (order_date) AS
SELECT
  id,
  CAST(id % 10000 AS BIGINT) AS customer_id,
  CAST((id * 7919 % 100000) / 100.0 AS DECIMAL(12, 2)) AS amount,
  date_add(DATE'2026-01-01', CAST(id % 365 AS INT)) AS order_date,
  concat('note-', sha2(CAST(id AS STRING), 256)) AS note
FROM range(5000000);

-- The same rows, liquid-clustered by customer.
CREATE OR REPLACE TABLE orders_clustered CLUSTER BY (customer_id) AS SELECT * FROM orders;
OPTIMIZE orders_clustered;

CREATE OR REPLACE TABLE customers AS
SELECT id AS customer_id, CAST(id % 5 AS INT) AS region_id, concat('customer-', id) AS name FROM range(10000);

CREATE OR REPLACE TABLE regions AS
SELECT CAST(id AS INT) AS region_id, element_at(array('north', 'south', 'east', 'west', 'central'), CAST(id AS INT) + 1) AS region
FROM range(5);

CREATE OR REPLACE TABLE users_pii AS
SELECT id, concat('user', id, '@example.com') AS email, lpad(CAST(id AS STRING), 9, '0') AS ssn FROM range(100);

CREATE OR REPLACE TABLE scratch (x BIGINT);

CREATE OR REPLACE VIEW big_orders AS SELECT id, customer_id, amount, order_date FROM orders WHERE amount > 900;

-- A plain SQL function (allowed), a Python function and a SQL function that calls a
-- model (both must be refused: they run code or bill per token outside the estimate).
CREATE OR REPLACE FUNCTION add_one(x BIGINT) RETURNS BIGINT RETURN x + 1;
CREATE OR REPLACE FUNCTION ask_model(t STRING) RETURNS STRING
  RETURN ai_query('databricks-meta-llama-3-3-70b-instruct', t);
CREATE OR REPLACE FUNCTION py_add_one(x BIGINT) RETURNS BIGINT LANGUAGE PYTHON AS $$
return x + 1
$$;

ANALYZE TABLE orders COMPUTE STATISTICS FOR ALL COLUMNS;
ANALYZE TABLE orders_clustered COMPUTE STATISTICS FOR ALL COLUMNS;
ANALYZE TABLE customers COMPUTE STATISTICS FOR ALL COLUMNS;

-- Grants. Principals are named by Application ID.
EXECUTE IMMEDIATE 'GRANT USE CATALOG ON CATALOG workspace TO `' || ro_app_id || '`';
EXECUTE IMMEDIATE 'GRANT USE SCHEMA, SELECT, EXECUTE ON SCHEMA workspace.stoplog_test TO `' || ro_app_id || '`';
EXECUTE IMMEDIATE 'GRANT USE CATALOG ON CATALOG workspace TO `' || rw_app_id || '`';
EXECUTE IMMEDIATE 'GRANT USE SCHEMA, SELECT, EXECUTE, MODIFY, CREATE TABLE ON SCHEMA workspace.stoplog_test TO `' || rw_app_id || '`';

-- Remove the default write privileges on workspace.default from everyone but you.
BEGIN
  FOR g AS SELECT DISTINCT grantee FROM workspace.information_schema.schema_privileges
           WHERE schema_name = 'default' AND privilege_type NOT IN ('USE SCHEMA', 'SELECT', 'EXECUTE', 'READ VOLUME', 'BROWSE')
             AND grantee <> current_user()
  DO
    EXECUTE IMMEDIATE 'REVOKE CREATE TABLE, CREATE VOLUME, CREATE MODEL, CREATE FUNCTION, CREATE MATERIALIZED VIEW ON SCHEMA workspace.default FROM `' || g.grantee || '`';
  END FOR;
END;

-- What you should see: one row per table with these row counts, and the two
-- service principals' grants on workspace.stoplog_test.
SELECT 'orders' AS object, COUNT(*) AS row_count FROM orders
UNION ALL SELECT 'orders_clustered', COUNT(*) FROM orders_clustered
UNION ALL SELECT 'customers', COUNT(*) FROM customers
UNION ALL SELECT 'regions', COUNT(*) FROM regions
UNION ALL SELECT 'users_pii', COUNT(*) FROM users_pii
UNION ALL SELECT concat('grants to ', grantee), COUNT(*) FROM workspace.information_schema.schema_privileges
  WHERE schema_name = 'stoplog_test' AND grantee IN (ro_app_id, rw_app_id) GROUP BY grantee;
