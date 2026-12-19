from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest
import requests
from django.db import connection, connections, transaction
from django.utils import timezone

from vm_manager import lifecycle, orchestration, pool
from vm_manager.capacity import NoNodeAvailable
from vm_manager.management.commands.reconcile_containers import Reconciler
from vm_manager.models import Container, ContainerType, NodeReservation
from vm_manager.observations import record_state
from vm_manager.test_utils import (
    create_container,
    create_container_type,
    create_node,
    create_user,
)
from vm_manager.vm_client import VMServiceClient

pytestmark = pytest.mark.django_db


def test_delete_recovers_only_metadata_on_404():
    c = create_container()
    client = Mock()
    response = requests.Response()
    response.status_code = 404
    client.delete_vm.side_effect = [
        requests.HTTPError(response=response),
        {"state": "stopped", "id": c.container_id},
    ]
    client.ensure_vm.return_value = {"id": c.container_id, "state": "stopped"}
    assert lifecycle.destroy(c, client)
    assert client.delete_vm.call_count == 2
    assert client.ensure_vm.call_args.args[1].mem_mib == c.memory_mb
    client.action_vm.assert_not_called()
    assert not Container.objects.filter(pk=c.pk).exists()


@pytest.mark.parametrize(
    "response",
    [
        {"state": "error"},
        {"state": "stopped", "id": "another"},
        {"status": "pending"},
        {},
    ],
)
def test_unconfirmed_delete_is_hidden_and_preserves_target(response):
    c = create_container()
    service = Mock()
    service.delete_vm.return_value = response
    assert not lifecycle.destroy(c, service)
    assert not Container.can_view_container(c.user, c)
    assert not record_state(c, "error")
    with pytest.raises(NoNodeAvailable):
        lifecycle.power(c, service, "start")
    service.action_vm.assert_not_called()
    c.refresh_from_db()
    assert c.delete_requested_at and c.delete_attempts == 1
    assert not lifecycle.destroy(c, service)
    service.delete_vm.assert_called_once()
    assert Reconciler(None, None).reconcile_batch([c]) == (0, 0)


def test_pool_does_not_assign_unconfirmed_deletion():
    ct = create_container_type()
    node = create_node()
    warm = create_container(
        user=pool.get_pool_user(), container_type=ct, node=node, is_pool=True
    )
    service = Mock()
    service.delete_vm.side_effect = requests.Timeout()
    assert not lifecycle.destroy(warm, service)
    assert not pool.claim_warm_container(
        user=create_user(), ct=ct, candidate_nodes=[node]
    )


def test_plan_edits_do_not_change_existing_guests_or_clone(monkeypatch):
    node = create_node()
    ct = create_container_type(memory_mb=512)
    c = create_container(
        node=node, container_type=ct, desired_state="stopped", status="stopped"
    )
    warm = create_container(
        user=pool.get_pool_user(), node=node, container_type=ct, is_pool=True
    )
    ct.memory_mb = 1024
    ct.save()
    c.save()
    assert c.memory_mb == 512
    assert pool.claim_warm_container(user=c.user, ct=ct, candidate_nodes=[node]) is None
    service = Mock()
    service.headers = {}
    service.duplicate_vm.return_value = {"id": "copy"}
    monkeypatch.setattr(orchestration, "VMServiceClient", lambda node: service)
    clone, _ = orchestration.duplicate_container(user=c.user, source=c)
    assert clone.memory_mb == service.duplicate_vm.call_args.args[1].mem_mib == 512
    warm.refresh_from_db()
    assert warm.memory_mb == 512 and warm.is_pool


@pytest.mark.parametrize("outcome", ["rejected", "timeout", "malformed", "database"])
def test_allocation_failure_classification(monkeypatch, outcome):
    user = create_user()
    ct = create_container_type()
    node = create_node()

    def dispatch(client, payload):
        lease = NodeReservation.objects.get()
        assert lease.operation == "create" and lease.requested_by_id == user.pk
        assert client.headers["X-Request-ID"] == f"allocation-{lease.pk}"
        if outcome == "rejected":
            response = requests.Response()
            response.status_code = 422
            raise requests.HTTPError(response=response)
        if outcome == "timeout":
            raise requests.Timeout()
        return {"id": "confirmed"} if outcome == "database" else {}

    monkeypatch.setattr(VMServiceClient, "create_vm", dispatch)
    if outcome == "database":
        monkeypatch.setattr(Container, "save", Mock(side_effect=RuntimeError("db")))
    with pytest.raises((requests.RequestException, ValueError, RuntimeError)):
        orchestration.claim_or_create_container(user=user, ct=ct)
    assert not Container.objects.exists()
    if outcome == "rejected":
        assert not NodeReservation.objects.exists()
    else:
        lease = NodeReservation.objects.get()
        assert lease.remote_id == ("confirmed" if outcome == "database" else None)
        assert node.get_used_resources() == (ct.vcpus, ct.memory_mb)
        NodeReservation.objects.update(expires_at=timezone.now())
        assert node.get_used_resources() == (0, 0)


def test_deactivation_is_transactional(monkeypatch, django_capture_on_commit_callbacks):
    c = create_container()
    quota = c.user.quota
    reconcile = Mock()
    monkeypatch.setattr("vm_manager.models._reconcile_quota", reconcile)
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            quota.active = False
            quota.save(update_fields=["active"])
            transaction.set_rollback(True)
    reconcile.assert_not_called()
    c.refresh_from_db()
    assert c.desired_state == "running"
    with django_capture_on_commit_callbacks(execute=True):
        quota.save(update_fields=["active"])
        reconcile.assert_not_called()
    reconcile.assert_called_once_with([c.pk])
    c.refresh_from_db()
    assert c.desired_state == "stopped"


@pytest.mark.django_db(transaction=True)
def test_power_and_delete_do_not_overlap():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL transaction boundaries")
    c = create_container()
    client = Mock()
    entered, release = Event(), Event()

    def blocking(*args, **kwargs):
        assert not connection.in_atomic_block
        entered.set()
        assert release.wait(6)
        return {"state": "stopped"}

    client.action_vm.side_effect = blocking

    def drive():
        try:
            return lifecycle.power(Container.objects.get(pk=c.pk), client, "stop")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(drive)
        try:
            assert entered.wait(5)
            with pytest.raises(NoNodeAvailable):
                lifecycle.power(c, client, "reboot")
            assert not lifecycle.destroy(c, client)
            client.delete_vm.assert_not_called()
        finally:
            release.set()
        assert future.result()
    c.refresh_from_db()
    assert c.delete_requested_at and c.desired_state == "stopped"
    client.delete_vm.return_value = {"state": "stopped"}
    assert lifecycle.destroy(c, client)
    client.delete_vm.assert_called_once()


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"id": "other", "state": "running"},
        {"action": "stop", "status": "ok"},
        {"state": "error"},
    ],
)
def test_unconfirmed_start_rolls_back_admission(reply):
    c = create_container(status="stopped", desired_state="stopped")
    client = Mock()
    client.ensure_vm.return_value = {"state": "stopped"}
    client.action_vm.return_value = reply
    with pytest.raises(requests.RequestException):
        lifecycle.power(c, client, "start")
    c.refresh_from_db()
    assert c.status == c.desired_state == "stopped"
    assert c.control_until <= timezone.now()


def test_expired_vm_cannot_be_started(monkeypatch):
    c = create_container(status="stopped")
    Container.objects.filter(pk=c.pk).update(expires_at=timezone.now())
    client = Mock()
    with pytest.raises(NoNodeAvailable):
        lifecycle.power(c, client, "start")
    c.refresh_from_db()
    rec = Reconciler(None, None)
    monkeypatch.setattr(rec, "_get_service_by_node", lambda n: client)
    assert rec.reconcile_batch([c]) == (0, 0)
    assert not client.mock_calls


def test_reconcile_lost_record_before_stop(monkeypatch):
    c = create_container(status="running", desired_state="stopped")
    client = Mock()
    response = requests.Response()
    response.status_code = 404
    client.get_vms.return_value = []
    client.get_vm.side_effect = requests.HTTPError(response=response)
    client.ensure_vm.return_value = {"id": c.container_id, "state": "running"}
    client.action_vm.return_value = {"id": c.container_id, "state": "stopped"}
    rec = Reconciler(None, None)
    monkeypatch.setattr(rec, "_get_service_by_node", lambda n: client)
    monkeypatch.setattr(rec, "_service_for", lambda obj: client)
    assert rec.reconcile_batch([c]) == (1, 1)
    assert client.action_vm.call_args.kwargs["action"].action == "stop"
    c.refresh_from_db()
    assert c.status == c.desired_state == "stopped"


def test_admin_review_only_after_reservation_expires():
    from django.contrib import admin
    from vm_manager.admin import NodeReservationAdmin

    request = Mock(user=create_user(is_superuser=True))
    reservation = NodeReservation.objects.create(
        node=create_node(),
        vcpus=1,
        memory_mb=256,
        disk_gib=5,
        expires_at=timezone.now() + timezone.timedelta(minutes=1),
    )
    model_admin = NodeReservationAdmin(NodeReservation, admin.site)
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request, reservation)
    assert not model_admin.has_delete_permission(request)
    assert not model_admin.has_delete_permission(request, reservation)
    reservation.expires_at = timezone.now()
    assert model_admin.has_delete_permission(request, reservation)


def test_pending_deletion_wins_over_stale_clone(monkeypatch):
    c = create_container(status="stopped", desired_state="stopped")
    client = Mock()
    client.delete_vm.side_effect = requests.Timeout()
    assert not lifecycle.destroy(c, client)
    monkeypatch.setattr(orchestration, "VMServiceClient", lambda node: client)
    with pytest.raises(NoNodeAvailable):
        orchestration.duplicate_container(user=c.user, source=c)
    client.duplicate_vm.assert_not_called()


def test_pool_pauses_only_the_uncertain_plan(monkeypatch):
    node = create_node()
    ContainerType.objects.update(poolable=False)
    plan = create_container_type()
    plan.poolable = True
    plan.pool_target = 1
    plan.save()
    service = Mock()
    service.headers = {}
    service.create_vm.side_effect = requests.Timeout()
    monkeypatch.setattr(pool, "VMServiceClient", lambda node: service)
    assert pool.replenish_pools([node]) == 0
    NodeReservation.objects.update(expires_at=timezone.now())
    assert pool.replenish_pools([node]) == 0
    service.create_vm.assert_called_once()
    other = create_container_type(container_type_name="healthy-plan")
    other.poolable = True
    other.pool_target = 1
    other.save()
    service.create_vm.side_effect = None
    service.create_vm.return_value = {"id": "healthy-id"}
    assert pool.replenish_pools([node]) == 1
    assert pool.warm_count(node, other) == 1 and pool.warm_count(node, plan) == 0
    NodeReservation.objects.filter(node=node, plan_id=plan.pk).delete()
    service.create_vm.return_value = {"id": "next-id"}
    assert pool.replenish_pools([node]) == 1


def test_quota_disabled_between_request_and_admission():
    c = create_container(status="stopped", desired_state="stopped")
    assert c.user.quota.active
    type(c.user.quota).objects.filter(user=c.user).update(active=False)
    service = Mock()
    with pytest.raises(NoNodeAvailable):
        lifecycle.power(c, service, "start")
    assert not service.mock_calls


@pytest.mark.parametrize("status", [404, 405, 503])
def test_user_start_supports_older_nodes_without_ensure(status):
    c = create_container(status="stopped", desired_state="stopped")
    service = Mock()
    service.ensure_vm.side_effect = requests.HTTPError(
        response=Mock(status_code=status)
    )
    service.action_vm.return_value = {"status": "ok", "action": "start"}
    if status == 503:
        with pytest.raises(requests.HTTPError):
            lifecycle.power(c, service, "start")
        service.action_vm.assert_not_called()
        c.refresh_from_db()
        assert c.desired_state == "stopped"
    else:
        assert lifecycle.power(c, service, "start")
        c.refresh_from_db()
        assert c.desired_state == "running" and c.status == "provisioning"


def test_user_stop_recovers_after_missing_node_record():
    c = create_container(status="running")
    service = Mock()
    service.action_vm.side_effect = [
        requests.HTTPError(response=Mock(status_code=404)),
        {"state": "stopped"},
    ]
    service.ensure_vm.return_value = {"state": "running"}
    assert lifecycle.power(c, service, "stop")
    c.refresh_from_db()
    assert c.desired_state == c.status == "stopped"
    assert all(
        call.kwargs["action"].action == "stop"
        for call in service.action_vm.call_args_list
    )
