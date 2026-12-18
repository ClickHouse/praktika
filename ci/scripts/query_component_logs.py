#!/usr/bin/env python3
"""Query praktika component logs (the chDB datalake) from your laptop.

Native component instances (runners, orchestrators, the s3/docker proxy) ship
their logs to the project artifact bucket as partitioned Parquet via the baked
``LogExport`` shipper (see ``praktika.infrastructure.native.log_export`` and
``docs/logging.md``). This is a thin helper to read them back with chDB —
grep-able by ``instance_id``, filterable by pool/date, full SQL.

Layout read:
    s3://<bucket>/component-logs/component=<pool>/date=<YYYY-MM-DD>/hour=<HH>/<instance>-<ms>.parquet

Columns: ts DateTime64(UTC), component, instance_id, source, level, message,
         fields (the raw log line as a JSON/text string).
Note: for plaintext runner/controller logs, ``ts`` is the shipment (flush) time
and ``level`` is empty — the true event time and level are embedded in
``message`` ("2026-.. [i-..] INFO .."). Proxy logs are JSON (``ts``/``level``
populated). Use ``--grep``/``--level`` which match the message too.

Prereqs:
    pip install chdb boto3
    AWS creds for the artifact-bucket account (SSO is fine — this resolves the
    session token automatically from the named profile).

--- CLI ---
    # recent overview (counts per pool)
    python ci/scripts/query_component_logs.py

    # everything one instance logged (grep by instance_id)
    python ci/scripts/query_component_logs.py --instance i-038cbbbde658b6673

    # full-text search across the fleet, last 6h
    python ci/scripts/query_component_logs.py --grep "out of memory" --since 6h

    # one pool, errors only
    python ci/scripts/query_component_logs.py --component praktika-pr-arm-2xsmall --level ERROR

    # raw SQL against the virtual table `LOGS`
    python ci/scripts/query_component_logs.py --sql \
        "SELECT instance_id, count() FROM LOGS WHERE level='ERROR' GROUP BY instance_id"

--- REPL ---
    from ci.scripts.query_component_logs import query, df
    print(query("SELECT component, count() FROM LOGS GROUP BY component"))
    frame = df("SELECT ts, message FROM LOGS WHERE instance_id = 'i-...' ORDER BY ts")  # -> pandas
"""

from __future__ import annotations

import argparse
import os

# Defaults for the praktika project. Override via env or the function args below.
BUCKET = os.environ.get("PRAKTIKA_LOG_BUCKET", "praktika-artifacts-eu-north-1")
REGION = os.environ.get("PRAKTIKA_LOG_REGION", "eu-north-1")
PREFIX = os.environ.get("PRAKTIKA_LOG_PREFIX", "component-logs")
PROFILE = os.environ.get("AWS_PROFILE", "Box")

# The virtual table name you write SQL against; replaced with the s3() source.
TABLE = "LOGS"


def _glob(component: str = "**", date: str = "**") -> str:
    """Build the S3 key glob, narrowing by partition when given (partition
    pruning — much faster/cheaper than scanning everything)."""
    parts = [PREFIX]
    parts.append(f"component={component}" if component != "**" else "**")
    if date != "**":
        parts.append(f"date={date}")
    parts.append("**/*.parquet")
    # collapse an accidental "**/**"
    glob = "/".join(parts).replace("**/**/", "**/")
    return glob


def _s3_source(component: str = "**", date: str = "**") -> str:
    """A chDB s3() table-function call with credentials resolved from the AWS
    profile (handles SSO session tokens)."""
    import boto3

    creds = boto3.Session(profile_name=PROFILE).get_credentials()
    if creds is None:
        raise SystemExit(
            f"No AWS credentials for profile {PROFILE!r}. Run `aws sso login "
            f"--profile {PROFILE}` (or set AWS_PROFILE)."
        )
    fc = creds.get_frozen_credentials()
    url = f"https://{BUCKET}.s3.{REGION}.amazonaws.com/{_glob(component, date)}"
    token = fc.token or ""
    # s3(url, key, secret, [session_token], format)
    args = [url, fc.access_key, fc.secret_key] + ([token] if token else []) + ["Parquet"]
    return "s3(" + ", ".join(f"'{a}'" for a in args) + ")"


def query(sql: str, *, component: str = "**", date: str = "**", fmt: str = "PrettyCompact"):
    """Run SQL against the datalake. Reference the logs as the table ``LOGS``.
    ``component``/``date`` narrow the partition scanned. Returns a string in the
    chosen chDB output ``fmt`` (PrettyCompact, JSONEachRow, CSV, ...)."""
    import chdb

    source = _s3_source(component, date)
    res = chdb.query(sql.replace(TABLE, source), fmt)
    return res.bytes().decode() if hasattr(res, "bytes") else str(res)


def df(sql: str, *, component: str = "**", date: str = "**"):
    """Same as query() but returns a pandas DataFrame (needs pandas+pyarrow)."""
    import io

    import pandas as pd

    return pd.read_csv(io.StringIO(query(sql, component=component, date=date, fmt="CSVWithNames")))


def _build_sql(args) -> str:
    where = []
    if args.instance:
        where.append(f"instance_id = '{args.instance}'")
    if args.level:
        # Proxy logs are JSON (level column populated); runner/controller logs are
        # plaintext "TS [i-...] LEVEL msg" (level embedded in message) — match both.
        # Case-insensitive: proxy JSON logs use lowercase levels ("error"); the
        # embedded level in plaintext runner logs is uppercase ("INFO").
        lv = args.level.upper()
        where.append(f"(upper(level) = '{lv}' OR upper(message) LIKE '% {lv} %')")
    if args.grep:
        esc = args.grep.replace("'", "''")
        where.append(f"message ILIKE '%{esc}%'")
    if args.since:
        where.append(f"ts >= now() - INTERVAL {_interval(args.since)}")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return (
        f"SELECT ts, component, instance_id, level, message FROM {TABLE}"
        f"{clause} ORDER BY ts DESC LIMIT {args.limit}"
    )


def _interval(s: str) -> str:
    units = {"h": "HOUR", "d": "DAY", "m": "MINUTE"}
    num, unit = s[:-1], s[-1].lower()
    if unit not in units or not num.isdigit():
        raise SystemExit(f"--since must look like 30m / 6h / 2d, got {s!r}")
    return f"{int(num)} {units[unit]}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sql", help=f"raw SQL; reference the logs as `{TABLE}`")
    ap.add_argument("--component", default="**", help="pool, e.g. praktika-pr-arm-2xsmall")
    ap.add_argument("--date", default="**", help="UTC date partition, e.g. 2026-12-16")
    ap.add_argument("--instance", help="filter to one instance_id")
    ap.add_argument("--grep", help="substring match on message (ILIKE)")
    ap.add_argument("--level", help="exact level, e.g. ERROR / WARNING / INFO")
    ap.add_argument("--since", help="relative window, e.g. 30m / 6h / 2d")
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--format", default="PrettyCompact", help="chDB output format")
    args = ap.parse_args(argv)

    if args.sql:
        sql = args.sql
    elif any([args.instance, args.grep, args.level, args.since]):
        sql = _build_sql(args)
    else:
        # default overview
        sql = (
            f"SELECT component, count() lines, uniq(instance_id) hosts, max(ts) latest "
            f"FROM {TABLE} GROUP BY component ORDER BY lines DESC"
        )
    print(query(sql, component=args.component, date=args.date, fmt=args.format))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
