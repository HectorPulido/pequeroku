import pytest
from django.utils import timezone

from platform_api.management.commands.reap_expired import Command
from vm_manager.models import Container
from vm_manager.test_utils import create_container, create_node, create_user

pytestmark = pytest.mark.django_db


class FakeClient:
    deleted = []

    def __init__(self, node, **kwargs):
        self.node = node

    def delete_vm(self, vm_id):
        FakeClient.deleted.append(vm_id)
        return {"status": "deleted"}


@pytest.fixture
def fake_reaper_client(monkeypatch):
    FakeClient.deleted = []
    monkeypatch.setattr(
        "platform_api.management.commands.reap_expired.VMServiceClient",
        FakeClient,
        raising=False,
    )
    return FakeClient


def test_reaps_expired_only(fake_reaper_client):
    user = create_user("reapu")
    node = create_node()
    past = timezone.now() - timezone.timedelta(seconds=10)
    future = timezone.now() + timezone.timedelta(hours=1)

    expired = create_container(
        user=user, node=node, container_id="exp-1", expires_at=past
    )
    persistent = create_container(
        user=user, node=node, container_id="keep-1", expires_at=None
    )
    not_yet = create_container(
        user=user, node=node, container_id="future-1", expires_at=future
    )

    reaped = Command().run_once()
    assert reaped == 1
    assert FakeClient.deleted == ["exp-1"]
    assert not Container.objects.filter(pk=expired.pk).exists()
    assert Container.objects.filter(pk=persistent.pk).exists()
    assert Container.objects.filter(pk=not_yet.pk).exists()


def test_reaper_keeps_retry_target_if_node_delete_fails(monkeypatch):
    class Boom:
        def __init__(self, node, **kwargs):
            pass

        def delete_vm(self, vm_id):
            raise RuntimeError("node down")

    monkeypatch.setattr(
        "platform_api.management.commands.reap_expired.VMServiceClient",
        Boom,
        raising=False,
    )
    user = create_user("reapu2")
    node = create_node()
    past = timezone.now() - timezone.timedelta(seconds=10)
    c = create_container(user=user, node=node, container_id="exp-2", expires_at=past)

    reaped = Command().run_once()
    assert reaped == 0
    c.refresh_from_db()
    assert c.delete_requested_at and c.delete_attempts == 1
    assert c.desired_state == "stopped"
    assert Command().run_once() == 0
    monkeypatch.setattr(
        "platform_api.management.commands.reap_expired.VMServiceClient", FakeClient
    )
    Container.objects.filter(pk=c.pk).update(control_until=timezone.now())
    assert Command().run_once() == 1
    assert not Container.objects.filter(pk=c.pk).exists()


@pytest.mark.parametrize("ide", [True, False])
def test_pending_delete_disappears_from_both_apis(
    ide, api, fake_vm, owned_container, monkeypatch
):
    from unittest.mock import Mock
    from django.urls import reverse
    from rest_framework.test import APIClient
    from .conftest import make_key

    user, _, c = owned_container
    monkeypatch.setattr(fake_vm, "delete_vm", Mock(return_value={"state": "error"}))
    public = api(make_key(user))
    public_path = f"/api/v1/containers/{c.pk}/"
    session = APIClient()
    session.force_authenticate(user=user)
    path = reverse("container-detail", args=[c.pk])
    result = session.delete(path) if ide else public.delete(public_path)
    assert result.status_code == 202
    c.refresh_from_db()
    assert c.delete_requested_at and c.delete_attempts == 1
    assert session.get(path).status_code == public.get(public_path).status_code == 404
