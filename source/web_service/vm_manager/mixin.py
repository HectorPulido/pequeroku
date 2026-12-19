from collections import defaultdict
from collections.abc import Iterable
from .observations import read_batch, record_state

from .models import Container, Node, ResourceQuota
from .vm_client import VMServiceClient
from . import orchestration


class VMSyncMixin:
    """Thin DRF-facing wrapper over :mod:`vm_manager.orchestration`.

    The scheduling/quota/service helpers now live as pure functions in
    ``orchestration`` so the public ``platform_api`` app can reuse them. These
    methods adapt request handling and group reads by node for the IDE, pool
    manager and reconciler.
    """

    BATCH_SIZE: int = 100

    # Scheduler helpers (delegate to orchestration)
    def _candidate_nodes(self, heartbeat_ttl_s: int = 60) -> list[Node]:
        return orchestration.candidate_nodes(heartbeat_ttl_s)

    def choose_node(
        self,
        needed_vcpus: int,
        needed_mem_mb: int,
        heartbeat_ttl_s: int = 3600,
    ) -> Node | None:
        return orchestration.choose_node(needed_vcpus, needed_mem_mb, heartbeat_ttl_s)

    def _group_by_node(self, objs: Iterable) -> dict[Node, list]:
        groups: dict[Node, list] = defaultdict(list)
        for obj in objs:
            groups[obj.node].append(obj)
        return groups

    def _observations(self, objs, *, confirm_missing=False):
        states = {}
        for node, items in self._group_by_node(objs).items():
            service = self._get_service_by_node(node)
            ids = [str(o.container_id) for o in items if o.container_id]
            for offset in range(0, len(ids), self.BATCH_SIZE):
                states.update(
                    read_batch(
                        service,
                        ids[offset : offset + self.BATCH_SIZE],
                        confirm_missing=confirm_missing,
                    )
                )
        return states

    def _sync_statuses(self, objs: list) -> list:
        states = self._observations(objs)
        return [c for c in objs if record_state(c, states.get(str(c.container_id)))]

    def _check_quota(self, request) -> ResourceQuota | None:
        return orchestration.check_quota(request.user)

    def _get_service_by_node(self, node: Node) -> VMServiceClient:
        return orchestration.get_service_by_node(node)

    def _get_service(self, obj: Container) -> VMServiceClient:
        return orchestration.get_service(obj)
