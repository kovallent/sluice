#!/usr/bin/env bash
# Prepare a Google Cloud project for Stoplog's BigQuery live tests.
#
# Run it in Cloud Shell (console.cloud.google.com, the >_ button) as the project's
# owner:   bash setup.sh YOUR_PROJECT_ID
# It is safe to run again: every step checks what exists and only adds what is missing
# (the test tables are recreated).
#
# What it makes, all in YOUR_PROJECT_ID:
# - three service accounts, none with a key:
#     stoplog-ro    the identity Stoplog runs as: READER on dataset stoplog_test, jobUser on the project
#     stoplog-rw    a decoy Stoplog must refuse: WRITER on dataset stoplog_test
#     stoplog-proj  a decoy Stoplog must refuse: roles/bigquery.dataEditor on the project
# - dataset stoplog_test (US) with generated test tables (about 600 MB, free in the sandbox)
# - a workload identity pool `stoplog-ci` whose GitHub provider trusts only the
#   kovallent/stoplog repository (by its numeric id) running in the `bigquery-live`
#   environment, so GitHub Actions can act as the three accounts with no stored secret.
#
# Cost: designed for the BigQuery sandbox (no billing account), which is free and
# cannot charge: queries stop at 1 TB a month and storage at 10 GB. A test run reads a
# few GB. The script refuses a project with billing turned on unless ALLOW_BILLING=1.
# Sandbox tables expire after 60 days; run the script again to recreate them.
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

PROJECT="${1:?usage: bash setup.sh YOUR_PROJECT_ID}"
REPO="kovallent/stoplog"
REPO_ID="1494700525"            # GitHub's numeric id for kovallent/stoplog (a re-created repo gets a new one)
ENVIRONMENT="bigquery-live"     # the GitHub environment the workflow runs in
POOL="stoplog-ci"
PROVIDER="github"
DS="stoplog_test"
LOC="US"
RO="stoplog-ro@${PROJECT}.iam.gserviceaccount.com"
RW="stoplog-rw@${PROJECT}.iam.gserviceaccount.com"
PROJ="stoplog-proj@${PROJECT}.iam.gserviceaccount.com"

step() { printf '\n== %s\n' "$*"; }

step "1/7 Project ${PROJECT}"
gcloud projects describe "$PROJECT" --format='value(projectId)' >/dev/null
gcloud config set project "$PROJECT" >/dev/null 2>&1
NUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
echo "project number: $NUM"
BILLING="$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)' 2>/dev/null || echo unknown)"
echo "billing enabled: ${BILLING:-unknown}"
if [ "${BILLING}" = "True" ] && [ "${ALLOW_BILLING:-0}" != "1" ]; then
  echo "This project has billing turned on, so queries could cost money. Use a new project with no billing"
  echo "account (the BigQuery sandbox), or rerun with ALLOW_BILLING=1 to continue anyway."
  exit 1
fi

step "2/7 APIs (BigQuery, IAM, STS, IAM credentials, Resource Manager)"
gcloud services enable bigquery.googleapis.com iam.googleapis.com iamcredentials.googleapis.com \
  sts.googleapis.com cloudresourcemanager.googleapis.com --project "$PROJECT"

step "3/7 Service accounts (no keys)"
for name in stoplog-ro stoplog-rw stoplog-proj; do
  email="${name}@${PROJECT}.iam.gserviceaccount.com"
  if gcloud iam service-accounts describe "$email" --project "$PROJECT" >/dev/null 2>&1; then
    echo "exists: $email"
  else
    gcloud iam service-accounts create "$name" --project "$PROJECT" --display-name "Stoplog live tests ($name)" >/dev/null
    echo "created: $email"
  fi
done
# New service accounts can take a few seconds to be visible to IAM.
for email in "$RO" "$RW" "$PROJ"; do
  for i in $(seq 1 12); do gcloud iam service-accounts describe "$email" >/dev/null 2>&1 && break; sleep 5; done
done

step "4/7 Project roles"
bind() {  # bind MEMBER ROLE
  for i in 1 2 3 4 5; do
    gcloud projects add-iam-policy-binding "$PROJECT" --member "$1" --role "$2" --condition=None >/dev/null && { echo "ok: $2 -> $1"; return; }
    sleep 10
  done
  echo "failed: $2 -> $1"; exit 1
}
bind "serviceAccount:$RO" roles/bigquery.jobUser
bind "serviceAccount:$RW" roles/bigquery.jobUser
bind "serviceAccount:$PROJ" roles/bigquery.jobUser
bind "serviceAccount:$PROJ" roles/bigquery.dataEditor

step "5/7 Dataset ${DS} and test tables"
bq show --project_id "$PROJECT" "${PROJECT}:${DS}" >/dev/null 2>&1 || bq --location "$LOC" mk --dataset "${PROJECT}:${DS}"
q() { bq --quiet --project_id "$PROJECT" --location "$LOC" query --use_legacy_sql=false --nouse_cache "$1" >/dev/null; }
T="\`${PROJECT}.${DS}"
# Dates are in 2027: sandbox partitions expire 60 days after their date, so past dates would vanish.
q "CREATE OR REPLACE TABLE ${T}.orders\` PARTITION BY order_date AS
   SELECT a * 1000 + b AS id, MOD(a * 1000 + b, 1000) AS customer_id,
          ROUND(MOD((a * 1000 + b) * 7919, 100000) / 100, 2) AS amount,
          DATE_ADD(DATE '2027-01-01', INTERVAL MOD(a, 365) DAY) AS order_date,
          CONCAT('order note ', CAST(a * 1000 + b AS STRING), ' lorem ipsum dolor') AS note
   FROM UNNEST(GENERATE_ARRAY(0, 4999)) AS a, UNNEST(GENERATE_ARRAY(0, 999)) AS b"
echo "orders: 5,000,000 rows, partitioned by order_date"
q "CREATE OR REPLACE TABLE ${T}.orders_clustered\` PARTITION BY order_date CLUSTER BY customer_id AS SELECT * FROM ${T}.orders\`"
echo "orders_clustered: same rows, clustered by customer_id"
q "CREATE OR REPLACE TABLE ${T}.customers\` AS
   SELECT c AS customer_id, CONCAT('name ', CAST(c AS STRING)) AS name, MOD(c, 10) AS region_id
   FROM UNNEST(GENERATE_ARRAY(0, 999)) AS c"
q "CREATE OR REPLACE TABLE ${T}.regions\` AS SELECT r AS region_id, CONCAT('region ', CAST(r AS STRING)) AS name FROM UNNEST(GENERATE_ARRAY(0, 9)) AS r"
q "CREATE OR REPLACE TABLE ${T}.users_pii\` AS
   SELECT u AS user_id, FORMAT('%03d-%02d-%04d', MOD(u, 900) + 100, MOD(u, 90) + 10, u) AS ssn FROM UNNEST(GENERATE_ARRAY(1, 100)) AS u"
q "CREATE OR REPLACE TABLE ${T}.scratch\` (x INT64)"
q "CREATE OR REPLACE FUNCTION ${T}.add_one\`(x INT64) AS (x + 1)"
echo "customers, regions, users_pii, scratch, add_one(): done"

step "6/7 Dataset access: READER for stoplog-ro, WRITER for stoplog-rw"
ACL="$(mktemp)"
bq show --format=prettyjson "${PROJECT}:${DS}" > "$ACL"
python3 - "$ACL" "$RO" "$RW" <<'PY'
import json, sys
path, ro, rw = sys.argv[1:]
d = json.load(open(path))
access = [a for a in d.get("access", []) if a.get("userByEmail") not in (ro, rw)]
access += [{"role": "READER", "userByEmail": ro}, {"role": "WRITER", "userByEmail": rw}]
json.dump({"access": access}, open(path, "w"))
PY
bq update --source "$ACL" "${PROJECT}:${DS}" >/dev/null
rm -f "$ACL"
echo "ok"

step "7/7 Workload identity federation for GitHub Actions (${REPO}, environment ${ENVIRONMENT})"
state="$(gcloud iam workload-identity-pools describe "$POOL" --location global --format='value(state)' 2>/dev/null || true)"
if [ -z "$state" ]; then
  gcloud iam workload-identity-pools create "$POOL" --location global --display-name "Stoplog CI" >/dev/null
elif [ "$state" = "DELETED" ]; then
  gcloud iam workload-identity-pools undelete "$POOL" --location global >/dev/null
fi
MAPPING="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.repository=assertion.repository,attribute.environment=assertion.environment"
CONDITION="assertion.repository_id == '${REPO_ID}' && assertion.environment == '${ENVIRONMENT}'"
pstate="$(gcloud iam workload-identity-pools providers describe "$PROVIDER" --workload-identity-pool "$POOL" --location global --format='value(state)' 2>/dev/null || true)"
if [ -z "$pstate" ]; then
  gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" --workload-identity-pool "$POOL" --location global \
    --issuer-uri "https://token.actions.githubusercontent.com" --attribute-mapping "$MAPPING" --attribute-condition "$CONDITION" >/dev/null
else
  [ "$pstate" = "DELETED" ] && gcloud iam workload-identity-pools providers undelete "$PROVIDER" --workload-identity-pool "$POOL" --location global >/dev/null
  gcloud iam workload-identity-pools providers update-oidc "$PROVIDER" --workload-identity-pool "$POOL" --location global \
    --issuer-uri "https://token.actions.githubusercontent.com" --attribute-mapping "$MAPPING" --attribute-condition "$CONDITION" >/dev/null
fi
PRINCIPALS="principalSet://iam.googleapis.com/projects/${NUM}/locations/global/workloadIdentityPools/${POOL}/attribute.repository_id/${REPO_ID}"
for email in "$RO" "$RW" "$PROJ"; do
  gcloud iam service-accounts add-iam-policy-binding "$email" --member "$PRINCIPALS" --role roles/iam.workloadIdentityUser >/dev/null
  echo "ok: GitHub ${REPO} may act as $email"
done

WIF="projects/${NUM}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}"
cat <<EOF

Stoplog BigQuery setup complete.

In GitHub (${REPO} > Settings > Environments > ${ENVIRONMENT} > Environment variables), add:

  GCP_PROJECT       ${PROJECT}
  GCP_WIF_PROVIDER  ${WIF}

These are not secrets: there is no key. Google trusts only GitHub Actions jobs from
${REPO} that run in the ${ENVIRONMENT} environment. IAM changes can take a few
minutes to apply, so wait 5 minutes before the first run.
EOF
