"""Pluggable result-export destinations.

The runner (per-job rows) and the orchestrator (the single workflow-usage row)
no longer talk to ``praktika.cidb.CIDB`` directly — they build the configured
list of exporters and iterate them. Each exporter owns its transport,
connection, target table and **row schema**, so a project can fan out CI results
to several destinations at once, *including two external databases with
different schemas*, and a new destination is just another entry in the registry
— no change to the call sites.

A project declares destinations as a list of :class:`ResultExport` configs on
``Settings.RESULT_EXPORT`` — each config carries its own secret / database /
table, so there is no single global "external CIDB" knob::

    from praktika.result_export import ResultExport, CIDB, EXTERNAL_CIDB

    RESULT_EXPORT = [
        ResultExport(CIDB),  # internal, reuses SECRET_CI_DB_CONNECTION
        ResultExport(EXTERNAL_CIDB, secret="praktika-ext-cidb",
                     database="default", table="praktika_checks"),
        ResultExport(EXTERNAL_CIDB, secret="analytics-cidb",  # a second external DB
                     database="analytics", table="praktika_results"),
    ]

``None`` (the default) keeps the single-destination behaviour: the internal
CIDB, reusing ``SECRET_CI_DB_CONNECTION`` / ``CI_DB_*``. The whole thing is
gated by the per-workflow ``Workflow.Config.enable_cidb``.

Mirrors the shape of the log-export seam (``infrastructure/native/log_export.py``):
plain string destination constants (so project config need not import this
module) and a config dataclass per destination.
"""

import dataclasses
import hashlib
import json
import re
import urllib.parse
from typing import List, Optional, Tuple

from ._environment import _Environment
from .info import Info
from .result import Result
from .settings import Settings
from .utils import Utils

# Destination string constants. Plain strings, matching the log-export seam, so
# a project's Settings can name a destination without importing this module.
CIDB = "cidb"
EXTERNAL_CIDB = "external_cidb"
_DESTINATIONS = (CIDB, EXTERNAL_CIDB)

# Bumped when the external row schema changes; written to the `schema_version`
# column so a consumer can tell producer generations apart.
EXTERNAL_SCHEMA_VERSION = 1


@dataclasses.dataclass
class ResultExport:
    """One result-export destination's config (what a project puts in
    ``Settings.RESULT_EXPORT``). Owns the destination's connection and target so
    multiple destinations — even two external DBs with different schemas —
    coexist without a shared global knob.

    - ``destination``: a destination constant (``CIDB`` / ``EXTERNAL_CIDB``).
    - ``secret``: SSM param name of the ``{url,user,password[,database,table]}``
      blob. Empty on ``cidb`` falls back to ``Settings.SECRET_CI_DB_CONNECTION``.
    - ``database`` / ``table``: target overrides. Empty falls back to the blob,
      then (``cidb`` only) to ``Settings.CI_DB_*``. ``external_cidb`` requires a
      ``table`` (e.g. ``praktika_checks``).
    - ``label``: optional display label when several share a destination.
    """

    destination: str
    secret: str = ""
    database: str = ""
    table: str = ""
    label: str = ""


def normalize_result_export(value) -> List[ResultExport]:
    """Accept ``None`` / a destination string / a :class:`ResultExport` / a list
    of those → a list of :class:`ResultExport`. ``None`` maps to ``[]`` (the
    caller supplies the default)."""
    if value is None:
        return []
    if isinstance(value, ResultExport):
        return [value]
    if isinstance(value, str):
        return [ResultExport(value)]
    out: List[ResultExport] = []
    for item in value:
        if isinstance(item, ResultExport):
            out.append(item)
        elif isinstance(item, str):
            out.append(ResultExport(item))
    return out


# --------------------------------------------------------------------------- #
# Failure fingerprint
# --------------------------------------------------------------------------- #

_RE_HEX = re.compile(r"0x[0-9a-fA-F]+|\b[0-9a-fA-F]{8,}\b")
_RE_NUM = re.compile(r"\d+")
_RE_WS = re.compile(r"\s+")


def failure_fingerprint(status, text: str) -> str:
    """A stable hash of the normalised failure text, for grouping recurring
    failures. Empty for non-failing rows or empty text.

    Normalisation strips volatile tokens (hex/uuids/addresses, then digits) and
    collapses whitespace so the same failure fingerprints identically across
    runs. Deliberately simple — refine the normalisation as needed; the column
    is advisory, not a key."""
    if status not in (Result.Status.FAIL, Result.Status.ERROR):
        return ""
    if not text:
        return ""
    t = text.lower()
    t = _RE_HEX.sub("", t)
    t = _RE_NUM.sub("", t)
    t = _RE_WS.sub(" ", t).strip()
    if not t:
        return ""
    return hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Base
# --------------------------------------------------------------------------- #


class ResultExporter:
    """Runtime behaviour for one :class:`ResultExport` config. Subclasses own
    their transport, connection, target table and row schema; the call sites
    stay destination-agnostic."""

    destination: str = ""

    def __init__(self, workflow, config: ResultExport):
        self.workflow = workflow
        self.config = config

    @property
    def label(self) -> str:
        """Display label — distinguishes several configs sharing a destination."""
        if self.config.label:
            return self.config.label
        if self.config.table:
            return f"{self.destination}:{self.config.table}"
        return self.destination

    def is_configured(self) -> Tuple[bool, str]:
        """``(ready, note)``. ``False`` with a non-fatal note when the
        destination is selected but its connection is not set up, so the caller
        skips it cleanly instead of erroring."""
        return True, ""

    def check(self) -> Tuple[bool, str]:
        """Smoke test the destination. ``(ok, info)``."""
        raise NotImplementedError

    def export_job_result(self, result: Result, result_name_for_cidb: str) -> None:
        """Write the per-job rows (job row + its test-case rows)."""
        raise NotImplementedError

    def export_workflow_usage(self, usage: dict) -> None:
        """Write the single workflow-level usage row."""
        raise NotImplementedError

    # Optional per-test-case statistics link (CIDB-only today).
    def supports_stats_link(self) -> bool:
        return False

    def get_stats_link(self, test_case_result: Result, job, env) -> str:
        return ""


# --------------------------------------------------------------------------- #
# cidb — the internal native CIDB (today's behaviour, unchanged)
# --------------------------------------------------------------------------- #


class CIDBExporter(ResultExporter):
    destination = CIDB

    def __init__(self, workflow, config: ResultExport):
        super().__init__(workflow, config)
        self._client = None  # set after a successful insert, for the stats link

    def _secret_name(self) -> str:
        # Empty config secret falls back to the internal connection, so a bare
        # enable_cidb=True keeps working with no RESULT_EXPORT set.
        return self.config.secret or Settings.SECRET_CI_DB_CONNECTION or ""

    def _database(self) -> Optional[str]:
        # None => CIDB falls back to Settings.CI_DB_DB_NAME (today's behaviour).
        return self.config.database or None

    def _table(self) -> Optional[str]:
        # None => CIDB falls back to Settings.CI_DB_TABLE_NAME.
        return self.config.table or None

    def _missing_config_note(self) -> str:
        return (
            f"NOTE: result export [{self.label}] is enabled but its connection "
            f"secret is not set — skipping. (cidb falls back to "
            f"Settings.SECRET_CI_DB_CONNECTION.)"
        )

    def is_configured(self) -> Tuple[bool, str]:
        if not self._secret_name():
            return False, self._missing_config_note()
        return True, ""

    def _connect(self):
        from .cidb import CIDB as CIDBClient

        conn_secret = self.workflow.get_secret(self._secret_name())
        assert conn_secret
        return CIDBClient.from_connection_secret(
            conn_secret.get_value(),
            database=self._database(),
            table=self._table(),
        )

    def check(self) -> Tuple[bool, str]:
        return self._connect().check()

    def export_job_result(self, result: Result, result_name_for_cidb: str) -> None:
        self._client = self._connect().insert(
            result, result_name_for_cidb=result_name_for_cidb
        )

    def export_workflow_usage(self, usage: dict) -> None:
        self._connect().insert_workflow_usage(**usage)

    def supports_stats_link(self) -> bool:
        # Same as before: only meaningful once the job rows were inserted.
        return self._client is not None

    def get_stats_link(self, test_case_result: Result, job, env) -> str:
        if self._client is None:
            return ""
        return self._client.get_link_to_test_case_statistics(
            test_case_result.name,
            failure_patterns=Settings.TEST_FAILURE_PATTERNS,
            test_output=test_case_result.info,
            url=Settings.CI_DB_READ_URL,
            user=Settings.CI_DB_READ_USER,
            job_name=job.name,
            pr_base_branches=[env.BASE_BRANCH, Settings.MAIN_BRANCH],
        )


# --------------------------------------------------------------------------- #
# external_cidb — an external ClickHouse with the refined praktika_checks schema
# --------------------------------------------------------------------------- #


@dataclasses.dataclass
class ExternalTableRecord:
    """Refined external schema (``docs/proposals/external-cidb-exporters.md``).
    Praktika-native vocabulary (job/stage/test), native status strings (no
    legacy ``convert_status`` mapping), ``run_attempt`` promoted to a column,
    ``change_url`` merging pr/commit url, ``attributes`` last."""

    pr_number: int
    sha: str
    workflow_name: str
    run_attempt: int
    job_name: str
    stage_name: str
    test_name: str
    job_status: str
    test_status: str
    job_duration_ms: Optional[int]
    test_duration_ms: Optional[int]
    started_at: str
    failure_fingerprint: str
    raw_text: str
    report_url: str
    change_url: str
    base_ref: str
    base_repo: str
    head_ref: str
    head_repo: str
    instance_type: str
    instance_id: str
    schema_version: int
    attributes: dict = dataclasses.field(default_factory=dict)


class ExternalCIDBExporter(CIDBExporter):
    destination = EXTERNAL_CIDB

    def _secret_name(self) -> str:
        # No fallback to the internal secret — external must be explicit.
        return self.config.secret or ""

    def _missing_config_note(self) -> str:
        return (
            f"NOTE: result export [{self.label}] is enabled but its secret or "
            f"table is not set — skipping external CIDB insert."
        )

    def is_configured(self) -> Tuple[bool, str]:
        # External needs both a connection secret and an explicit table — the
        # Settings.CI_DB_TABLE_NAME fallback would wrongly target the internal
        # `checks` table.
        if not self._secret_name() or not self.config.table:
            return False, self._missing_config_note()
        return True, ""

    # ---- row building (refined schema) ---- #

    @classmethod
    def _rows_for_job(cls, result: Result, result_name_for_cidb: str) -> List[str]:
        from .cidb import CIDB as CIDBClient

        env = _Environment.get()
        instance_type = ",".join(
            filter(None, [env.INSTANCE_TYPE, env.INSTANCE_LIFE_CYCLE])
        )
        base = ExternalTableRecord(
            pr_number=env.PR_NUMBER,
            sha=env.SHA,
            workflow_name=env.WORKFLOW_NAME,
            run_attempt=env.RUN_ATTEMPT,
            job_name=result.name,
            stage_name="",
            test_name="",
            job_status=result.status,
            test_status="",
            job_duration_ms=int(result.duration * 1000) if result.duration else None,
            test_duration_ms=None,
            started_at=Utils.timestamp_to_str(result.start_time),
            failure_fingerprint=failure_fingerprint(result.status, result.info),
            raw_text=result.info,
            report_url=Info().get_job_report_url(),
            change_url=env.CHANGE_URL or env.COMMIT_URL,
            base_ref=env.BASE_BRANCH,
            base_repo=env.REPOSITORY,
            head_ref=env.BRANCH,
            head_repo=env.FORK_NAME,
            instance_type=instance_type,
            instance_id=env.INSTANCE_ID,
            schema_version=EXTERNAL_SCHEMA_VERSION,
            # Host usage is a job-level metric; run_attempt is a column now.
            attributes=CIDBClient._host_usage_attributes(result.ext.get("metrics")),
        )
        rows = [json.dumps(dataclasses.asdict(base))]

        test_cases = CIDBClient._get_sub_result_with_test_cases(
            result, result_name_for_cidb
        )
        if test_cases:
            for tc in test_cases.results:
                rec = dataclasses.replace(base)
                rec.attributes = {}  # job-level only
                rec.stage_name = result_name_for_cidb or ""
                rec.test_name = tc.name
                rec.test_status = tc.status
                rec.test_duration_ms = int(tc.duration * 1000) if tc.duration else None
                if tc.start_time:
                    rec.started_at = Utils.timestamp_to_str(tc.start_time)
                rec.raw_text = tc.info
                rec.failure_fingerprint = failure_fingerprint(tc.status, tc.info)
                rec.report_url = (
                    base.report_url
                    + f"&name_1={urllib.parse.quote(result.name, safe='')}"
                )
                rows.append(json.dumps(dataclasses.asdict(rec)))
        return rows

    def export_job_result(self, result: Result, result_name_for_cidb: str) -> None:
        rows = self._rows_for_job(result, result_name_for_cidb)
        self._client = self._connect()
        self._client.insert_rows(rows)

    def export_workflow_usage(self, usage: dict) -> None:
        from .cidb import CIDB as CIDBClient

        attributes = CIDBClient.build_usage_attributes(**usage)
        if not attributes:
            print(f"NOTE: no workflow usage data to insert into [{self.label}]")
            return
        info = Info()
        record = ExternalTableRecord(
            pr_number=info.pr_number,
            sha=info.sha,
            workflow_name=info.workflow_name,
            run_attempt=usage.get("run_attempt", 1) or 1,
            job_name=info.workflow_name,
            stage_name="",
            test_name="",
            job_status="",  # synthetic usage row — carries no job status
            test_status="",
            job_duration_ms=0,
            test_duration_ms=0,
            started_at=Utils.timestamp_to_str(Utils.timestamp()),
            failure_fingerprint="",
            raw_text="",
            report_url=info.get_report_url(),
            change_url=info.change_url or info.commit_url,
            base_ref=info.base_branch,
            base_repo=info.repo_name,
            head_ref=info.git_branch,
            head_repo=info.fork_name,
            instance_type=",".join(
                filter(None, [info.instance_type, info.instance_lifecycle])
            ),
            instance_id=info.instance_id,
            schema_version=EXTERNAL_SCHEMA_VERSION,
            attributes=attributes,
        )
        self._connect().insert_rows([json.dumps(dataclasses.asdict(record))])

    # The stats-link UI points at the internal read replica; not wired for the
    # external table yet.
    def supports_stats_link(self) -> bool:
        return False


# --------------------------------------------------------------------------- #
# Registry / factory
# --------------------------------------------------------------------------- #

_REGISTRY = {
    CIDB: CIDBExporter,
    EXTERNAL_CIDB: ExternalCIDBExporter,
}


def configured_result_export() -> List[ResultExport]:
    """The project's selected destination configs. Defaults to a single internal
    CIDB so a bare ``enable_cidb=True`` keeps today's behaviour."""
    configs = normalize_result_export(getattr(Settings, "RESULT_EXPORT", None))
    return configs or [ResultExport(CIDB)]


def build_result_exporters(workflow) -> List[ResultExporter]:
    """Instantiate the configured exporters for ``workflow``. Unknown
    destinations are skipped with a warning rather than failing the run."""
    exporters: List[ResultExporter] = []
    for config in configured_result_export():
        factory = _REGISTRY.get(config.destination)
        if factory is None:
            print(
                f"WARNING: unknown result-export destination [{config.destination}] "
                f"— skipping. Known: {', '.join(_DESTINATIONS)}"
            )
            continue
        exporters.append(factory(workflow, config))
    return exporters
