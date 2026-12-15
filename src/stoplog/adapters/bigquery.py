"""BigQuery adapter.

- Pre-flight estimate: a dry-run job (``dry_run=True, use_query_cache=False``) returns
  ``total_bytes_processed``, ``statement_type``, the referenced tables and the
  referenced routines. On-demand pricing bills at least 10 MB per referenced table
  (and per query), rounded up to the MB, so the USD figure uses an upper bound on the
  bytes billed. The tier is ``exact`` for plain tables and ``upper_bound`` when a
  referenced table is clustered (block pruning happens at run time, so the dry run
  over-counts) or is a view, materialized view or INFORMATION_SCHEMA view; external
  tables and tables whose metadata cannot be read are ``heuristic``.
- Routines: a dry run reports the routines a query calls. Remote functions (Cloud Run
  or Cloud Functions behind a SQL name) and non-SQL, non-JavaScript UDFs run code
  outside BigQuery that the byte estimate does not price and that can call any
  endpoint, so the estimate fails (blocked) when a query calls one.
- Execution: ``maximum_bytes_billed`` is set on the real job as a hard backstop just
  above the estimate, plus ``job_timeout_ms`` and labels for agent/session attribution.
  A client-side timeout cancels the job. BigQuery runs ``SELECT 1; DROP TABLE t`` as a
  multi-statement script, so execute() refuses any SQL whose dry-run statement type is
  not SELECT (a second layer under the AST guard), unless ``allow_write_grants``.
- Preflight: the identity's IAM permissions are tested on the project (Resource
  Manager ``testIamPermissions``), on every table of the served datasets (BigQuery
  ``tables.testIamPermissions``, which includes dataset and project grants) and in
  the datasets' access lists. Write or admin permissions are refused unless
  ``allow_write_grants``; a check that cannot run refuses too (fail-closed).
- Routing to another warehouse is not supported (BigQuery has no per-query warehouse).
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from ..cost import Accuracy, CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, PreflightError, QueryResult

MIB = 1024**2
MIN_BILLED = 10 * MIB
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
CRM_TEST = "https://cloudresourcemanager.googleapis.com/v1/projects/{project}:testIamPermissions"

#: Project-level permissions that let the identity change data or metadata.
PROJECT_WRITE_PERMISSIONS = [
    "bigquery.datasets.create",
    "bigquery.datasets.update",
    "bigquery.datasets.delete",
    "bigquery.tables.create",
    "bigquery.tables.update",
    "bigquery.tables.updateData",
    "bigquery.tables.delete",
    "bigquery.routines.create",
    "bigquery.routines.update",
    "bigquery.routines.delete",
    "bigquery.models.create",
    "bigquery.models.updateData",
    "bigquery.models.delete",
    "bigquery.transfers.update",
    "bigquery.jobs.update",
]
#: Permissions that let the identity grant itself more, or act as someone else.
ADMIN_PERMISSIONS = [
    "resourcemanager.projects.setIamPolicy",
    "iam.serviceAccounts.actAs",
    "iam.serviceAccounts.getAccessToken",
    "iam.serviceAccountKeys.create",
]
#: Reported, not refused: connections let remote functions and federated queries run
#: with the connection's own service account.
WARN_PERMISSIONS = ["bigquery.connections.use"]
TABLE_WRITE_PERMISSIONS = [
    "bigquery.tables.updateData",
    "bigquery.tables.update",
    "bigquery.tables.delete",
    "bigquery.tables.setIamPolicy",
]
#: Dataset access-list roles that can write (legacy names and IAM role names).
WRITE_ACL_ROLES = {
    "WRITER",
    "OWNER",
    "roles/bigquery.dataEditor",
    "roles/bigquery.dataOwner",
    "roles/bigquery.admin",
    "roles/editor",
    "roles/owner",
}
MAX_TABLES_CHECKED = 1000
SAFE_ROUTINE_LANGUAGES = {"SQL", "JAVASCRIPT"}


def _label(v: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", str(v).lower())[:63]


def _round_up_mib(n: int) -> int:
    return -(-n // MIB) * MIB


def billed_upper_bound(processed: int, n_tables: int) -> int:
    """An upper bound on on-demand bytes billed: each referenced table is billed at
    least 10 MB and rounded up to the MB, so sum(max(round_up(b_i), 10 MB)) is at most
    processed + n_tables * 11 MiB. A query is billed at least 10 MB, and metadata
    queries (INFORMATION_SCHEMA) list no referenced table and dry-run at 0 bytes, so
    the bound never goes below 10 MB."""
    return max(_round_up_mib(processed) + n_tables * (MIN_BILLED + MIB), MIN_BILLED)


class _Cache:
    """A small thread-safe LRU with a TTL, for table and routine metadata and for the
    statement types of SQL already dry-run."""

    def __init__(self, size: int = 512, ttl: float = 300.0):
        self._d: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self.size, self.ttl = size, ttl

    def get(self, key):
        with self._lock:
            hit = self._d.get(key)
            if hit is None or time.monotonic() - hit[0] > self.ttl:
                self._d.pop(key, None)
                return None
            self._d.move_to_end(key)
            return hit[1]

    def put(self, key, value) -> None:
        with self._lock:
            self._d[key] = (time.monotonic(), value)
            self._d.move_to_end(key)
            while len(self._d) > self.size:
                self._d.popitem(last=False)


class BigQueryAdapter(Adapter):
    dialect = "bigquery"
    name = "bigquery"
    supports_routing = False

    def __init__(self, conf, client: Any, bq_module: Any, *, http: Any = None, identity: str | None = None):
        self.conf = conf
        self.client = client
        self.bq = bq_module
        #: An authorized requests session for the Resource Manager call in preflight.
        self.http = http
        #: The service account email the client runs as, when known.
        self.identity = identity
        self.default_catalog = conf.project
        self.default_db = (conf.default_dataset or "").split(".")[-1]
        self._tables = _Cache()
        self._routines = _Cache()
        self._stypes = _Cache(size=1024, ttl=600.0)

    @classmethod
    def connect(cls, conf) -> BigQueryAdapter:
        try:
            import google.auth  # type: ignore
            from google.auth import impersonated_credentials  # type: ignore
            from google.auth.transport.requests import AuthorizedSession  # type: ignore
            from google.cloud import bigquery  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the BigQuery extra: pip install 'stoplog[bigquery]'") from e
        # load_credentials_from_file reads service-account keys and external-account
        # (workload identity federation) configs alike.
        if conf.credentials_file:
            creds, _ = google.auth.load_credentials_from_file(conf.credentials_file, scopes=SCOPES)
        else:
            creds, _ = google.auth.default(scopes=SCOPES)
        if conf.impersonate_service_account:
            creds = impersonated_credentials.Credentials(
                source_credentials=creds, target_principal=conf.impersonate_service_account, target_scopes=SCOPES
            )
        identity = conf.impersonate_service_account or getattr(creds, "service_account_email", None)
        if identity in ("default", ""):
            identity = None
        client = bigquery.Client(project=conf.project, location=conf.location, credentials=creds)
        return cls(conf, client, bigquery, http=AuthorizedSession(creds), identity=identity)

    def _dataset_id(self, ds: str) -> str:
        return ds if "." in ds else f"{self.conf.project}.{ds}"

    def _config(self, **kw):
        if self.conf.default_dataset:
            kw["default_dataset"] = self._dataset_id(self.conf.default_dataset)
        return self.bq.QueryJobConfig(**kw)

    # ------------------------------------------------------------ preflight

    def _datasets(self) -> list[str]:
        if self.conf.default_dataset:
            return [self._dataset_id(self.conf.default_dataset)]
        return [f"{d.project}.{d.dataset_id}" for d in self.client.list_datasets()]

    def preflight(self) -> list[str]:
        warnings: list[str] = []
        if not self.conf.credentials_file and not self.conf.impersonate_service_account:
            warnings.append(
                "using Application Default Credentials; prefer a dedicated service account with only "
                "roles/bigquery.dataViewer (on the datasets) + roles/bigquery.jobUser (on the project)."
            )
        problems: list[str] = []
        try:
            granted = self._project_permissions(
                PROJECT_WRITE_PERMISSIONS + ADMIN_PERMISSIONS + WARN_PERMISSIONS + ["bigquery.jobs.create"]
            )
        except Exception as e:
            raise PreflightError(
                f"could not test the identity's IAM permissions on project {self.conf.project} (fail-closed): "
                f"{type(e).__name__}: {str(e)[:300]}. Enable the Cloud Resource Manager API "
                f"(gcloud services enable cloudresourcemanager.googleapis.com --project {self.conf.project})."
            ) from e
        admin = sorted(set(granted) & set(ADMIN_PERMISSIONS))
        if admin:
            raise PreflightError(
                f"the BigQuery identity has admin permissions on project {self.conf.project}: "
                f"{', '.join(admin)}. Use a service account with only dataViewer and jobUser."
            )
        if "bigquery.jobs.create" not in granted:
            raise PreflightError(
                f"the BigQuery identity cannot create jobs in project {self.conf.project}; "
                "grant roles/bigquery.jobUser on the project."
            )
        writes = sorted(set(granted) & set(PROJECT_WRITE_PERMISSIONS))
        if writes:
            problems.append(f"project {self.conf.project}: {', '.join(writes)}")
        for p in sorted(set(granted) & set(WARN_PERMISSIONS)):
            warnings.append(
                f"the identity has {p}: remote functions and federated queries can run through connections "
                "(the guard blocks EXTERNAL_QUERY and remote functions, but grants are the backstop)."
            )

        try:
            datasets = self._datasets()
            for ds in datasets:
                problems.extend(self._dataset_problems(ds, warnings))
        except PreflightError:
            raise
        except Exception as e:
            raise PreflightError(
                f"could not check BigQuery dataset and table permissions (fail-closed): "
                f"{type(e).__name__}: {str(e)[:300]}"
            ) from e
        if problems and not self.conf.allow_write_grants:
            raise PreflightError(
                "the BigQuery identity can write (" + "; ".join(problems) + "). Use a service account "
                "with only roles/bigquery.dataViewer and roles/bigquery.jobUser, or set "
                "allow_write_grants: true if writes are intended."
            )
        if problems:
            warnings.append("allow_write_grants is on; the identity can write: " + "; ".join(problems))
        warnings.append(
            "read-only is enforced by the AST guard, the dry-run statement type and the identity's IAM grants."
        )
        return warnings

    def _project_permissions(self, permissions: list[str]) -> list[str]:
        if self.http is None:
            raise AdapterError("no authorized HTTP session for the Resource Manager API")
        r = self.http.post(CRM_TEST.format(project=self.conf.project), json={"permissions": permissions}, timeout=30)
        if r.status_code != 200:
            raise AdapterError(f"HTTP {r.status_code}: {r.text[:300]}")
        return list(r.json().get("permissions", []))

    def _dataset_problems(self, ds: str, warnings: list[str]) -> list[str]:
        problems: list[str] = []
        dataset = self.client.get_dataset(ds)
        me = (self.identity or "").lower()
        for entry in dataset.access_entries or []:
            role = entry.role or ""
            if role not in WRITE_ACL_ROLES:
                continue
            etype, eid = entry.entity_type, str(entry.entity_id or "")
            if etype in ("userByEmail", "iamMember") and me and eid.lower().removeprefix("serviceaccount:") == me:
                problems.append(f"dataset {ds}: {role} granted to the identity")
            elif etype == "specialGroup" and eid in ("allAuthenticatedUsers", "allUsers"):
                problems.append(f"dataset {ds}: {role} granted to {eid}")
            elif etype in ("groupByEmail", "domain"):
                warnings.append(
                    f"dataset {ds}: {role} is granted to {etype} {eid}; group membership cannot be checked, "
                    "so make sure the Stoplog identity is not in it."
                )
        tables = list(self.client.list_tables(ds, max_results=MAX_TABLES_CHECKED + 1))
        if len(tables) > MAX_TABLES_CHECKED:
            warnings.append(
                f"dataset {ds} has more than {MAX_TABLES_CHECKED} tables; only the first {MAX_TABLES_CHECKED} were checked for write permissions."
            )
        for t in tables[:MAX_TABLES_CHECKED]:
            res = self.client.test_iam_permissions(f"{t.project}.{t.dataset_id}.{t.table_id}", TABLE_WRITE_PERMISSIONS)
            granted = sorted(set(res.get("permissions", [])) & set(TABLE_WRITE_PERMISSIONS))
            if granted:
                problems.append(f"table {t.dataset_id}.{t.table_id}: {', '.join(granted)}")
                break  # one table is enough to refuse; the rest of the dataset usually matches
        return problems

    # ------------------------------------------------------------ estimate

    def _table_kind(self, ref) -> tuple[str, list[str] | None]:
        """(table type, clustering fields). Dry runs list INFORMATION_SCHEMA views as
        referenced tables (live, 2026-12-14), and they have no table metadata: they are
        "METADATA". A table whose metadata cannot be read is "UNKNOWN"; both lower the
        tier instead of failing the estimate."""
        if "information_schema" in f"{ref.dataset_id}.{ref.table_id}".lower():
            return ("METADATA", None)
        key = f"{ref.project}.{ref.dataset_id}.{ref.table_id}"
        hit = self._tables.get(key)
        if hit is None:
            try:
                t = self.client.get_table(key)
                hit = (
                    str(getattr(t, "table_type", "") or "TABLE"),
                    list(getattr(t, "clustering_fields", None) or []) or None,
                )
            except Exception:
                hit = ("UNKNOWN", None)
            self._tables.put(key, hit)
        return hit

    def _routine_problem(self, ref: dict) -> str | None:
        key = f"{ref.get('projectId')}.{ref.get('datasetId')}.{ref.get('routineId')}"
        hit = self._routines.get(key)
        if hit is None:
            r = self.client.get_routine(key)
            if getattr(r, "remote_function_options", None) is not None:
                hit = ("remote function",)
            else:
                lang = str(getattr(r, "language", None) or "SQL").upper()
                hit = (f"{lang} routine",) if lang not in SAFE_ROUTINE_LANGUAGES else ("",)
            self._routines.put(key, hit)
        return f"{key} is a {hit[0]}" if hit[0] else None

    def estimate(self, sql: str) -> CostEstimate:
        try:
            job = self.client.query(sql, job_config=self._config(dry_run=True, use_query_cache=False))
            nbytes = int(job.total_bytes_processed or 0)
            stype = getattr(job, "statement_type", None)
            tables = list(getattr(job, "referenced_tables", None) or [])
            props = getattr(job, "_properties", None) or {}
            routines = ((props.get("statistics") or {}).get("query") or {}).get("referencedRoutines") or []
            self._stypes.put(sql, stype)
            bad = [p for p in (self._routine_problem(r) for r in routines) if p]
            kinds = {f"{t.dataset_id}.{t.table_id}": self._table_kind(t) for t in tables}
        except Exception as e:
            return CostEstimate.failed("bigquery.dry_run", f"{type(e).__name__}: {str(e)[:300]}")
        if bad:
            return CostEstimate.failed(
                "bigquery.dry_run",
                "the query calls code outside BigQuery that the dry run does not price "
                "and that can reach any endpoint: " + "; ".join(bad),
            )
        clustered = sorted(k for k, (_, cl) in kinds.items() if cl)
        external = sorted(k for k, (tt, _) in kinds.items() if tt in ("EXTERNAL", "UNKNOWN"))
        views = sorted(k for k, (tt, _) in kinds.items() if tt in ("VIEW", "MATERIALIZED_VIEW", "METADATA"))
        accuracy: Accuracy = "heuristic" if external else ("upper_bound" if clustered or views else "exact")
        billed = billed_upper_bound(nbytes, len(tables))
        details: dict = {
            "usd_per_tib": self.conf.usd_per_tib,
            "billed_bytes_upper": billed,
            "referenced_tables": len(tables),
            "note": "Bytes billed under on-demand pricing (10 MB minimum per table); not marginal cost under capacity (slot) pricing.",
        }
        if clustered:
            details["clustered_tables"] = clustered
        if external:
            details["external_tables"] = external
        if routines:
            details["routines"] = len(routines)
        return CostEstimate(
            bytes=nbytes,
            usd=bytes_to_usd(billed, self.conf.usd_per_tib),
            accuracy=accuracy,
            source="bigquery.dry_run",
            statement_type=stype,
            details=details,
        )

    # ------------------------------------------------------------ execute

    def _statement_type(self, sql: str) -> str | None:
        stype = self._stypes.get(sql)
        if stype is None:
            job = self.client.query(sql, job_config=self._config(dry_run=True, use_query_cache=False))
            stype = getattr(job, "statement_type", None)
            self._stypes.put(sql, stype)
        return stype

    def execute(
        self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None
    ) -> QueryResult:
        if warehouse:
            raise AdapterError("BigQuery adapter cannot route to another warehouse")
        if not self.conf.allow_write_grants:
            try:
                stype = self._statement_type(sql)
            except Exception as e:
                raise AdapterError(f"BigQuery error: {str(e)[:300]}") from e
            if str(stype or "").upper() != "SELECT":
                raise AdapterError(
                    f"BigQuery reports statement type {stype}, not SELECT; refused (BigQuery runs "
                    "stacked statements as a script)."
                )
        kw: dict = {
            "use_query_cache": True,
            "job_timeout_ms": int(timeout_seconds * 1000),
            "labels": {_label(k): _label(v) for k, v in {"app": "stoplog", **(tags or {})}.items()},
        }
        if max_bytes_billed is not None:
            kw["maximum_bytes_billed"] = int(max_bytes_billed)
        job = None
        try:
            job = self.client.query(sql, job_config=self._config(**kw))
            it = job.result(max_results=max_rows + 1, timeout=timeout_seconds)
            cols = [f.name for f in (it.schema or [])]
            rows = [list(r.values()) for r in it]
        except Exception as e:
            if job is not None and isinstance(e, (FutureTimeout, TimeoutError)):
                try:
                    job.cancel()
                except Exception:
                    pass
                raise AdapterError(
                    f"BigQuery timeout after {timeout_seconds}s; job {getattr(job, 'job_id', '?')} cancelled"
                ) from e
            where = f" (job {job.job_id})" if job is not None and getattr(job, "job_id", None) else ""
            raise AdapterError(f"BigQuery error{where}: {str(e)[:300]}") from e
        billed = getattr(job, "total_bytes_billed", None)
        return QueryResult(
            columns=cols,
            rows=[[_jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            actual_bytes=billed,
            actual_usd=bytes_to_usd(int(billed), self.conf.usd_per_tib) if billed is not None else None,
            query_id=getattr(job, "job_id", None),
            details={"cache_hit": getattr(job, "cache_hit", None), "location": getattr(job, "location", None)},
        )

    def list_tables(self) -> list[dict]:
        out = []
        for ds in self._datasets():
            for t in self.client.list_tables(ds):
                out.append({"database": t.project, "schema": t.dataset_id, "name": t.table_id})
        return out

    def describe_table(self, table: str) -> list[dict]:
        parts = table.split(".")
        if len(parts) == 1 and self.conf.default_dataset:
            table = f"{self._dataset_id(self.conf.default_dataset)}.{table}"
        t = self.client.get_table(table)
        return [{"name": f.name, "type": f.field_type} for f in t.schema]


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
