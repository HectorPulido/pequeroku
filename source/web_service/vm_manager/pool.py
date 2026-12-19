"""
Warm pool of pre-booted VMs.

Booting QEMU and waiting for SSH (``vm_service``) is the slow part of creating a
container (~10s on KVM, much more on TCG). To make creation feel instant we keep a
few VMs of the common types already booted and SSH-ready, owned by a dedicated
system user (``__pool__``) and flagged ``is_pool=True``. When a user creates a
container we atomically claim one of those warm VMs and re-assign it to them — a
plain DB row update, no QEMU work on the hot path.

Heavy types are never pre-built: a type is only warmed when
``poolable and pool_target > 0`` (see ``ContainerType``).

Everything here lives in ``web_service``; ``vm_service`` and the golden image are
untouched. Warm VMs are ordinary ``Container`` rows, so the reconciler keeps them
alive and capacity/credit accounting already treats them correctly (they reserve
node capacity via ``desired_state="running"`` but consume no real user's credits
until claimed).
"""

from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from .provisioning import provision
from . import lifecycle
from .capacity import NoNodeAvailable
from .models import Container, ContainerType, Node, NodeReservation
from .vm_client import VMServiceClient

# System user that owns unclaimed warm-pool VMs.
POOL_USERNAME = "__pool__"


def get_pool_user():
    """Return (creating if needed) the system user that owns warm-pool VMs."""
    User = get_user_model()
    user, _ = User.objects.get_or_create(
        username=POOL_USERNAME,
        defaults={"is_active": False},
    )
    return user


def provision_container(
    node: Node,
    ct: ContainerType,
    *,
    user,
    is_pool: bool,
    name: str | None = None,
) -> Container:
    return provision(
        node=node,
        user=user,
        ct=ct,
        client_factory=VMServiceClient,
        name=name,
        is_pool=is_pool,
    )


def _matching_size(ct):
    return {"vcpus": ct.vcpus, "memory_mb": ct.memory_mb, "disk_gib": ct.disk_gib}


def claim_warm_container(
    *,
    user,
    ct: ContainerType,
    candidate_nodes: list[Node],
    expires_at=None,
    first_start=True,
    name: str | None = None,
) -> Container | None:
    """
    Atomically claim a ready warm VM of type ``ct`` and hand it to ``user``.

    Returns the claimed ``Container`` (now owned by ``user``, ``is_pool=False``), or
    ``None`` if no ready warm VM is available — in which case the caller falls back
    to booting one on demand.

    Concurrency-safe on PostgreSQL via ``select_for_update(skip_locked=True)``: two
    simultaneous creates never grab the same VM, and a locked row is skipped rather
    than waited on. On backends without row locking (e.g. SQLite in tests) the clause
    is a no-op, which is fine for single-threaded test runs.
    """
    node_ids = [n.pk for n in candidate_nodes]
    if not node_ids:
        return None

    with transaction.atomic():
        warm = (
            Container.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(
                lifecycle.available(timezone.now()), Container.unexpired(timezone.now())
            )
            .filter(
                is_pool=True,
                delete_requested_at__isnull=True,
                **_matching_size(ct),
                status=Container.Status.RUNNING,
                container_type=ct,
                node_id__in=node_ids,
                node__active=True,
                node__healthy=True,
                desired_state="running",
            )
            .order_by("created_at")
            .first()
        )
        if warm is None:
            return None

        warm.expires_at = expires_at
        warm.first_start = first_start
        warm.is_pool = False
        warm.user = user
        if name:
            warm.name = name
        warm.save(
            update_fields=["expires_at", "first_start", "is_pool", "user", "name"]
        )
        return warm


def warm_count(node: Node, ct: ContainerType) -> int:
    """Warm VMs of ``ct`` currently on ``node`` (any status, so in-flight ones count)."""
    return Container.objects.filter(
        is_pool=True,
        node=node,
        container_type=ct,
        delete_requested_at__isnull=True,
        **_matching_size(ct),
    ).count()


def _matching_pool(nodes):
    return Container.objects.filter(
        node__in=nodes,
        is_pool=True,
        delete_requested_at__isnull=True,
        vcpus=F("container_type__vcpus"),
        memory_mb=F("container_type__memory_mb"),
        disk_gib=F("container_type__disk_gib"),
    )


def pool_summary(nodes):
    """Report claimable VMs separately from failures and work still in progress."""
    now = timezone.now()
    ready = Q(
        lifecycle.available(now),
        Container.unexpired(now),
        status="running",
        desired_state="running",
    )
    return _matching_pool(nodes).aggregate(
        ready=Count("pk", filter=ready),
        preparing=Count(
            "pk", filter=Q(status__in=("created", "creating", "provisioning"))
        ),
        failed=Count("pk", filter=Q(status="error")),
        total=Count("pk"),
    )


def replenish_pools(nodes: list[Node]) -> int:
    """
    Top up each poolable type on each node up to its ``pool_target``, respecting
    free node capacity. Returns how many warm VMs were provisioned.
    """
    pool_user = get_pool_user()
    types = list(ContainerType.objects.filter(poolable=True, pool_target__gt=0))
    if not nodes or not types:
        return 0
    counts = {
        (row["node_id"], row["container_type_id"]): row["total"]
        for row in _matching_pool(nodes)
        .values("node_id", "container_type_id")
        .annotate(total=Count("pk"))
    }
    uncertain = set(
        NodeReservation.objects.filter(node__in=nodes, operation="pool").values_list(
            "node_id", "plan_id"
        )
    )
    provisioned = 0
    for node in nodes:
        for ct in types:
            key = (node.pk, ct.pk)
            if key in uncertain:
                continue
            deficit = int(ct.pool_target) - counts.get(key, 0)
            for _ in range(max(deficit, 0)):
                try:
                    provision_container(node, ct, user=pool_user, is_pool=True)
                    provisioned += 1
                except NoNodeAvailable:
                    break
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "Pool provisioning paused on node %s for plan %s (%s)",
                        node.pk,
                        ct.pk,
                        type(exc).__name__,
                    )
                    break
    return provisioned


def trim_pools(nodes: list[Node]) -> int:
    """
    Destroy surplus warm VMs: anything beyond ``pool_target`` per type, and every
    warm VM of a now non-poolable type. Returns how many were destroyed.
    """
    types = ContainerType.objects.filter(poolable=True).in_bulk()
    trimmed = 0

    warm = (
        Container.objects.filter(
            is_pool=True, node__in=nodes, delete_requested_at__isnull=True
        )
        .select_related("node")
        .order_by("-created_at")
    )
    groups: dict[tuple[int, int], list[Container]] = {}
    for c in warm:
        plan = types.get(c.container_type_id)
        if plan is None or any(
            getattr(c, k) != v for k, v in _matching_size(plan).items()
        ):
            trimmed += int(_destroy_warm(c))
        else:
            groups.setdefault((c.node_id, plan.pk), []).append(c)

    for (_, ct_id), rows in groups.items():
        # Prefer retiring failed surplus over a healthy, claimable VM.
        rows.sort(key=lambda c: (c.status == "running", c.status != "error"))
        allowed = types[ct_id].pool_target
        for c in rows[: max(len(rows) - allowed, 0)]:
            trimmed += int(_destroy_warm(c))
    return trimmed


def _destroy_warm(c: Container) -> bool:
    """Recheck pool ownership under the same lock used to claim the VM."""
    return c.is_pool and lifecycle.destroy(c, VMServiceClient(c.node))
