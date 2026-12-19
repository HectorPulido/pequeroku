"""Short-lived scheduling snapshots. Admission always reads again under lock."""

from dataclasses import dataclass
from typing import cast

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import Container, Node, NodeReservation


@dataclass(frozen=True)
class NodeUsage:
    node: Node
    vcpus: int = 0
    memory_mb: int = 0
    disk_gib: int = 0
    running: int = 0

    def free(self) -> tuple[int, int]:
        return (
            max(cast(int, self.node.capacity_vcpus) - self.vcpus, 0),
            max(cast(int, self.node.capacity_mem_mb) - self.memory_mb, 0),
        )

    def fits(self, cpu: int, memory: int, disk: int = 0) -> bool:
        free_cpu, free_memory = self.free()
        limit = self.node.capacity_disk_gib
        return (
            cpu <= free_cpu
            and memory <= free_memory
            and (not disk or limit is None or self.disk_gib + disk <= limit)
        )

    def score(self) -> float:
        cpu, memory = self.free()
        return 2.0 * memory + cpu - 0.5 * self.running


def usage_by_node(nodes: list[Node]) -> dict[int, NodeUsage]:
    """Aggregate the two relations separately to avoid multiplying VM and lease rows."""
    ids = [node.pk for node in nodes]
    running = Q(desired_state="running")
    consumes = running | (Q(delete_requested_at__isnull=False) & ~Q(status="stopped"))
    containers = (
        Container.objects.filter(node_id__in=ids)
        .values("node_id")
        .annotate(
            cpu=Sum("vcpus", filter=consumes, default=0),
            memory=Sum("memory_mb", filter=consumes, default=0),
            disk=Sum("disk_gib"),
            running=Count("pk", filter=running),
        )
    )
    leases = (
        NodeReservation.objects.filter(node_id__in=ids, expires_at__gt=timezone.now())
        .values("node_id")
        .annotate(cpu=Sum("vcpus"), memory=Sum("memory_mb"), disk=Sum("disk_gib"))
    )
    # A lease becomes a VM atomically. Reading leases first can transiently
    # overcount a swap, but cannot skip both sides of it during admission.
    pending = {row["node_id"]: row for row in leases}
    used = {row["node_id"]: row for row in containers}
    result = {}
    for node in nodes:
        vm = used.get(node.pk, {})
        lease = pending.get(node.pk, {})
        result[node.pk] = NodeUsage(
            node,
            vm.get("cpu", 0) + lease.get("cpu", 0),
            vm.get("memory", 0) + lease.get("memory", 0),
            vm.get("disk", 0) + lease.get("disk", 0),
            vm.get("running", 0),
        )
    return result
