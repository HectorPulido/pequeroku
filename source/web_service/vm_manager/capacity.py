"""Admission for the IDE, API, jobs and warm pool. Never hold a DB lock over HTTP."""

import logging
from contextlib import contextmanager
from datetime import timedelta
from typing import cast

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Container, ContainerType, Node, NodeReservation, ResourceQuota
from .vm_client import VMServiceClient


class NoNodeAvailable(Exception):
    """No eligible node has spare capacity."""


def policy_allows(node: Node) -> bool:
    if not settings.VM_REQUIRE_SHARED_NODES:
        return True
    try:
        response = VMServiceClient(node, timeout=3).get_health()
        data = response.json()
        return (
            response.ok
            and str(data["ok"]) == "True"
            and data["private_uids"] is True
            and data["isolation"] == "shared"
            and data["accelerator"] == "kvm"
        )
    except Exception:
        return False


def _lock_node(node: Node) -> Node:
    current = (
        Node.objects.select_for_update()
        .filter(
            pk=node.pk,
            active=True,
            healthy=True,
            heartbeat_at__gte=timezone.now() - timedelta(hours=1),
            node_host=node.node_host,
        )
        .first()
    )
    if current is None:
        raise NoNodeAvailable()
    return current


def _check(node: Node, cpu: int, memory: int, disk: int = 0) -> None:
    if not node.usage().fits(cpu, memory, disk):
        raise NoNodeAvailable()


def _check_pool_slot(node: Node, plan: ContainerType) -> None:
    """Called under the node lock, including the interval before HTTP dispatch."""
    size = dict(vcpus=plan.vcpus, memory_mb=plan.memory_mb, disk_gib=plan.disk_gib)
    target = (
        ContainerType.objects.filter(pk=plan.pk, poolable=True, **size)
        .values_list("pool_target", flat=True)
        .first()
    )
    if (
        not target
        or node.reservations.filter(
            Q(operation="pool")
            | Q(operation__isnull=True, expires_at__gt=timezone.now()),
            plan_id=plan.pk,
        ).exists()
    ):
        raise NoNodeAvailable()
    if (
        Container.objects.filter(
            node=node,
            is_pool=True,
            container_type=plan,
            delete_requested_at__isnull=True,
            **size
        ).count()
        >= target
    ):
        raise NoNodeAvailable()


@contextmanager
def reserve(
    node: Node,
    cpu: int,
    memory: int,
    disk: int,
    *,
    pool_plan: ContainerType | None = None
):
    """Swap the lease for a real Container only after the remote call succeeds."""
    if not policy_allows(node):
        raise NoNodeAvailable()
    with transaction.atomic():
        current = _lock_node(node)
        current.reservations.filter(
            expires_at__lte=timezone.now(), operation__isnull=True
        ).delete()
        if pool_plan is not None:
            _check_pool_slot(current, pool_plan)
            _check(
                current,
                cpu + cast(int, settings.VM_POOL_RESERVE_VCPUS),
                memory + cast(int, settings.VM_POOL_RESERVE_MEMORY_MB),
                disk,
            )
        else:
            _check(current, cpu, memory, disk)
        lease = NodeReservation.objects.create(
            node=current,
            plan_id=pool_plan.pk if pool_plan else None,
            vcpus=cpu,
            memory_mb=memory,
            disk_gib=disk,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
    try:
        yield lease
    except Exception:
        if lease.pk and lease.operation:
            logging.getLogger(__name__).warning(
                "Unconfirmed %s on node %s, reservation %s, VM %s",
                lease.operation,
                current.pk,
                lease.pk,
                lease.remote_id,
            )
        raise
    finally:
        # A dispatched request with no confirmed outcome remains inspectable.
        # expires_at still bounds the time it counts against capacity.
        if lease.pk and not lease.operation:
            lease.delete()


@contextmanager
def admit_start(container: Container):
    """Existing desired-running VMs already occupy a slot, including during recovery."""
    if not policy_allows(container.node):
        raise NoNodeAvailable()
    with transaction.atomic():
        node = _lock_node(container.node)
        current = (
            Container.objects.select_for_update()
            .filter(
                pk=container.pk,
                node=node,
                control_until=container.control_until,
                delete_requested_at__isnull=True,
            )
            .first()
        )
        if (
            current is None
            or ResourceQuota.objects.filter(
                user_id=current.user_id, active=False
            ).exists()
        ):
            raise NoNodeAvailable()
        changed = current.desired_state != Container.DesirableStatus.RUNNING
        if changed:
            _check(node, current.vcpus, current.memory_mb)
            current.desired_state = Container.DesirableStatus.RUNNING
            current.save(update_fields=["desired_state"])
        container.desired_state = current.desired_state
    try:
        yield
    except Exception:
        if changed:
            Container.objects.filter(
                pk=container.pk,
                desired_state="running",
                control_until=container.control_until,
            ).update(desired_state="stopped")
        raise
