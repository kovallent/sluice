# Snowflake live tests

`tests/live/test_snowflake.py` and the lexer probes in `tests/live/test_lexer_agreement.py` run against a real Snowflake account. They run only when `STOPLOG_LIVE=1` and `STOPLOG_LIVE_ENGINES` names `snowflake`; otherwise they are deselected, not skipped.

## One-time account setup

1. Make a key pair (the CI user is a `TYPE = SERVICE` user, which cannot have a password):
   ```bash
   openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out stoplog_ci_key.p8 -nocrypt
   openssl rsa -in stoplog_ci_key.p8 -pubout -out stoplog_ci_key.pub
   ```
2. In `setup.sql`, replace `PASTE_PUBLIC_KEY_HERE` with the body of `stoplog_ci_key.pub` on one line, and run the script in a Snowsight worksheet as `ACCOUNTADMIN`. It creates two X-Small warehouses with a 60-second auto-suspend under a 10-credit monthly resource monitor, a small test database, the read-only role `STOPLOG_RO`, two write-capable roles Stoplog must refuse (`STOPLOG_RW`, and `STOPLOG_NESTED` which inherits it), and the service user `STOPLOG_CI`.
3. Optional: run `adaptive.sql` as `ACCOUNTADMIN` to add an adaptive warehouse, `STOPLOG_ADAPTIVE_WH`. `test_adaptive_warehouse_is_blocked_while_cost_rules_are_on` checks that Stoplog blocks it while cost rules are on, without running anything on it. Without the warehouse, the test checks that a missing warehouse is blocked instead, and warns that adaptive was covered by mocks only.
4. In GitHub, create the environment `snowflake-live` and add the secrets `SNOWFLAKE_ACCOUNT` (the `orgname-accountname` identifier the script prints last) and `SNOWFLAKE_PRIVATE_KEY` (the whole `.p8` file). Never commit or paste them anywhere else.

The `Live Snowflake` workflow (`.github/workflows/live-snowflake.yml`) runs on pull requests that touch the Snowflake adapter or these tests, and on demand.

## Running locally

```bash
export SNOWFLAKE_ACCOUNT=orgname-accountname
export SNOWFLAKE_PRIVATE_KEY_FILE=$HOME/.ssh/stoplog_ci_key.p8
STOPLOG_LIVE=1 STOPLOG_LIVE_ENGINES=snowflake STOPLOG_LIVE_REPORT_DIR=live-report pytest tests/live -rs
```

`SNOWFLAKE_USER`, `SNOWFLAKE_WAREHOUSE` and `SNOWFLAKE_CAPPED_WAREHOUSE` override the names from `setup.sql`.

## Why the CI user holds a write role

The script grants `STOPLOG_RW` to `STOPLOG_CI` and sets its `DEFAULT_SECONDARY_ROLES = ('ALL')`, which is Snowflake's default for new users since the 2024_08 behavior change. With that default, a session whose primary role is read-only can still use every other role granted to the user. The tests show a plain `STOPLOG_RO` session writing through `STOPLOG_RW`, then show that Stoplog's session (which runs `USE SECONDARY ROLES NONE` and checks it) cannot. In a real deployment, give the Stoplog user only the read-only role and set `DEFAULT_SECONDARY_ROLES = ()`.

## What the accuracy test writes

`test_cost_estimate_accuracy` runs a fixed set of queries on the test database and on `SNOWFLAKE_SAMPLE_DATA` (TPC-H SF1 and SF10) with the result cache off, and compares each `EXPLAIN USING JSON` estimate with `QUERY_HISTORY` (`BYTES_SCANNED`, `EXECUTION_TIME`, partitions). It writes `snowflake-accuracy.json` (including each plan's `GlobalStats`) and a table in the CI run summary. It fails only if a query scans more than `bytesAssigned`, which the adapter labels an upper bound.
