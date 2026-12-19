"""Execute synchronous and asynchronous jobs after a single caller has claimed them.

Both paths use the same readiness deadline, save the command result before
cleanup and leave a TTL for the reaper if the worker dies.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import timedelta

import requests
from django.utils import timezone
from vm_manager.observations import state_of

from vm_manager import orchestration

from . import vmops
from .errors import APIError
from .models import Run

logger = logging.getLogger(__name__)

# Extra time-to-live granted to a run's VM beyond its command timeout, so the
# reaper can finish cleanup if the worker dies mid-run.
_TTL_MARGIN_SECONDS = 60

# How long to wait for an on-demand VM to reach 'running' before giving up.
_READY_POLL_SECONDS = 2


def _wait_running(container, deadline: float) -> bool:
    """Poll the node until the VM is 'running' (SSH-ready) or the deadline passes."""
    svc = orchestration.get_service(container)
    key = str(container.container_id)
    while time.monotonic() < deadline:
        try:
            state = state_of(svc.get_vm(key), key)
            if state == "running":
                return True
            if state == "error":
                return False
        except (requests.RequestException, OSError, ValueError):
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(_READY_POLL_SECONDS, remaining))
    return False


def _fail_unfinished(run_id, reason):
    return Run.objects.filter(pk=run_id, status=Run.Status.RUNNING).update(
        status=Run.Status.FAILED,
        finished_at=timezone.now(),
        files=[],
        error_code="internal_error",
        stderr=reason,
    )


def expire_abandoned():
    """Never replay commands after a worker crash. Allow a grace period for cleanup."""
    now = timezone.now()
    candidates = Run.objects.filter(
        status=Run.Status.RUNNING, started_at__lt=now - timedelta(minutes=5)
    )
    for pk, started, timeout in candidates.values_list(
        "pk", "started_at", "timeout_seconds"
    ).iterator():
        if started + timedelta(seconds=timeout + 300) < now:
            _fail_unfinished(pk, "Worker lost. Command outcome unknown.")


def execute_claimed(run: Run) -> None:
    try:
        execute_run(run)
    except Exception:
        logger.exception("Failed to finalize run %s", run.pk)
        _fail_unfinished(run.pk, "Worker failed. Command outcome unknown.")
        run.refresh_from_db()


def execute_run(run: Run) -> Run:
    """Run the full lifecycle and persist the outcome onto ``run``."""
    start = time.monotonic()
    if run.status != Run.Status.RUNNING or run.started_at is None:
        raise ValueError("Run must be claimed before execution")

    container = None
    try:
        ct = run.container_type
        if ct is None:
            raise APIError("invalid_request", "Run has no container type")

        if run.is_async:
            # A queued job can outlive the authorization used when submitted.
            quota = orchestration.check_quota(run.user)
            if not quota or not quota.can_create_container(ct):
                raise APIError(
                    "quota_exceeded", "Run is no longer allowed by the current quota"
                )

        expires_at = timezone.now() + timedelta(
            seconds=int(run.timeout_seconds) + _TTL_MARGIN_SECONDS
        )
        container, _warning, _from_pool = orchestration.claim_or_create_container(
            user=run.user,
            ct=ct,
            name=f"run-{run.pk}",
            expires_at=expires_at,
            first_start=False,
        )
        run.container = container
        run.save(update_fields=["container"])

        deadline = start + float(run.timeout_seconds)
        if not _wait_running(container, deadline):
            run.status = Run.Status.TIMEOUT
            run.error_code = "timeout"
            run.stderr = "VM did not become ready before the timeout"
            return run

        if run.files:
            vmops.upload_files(container, run.files, dest_path="/app")

        remaining = math.ceil(deadline - time.monotonic())
        if remaining <= 0:
            run.status = Run.Status.TIMEOUT
            run.error_code = "timeout"
            run.stderr = "Run timed out before command execution"
            return run
        result = vmops.exec_sh(container, run.command, timeout=remaining)
        run.stdout = result["stdout"]
        run.stderr = result["stderr"]
        run.exit_code = result["exit_code"]
        run.truncated = result["truncated"]
        run.status = Run.Status.SUCCEEDED
    except orchestration.NoNodeAvailable:
        run.status = Run.Status.FAILED
        run.error_code = "node_unavailable"
        run.stderr = "No eligible node with sufficient capacity"
    except APIError as e:
        run.status = Run.Status.FAILED
        run.error_code = e.code
        if not run.stderr:
            run.stderr = e.message
    except Exception:  # pragma: no cover - defensive
        run.status = Run.Status.FAILED
        run.error_code = "internal_error"
        if not run.stderr:
            logger.exception("Run %s failed", run.pk)
            run.stderr = "Run failed"
    finally:
        # Store the command outcome before attempting any remote cleanup.
        # The container FK is cleared by SET_NULL only on confirmed deletion.
        run.duration_ms = int((time.monotonic() - start) * 1000)
        run.finished_at = timezone.now()
        run.files = []
        fields = (
            "duration_ms",
            "finished_at",
            "files",
            "status",
            "error_code",
            "stdout",
            "stderr",
            "exit_code",
            "truncated",
        )
        Run.objects.filter(pk=run.pk, status=Run.Status.RUNNING).update(
            **{field: getattr(run, field) for field in fields}
        )
        if container is not None:
            vmops.destroy(container)
        run.refresh_from_db()
    return run
