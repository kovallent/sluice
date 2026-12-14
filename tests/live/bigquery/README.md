# BigQuery live tests

`tests/live/test_bigquery.py` and the lexer probes in `tests/live/test_lexer_agreement.py` run against a real BigQuery project. They run only when `STOPLOG_LIVE=1` and `STOPLOG_LIVE_ENGINES` names `bigquery`; otherwise they are deselected, not skipped.

## One-time setup (about 10 minutes, no key, no billing)

1. Go to [console.cloud.google.com](https://console.cloud.google.com), sign in, and create a new project (project picker at the top > **New project**). Do not link a billing account: a project without billing is the free [BigQuery sandbox](https://cloud.google.com/bigquery/docs/sandbox) and cannot be charged. Note the **project ID** (for example `stoplog-live-123456`), not the name.
2. Open Cloud Shell (the `>_` button at the top right) and run, with your project ID:
   ```bash
   curl -fsSLO https://raw.githubusercontent.com/kovallent/stoplog/main/tests/live/bigquery/setup.sh
   bash setup.sh YOUR_PROJECT_ID
   ```
   (Before the PR merges, use the branch name instead of `main` in the URL.) The script makes three service accounts with no keys, a `stoplog_test` dataset with generated tables, and a workload identity pool that trusts only `kovallent/stoplog` jobs in the `bigquery-live` environment. It ends with `Stoplog BigQuery setup complete.` and two values.
3. In GitHub, open **kovallent/stoplog > Settings > Environments > New environment**, name it `bigquery-live`, and under **Environment variables** add the two values the script printed: `GCP_PROJECT` and `GCP_WIF_PROVIDER`. They are variables, not secrets: nothing secret exists.
4. Wait about 5 minutes for IAM to apply, then run the `Live BigQuery` workflow (or re-run it on the pull request).

The script is safe to run again; it recreates the test tables. Sandbox tables expire after 60 days, so rerun it if the tests report missing tables.

## Identities

| Service account | Grants | Expected |
|---|---|---|
| `stoplog-ro` | `READER` on dataset `stoplog_test`, `roles/bigquery.jobUser` on the project | Stoplog serves it |
| `stoplog-rw` | `WRITER` on dataset `stoplog_test` (a dataset-level grant) | preflight refuses it |
| `stoplog-proj` | `roles/bigquery.dataEditor` on the project | preflight refuses it |

The tests prove each decoy really can create a table, and that the read-only account cannot.

## Running locally

With your own `gcloud auth application-default login` credentials and `roles/iam.serviceAccountTokenCreator` on the three accounts:

```bash
GCP_PROJECT=YOUR_PROJECT_ID STOPLOG_LIVE=1 STOPLOG_LIVE_ENGINES=bigquery STOPLOG_LIVE_REPORT_DIR=live-report pytest tests/live -rs
```

## What the accuracy test writes

`test_cost_estimate_accuracy` runs about 20 queries (generated tables, a clustered copy, three tiny tables, `INFORMATION_SCHEMA`, a SQL UDF and two small public datasets) with the cache off, and compares each dry-run estimate with the job's `total_bytes_processed` and `total_bytes_billed`. It writes `bigquery-accuracy.json` and a table in the run summary. It fails if a job bills more than the estimate's `billed_bytes_upper`, or processes more than an `exact` estimate.
