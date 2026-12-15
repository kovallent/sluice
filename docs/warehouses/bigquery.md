# BigQuery

Tested against a live BigQuery sandbox project in the keyless `Live BigQuery` workflow (141 of 141 pass), plus mocks. The commands below follow [`tests/live/bigquery/setup.sh`](../../tests/live/bigquery/setup.sh), which those runs use, without its test decoys.

```bash
pip install "stoplog[bigquery] @ git+https://github.com/kovallent/stoplog"
```

## 1. Create a read-only identity

A service account with **`roles/bigquery.dataViewer` on the datasets** the agent may read and **`roles/bigquery.jobUser` on the project** that runs the jobs. Nothing else. Stoplog also needs the Cloud Resource Manager API turned on to test the identity's permissions at startup.

```bash
PROJECT=my-project
DATASET=analytics
SA=stoplog-ro@${PROJECT}.iam.gserviceaccount.com

gcloud services enable bigquery.googleapis.com cloudresourcemanager.googleapis.com iamcredentials.googleapis.com --project "$PROJECT"
gcloud iam service-accounts create stoplog-ro --project "$PROJECT" --display-name "Stoplog (read only)"

# Run queries in the project:
gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$SA" --role roles/bigquery.jobUser --condition=None

# Read one dataset (a dataset-level grant, not a project-wide dataViewer):
bq query --use_legacy_sql=false --project_id "$PROJECT" \
  "GRANT \`roles/bigquery.dataViewer\` ON SCHEMA \`${PROJECT}.${DATASET}\` TO 'serviceAccount:${SA}'"
```

The live setup grants the dataset role through the dataset's access list (`READER`), which is the same role; either form works.

Avoid key files. Two keyless ways to sign in as the account:

- **Impersonation:** the person or machine running Stoplog signs in with `gcloud auth application-default login` and holds `roles/iam.serviceAccountTokenCreator` on `stoplog-ro`; set `impersonate_service_account`.
- **Workload identity federation:** for CI or another cloud, point `credentials_file` at an external-account config (what the `Live BigQuery` workflow does).

Do not grant `roles/bigquery.dataEditor`, `dataOwner`, `admin`, `roles/editor` or `roles/owner` on the project or the datasets, and keep the account out of groups that hold a write role on a dataset (Stoplog cannot see group membership and warns when a dataset grants a write role to a group).

## 2. Connect Stoplog

```yaml
connection:
  type: bigquery
  project: my-project                 # where jobs run and are billed
  location: US
  default_dataset: analytics          # also the dataset the startup check inspects
  impersonate_service_account: stoplog-ro@my-project.iam.gserviceaccount.com
  usd_per_tib: 6.25                   # your on-demand rate
```

Then run `stoplog doctor --policy policies.yaml`.

## 3. What Stoplog enforces on BigQuery

| Layer | What it does |
|---|---|
| AST guard | Everything in the README's "What it enforces" table, plus BigQuery's generative AI functions (`AI.*`, `ML.GENERATE_*`) blocked by default. |
| Startup check | Tests the identity's IAM permissions on the project (Resource Manager `testIamPermissions`), on the tables of the served datasets (the first 1,000 per dataset; `default_dataset` only when it is set) and in the datasets' access lists. Any permission to create, change or delete datasets, tables, routines or models is refused; permission to change IAM or act as a service account is always refused; no `bigquery.jobs.create` is refused. A check that cannot run refuses too. |
| Every job | A dry run first. Its statement type must be `SELECT`, because BigQuery runs `SELECT 1; DROP TABLE t` as a script. Queries that call remote functions or non-SQL, non-JavaScript UDFs are blocked, since they run code outside BigQuery that no dry run prices. |
| Run time | `maximum_bytes_billed` set just above the billed upper bound, so **BigQuery itself fails a job that would bill more**. `job_timeout_ms`, client-side cancel, and job labels for agent and session. |
| Not available | Routing: BigQuery has no per-query warehouse, so routing rules block instead. |

## 4. Cost estimates and accuracy

- **Source:** a dry-run job (`dry_run=True`, `use_query_cache=False`), free and never run: `total_bytes_processed`, the referenced tables and routines.
- **Billing minimum:** on-demand pricing bills at least 10 MB per referenced table and per query. The estimate prices `billed_bytes_upper` = round-up(bytes) + 11 MiB per referenced table, at least 10 MiB, at `usd_per_tib` (default 6.25, the on-demand list price).
- **Tiers:** `exact` when every referenced table is a plain table; `upper_bound` when one is clustered (block pruning happens at run time, so the dry run over-counts), a view, a materialized view or an `INFORMATION_SCHEMA` view; `heuristic` with an external table.
- **Measured live** (2026-12-14, sandbox project, about 20 queries): every `exact` estimate matched bytes processed to the byte, and bytes billed stayed within `billed_bytes_upper` on 21 of 21. Three tiny tables billed exactly the 30 MiB minimum.
- **Actual cost:** BigQuery reports bytes billed per job, so budgets are settled to the real figure after each query.
- **Capacity (editions) pricing:** the bytes are still right, but the USD figure is not your marginal cost. Use `cost.approval_bytes` and `cost.max_bytes` there.

Details: [`docs/COST_ESTIMATES.md`](../COST_ESTIMATES.md#bigquery).

## Known limits

- Reservation and editions projects are not detected yet; the USD figure assumes on-demand pricing.
- Live tests ran in a sandbox project (no billing) on generated tables and small public datasets.
