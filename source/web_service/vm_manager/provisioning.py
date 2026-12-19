"""Record remote allocations before dispatch and exchange the lease for a VM."""

import requests
from django.db import transaction
from django.utils import timezone

from .capacity import reserve
from .models import Container
from .vm_client import VMCreate, VMDuplicate


def provision(
    *,
    node,
    user,
    ct,
    client_factory,
    name=None,
    source=None,
    is_pool=False,
    expires_at=None,
    first_start=True,
):
    # A clone inherits its actual disk and CPU/memory allocation, even after
    # a plan edit. All paths use the same values for admission, HTTP and storage.
    size = source if source is not None else ct
    cpu, memory, disk = int(size.vcpus), int(size.memory_mb), int(size.disk_gib)
    with reserve(node, cpu, memory, disk, pool_plan=ct if is_pool else None) as lease:
        client = client_factory(lease.node)
        lease.operation = "duplicate" if source else ("pool" if is_pool else "create")
        lease.started_at = timezone.now()
        lease.requested_by_id = user.pk
        lease.plan_id = ct.pk if ct else None
        lease.save(
            update_fields=["operation", "started_at", "requested_by_id", "plan_id"]
        )
        if hasattr(client, "headers"):
            client.headers["X-Request-ID"] = f"allocation-{lease.pk}"
        try:
            if source:
                vm = client.duplicate_vm(
                    str(source.container_id),
                    VMDuplicate(vcpus=cpu, mem_mib=memory, disk_gib=disk, start=True),
                )
            else:
                vm = client.create_vm(
                    VMCreate(vcpus=cpu, mem_mib=memory, disk_gib=disk)
                )
        except requests.HTTPError as exc:
            # Only explicit request rejections establish that nothing started.
            if exc.response is not None and exc.response.status_code in (
                400,
                401,
                403,
                404,
                405,
                409,
                422,
            ):
                lease.delete()
            raise
        if (
            not isinstance(vm, dict)
            or not isinstance(vm.get("id"), str)
            or not 0 < len(vm["id"]) <= 64
        ):
            raise ValueError("Node did not confirm a VM identifier")
        lease.remote_id = vm["id"]
        lease.save(update_fields=["remote_id"])
        with transaction.atomic():
            container = Container(
                node=lease.node,
                user=user,
                container_type=ct,
                name=name or "",
                container_id=lease.remote_id,
                status="creating",
                is_pool=is_pool,
                vcpus=cpu,
                memory_mb=memory,
                disk_gib=disk,
                expires_at=expires_at,
                first_start=first_start,
            )
            container.save(force_insert=True, use_plan=False)
            lease.delete()
        return container
