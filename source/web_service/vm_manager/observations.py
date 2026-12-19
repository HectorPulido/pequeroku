"""A failed read carries no information about a VM's power state."""

import logging

import requests
from django.utils import timezone

from .models import Container

logger = logging.getLogger(__name__)


def state_of(row, vm_id):
    if not isinstance(row, dict) or row.get("ok") is False:
        return None
    if str(row.get("id", row.get("vm_id", vm_id))) != vm_id:
        return None
    state = row.get("state")
    return state if state in Container.Status.values or state == "creating" else None


def index_rows(payload):
    """Accept the node's list and the two historical response shapes."""
    if isinstance(payload, dict):
        if not isinstance(payload.get("data"), list):
            return payload
        payload = payload["data"]
    if not isinstance(payload, list):
        return {}
    index = {}
    for row in payload:
        if isinstance(row, dict):
            key = str(row.get("id") or row.get("vm_id"))
            # Ambiguous duplicate entries cannot authorize an action.
            index[key] = row if key not in index else None
    return index


def read_batch(service, ids, *, confirm_missing=False):
    """Return fresh states. None denotes a confirmed 404, absent keys are unknown."""
    try:
        payload = service.get_vms(ids)
    except (requests.RequestException, OSError, ValueError):
        logger.warning("VM status batch unavailable (%d entries)", len(ids))
        return {}
    rows = index_rows(payload)
    if (
        isinstance(payload, dict)
        and payload
        and not isinstance(payload.get("data"), list)
        and not any(key in rows for key in ids)
    ):
        # A non-empty error envelope is not a successful empty inventory.
        return {}
    result = {}
    for key in ids:
        row = rows.get(key)
        if confirm_missing and key not in rows and isinstance(payload, (dict, list)):
            try:
                row = service.get_vm(key)
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 404:
                    result[key] = None
                continue
            except (requests.RequestException, OSError, ValueError):
                continue
        state = state_of(row, key)
        if state is not None:
            result[key] = state
    return result


def current_snapshot(c):
    """Guard the read/write gap without holding a transaction over node I/O."""
    return Container.objects.filter(
        Container.unexpired(timezone.now()),
        pk=c.pk,
        container_id=c.container_id,
        node_id=c.node_id,
        delete_requested_at__isnull=True,
        control_until=c.control_until,
        desired_state=c.desired_state,
        status=c.status,
        user_id=c.user_id,
        is_pool=c.is_pool,
    )


def record_state(c, state):
    if c.control_until and c.control_until > timezone.now():
        return False
    if state and state != c.status and current_snapshot(c).update(status=state):
        c.status = state
        return True
    return False


def refresh_one(c, service):
    try:
        row = service.get_vm(str(c.container_id))
    except (requests.RequestException, OSError, ValueError):
        return
    record_state(c, state_of(row, str(c.container_id)))
