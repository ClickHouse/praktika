from __future__ import annotations

from collections.abc import Callable
import contextlib
import errno
import fnmatch
import importlib.util
import json
import logging
import logging.handlers
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

FIRST_BOOT_RESERVED_CAPACITY_LOG_INTERVAL_S = 60 * 60
WORKDIR_CLEANUP_ATTEMPTS = 3
WORKDIR_CLEANUP_RETRY_DELAY_S = 2

# Boot watchdog contract. The controller touches CONTROLLER_READY_MARKER once it
# reaches its serving loop and keeps refreshing it (ReadinessBeacon) for its whole
# life; the baked boot watchdog reaps a box whose marker is missing or staler than
# the freshness window. /run is tmpfs, so the marker never survives a reboot — its
# presence is proof the controller actually came up THIS boot. Keep the beacon
# interval well under the watchdog's freshness window (image_builder.py), and the
# window well under OnBootSec, so a healthy box is always fresh at the 5min check.
CONTROLLER_READY_MARKER = "/run/praktika-controller.ready"
READINESS_BEACON_INTERVAL_S = 20

# Fixed subdirectory of the per-pool work_dir into which the repo is cloned or
# a snapshot restored. The work_dir is already scoped per event (its parent
# carries the PR/push identity), so a stable name here keeps the checkout path
# identical across events on the same pool.
REPO_SUBDIR = "repo"


@contextlib.contextmanager
def profile_step(log, label):
    """Time a bootstrap step and log its duration as a ``[profile]`` line.

    The controller bootstrap (clone, ephemeral merge, snapshot pack/upload,
    runtime install) can take minutes on large trees (e.g. ClickHouse); wrapping
    each step gives a per-step breakdown to profile against without external
    tooling. A no-op if ``log`` is None."""
    start = time.time()
    try:
        yield
    finally:
        if log is not None:
            log.info("[profile] %s: %.2fs", label, time.time() - start)


class LogRateLimiter:
    def __init__(
        self,
        interval_s: int | float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._interval_s = max(0, interval_s)
        self._clock = clock
        self._last_log_at: float | None = None

    def should_log(self) -> bool:
        now = self._clock()
        if self._last_log_at is None or now - self._last_log_at >= self._interval_s:
            self._last_log_at = now
            return True
        return False


def resolve_praktika_base_venv(clone_dir: str | os.PathLike[str], log) -> str:
    """Read the shared Praktika base-venv selection from repo settings."""
    settings_file = Path(clone_dir) / "ci" / "settings" / "settings.py"
    base_venv = ""
    if settings_file.exists():
        try:
            spec = importlib.util.spec_from_file_location(
                "repo_settings", str(settings_file)
            )
            mod = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(mod)
            base_venv = getattr(mod, "PRAKTIKA_BASE_VENV", "") or ""
        except Exception as e:
            log.warning(
                "Could not read Praktika runtime config from %s: %s",
                settings_file,
                e,
            )
    return base_venv


def configure_logging(
    name: str, instance_id: str, log_file: str = ""
) -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s [{instance_id}] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Also persist the controller log to a rotating file on the instance, so it is
    # inspectable on the box independently of CloudWatch. Best-effort: never let a
    # logging-setup failure take down the controller.
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                log_file, maxBytes=50 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            fh.setFormatter(
                logging.Formatter(
                    f"%(asctime)s [{instance_id}] %(levelname)s %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            logging.getLogger().addHandler(fh)
        except Exception as e:  # noqa: BLE001
            logging.getLogger(name).warning("Could not set up file logging: %s", e)
    return logging.getLogger(name)


class TaskLogCapture:
    """Capture ALL controller log records emitted while handling one job into a
    temp file, so a debug run can attach the full per-job controller log (auth,
    clone/restore, dispatch, teardown) to the job result. Attaches to the root
    logger, so child-logger records (clone_repo, restore_repo_snapshot,
    heartbeats) are included. The caller uploads ``path`` and then calls cleanup().
    """

    def __init__(self, instance_id: str = "", level: int = logging.INFO) -> None:
        fd, self.path = tempfile.mkstemp(prefix="controller-job-", suffix=".log")
        os.close(fd)
        self._handler = logging.FileHandler(self.path, encoding="utf-8")
        self._handler.setLevel(level)
        self._handler.setFormatter(
            logging.Formatter(
                f"%(asctime)s [{instance_id}] %(levelname)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    def start(self) -> "TaskLogCapture":
        logging.getLogger().addHandler(self._handler)
        return self

    def save_to(self, dest_path) -> None:
        """Copy the captured log so far to dest_path (best-effort)."""
        try:
            os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
            self._handler.flush()
            shutil.copyfile(self.path, dest_path)
        except Exception:
            pass

    def stop(self) -> None:
        root = logging.getLogger()
        if self._handler in root.handlers:
            root.removeHandler(self._handler)
        self._handler.close()

    def cleanup(self) -> None:
        try:
            os.remove(self.path)
        except OSError:
            pass


def get_github_token(region: str = "") -> str:
    """Mint a GitHub installation token by invoking the GH auth lambda."""
    import boto3

    region = (
        region
        or os.environ.get("AWS_DEFAULT_REGION", "").strip()
        or os.environ.get("AWS_REGION", "").strip()
    )
    if not region:
        raise RuntimeError("AWS_DEFAULT_REGION or AWS_REGION must be set")

    lambda_name = os.environ.get("GH_AUTH_LAMBDA_NAME", "").strip() or (
        f"{os.environ.get('PRAKTIKA_PROJECT_SLUG', '').strip()}-gh-token"
        if os.environ.get("PRAKTIKA_PROJECT_SLUG", "").strip()
        else "gh-token"
    )
    client = boto3.client("lambda", region_name=region)
    response = client.invoke(
        FunctionName=lambda_name,
        InvocationType="RequestResponse",
        Payload=b"{}",
    )
    payload = response["Payload"].read().decode("utf-8")
    data = json.loads(payload)
    if "FunctionError" in response:
        raise RuntimeError(f"GH auth lambda [{lambda_name}] failed (payload redacted)")
    if isinstance(data, dict) and "statusCode" in data:
        if int(data.get("statusCode", 500)) >= 400:
            raise RuntimeError(
                f"GH auth lambda [{lambda_name}] returned statusCode={data.get('statusCode')} "
                "(body redacted)"
            )
        body = data.get("body", "{}")
        data = json.loads(body) if isinstance(body, str) else body
    token = data.get("token")
    if not token:
        raise RuntimeError(
            f"GH auth lambda [{lambda_name}] returned no token (payload redacted)"
        )
    return token


def _strip_jsonc(text: str) -> str:
    """Return ``text`` with JSONC niceties removed so plain ``json.loads`` accepts
    it: ``//`` line comments, ``/* */`` block comments, and trailing commas.

    Lets an operator comment out a line/field in the ci_config parameter without
    silently disabling the WHOLE config (strict ``json.loads`` would reject the
    comment and the caller would fall back to ``{}``). The scan is string-aware, so
    a ``//`` inside a value (e.g. an ``https://`` wheel URL) or a quoted ``/*`` is
    left untouched — only comments outside of strings are dropped."""
    out = []
    i, n = 0, len(text)
    in_str = escaped = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1  # skip to end of line
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2  # skip closing */
        elif c in "}]":
            # Drop a trailing comma before this closing bracket. Done here (not via
            # regex on the whole text) so it stays string-aware: a "," inside a
            # value like "x,]" is never touched because we only reach this branch
            # outside of strings.
            j = len(out) - 1
            while j >= 0 and out[j].isspace():
                j -= 1
            if j >= 0 and out[j] == ",":
                del out[j]
            out.append(c)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def load_ci_config(region: str = "", log=None) -> dict:
    """Per-project, CI-wide config read from the SSM parameter
    ``{PRAKTIKA_PROJECT_SLUG}-ci-config`` as a JSON object.

    This is the out-of-repo knob surface for the whole CI (controller today, and
    praktika's runtime later can read the same parameter): values that must apply
    regardless of the (possibly old) checked-out branch state, e.g.
    ``{"force_merge_commit": true}`` to force the ephemeral PR merge on during a
    migration. It lives in SSM rather than an instance tag so operators can flip a
    value and have the next run pick it up, without replacing instances.

    Best-effort: a missing / unreadable / non-JSON / non-object parameter yields
    ``{}`` (every feature off), so the parameter is entirely optional and absence
    is safe. Read fresh by the caller each run — one ``GetParameter`` is trivial
    next to a full CI run and keeps the config live-editable.

    JSONC is tolerated (``//`` and ``/* */`` comments, trailing commas) so an
    operator can comment out a field without accidentally invalidating the whole
    parameter (which would silently read as ``{}``). See ``_strip_jsonc``.
    """
    import boto3

    slug = os.environ.get("PRAKTIKA_PROJECT_SLUG", "").strip()
    if not slug:
        return {}
    region = (
        region
        or os.environ.get("AWS_DEFAULT_REGION", "").strip()
        or os.environ.get("AWS_REGION", "").strip()
    )
    if not region:
        return {}
    name = f"{slug}-ci-config"
    try:
        ssm = boto3.client("ssm", region_name=region)
        value = ssm.get_parameter(Name=name)["Parameter"]["Value"]
        data = json.loads(_strip_jsonc(value))
        if not isinstance(data, dict):
            if log:
                log.warning("Controller config %s is not a JSON object; ignoring", name)
            return {}
        return data
    except Exception as e:  # noqa: BLE001 - missing/unreadable config -> defaults
        if log:
            log.debug("No controller config from %s: %s", name, e)
        return {}


def imds_token() -> str:
    import requests

    resp = requests.put(
        "http://169.254.169.254/latest/api/token",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
        timeout=2,
    )
    resp.raise_for_status()
    return resp.text


def instance_tag(tag_name: str, token: str | None = None) -> str:
    import requests

    token = token or imds_token()
    resp = requests.get(
        f"http://169.254.169.254/latest/meta-data/tags/instance/{tag_name}",
        headers={"X-aws-ec2-metadata-token": token},
        timeout=2,
    )
    if resp.status_code == 404:
        return ""
    resp.raise_for_status()
    return resp.text.strip()


def instance_ami_id(token: str | None = None) -> str:
    """The AMI id this instance booted from, via IMDS. "" if unavailable."""
    import requests

    token = token or imds_token()
    resp = requests.get(
        "http://169.254.169.254/latest/meta-data/ami-id",
        headers={"X-aws-ec2-metadata-token": token},
        timeout=2,
    )
    if resp.status_code == 404:
        return ""
    resp.raise_for_status()
    return resp.text.strip()


def flush_component_logs(log) -> None:
    """Ship the final component-log window to the datalake before this box is
    terminated.

    The datalake shipper (``praktika-log-exporter.service``) is a oneshot run on
    a ``flush_interval_sec`` timer, and an auto-scaled box self-terminates the
    instant its run finishes -- so the last (<= flush) window, which for a short
    run is the whole run plus any closing traceback, never ships and the S3
    datalake trails CloudWatch (see RCA: a run's final error landed in CloudWatch
    but not the datalake). Trigger one synchronous flush here, while the network
    is still up, right before termination.

    ``restart`` (not ``start``): the exporter is a oneshot that reads each source
    once up front, so ``start --wait`` would merely join an already-running timer
    invocation whose read happened *before* the closing traceback was written, and
    return without shipping it. ``restart`` drains any in-flight run and guarantees
    a fresh collection that re-reads to EOF. The exporter persists byte offsets
    atomically and only after a successful upload, so interrupting an in-flight run
    at worst re-ships a window (a tolerated duplicate), never corrupts state.

    Best-effort and bounded: a missing unit (the ``cloudwatch`` destination, or
    log export disabled) or a slow flush must never block or crash teardown.
    """
    try:
        subprocess.run(
            ["systemctl", "restart", "--wait", "praktika-log-exporter.service"],
            timeout=25,
            check=False,
            capture_output=True,
        )
    except Exception:
        if log is not None:
            log.debug("Final component-log flush skipped", exc_info=True)


def terminate_if_auto_scaled(*, region: str, instance_id: str, log) -> bool:
    """Terminate this box and decrement ASG desired capacity when it is
    auto-scaled (``praktika_scaling`` == "auto"). Returns True if termination was
    requested — the caller must then stop polling. Returns False for a pinned/dev
    box or when the region/tags needed to self-terminate are missing.
    """
    if not region or not instance_id or instance_id == "local-dev":
        return False
    try:
        token = imds_token()
        if instance_tag("praktika_scaling", token=token) != "auto":
            return False
        asg_name = instance_tag("praktika_asg", token=token)
        if not asg_name:
            return False

        import boto3

        flush_component_logs(log)
        log.info("Terminating %s and decrementing ASG %s", instance_id, asg_name)
        boto3.client("autoscaling", region_name=region).terminate_instance_in_auto_scaling_group(
            InstanceId=instance_id,
            ShouldDecrementDesiredCapacity=True,
        )
        return True
    except Exception:
        log.exception("Auto-scale termination failed")
        return False


def try_scale_in_if_idle(
    *,
    queue_name: str,
    region: str,
    instance_id: str,
    has_received_message: bool = True,
    reserved_capacity_log_limiter: LogRateLimiter | None = None,
    log,
) -> bool:
    """Self-terminate an idle auto-scaled box. Called on an empty poll — the 20s
    long-poll returned no message, i.e. no work was ready for this instance — so it
    scales in right away instead of waiting for the whole shared queue to drain.
    The old gate also required the queue's in-flight count to be zero, which let a
    single still-working sibling pin every idle box so the fleet never shrank after
    a burst (see scale_in_stuck_rca.md). A reserved instance is still preserved
    until it has run its first job; after that it scales in like any other.
    """
    if not region or not instance_id:
        return False
    try:
        token = imds_token()
        if instance_tag("praktika_scaling", token=token) != "auto":
            return False
        asg_name = instance_tag("praktika_asg", token=token)
        if not asg_name:
            return False
        capacity_reserve = max(
            0,
            int(instance_tag("praktika_capacity_reserve", token=token) or "0"),
        )
        if capacity_reserve and not has_received_message:
            if (
                reserved_capacity_log_limiter is None
                or reserved_capacity_log_limiter.should_log()
            ):
                log.info(
                    "Queue %s is idle, preserving reserved instance %s until first job",
                    queue_name,
                    instance_id,
                )
            return False

        import boto3

        autoscaling = boto3.client("autoscaling", region_name=region)
        log.info(
            "Queue %s is idle, terminating %s and decrementing ASG %s",
            queue_name,
            instance_id,
            asg_name,
        )
        flush_component_logs(log)
        autoscaling.terminate_instance_in_auto_scaling_group(
            InstanceId=instance_id,
            ShouldDecrementDesiredCapacity=True,
        )
        subprocess.Popen(["/sbin/shutdown", "-h", "now"])
        return True
    except Exception:
        log.exception("Idle scale-in check failed")
        return False


def terminate_instance_for_replacement(
    *,
    region: str,
    instance_id: str,
    log,
    reason: str,
) -> None:
    """Terminate this runner without decrementing ASG desired capacity."""
    log.error("Terminating instance %s for replacement: %s", instance_id, reason)
    flush_component_logs(log)
    if region and instance_id and instance_id != "local-dev":
        try:
            import boto3

            autoscaling = boto3.client("autoscaling", region_name=region)
            autoscaling.terminate_instance_in_auto_scaling_group(
                InstanceId=instance_id,
                ShouldDecrementDesiredCapacity=False,
            )
            return
        except Exception:
            log.exception("Failed to request ASG replacement termination")

    subprocess.Popen(["/sbin/shutdown", "-h", "now"])


# S3 key prefix (under the project artifact bucket) where the pool autoscaler
# publishes each ASG's current target AMI. Must match the producer side in
# praktika/infrastructure/native/lambda_pool_autoscaler.py. Hardcoded by
# convention — it is a fixed location, not something to configure per project.
AMI_TARGET_S3_PREFIX = "ami-targets"


def should_recycle_for_ami(*, region: str, instance_id: str, log) -> bool:
    """True iff this auto-scaled box booted from an AMI that no longer matches its
    ASG's current launch template (e.g. the image was rebaked and the launch
    template's $Default version advanced). Used at the idle boundary so a reserved
    instance — which otherwise never self-terminates — recycles onto the new AMI.

    The target AMI is read from a small S3 object the pool autoscaler publishes
    per ASG (``{bucket}/ami-targets/{asg}.json``), NOT by describing the ASG /
    launch template from here. With thousands of runners crossing the idle
    boundary together, per-instance ``DescribeAutoScalingGroups`` blew the
    account-wide request-rate limit (thundering herd); S3 reads scale to any
    number of callers. The autoscaler already describes every ASG once per tick,
    so publishing from there adds no new describe volume.

    Fail-safe: any missing tag/region, a missing/unreadable target object, or any
    AWS error returns False (never recycle on uncertainty), so a transient IMDS/S3
    hiccup — or an autoscaler that hasn't published yet — can't churn the pool.
    Only the call site guarantees the box is idle; this function detects drift."""
    if not region or not instance_id or instance_id == "local-dev":
        return False
    try:
        token = imds_token()
        if instance_tag("praktika_scaling", token=token) != "auto":
            return False
        asg_name = instance_tag("praktika_asg", token=token)
        if not asg_name:
            return False
        running_ami = instance_ami_id(token=token)
        if not running_ami:
            return False
        bucket = instance_tag("praktika_artifact_bucket", token=token)
        if not bucket:
            return False

        import boto3

        key = f"{AMI_TARGET_S3_PREFIX}/{asg_name}.json"
        try:
            body = (
                boto3.client("s3", region_name=region)
                .get_object(Bucket=bucket, Key=key)["Body"]
                .read()
            )
        except Exception:
            # No published target yet (fresh pool, or the autoscaler has not run)
            # or a transient S3 error. Expected on first boot — stay quiet and
            # fail-safe rather than log.exception on every idle poll.
            return False
        target_ami = (json.loads(body) or {}).get("target_ami", "")
        if not target_ami:
            return False

        if target_ami != running_ami:
            log.info(
                "AMI drift: instance %s runs %s, ASG %s launch template now %s",
                instance_id,
                running_ami,
                asg_name,
                target_ami,
            )
            return True
        return False
    except Exception:
        log.exception("AMI-drift recycle check failed")
        return False


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


# Prefix of every per-job container name derived in praktika/runner.py
# (``praktika_<sha1(worktree:job)[:12]>``). A runner box takes one task at a
# time, so between tasks nothing of ours should be running under this prefix.
STALE_CONTAINER_NAME_PREFIX = "praktika_"


def reclaim_stale_containers(
    log, *, name_prefix: str = STALE_CONTAINER_NAME_PREFIX, timeout_s: int = 120
) -> None:
    """Force-remove job containers leaked by the PREVIOUS task before the next.

    A runner takes one task at a time, so any ``praktika_*`` container still
    present at the task boundary is a leak — nothing else reclaims it on this
    path (``Runner.run`` only ever inspects the job's OWN derived container
    name, so a differently-named survivor from another lane is invisible to
    it). Because job containers run ``--network=host``, a survivor keeps
    squatting host-loopback ports — notably the sccache server port — so the
    next build's ``sccache --start-server`` silently no-ops against it and
    every compile executes in the dead container's mount namespace, where the
    work root has since been deleted and recreated (``execve`` → ENOENT).

    Raises on any docker failure so the caller can fail closed (replace the
    instance) rather than start a build against a poisoned host network. A
    missing docker binary is treated as "nothing to reclaim" so the path stays
    usable on hosts without docker (local-dev)."""
    name_filter = f"name=^{name_prefix}"
    try:
        listed = subprocess.run(
            ["docker", "ps", "-aq", "--filter", name_filter],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except FileNotFoundError:
        return
    if listed.returncode != 0:
        raise RuntimeError(f"docker ps failed: {listed.stderr.strip()}")
    ids = listed.stdout.split()
    if not ids:
        return
    log.warning(
        "Reclaiming %d stale container(s) leaked by a previous task: %s",
        len(ids),
        " ".join(ids),
    )
    removed = subprocess.run(
        ["docker", "rm", "-f", *ids],
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if removed.returncode != 0:
        raise RuntimeError(f"docker rm -f failed: {removed.stderr.strip()}")


def clean_work_root(
    work_dir: str | os.PathLike[str],
    log,
    *,
    attempts: int = WORKDIR_CLEANUP_ATTEMPTS,
    retry_delay_s: int | float = WORKDIR_CLEANUP_RETRY_DELAY_S,
) -> None:
    """Clean runner work root before accepting another task.

    The root itself is kept stable; every checkout/temp entry inside it is
    removed. ENOTEMPTY is retried because it usually means a just-finished
    child process was still creating files while rmtree walked the tree.
    """
    root = Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    for path in list(root.iterdir()):
        for attempt in range(1, max(1, attempts) + 1):
            try:
                _remove_path(path)
                break
            except OSError as e:
                is_last = attempt >= attempts
                if e.errno == errno.ENOENT:
                    break
                if e.errno == errno.ENOTEMPTY and not is_last:
                    log.warning(
                        "Workdir cleanup raced on %s (%s), retrying %s/%s",
                        path,
                        e,
                        attempt,
                        attempts,
                    )
                    time.sleep(retry_delay_s)
                    continue
                raise


def terminate_process_group(proc, log, *, grace_s: int | float = 10) -> None:
    """Terminate the process group rooted at ``proc`` if it still exists."""
    if proc is None or getattr(proc, "pid", None) is None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        # The group leader may already be gone while background children still
        # exist in the session we created. start_new_session=True makes pid=pgid.
        pgid = proc.pid
    except Exception as e:
        log.warning("Could not resolve process group for %s: %s", proc.pid, e)
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception as e:
        log.warning("Could not SIGTERM process group %s: %s", pgid, e)
        return

    deadline = time.time() + max(0, grace_s)
    while time.time() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.2)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except Exception as e:
        log.warning("Could not SIGKILL process group %s: %s", pgid, e)


class ReadinessBeacon:
    """Prove the controller is alive to the baked boot watchdog.

    Touches CONTROLLER_READY_MARKER on a dedicated daemon thread, so the marker
    stays fresh even while the poll loop is busy running a long job. A launcher
    wedged in a timeout-less IMDS curl keeps the systemd unit ``active`` (it is
    ``Type=simple``) but never starts this beat, so the marker goes stale/absent
    and the watchdog reaps the box — which a plain ``systemctl is-active`` check
    would miss. Best-effort: a touch failure must never crash the controller.
    """

    def __init__(self, path=CONTROLLER_READY_MARKER, interval=None, log=None):
        self._path = path
        self._interval = interval or READINESS_BEACON_INTERVAL_S
        self._log = log
        self._stop = threading.Event()
        self._thread = None

    def _touch(self):
        try:
            with open(self._path, "a"):
                os.utime(self._path, None)
        except Exception as e:  # noqa: BLE001
            if self._log is not None:
                self._log.warning(
                    "readiness beacon could not touch %s: %s: %s",
                    self._path,
                    type(e).__name__,
                    e,
                )

    def start(self):
        if self._thread is not None:
            return
        self._touch()  # mark ready immediately; don't wait a full interval
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="readiness-beacon"
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
            self._thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def _run(self):
        while not self._stop.wait(self._interval):
            self._touch()


class VisibilityHeartbeat:
    """Extend SQS message visibility while we process it."""

    def __init__(
        self, sqs_client, queue_url, receipt_handle, visibility_timeout, interval=None
    ):
        self._sqs = sqs_client
        self._queue_url = queue_url
        self._receipt = receipt_handle
        self._visibility = visibility_timeout
        self._interval = interval or max(30, visibility_timeout * 6 // 10)
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="sqs-heartbeat"
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
            self._thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def _run(self):
        while not self._stop.wait(self._interval):
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=self._receipt,
                    VisibilityTimeout=self._visibility,
                )
            except Exception as e:
                logging.getLogger(__name__).warning(
                    "change_message_visibility failed: %s: %s",
                    type(e).__name__,
                    e,
                )


class CancelWatchdog:
    """Kill a subprocess if the per-run S3 cancel flag appears."""

    def __init__(self, s3_client, bucket, key, proc, interval=10, log=None):
        self._s3 = s3_client
        self._bucket = bucket
        self._key = key
        self._proc = proc
        self._interval = interval
        self._stop = threading.Event()
        self._thread = None
        self._log = log or logging.getLogger(__name__)

    def start(self):
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="cancel-watchdog"
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.stop()

    def _run(self):
        while not self._stop.wait(self._interval):
            try:
                self._s3.head_object(Bucket=self._bucket, Key=self._key)
                self._log.info(
                    "Cancel flag found at s3://%s/%s - killing job",
                    self._bucket,
                    self._key,
                )
                terminate_process_group(self._proc, self._log)
                return
            except Exception:
                pass


class Heartbeat:
    """Periodically write a per-job liveness payload to S3."""

    def __init__(
        self,
        s3_client,
        bucket,
        key,
        interval,
        status="running",
        fields=None,
        log=None,
        heartbeat_file=None,
    ):
        self._s3 = s3_client
        self._bucket = bucket
        self._key = key
        self._interval = max(1, int(interval or 30))
        self._status = status
        self._fields = dict(fields or {})
        self._stop = threading.Event()
        self._thread = None
        self._log = log or logging.getLogger(__name__)
        self._lock = threading.Lock()
        # Job chain: the job runner rewrites this file as it walks the chain so the
        # heartbeat follows the live member (its key + phase); absent for a normal job.
        self._heartbeat_file = heartbeat_file
        # Beat immediately when it names a new member's key so a short chain member
        # (finishing within one _interval) still heartbeats under its own key; poll on
        # a short tick while keeping the steady write cadence at _interval.
        self._last_key = None
        self._last_beat_ts = 0.0
        self._poll = min(self._interval, 5)

    def set_heartbeat_file(self, path):
        self._heartbeat_file = path

    def _resolve_target(self):
        """Return (key, extra_fields): the live job chain member's heartbeat key +
        phase from the heartbeat file when present and valid, else the task's own
        key."""
        key = self._key
        extra = {}
        pf = self._heartbeat_file
        if pf:
            try:
                with open(pf, "r", encoding="utf-8") as f:
                    ptr = json.load(f)
                hk = ptr.get("heartbeat_s3_key")
                if hk:
                    key = hk
                    phase = ptr.get("phase")
                    if phase:
                        extra["phase"] = phase
            except FileNotFoundError:
                pass
            except Exception as e:
                self._log.warning(
                    "heartbeat file read failed: %s: %s", type(e).__name__, e
                )
        return key, extra

    def start(self):
        self._beat()
        self._thread = threading.Thread(target=self._run, daemon=True, name="heartbeat")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.stop()

    def _beat(self):
        try:
            key, extra = self._resolve_target()
            with self._lock:
                body = {"ts": time.time(), "status": self._status}
                body.update(self._fields)
            body.update(extra)
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=json.dumps(body).encode(),
                ContentType="application/json",
            )
            self._last_key = key
            self._last_beat_ts = time.time()
        except Exception as e:
            self._log.warning("heartbeat put failed: %s: %s", type(e).__name__, e)

    def _run(self):
        # Short poll so a heartbeat-file flip (new job chain member) is beaten
        # promptly; otherwise beat at the steady _interval cadence.
        while not self._stop.wait(self._poll):
            key, _ = self._resolve_target()
            if key != self._last_key or (time.time() - self._last_beat_ts) >= self._interval:
                self._beat()

    def update(self, *, status=None, **fields):
        with self._lock:
            if status is not None:
                self._status = status
            self._fields.update(fields)
        self._beat()


def git(args, cwd=None) -> str:
    result = subprocess.run(
        ["git", *(["-C", cwd] if cwd else []), *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={result.returncode}):\n"
            f"stdout: {result.stdout.strip()}\nstderr: {result.stderr.strip()}"
        )
    return result.stdout


def head_commit_info(clone_dir, log=None) -> dict:
    """The checked-out HEAD commit's subject line + author email(s).

    Captured from the head clone BEFORE the ephemeral merge rewrites HEAD to the
    merge commit. The merged snapshot every job restores is history-free, so the
    head commit object is unreachable downstream — carrying this on the run keeps
    the report header, CIDB, and Slack notifications anchored to the PR branch
    head instead of the synthetic "Merge … into …" commit. Best-effort: any field
    that can't be read comes back empty."""
    info = {"message": "", "authors": []}
    try:
        info["message"] = git(["log", "-1", "--pretty=%s", "HEAD"], cwd=clone_dir).strip()
    except Exception as e:  # noqa: BLE001
        if log is not None:
            log.warning("Could not read head commit subject: %s", e)
    try:
        info["authors"] = [
            e
            for e in git(["log", "-1", "--pretty=%ae", "HEAD"], cwd=clone_dir).splitlines()
            if "@" in e
        ]
    except Exception as e:  # noqa: BLE001
        if log is not None:
            log.warning("Could not read head commit authors: %s", e)
    return info


_GITHUB_API_BASE = "https://api.github.com"


def _github_api(method, url, token, body=None, timeout=15):
    import urllib.request

    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def post_early_check(
    repo,
    head_sha,
    token,
    name,
    log=None,
    details_url=None,
    title=None,
    summary=None,
):
    """Open an ``in_progress`` check run before the (slow) clone so the PR
    shows CI immediately and an interrupted clone still leaves a signal.

    ``title``/``summary`` populate the check's output so the PR surfaces what
    the controller is doing (preparing the runtime, checking mergeability) and
    which orchestrator instance owns the run while the clone is still running.

    Best-effort: returns the check-run id, or ``None`` on any failure (a fork
    head_sha not in the base repo, a transient API error, …). Posting the
    early check must never block the workflow.
    """
    body = {
        "name": name,
        "head_sha": head_sha,
        "status": "in_progress",
        "actions": [
            {
                "label": "Cancel",
                "description": "Cancel this CI run",
                "identifier": "cancel",
            }
        ],
    }
    if details_url:
        body["details_url"] = details_url
    if title or summary:
        body["output"] = {"title": title or name, "summary": summary or ""}
    try:
        data = _github_api(
            "POST", f"{_GITHUB_API_BASE}/repos/{repo}/check-runs", token, body
        )
        check_id = data.get("id")
        if log is not None:
            log.info("Opened early check run id=%s name=%r on %s", check_id, name, head_sha[:12])
        return check_id
    except Exception as e:
        if log is not None:
            log.warning("Could not open early check run (continuing): %s", e)
        return None


def finalize_check(repo, check_id, token, conclusion, title, summary, log=None):
    """Best-effort: mark an early check run completed. Used when the controller
    fails before the orchestrator subprocess takes over the check (e.g. the
    clone or runtime resolution fails), so the PR shows the failure instead of
    a check stuck ``in_progress``."""
    if not check_id:
        return
    body = {
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": title, "summary": summary},
    }
    try:
        _github_api(
            "PATCH",
            f"{_GITHUB_API_BASE}/repos/{repo}/check-runs/{check_id}",
            token,
            body,
        )
        if log is not None:
            log.info("Finalized early check run %s as %s", check_id, conclusion)
    except Exception as e:
        if log is not None:
            log.warning("Could not finalize early check run %s: %s", check_id, e)


# Warm clone: an idle orchestrator pre-fetches the repo's PR base branch(es) into
# a sibling of the per-event clone dir so the real clone just applies the PR delta.
# The ready sentinel is written LAST, so its presence means the warm repo is
# complete and safe to adopt.
WARM_SUBDIR = "warm-repo"
_WARM_READY = ".praktika_warm_ready"


def warm_repo_dir(work_dir):
    return os.path.join(str(work_dir), WARM_SUBDIR)


def warm_branches(repo, patterns, token, work_dir, log=None, timeout=600):
    """Pre-populate a warm ``.git`` for ``repo`` covering the branches matched by
    ``patterns`` (PR base + push branches; concrete names or globs like
    ``release/2*``) so a later ``clone_repo`` adopts it and only transfers the PR
    delta.

    ``patterns`` are resolved against the remote's actual heads (``ls-remote`` +
    fnmatch), so globs expand and names that don't exist (e.g. a push-branch
    placeholder) are simply skipped — no error. Then two fetches: each resolved
    branch tip at ``--depth=1`` (its tree+blobs, so a head fetch based on ANY of
    them dedups to ~the changed files) then an ``--unshallow --filter=tree:0`` to
    bring full commit history treeless (so the ephemeral merge needs no per-task
    unshallow). The first resolved branch is checked out as the worktree, so the
    per-task ``checkout -f <head>`` rewrites only the changed files. The token is
    scrubbed from the persisted remote (``clone_repo`` re-auths). Best-effort:
    writes the ready sentinel only on full success."""
    patterns = [p.strip() for p in patterns if p and p.strip()]
    if not patterns:
        if log is not None:
            log.warning("Warm skipped: no branch patterns for %s", repo)
        return False
    warm = warm_repo_dir(work_dir)
    shutil.rmtree(warm, ignore_errors=True)
    os.makedirs(warm, exist_ok=True)
    url = f"https://x-access-token:{token}@github.com/{repo}.git"
    # Assign before the try so the except handler (which logs ",".join(branches))
    # can't raise UnboundLocalError on an early failure (git init / remote add /
    # ls-remote) — that would escape the handler and skip rmtree(warm)/return False,
    # leaving the warm dir behind with the token-bearing remote URL baked in.
    branches = []

    def _g(args, step):
        with profile_step(log, step):
            subprocess.run(
                ["git", "-C", warm, *args],
                check=True, capture_output=True, text=True, timeout=timeout,
            )

    try:
        subprocess.run(["git", "init", "-q", warm], check=True)
        subprocess.run(["git", "-C", warm, "remote", "add", "origin", url], check=True)
        # Resolve patterns to branches that actually exist (globs expand; missing
        # names skipped). ls-remote lists refs only — no object transfer.
        ls = subprocess.run(
            ["git", "-C", warm, "ls-remote", "--heads", "origin"],
            check=True, capture_output=True, text=True, timeout=timeout,
        ).stdout
        heads = [
            line.split("\t", 1)[1][len("refs/heads/") :]
            for line in ls.splitlines()
            if "\trefs/heads/" in line
        ]
        for pat in patterns:
            for name in heads:
                if (name == pat or fnmatch.fnmatch(name, pat)) and name not in branches:
                    branches.append(name)
        if not branches:
            if log is not None:
                log.warning("Warm skipped: no remote branches match %s for %s", patterns, repo)
            shutil.rmtree(warm, ignore_errors=True)
            return False
        if log is not None:
            log.info("Warm resolving %s -> %d branch(es): %s", patterns, len(branches), branches)
        _g(
            ["fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
             "origin", *branches],
            "warm: fetch branch tips (depth 1)",
        )
        _g(
            ["fetch", "--unshallow", "--filter=tree:0", "--no-tags",
             "--no-recurse-submodules", "origin", *branches],
            "warm: unshallow history (treeless)",
        )
        # The depth-1 tip fetch above runs before origin is a promisor remote, so
        # its pack lands WITHOUT a `.promisor` sidecar while the treeless unshallow
        # leaves most history trees missing. That mix (a non-promisor pack whose
        # closure reaches absent trees) deterministically crashes git >= 2.48's
        # index-pack "repack local links" step on the adopt-time `--filter=tree:0`
        # delta fetch: `BUG: pack-objects.c: should_include_obj should only be
        # called on existing objects` -> signal 6 -> every clone falls back to cold.
        # Mark every pack promisor (origin IS the promisor remote; the missing trees
        # are lazily fetchable) so the whole warm repo is a consistent partial clone
        # and index-pack skips the buggy local-links walk.
        pack_dir = os.path.join(warm, ".git", "objects", "pack")
        for f in os.listdir(pack_dir):
            if f.endswith(".pack"):
                sidecar = os.path.join(pack_dir, f[:-len(".pack")] + ".promisor")
                if not os.path.exists(sidecar):
                    open(sidecar, "a").close()
        # Materialize the first branch as the worktree now (idle), so the per-task
        # adopt's `checkout -f <head>` only rewrites the PR's changed files instead
        # of the whole ~30k-file tree. Its tip tree+blobs are already local (from
        # the depth-1 fetch), so this checkout is local — no promisor round-trips.
        _g(
            ["-c", "checkout.workers=0", "checkout", "-q", branches[0]],
            "warm: checkout branch",
        )
        # Don't persist the token in the baked remote; clone_repo re-auths.
        subprocess.run(
            ["git", "-C", warm, "remote", "set-url", "origin",
             f"https://github.com/{repo}.git"],
            check=True,
        )
        Path(warm, _WARM_READY).write_text(
            f"{repo}\n{','.join(branches)}\n", encoding="utf-8"
        )
        if log is not None:
            log.info("Warm repo ready: %s [%s] in %s", repo, ",".join(branches), warm)
        return True
    except Exception as e:  # noqa: BLE001
        if log is not None:
            log.warning("Warm repo failed for %s [%s]: %s", repo, ",".join(branches), e)
        shutil.rmtree(warm, ignore_errors=True)
        return False


def _adopt_warm_repo(clone_dir, warm_dir, clone_url, head_sha, log):
    """Adopt a ready warm repo as ``clone_dir`` and apply the PR delta.

    Moves the warm ``.git`` into place, re-auths origin, fetches ``head_sha``
    (a small delta — base objects + full history are already present, so no
    unshallow), and force-checks-out + cleans so the worktree is EXACTLY the
    authorized tree (the warm base is the trusted branch). Returns ``actual_sha``
    on success, or None to fall back to the cold clone."""
    ready = os.path.join(warm_dir, _WARM_READY)
    if not os.path.exists(ready):
        return None
    try:
        if os.path.exists(clone_dir):
            shutil.rmtree(clone_dir)
        os.replace(warm_dir, clone_dir)  # same filesystem (both under work_dir)
        os.remove(os.path.join(clone_dir, _WARM_READY))
        git(["remote", "set-url", "origin", clone_url], cwd=clone_dir)
        # History is present (warm unshallowed), so this is a small delta and does
        # NOT deepen; --filter=tree:0 keeps it to commits (changed blobs lazy on
        # checkout). Still pinned to the authorized head_sha.
        with profile_step(log, "clone: fetch head (warm delta)"):
            git(
                ["fetch", "--filter=tree:0", "--no-tags", "--no-recurse-submodules",
                 "origin", head_sha],
                cwd=clone_dir,
            )
        with profile_step(log, "clone: checkout head (warm)"):
            git(["-c", "checkout.workers=0", "checkout", "-f", head_sha], cwd=clone_dir)
            git(["clean", "-ffdq"], cwd=clone_dir)
        return git(["rev-parse", "HEAD"], cwd=clone_dir).strip()
    except Exception as e:  # noqa: BLE001
        if log is not None:
            log.warning("Could not adopt warm repo (%s); cold clone instead", e)
        return None


def clone_repo(
    repo,
    head_sha,
    pr_number,
    token,
    work_dir,
    branch=None,
    log=None,
    clean_existing=True,
    warm_dir=None,
):
    """Clone repo into a per-event work dir.

    If ``warm_dir`` holds a ready warm repo (see warm_branches), adopt it so
    the fetch is only the PR delta and the merge needs no unshallow; otherwise do
    the cold depth-1 clone."""
    work_dir = str(work_dir)
    clone_dir = os.path.join(work_dir, REPO_SUBDIR)

    clone_url = f"https://x-access-token:{token}@github.com/{repo}.git"
    if log is not None:
        if pr_number:
            log.info("Cloning %s PR#%s at %s", repo, pr_number, head_sha[:12])
        else:
            log.info("Cloning %s branch=%s at %s", repo, branch, head_sha[:12])

    if warm_dir:
        actual_sha = _adopt_warm_repo(clone_dir, warm_dir, clone_url, head_sha, log)
        if actual_sha is not None:
            if log is not None:
                log.info("Adopted warm repo -> %s in %s", actual_sha[:12], clone_dir)
            return clone_dir, actual_sha

    if os.path.exists(clone_dir) and clean_existing:
        shutil.rmtree(clone_dir)
    elif os.path.exists(clone_dir) and any(Path(clone_dir).iterdir()):
        raise RuntimeError(
            f"Workdir {clone_dir} is not clean before clone; refusing in-task cleanup"
        )
    os.makedirs(clone_dir, exist_ok=True)

    git(["init", clone_dir])
    git(["remote", "add", "origin", clone_url], cwd=clone_dir)
    # Always pin the checkout to the authorized head_sha, never the live
    # refs/pull/N/head. The PR head can advance after a run is authorized, and
    # BOTH the orchestrator and every job runner clone through here — checking
    # out the live ref would let a later job clone and execute a newly pushed,
    # unapproved fork commit under this run's authorization. Fetching by sha is a
    # reachable-SHA fetch (GitHub advertises PR commits, so a fork PR's head_sha
    # is fetchable from the base repo); if the sha was force-pushed away and is no
    # longer reachable, the fetch fails and the caller aborts — the safe outcome.
    #
    # --no-tags: don't auto-follow the remote's tags (thousands on large repos
    # like ClickHouse) — we only need this one sha. --no-recurse-submodules: the
    # bootstrap tree never needs submodules; jobs that do fetch them themselves.
    with profile_step(log, "clone: fetch head (depth 1)"):
        git(
            [
                "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
                "origin", head_sha,
            ],
            cwd=clone_dir,
        )
    # Parallel checkout (checkout.workers=0 => one worker per core) speeds up
    # writing a large working tree (ClickHouse is ~30k+ files) to disk.
    with profile_step(log, "clone: checkout head"):
        git(["-c", "checkout.workers=0", "checkout", head_sha], cwd=clone_dir)

    actual_sha = git(["rev-parse", "HEAD"], cwd=clone_dir).strip()
    if log is not None:
        log.info("Checked out %s in %s", actual_sha[:12], clone_dir)
    return clone_dir, actual_sha


def restore_repo_snapshot(
    s3_client,
    snapshot_key,
    snapshot_sha,
    pr_number,
    work_dir,
    branch=None,
    log=None,
):
    """Restore the repo snapshot published by the Config Workflow.

    In repo-snapshot mode the first job builds the repo state once (the ephemeral
    PR merge, or the plain head) and uploads a minimal, history-free snapshot to
    S3, content-addressed by its sha256. Every later job restores that exact tree
    here instead of cloning — with no GitHub interaction at all, which is more
    reliable and faster than N independent clones on a large pipeline.

    Security mirrors clone_repo's model:
    - Content-addressed integrity: the object basename is its sha256; we re-hash
      the download and reject any mismatch (tamper-evidence).
    - Authorized-commit guard: the restored HEAD must equal the authorized
      snapshot_sha (the repo-snapshot equivalent of clone_repo's stale-head guard).
    - The snapshot_key is stamped by the orchestrator from the trusted Config
      Workflow's RunConfig — a job cannot redirect it — and the PRs/ (untrusted)
      and REFs/ (trusted) tiers are IAM-scoped: writes never cross tiers
      (enforced), while cross-tier reads are only best-effort-blocked (the
      bucket is public-read). The content-addressed hash + authorized-commit
      guard above are what actually gate what executes.
    """
    import hashlib
    import shlex

    work_dir = str(work_dir)
    clone_dir = os.path.join(work_dir, REPO_SUBDIR)
    if os.path.exists(clone_dir):
        shutil.rmtree(clone_dir)
    os.makedirs(clone_dir, exist_ok=True)

    # snapshot_key is "<bucket>/<key...>"; the object basename is "<sha256>.tar.zst".
    cleaned = (
        snapshot_key[len("s3://") :]
        if snapshot_key.startswith("s3://")
        else snapshot_key
    )
    bucket, key = cleaned.split("/", 1)
    expected_hash = os.path.basename(key)
    if expected_hash.endswith(".tar.zst"):
        expected_hash = expected_hash[: -len(".tar.zst")]
    if log is not None:
        log.info("Restoring repo snapshot %s (sha %s)", key, snapshot_sha[:12])

    archive_path = os.path.join(work_dir, f".repo_snapshot_{snapshot_sha[:12]}.tar.zst")
    try:
        with profile_step(log, "restore: download snapshot"):
            s3_client.download_file(bucket, key, archive_path)

        with profile_step(log, "restore: verify sha256"):
            h = hashlib.sha256()
            with open(archive_path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            actual_hash = h.hexdigest()
            if actual_hash != expected_hash:
                raise RuntimeError(
                    f"Repo snapshot hash mismatch for {key}: expected "
                    f"{expected_hash}, got {actual_hash} — refusing to run"
                )

        # Self-contained shallow repo (.git + worktree at snapshot_sha, no history).
        with profile_step(log, "restore: unpack (zstd | tar)"):
            subprocess.run(
                f"zstd -dc {shlex.quote(archive_path)} | "
                f"tar -xf - -C {shlex.quote(clone_dir)}",
                shell=True,
                check=True,
                executable="/bin/bash",
            )
    finally:
        if os.path.exists(archive_path):
            os.remove(archive_path)

    actual_sha = git(["rev-parse", "HEAD"], cwd=clone_dir).strip()
    if actual_sha != snapshot_sha:
        raise RuntimeError(
            f"Restored snapshot HEAD {actual_sha} != authorized snapshot commit "
            f"{snapshot_sha} — refusing to run"
        )
    if log is not None:
        log.info("Restored repo snapshot %s in %s", actual_sha[:12], clone_dir)
    return clone_dir, actual_sha
