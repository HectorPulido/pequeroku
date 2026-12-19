from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest
from django.db import connection, connections
from django.utils import timezone

from vm_manager import capacity, orchestration
from vm_manager.models import ContainerType, NodeReservation
from vm_manager.test_utils import create_container, create_node, create_user

pytestmark = pytest.mark.django_db


def test_failed_creation_releases_last_slot():
    node = create_node(capacity_vcpus=1)
    with pytest.raises(TimeoutError):
        with capacity.reserve(node, 1, 512, 5):
            assert node.get_free_resources()[0] == 0
            with pytest.raises(capacity.NoNodeAvailable):
                with capacity.reserve(node, 1, 512, 5):
                    pytest.fail("overbooked")
            raise TimeoutError()
    assert node.get_free_resources()[0] == 1
    assert not node.reservations.exists()


@pytest.mark.parametrize("state", ["inactive", "unhealthy", "stale", "full"])
def test_admission_rechecks_stale_selection(state):
    node = create_node()
    changes = {
        "inactive": {"active": False},
        "unhealthy": {"healthy": False},
        "stale": {"heartbeat_at": timezone.now() - timedelta(hours=2)},
        "full": {"capacity_mem_mb": 128},
    }
    type(node).objects.filter(pk=node.pk).update(**changes[state])
    with pytest.raises(capacity.NoNodeAvailable):
        with capacity.reserve(node, 1, 512, 5):
            pytest.fail("stale admission")


def test_stopped_disk_and_expired_reservations():
    node = create_node(capacity_vcpus=2)
    node.capacity_disk_gib = 15
    node.save()
    create_container(
        node=node, user=create_user(), desired_state="stopped", status="stopped"
    )
    NodeReservation.objects.create(
        node=node,
        vcpus=2,
        memory_mb=4096,
        disk_gib=10,
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    with capacity.reserve(node, 1, 512, 5):
        with pytest.raises(capacity.NoNodeAvailable):
            with capacity.reserve(node, 1, 512, 5):
                pytest.fail("disk overbooked")
    assert not node.reservations.exists()


def test_resume_cannot_use_another_vms_slot():
    node = create_node(capacity_vcpus=2)
    user = create_user()
    running = create_container(node=node, user=user)
    stopped = create_container(
        node=node, user=user, desired_state="stopped", status="stopped"
    )
    with capacity.admit_start(running):
        assert node.get_free_resources()[0] == 0
    with pytest.raises(capacity.NoNodeAvailable):
        with capacity.admit_start(stopped):
            pytest.fail("resumed on full node")
    running.delete()
    with pytest.raises(TimeoutError):
        with capacity.admit_start(stopped):
            assert node.get_free_resources()[0] == 0
            raise TimeoutError()
    stopped.refresh_from_db()
    assert stopped.desired_state == "stopped"


def test_shared_policy_requires_upgraded_node(settings, monkeypatch):
    node = create_node()
    settings.VM_REQUIRE_SHARED_NODES = True
    client = Mock()
    monkeypatch.setattr(capacity, "VMServiceClient", client)
    response = client.return_value.get_health.return_value
    response.ok = True
    for data in (
        {"ok": "True"},
        {"ok": "True", "accelerator": "tcg", "isolation": "auto"},
        {"ok": "True", "accelerator": "kvm", "isolation": "auto"},
    ):
        response.json.return_value = data
        assert node not in orchestration.candidate_nodes()
    response.json.return_value = {
        "ok": "True",
        "accelerator": "kvm",
        "isolation": "shared",
        "private_uids": True,
    }
    assert node in orchestration.candidate_nodes()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("warm", [False, True])
def test_last_slot_serializes_on_postgresql(warm):
    if connection.vendor != "postgresql":
        pytest.skip("Requires row locks")
    node = create_node(capacity_vcpus=4 if warm else 1)
    plan = None
    if warm:
        plan = ContainerType.objects.create(
            container_type_name="last-warm-slot",
            poolable=True,
            pool_target=1,
            vcpus=1,
            memory_mb=512,
            disk_gib=5,
        )
    ready = Barrier(2, timeout=10)
    done = Barrier(2, timeout=10)

    def attempt():
        try:
            ready.wait()
            try:
                with capacity.reserve(node, 1, 512, 5, pool_plan=plan):
                    done.wait()
                    return True
            except capacity.NoNodeAvailable:
                done.wait()
                return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as workers:
        results = [workers.submit(attempt) for _ in range(2)]
        assert sorted(f.result() for f in results) == [False, True]


@pytest.mark.parametrize("size", [1, 8, 32])
def test_scheduler_query_count_and_stable_ties(
    size, django_assert_num_queries, settings
):
    settings.VM_REQUIRE_SHARED_NODES = False
    nodes = [create_node(name=f"node-{i}") for i in range(size)]
    with django_assert_num_queries(3):
        assert orchestration.choose_node(1, 512, needed_disk_gib=5) == nodes[0]


def test_scheduler_accounts_once_for_each_vm_and_active_lease():
    node = create_node(capacity_vcpus=7, capacity_mem_mb=2048)
    node.capacity_disk_gib = 45
    node.save()
    user = create_user()
    create_container(node=node, user=user)
    create_container(node=node, user=user, desired_state="stopped", status="stopped")
    create_container(
        node=node,
        user=user,
        desired_state="stopped",
        delete_requested_at=timezone.now(),
    )
    for seconds in (60, 120, -1):
        NodeReservation.objects.create(
            node=node,
            vcpus=1,
            memory_mb=256,
            disk_gib=5,
            expires_at=timezone.now() + timedelta(seconds=seconds),
        )
    usage = node.usage()
    assert usage.free() == (1, 512)
    assert usage.running == 1
    assert usage.disk_gib == 40
    assert usage.score() == 1024.5
    assert orchestration.choose_node(1, 512, needed_disk_gib=5) == node
    assert orchestration.choose_node(1, 512, needed_disk_gib=6) is None
    assert orchestration.choose_node(2, 512) is None
    assert orchestration.choose_node(1, 513) is None
