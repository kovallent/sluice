"""BigQuery adapter.

- Pre-flight estimate: a dry-run job (``dry_run=True, use_query_cache=False``) returns
  ``total_bytes_processed`` and ``statement_type``. Under on-demand pricing that is the
  billed scan, so the tier is ``exact`` (BigQuery bills at least 10 MiB per table).
- Execution: ``maximum_bytes_billed`` is set on the real job as a hard backstop just
  above the estimate, plus ``job_timeout_ms`` and labels for agent/session attribution.
- Statement type from the dry run must be SELECT for read-only policies (the engine
  checks it in addition to the AST guard).
- Routing to another warehouse is not supported (BigQuery has no per-query warehouse).
"""

from __future__ import annotations

import re
from typing import Any

from ..cost import CostEstimate, bytes_to_usd
from .base import Adapter, AdapterError, QueryResult

MIN_BILLED = 10 * 1024**2


def _label(v: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", str(v).lower())[:63]


class BigQueryAdapter(Adapter):
    dialect = "bigquery"
    name = "bigquery"
    supports_routing = False

    def __init__(self, conf, client: Any, bq_module: Any):
        self.conf = conf
        self.client = client
        self.bq = bq_module
        self.default_catalog = conf.project
        self.default_db = (conf.default_dataset or "").split(".")[-1]

    @classmethod
    def connect(cls, conf) -> "BigQueryAdapter":
        try:
            from google.cloud import bigquery  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise AdapterError("install the BigQuery extra: pip install 'sluice-gateway[bigquery]'") from e
        if conf.credentials_file:
            client = bigquery.Client.from_service_account_json(conf.credentials_file, project=conf.project, location=conf.location)
        else:
            client = bigquery.Client(project=conf.project, location=conf.location)
        return cls(conf, client, bigquery)

    def _config(self, **kw):
        if self.conf.default_dataset:
            ds = self.conf.default_dataset if "." in self.conf.default_dataset else f"{self.conf.project}.{self.conf.default_dataset}"
            kw["default_dataset"] = ds
        return self.bq.QueryJobConfig(**kw)

    def preflight(self) -> list[str]:
        w = []
        if not self.conf.credentials_file:
            w.append("using Application Default Credentials; prefer a dedicated service account with only "
                     "roles/bigquery.dataViewer + roles/bigquery.jobUser, never a person's owner credentials.")
        w.append("BigQuery IAM grants are not verified at startup; read-only is enforced by the AST guard and the dry-run statement type.")
        return w

    def estimate(self, sql: str) -> CostEstimate:
        try:
            job = self.client.query(sql, job_config=self._config(dry_run=True, use_query_cache=False))
            nbytes = int(job.total_bytes_processed or 0)
            stype = getattr(job, "statement_type", None)
        except Exception as e:
            return CostEstimate.failed("bigquery.dry_run", f"{type(e).__name__}: {str(e)[:300]}")
        billed = max(nbytes, MIN_BILLED) if nbytes > 0 else 0
        return CostEstimate(
            bytes=nbytes,
            usd=bytes_to_usd(billed, self.conf.usd_per_tib),
            accuracy="exact",
            source="bigquery.dry_run",
            statement_type=stype,
            details={"usd_per_tib": self.conf.usd_per_tib, "note": "Exact under on-demand pricing; not meaningful under capacity (slot) pricing."},
        )

    def execute(self, sql, *, timeout_seconds, max_rows, warehouse=None, tags=None, max_bytes_billed=None) -> QueryResult:
        if warehouse:
            raise AdapterError("BigQuery adapter cannot route to another warehouse")
        kw: dict = {"use_query_cache": True, "job_timeout_ms": int(timeout_seconds * 1000),
                    "labels": {_label(k): _label(v) for k, v in {"app": "sluice", **(tags or {})}.items()}}
        if max_bytes_billed is not None:
            kw["maximum_bytes_billed"] = int(max_bytes_billed)
        try:
            job = self.client.query(sql, job_config=self._config(**kw))
            it = job.result(max_results=max_rows + 1, timeout=timeout_seconds)
            cols = [f.name for f in (it.schema or [])]
            rows = [list(r.values()) for r in it]
        except Exception as e:
            raise AdapterError(f"BigQuery error: {str(e)[:300]}") from e
        billed = getattr(job, "total_bytes_billed", None)
        return QueryResult(
            columns=cols,
            rows=[[_jsonable(v) for v in r] for r in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            actual_bytes=billed,
            actual_usd=bytes_to_usd(int(billed), self.conf.usd_per_tib) if billed is not None else None,
            query_id=getattr(job, "job_id", None),
        )

    def list_tables(self) -> list[dict]:
        out = []
        datasets = [self.conf.default_dataset] if self.conf.default_dataset else [d.dataset_id for d in self.client.list_datasets()]
        for ds in datasets:
            for t in self.client.list_tables(ds):
                out.append({"database": t.project, "schema": t.dataset_id, "name": t.table_id})
        return out

    def describe_table(self, table: str) -> list[dict]:
        parts = table.split(".")
        if len(parts) == 1 and self.conf.default_dataset:
            table = f"{self.conf.default_dataset}.{table}"
        t = self.client.get_table(table)
        return [{"name": f.name, "type": f.field_type} for f in t.schema]


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)
