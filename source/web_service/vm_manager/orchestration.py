"""Framework-agnostic orchestration helpers.

The scheduling / quota / container-creation logic used to live inside
``VMSyncMixin`` (a DRF mixin) and the IDE's ``ContainersViewSet.create``. That
coupled it to ``self``/``request`` and made it unreachable from the public
``platform_api`` app without copy-paste. It now lives here as plain functions so
both the IDE viewset and the public API call the SAME code path. ``VMSyncMixin``
keeps thin methods that delegate here, preserving its existing behavior.

Nothing here depends on DRF; callers pass plain ``User``/``ContainerType``
objects. Models still live in ``vm_manager.models`` — this module is about logic,
not data.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth.models import User
from django.utils import timezone

from . import pool, capacity, lifecycle
from .capacity import NoNodeAvailable as NoNodeAvailable
from .models import Container, ContainerType, Node, ResourceQuota
from .vm_client import VMServiceClient
from .provisioning import provision
from .usage import usage_by_node

# Default output cap shared by the public API and the MCP server (256 KiB). Keeping
# it here means exec/runs and the MCP facade truncate identically.
DEFAULT_OUTPUT_LIMIT = 256 * 1024


# --- Scheduling -------------------------------------------------------------


def candidate_nodes(heartbeat_ttl_s: int = 60) -> list[Node]:
    """Active, healthy nodes whose heartbeat is recent enough to schedule onto."""
    cutoff = timezone.now() - timedelta(seconds=heartbeat_ttl_s)
    nodes = Node.objects.filter(
        active=True, healthy=True, heartbeat_at__gte=cutoff
    ).order_by("pk")
    return [n for n in nodes if capacity.policy_allows(n)]


def choose_node(
    needed_vcpus: int,
    needed_mem_mb: int,
    heartbeat_ttl_s: int = 3600,
    needed_disk_gib: int = 0,
) -> Node | None:
    """Best node by capacity score, or ``None`` if none can fit the request."""
    nodes = candidate_nodes(heartbeat_ttl_s)
    feasible = (
        usage
        for usage in usage_by_node(nodes).values()
        if usage.fits(int(needed_vcpus), int(needed_mem_mb), needed_disk_gib)
    )
    best = max(feasible, key=lambda usage: usage.score(), default=None)
    return best.node if best else None


def get_service_by_node(node: Node) -> VMServiceClient:
    return VMServiceClient(node, blocking=True)


def get_service(container: Container) -> VMServiceClient:
    return VMServiceClient(container.node, blocking=True)


# --- Quota ------------------------------------------------------------------


def check_quota(user: User) -> ResourceQuota | None:
    """Return the user's quota if it exists and is active, else ``None``."""
    quota = getattr(user, "quota", None)
    if not quota or not quota.active:
        return None
    return quota


# --- Container creation -----------------------------------------------------


def claim_or_create_container(
    *,
    user: User,
    ct: ContainerType,
    name: str | None = None,
    expires_at=None,
    first_start: bool = True,
) -> tuple[Container, str | None, bool]:
    """Hand ``user`` a container of type ``ct``.

    Fast path: claim a pre-booted warm-pool VM if one of this type is ready (a
    plain DB re-assignment, no QEMU boot). Otherwise boot one on demand on the
    best eligible node. Raises NoNodeAvailable when admission fails.

    Returns (container, warning, from_pool). ``expires_at`` (optional) marks the container for
    the TTL reaper; ``None`` means persistent.

    ``first_start`` controls the one-time "default" welcome template. The IDE
    leaves it ``True`` (fresh workspaces get seeded on first open). The public
    API / MCP and ephemeral runs pass ``False``: those workspaces are populated
    programmatically before any IDE session, so the seed must not run against
    them — see :func:`vm_manager.templates.first_start_of_container`.
    """
    claimed = pool.claim_warm_container(
        user=user,
        ct=ct,
        candidate_nodes=candidate_nodes(heartbeat_ttl_s=3600),
        name=name,
        expires_at=expires_at,
        first_start=first_start,
    )
    if claimed is not None:
        return claimed, None, True

    vcpus = int(ct.vcpus)
    mem_mb = int(ct.memory_mb)
    disk_gib = int(ct.disk_gib)

    node = choose_node(vcpus, mem_mb, needed_disk_gib=disk_gib)
    if node is None:
        raise NoNodeAvailable()

    c = provision(
        node=node,
        user=user,
        ct=ct,
        client_factory=VMServiceClient,
        name=name,
        expires_at=expires_at,
        first_start=first_start,
    )
    return c, None, False


def duplicate_container(
    *,
    user: User,
    source: Container,
    name: str | None = None,
) -> tuple[Container, str | None]:
    """Clone ``source`` into a new container owned by ``user``.

    This is a disk-level duplicate: the vm-service copies the source VM's qcow2
    overlay into a fresh VM, so the copy boots with identical data. Because the
    disk lives on the source's node, the duplicate is always placed on that SAME
    node (cross-node cloning is not supported here) and the warm pool is bypassed
    (a clone must copy a specific source disk, not a generic pool VM).

    The source VM must be stopped — the node refuses (409) otherwise. Callers are
    responsible for quota checks. Returns ``(container, warning)``; raises
    :class:`NoNodeAvailable` if the source has no node.
    """
    node = source.node
    if node is None:
        raise NoNodeAvailable()

    with lifecycle.control(source):
        c = provision(
            node=node,
            user=user,
            ct=source.container_type,
            client_factory=VMServiceClient,
            name=name,
            source=source,
            first_start=False,
        )
    return c, None


# --- Output handling --------------------------------------------------------


def truncate_output(text: str, limit: int = DEFAULT_OUTPUT_LIMIT) -> tuple[str, bool]:
    """Cap ``text`` at ``limit`` bytes (UTF-8). Returns ``(text, truncated)``.

    Truncation is byte-accurate (keeps the tail of multibyte chars valid) so
    HTTP payloads and LLM context stay bounded.
    """
    if text is None:
        return "", False
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    clipped = encoded[:limit].decode("utf-8", errors="ignore")
    return clipped, True
