"""Pluggable log shipping for native infrastructure components.

A ``LogSink`` is the single seam every native component (``S3Proxy``,
``DockerProxy``, ...) embeds to get its logs off the box. The component is
backend-agnostic: at user_data-render time it asks the sink for three things —

  * ``managed_policy_arns()`` — AWS-managed policies the backend needs on the
    EC2 role (e.g. ``CloudWatchAgentServerPolicy``),
  * ``iam_statements()``     — inline policy fragments (e.g. ``s3:PutObject`` on
    the datalake prefix),
  * ``user_data_block()``    — the bash spliced into the boot script that
    installs + starts whatever ships the logs,

and the ``backend`` field selects *which tool* does the shipping. Swapping the
tool (chDB datalake <-> CloudWatch agent <-> raw gzip-to-S3) is a one-field
change that never touches the component.

Backends:

  * ``chdb_datalake`` (default) — an on-box shipper (``log_shipper`` module, run
    from the same praktika wheel the component already installs) parses log
    lines with chDB and writes partitioned Parquet into the project artifact
    bucket, so component logs become SQL-queryable with the same engine PNA uses
    (``docs/proposals/native-analytics.md``) and joinable with the CI DB.
  * ``cloudwatch`` — the ``amazon-cloudwatch-agent`` file tailer. Durable, zero
    new runtime code, and the SSM break-glass companion the S3-proxy hardening
    notes recommend. This is the behavior S3Proxy shipped before the sink.
  * ``s3_raw`` — logrotate + gzip + ``aws s3 cp`` of the raw files. No parsing,
    no chDB; the dependency-free fallback for a box where chDB is not worth it.
  * ``none`` — ship nothing.

Known limitations (documented rather than coded around):
  * The datalake shipper is best-effort (per-source byte offset): a retry re-ships
    a window (duplicates), and the offset can drop a little around log rotation or
    a terminating instance's last (<= flush) window. Fine for logs — dedupe/accept
    gaps at query time; closing these would need inode + shutdown-flush machinery.
  * One Parquet object per source per flush => small-file growth. Fine for glob
    reads for months; raise ``flush_interval_sec`` or add a compaction timer
    later if the object count becomes a problem.
  * The ``cloudwatch`` backend tails ``files`` only (what the proxies emit);
    ``journald_units`` is supported by ``chdb_datalake``/``s3_raw`` only.
  * The datalake lands in the project artifact bucket, which may be public-read;
    the grant is scoped to each component's own ``component=<c>/`` prefix, and
    keys are unguessable, but logs are world-retrievable by exact key there. Point
    ``datalake_bucket`` at a private bucket if a project needs them closed.
"""

from dataclasses import dataclass, field
from typing import List

# Backend identifiers. Keep these as plain strings (not an enum) so a project
# config can set `backend="cloudwatch"` without importing this module.
CHDB_DATALAKE = "chdb_datalake"
CLOUDWATCH = "cloudwatch"
S3_RAW = "s3_raw"
NONE = "none"

_BACKENDS = (CHDB_DATALAKE, CLOUDWATCH, S3_RAW, NONE)

_CLOUDWATCH_AGENT_POLICY = "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy"


def _sh_single_quote(value: str) -> str:
    """Single-quote a value for safe interpolation into the bash we emit."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _datalake_write_arns(bucket: str, prefix: str, component: str) -> List[str]:
    bucket = (bucket or "").strip()
    if not bucket:
        return []
    # Scope the grant to this component's own partition
    # (component-logs/component=<c>/*), so an untrusted pool can only write its
    # own namespace — not forge records under another component/trust tier.
    segs = [s for s in [(prefix or "").strip("/"), f"component={component}" if component else ""] if s]
    key_glob = "/".join(segs + ["*"])
    return [f"arn:aws:s3:::{bucket}/{key_glob}"]


@dataclass
class LogSink:
    # Which tool ships the logs. One of _BACKENDS.
    backend: str = CHDB_DATALAKE
    # Logical component name -> parquet partition / CW stream suffix / S3 key seg.
    component: str = ""

    # What to collect.
    files: List[str] = field(default_factory=list)            # log file paths
    journald_units: List[str] = field(default_factory=list)   # systemd unit names

    # --- chdb_datalake / s3_raw backend ---
    # Artifact bucket the Parquet/gzip objects land in. Left empty: filled by
    # CloudInfrastructure during namespacing from the project's primary storage.
    datalake_bucket: str = ""
    datalake_prefix: str = "component-logs"
    # S3 region of datalake_bucket. Empty => the shipper uses the instance region.
    datalake_region: str = ""
    # systemd timer cadence for the shipper.
    flush_interval_sec: int = 60
    # Runtime writer tool inside the shipper (chdb today; the seam leaves room
    # for a pyarrow/duckdb writer without changing the provisioning side).
    writer: str = "chdb"
    # How the shipper reaches the box:
    #   "boot_install" (default) — the component pip-installs the wheel + chdb at
    #     boot and user_data_block() renders the full install+unit block. Right for
    #     single pip-at-boot components like S3Proxy/DockerProxy.
    #   "baked" — the shipper + chdb are already in the AMI (base venv) and a baked
    #     systemd unit is tag-activated at boot. user_data_block() renders nothing;
    #     the component only contributes iam_statements(). Right for the runner
    #     fleet, where per-boot pip-installing chdb across churn would be wasteful.
    deploy_mode: str = "boot_install"

    # --- cloudwatch backend ---
    # Log group the files ship to. The role's CloudWatchAgentServerPolicy creates
    # the group/stream on first write.
    cloudwatch_log_group: str = ""
    retention_in_days: int = 90

    def validate(self) -> None:
        if self.backend not in _BACKENDS:
            raise ValueError(
                f"LogSink.backend={self.backend!r} is not one of {_BACKENDS}"
            )
        if self.backend == NONE:
            return
        if not self.component:
            raise ValueError("LogSink.component is required for an active sink")
        if not self.files and not self.journald_units:
            raise ValueError(
                "LogSink has nothing to collect (set files and/or journald_units)"
            )
        if self.backend == CLOUDWATCH and self.journald_units:
            raise ValueError(
                "LogSink.cloudwatch backend tails files only; "
                "journald_units needs chdb_datalake or s3_raw"
            )
        if self.backend == CLOUDWATCH and not self.cloudwatch_log_group:
            raise ValueError("LogSink.cloudwatch backend needs cloudwatch_log_group")
        if self.backend in (CHDB_DATALAKE, S3_RAW) and not self.datalake_bucket:
            raise ValueError(
                f"LogSink.{self.backend} backend needs datalake_bucket"
            )

    def is_active(self) -> bool:
        return self.backend not in ("", NONE)

    def is_ready(self) -> bool:
        """True once the sink has everything it needs to render (its destination
        is resolved). Components call this to defer rendering until namespacing
        fills the datalake bucket / log group, mirroring proxied_buckets."""
        if not self.is_active():
            return False
        if self.backend == CLOUDWATCH:
            return bool(self.cloudwatch_log_group)
        if self.backend in (CHDB_DATALAKE, S3_RAW):
            return bool(self.datalake_bucket)
        return True

    # --- what the component asks for ---------------------------------------

    def managed_policy_arns(self) -> List[str]:
        if self.backend == CLOUDWATCH:
            return [_CLOUDWATCH_AGENT_POLICY]
        return []

    def iam_statements(self) -> List[dict]:
        if self.backend in (CHDB_DATALAKE, S3_RAW):
            arns = _datalake_write_arns(
                self.datalake_bucket, self.datalake_prefix, self.component
            )
            if arns:
                return [
                    {
                        "Sid": "ShipComponentLogsToDatalake",
                        "Effect": "Allow",
                        "Action": ["s3:PutObject"],
                        "Resource": arns,
                    }
                ]
        return []

    def user_data_block(self, python_bin: str = "/usr/bin/python3", region_var: str = "$REGION") -> str:
        """Bash spliced into the component boot script. ``python_bin`` is the
        interpreter the component already installed the praktika wheel into;
        ``region_var`` is the shell variable the script resolved the instance
        region into (expanded at boot, not here)."""
        self.validate()
        # Baked deploy: the unit + chdb live in the AMI and are tag-activated at
        # boot by the image's configure script, so there is nothing to splice into
        # user_data. The component still contributes iam_statements().
        if self.deploy_mode == "baked":
            return ""
        if self.backend == CLOUDWATCH:
            return self._cloudwatch_block(region_var)
        if self.backend == CHDB_DATALAKE:
            return self._chdb_block(python_bin, region_var)
        if self.backend == S3_RAW:
            return self._s3_raw_block(region_var)
        return ""

    # --- backend renderers --------------------------------------------------

    def _cloudwatch_block(self, region_var: str) -> str:
        collect = ",\n".join(
            "\t\t\t\t\t\t{\n"
            f'\t\t\t\t\t\t\t"file_path": "{path}",\n'
            f'\t\t\t\t\t\t\t"log_group_name": "{self.cloudwatch_log_group}",\n'
            '\t\t\t\t\t\t\t"log_stream_name": "{instance_id}",\n'
            f'\t\t\t\t\t\t\t"retention_in_days": {int(self.retention_in_days)}\n'
            "\t\t\t\t\t\t}"
            for path in self.files
        )
        return (
            "# --- Ship logs to CloudWatch via the instance role "
            "(CloudWatchAgentServerPolicy) ---\n"
            "dnf install -y amazon-cloudwatch-agent\n"
            "cat > /etc/praktika-cw-agent.json <<CWCFG\n"
            "{\n"
            f'\t"agent": {{ "region": "{region_var}" }},\n'
            '\t"logs": {\n'
            '\t\t"logs_collected": {\n'
            '\t\t\t"files": {\n'
            '\t\t\t\t"collect_list": [\n'
            f"{collect}\n"
            "\t\t\t\t]\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
            "CWCFG\n"
            "/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl "
            "-a fetch-config -m ec2 -c file:/etc/praktika-cw-agent.json -s\n"
        )

    def _shipper_source_args(self) -> str:
        parts = []
        for path in self.files:
            parts.append(f"--file {_sh_single_quote(path)}")
        for unit in self.journald_units:
            parts.append(f"--unit {_sh_single_quote(unit)}")
        return " ".join(parts)

    def _chdb_block(self, python_bin: str, region_var: str) -> str:
        region_arg = (
            f"--region {_sh_single_quote(self.datalake_region)} "
            if self.datalake_region
            else ""
        )
        n = int(self.flush_interval_sec)
        exec_start = (
            f"{python_bin} -m praktika.infrastructure.native.log_shipper "
            f"--component {_sh_single_quote(self.component)} "
            f"--bucket {_sh_single_quote(self.datalake_bucket)} "
            f"--prefix {_sh_single_quote(self.datalake_prefix)} "
            f"{region_arg}"
            f"--writer {_sh_single_quote(self.writer)} "
            "--state-dir /var/lib/praktika-log-shipper "
            f"{self._shipper_source_args()}"
        )
        # Unquoted heredocs so ${REGION} (region_var) expands at boot. The unit
        # bodies contain no other '$', so nothing else is at risk of expansion.
        return (
            "# --- Component log shipping: parse with chDB, write Parquet to the "
            "datalake (S3) ---\n"
            "# Runs the log_shipper module from the same praktika wheel as the "
            "signer, on a timer.\n"
            f"{python_bin} -m pip install --quiet {_sh_single_quote(self.writer)}\n"
            "install -d /var/lib/praktika-log-shipper\n"
            "cat > /etc/systemd/system/praktika-log-shipper.service <<UNIT\n"
            "[Unit]\n"
            "Description=praktika component log shipper (chDB -> datalake Parquet on S3)\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"Environment=AWS_DEFAULT_REGION={region_var}\n"
            f"ExecStart={exec_start}\n"
            "UNIT\n"
            "cat > /etc/systemd/system/praktika-log-shipper.timer <<UNIT\n"
            "[Unit]\n"
            f"Description=run praktika log shipper every {n}s\n"
            "[Timer]\n"
            f"OnBootSec={n}s\n"
            f"OnUnitActiveSec={n}s\n"
            "AccuracySec=5s\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
            "UNIT\n"
            "systemctl daemon-reload\n"
            "systemctl enable --now praktika-log-shipper.timer\n"
        )

    def _s3_raw_block(self, region_var: str) -> str:
        # Minimal: gzip each file on the flush cadence and copy to the datalake
        # prefix under a raw/ segment. No parsing. journald units are dumped via
        # journalctl. Kept intentionally small; chdb_datalake is the rich path.
        dest = (
            f"s3://{self.datalake_bucket}/"
            f"{self.datalake_prefix.strip('/')}/raw/component={self.component}"
        )
        region_arg = (
            f" --region {_sh_single_quote(self.datalake_region)}"
            if self.datalake_region
            else ""
        )
        lines = [
            "# --- Component log shipping: raw gzip -> S3 (no parsing) ---",
            "install -d /var/lib/praktika-log-shipper",
            "cat > /usr/local/bin/praktika-log-raw-ship <<'RAWSHIP'",
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            'IID=$(curl -s -H "X-aws-ec2-metadata-token: $('
            'curl -sX PUT http://169.254.169.254/latest/api/token '
            '-H \"X-aws-ec2-metadata-token-ttl-seconds: 60\")" '
            "http://169.254.169.254/latest/meta-data/instance-id)",
            'STAMP=$(date -u +%Y-%m-%d/%H/%Y%m%dT%H%M%SZ)',
        ]
        for path in self.files:
            safe = _sh_single_quote(path)
            lines.append(
                f"[ -f {safe} ] && gzip -c {safe} | "
                f'aws s3 cp{region_arg} - "{dest}/date=${{STAMP%%/*}}/'
                f'$IID-$(basename {safe}).${{STAMP##*/}}.gz" || true'
            )
        for unit in self.journald_units:
            safe = _sh_single_quote(unit)
            lines.append(
                f"journalctl -u {safe} --no-pager | gzip -c | "
                f'aws s3 cp{region_arg} - "{dest}/date=${{STAMP%%/*}}/'
                f'$IID-{unit}.${{STAMP##*/}}.gz" || true'
            )
        lines += [
            "RAWSHIP",
            "chmod +x /usr/local/bin/praktika-log-raw-ship",
            "cat > /etc/systemd/system/praktika-log-shipper.service <<UNIT",
            "[Unit]",
            "Description=praktika component log shipper (raw gzip -> S3)",
            "[Service]",
            "Type=oneshot",
            f"Environment=AWS_DEFAULT_REGION={region_var}",
            "ExecStart=/usr/local/bin/praktika-log-raw-ship",
            "UNIT",
            "cat > /etc/systemd/system/praktika-log-shipper.timer <<UNIT",
            "[Unit]",
            "Description=run praktika raw log shipper",
            "[Timer]",
            f"OnBootSec={int(self.flush_interval_sec)}s",
            f"OnUnitActiveSec={int(self.flush_interval_sec)}s",
            "AccuracySec=5s",
            "[Install]",
            "WantedBy=timers.target",
            "UNIT",
            "systemctl daemon-reload",
            "systemctl enable --now praktika-log-shipper.timer",
            "",
        ]
        return "\n".join(lines)
