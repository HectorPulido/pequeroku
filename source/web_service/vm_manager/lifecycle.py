"""Serialize node mutations without keeping SQL transactions open during HTTP."""

import logging
from contextlib import contextmanager, nullcontext
from datetime import timedelta

import requests
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .capacity import admit_start, NoNodeAvailable
from .models import Container
from .observations import current_snapshot, state_of
from .vm_client import VMAction, VMEnsure

logger = logging.getLogger(__name__)
# Long enough for ensure, action and the client's fallback health probes.
CONTROL_TIMEOUT = timedelta(minutes=3)


def vm_spec(c):
    return VMEnsure(vcpus=c.vcpus, mem_mib=c.memory_mb, disk_gib=c.disk_gib)


def available(now):
    return Q(control_until__isnull=True) | Q(control_until__lte=now)


@contextmanager
def control(c):
    """Use the lease timestamp as a revision even after release."""
    now = timezone.now()
    until = now + CONTROL_TIMEOUT
    if not current_snapshot(c).filter(available(now)).update(control_until=until):
        raise NoNodeAvailable()
    c.control_until = until
    try:
        yield
    finally:
        released = timezone.now()
        Container.objects.filter(pk=c.pk, control_until=until).update(
            control_until=released
        )
        c.control_until = released


def _restore(client, c, *, optional=False):
    key = str(c.container_id)
    try:
        reply = client.ensure_vm(key, vm_spec(c))
    except requests.HTTPError as exc:
        # Explicit user starts also support controllers predating /ensure.
        if (
            optional
            and exc.response is not None
            and exc.response.status_code in (404, 405)
        ):
            return None
        raise
    state = state_of(reply, key)
    if state is None:
        raise requests.RequestException("Node did not confirm VM metadata")
    return state


def _action_state(reply, key, action):
    state = state_of(reply, key)
    if (
        isinstance(reply, dict)
        and str(reply.get("id", reply.get("vm_id", key))) == key
        and reply.get("action", action) == action
        and reply.get("ok") is not False
    ):
        expected = (
            ("stopped",)
            if action == "stop"
            else ("running", "provisioning", "creating", "created")
        )
        if state in expected:
            return state
        # Older nodes replied with a simple acknowledgement.
        if "state" not in reply and (
            reply.get("ok") is True or reply.get("status") == "ok"
        ):
            return "stopped" if action == "stop" else "provisioning"
    raise requests.RequestException("Node did not confirm power action")


def power(c, client, action, *, reconcile=False, missing=False):
    """Share admission and intent across the IDE, public API and reconciler."""
    starting = action in ("start", "reboot")
    key = str(c.container_id)
    with control(c):
        with admit_start(c) if starting and not reconcile else nullcontext():
            if missing:
                restored = _restore(client, c)
                if starting and restored != "stopped":
                    return False
            elif starting and not reconcile:
                _restore(client, c, optional=True)
            if not current_snapshot(c).exists():
                raise NoNodeAvailable()
            command = VMAction(action=action, cleanup_disks=False)
            try:
                reply = client.action_vm(key, action=command)
            except requests.HTTPError as exc:
                if (
                    starting
                    or missing
                    or exc.response is None
                    or exc.response.status_code != 404
                ):
                    raise
                _restore(client, c)
                if not current_snapshot(c).exists():
                    raise NoNodeAvailable()
                reply = client.action_vm(key, action=command)
            state = _action_state(reply, key, action)
            desired = "running" if starting else "stopped"
            if current_snapshot(c).update(status=state, desired_state=desired):
                c.status, c.desired_state = state, desired
            return True


def _confirm_delete(client, c):
    key = str(c.container_id)
    try:
        result = client.delete_vm(key)
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
        # Losing the Redis record is not proof of disk removal. Recreate
        # metadata only; never boot the VM while it is being deleted.
        _restore(client, c)
        result = client.delete_vm(key)
    if result is None:  # Historical 204
        return True
    return (
        isinstance(result, dict)
        and str(result.get("id", result.get("vm_id", key))) == key
        and result.get("ok") is not False
        and (
            result.get("state") == "stopped"
            or ("state" not in result and result.get("status") == "deleted")
        )
    )


def destroy(c, client, *, expired=False):
    """Detach before dispatch. Only a confirmed removal releases the disk record."""
    now = timezone.now()
    with transaction.atomic():
        locked = (
            Container.objects.select_for_update()
            .filter(
                pk=c.pk,
                node_id=c.node_id,
                container_id=c.container_id,
                user_id=c.user_id,
                is_pool=c.is_pool,
            )
            .first()
        )
        if locked is None:
            return False
        if (
            expired
            and not locked.delete_requested_at
            and (not locked.expires_at or locked.expires_at > now)
        ):
            return False
        if not locked.delete_requested_at:
            locked.delete_requested_at = now
            locked.desired_state = Container.DesirableStatus.STOPPED
            locked.save(update_fields=["delete_requested_at", "desired_state"])
        if locked.control_until and locked.control_until > now:
            return False
        locked.control_until = now + CONTROL_TIMEOUT
        locked.delete_attempts = (locked.delete_attempts or 0) + 1
        locked.save(update_fields=["control_until", "delete_attempts"])

    pending = Container.objects.filter(
        pk=locked.pk,
        node_id=locked.node_id,
        container_id=locked.container_id,
        control_until=locked.control_until,
        delete_requested_at=locked.delete_requested_at,
    )
    try:
        confirmed = _confirm_delete(client, locked)
    except Exception as exc:
        logger.warning(
            "Delete failed for node %s VM %s (%s)",
            locked.node_id,
            locked.container_id,
            type(exc).__name__,
        )
        confirmed = False
    if confirmed:
        with transaction.atomic():
            row = pending.select_for_update().first()
            if row is not None:
                row.delete()
                return True
    delay = min(3600, 30 * 2 ** min(locked.delete_attempts - 1, 7))
    pending.update(control_until=timezone.now() + timedelta(seconds=delay))
    logger.warning(
        "Delete pending for node %s VM %s, attempt %s",
        locked.node_id,
        locked.container_id,
        locked.delete_attempts,
    )
    return False
