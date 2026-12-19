import pytest

from platform_api.models import Run
from vm_manager.models import Container

from .conftest import make_key

pytestmark = pytest.mark.django_db


def test_sync_run_executes_and_destroys(api, fake_vm, user_with_type):
    user, ct = user_with_type
    token = make_key(user)
    res = api(token).post(
        "/api/v1/runs/",
        {"command": "echo hi", "type": ct.pk},
        format="json",
    )
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["status"] == "succeeded"
    assert body["stdout"] == "hi\n"
    assert body["exit_code"] == 0
    # Ephemeral VM is gone (created then destroyed); no leftover container.
    assert Container.objects.filter(user=user).count() == 0
    run = Run.objects.get(pk=body["id"])
    assert run.container is None
    assert run.files == []


def test_sync_run_with_files(api, fake_vm, user_with_type):
    user, ct = user_with_type
    token = make_key(user)
    res = api(token).post(
        "/api/v1/runs/",
        {
            "command": "python main.py",
            "files": [{"path": "main.py", "content": "print('x')"}],
            "type": ct.pk,
        },
        format="json",
    )
    assert res.status_code == 200, res.content
    assert res.json()["status"] == "succeeded"


def test_run_defaults_to_cheapest_allowed_type(api, fake_vm, node):
    from vm_manager.test_utils import create_container_type, create_quota, create_user

    user = create_user("runuser")
    cheap = create_container_type(container_type_name="cheap", credits_cost=1)
    pricey = create_container_type(container_type_name="pricey", credits_cost=3)
    create_quota(user=user, credits=9, allowed_types=[cheap, pricey])
    token = make_key(user)
    res = api(token).post("/api/v1/runs/", {"command": "echo hi"}, format="json")
    assert res.status_code == 200, res.content
    assert res.json()["status"] == "succeeded"


def test_async_run_returns_202_and_is_pending(api, fake_vm, user_with_type):
    user, ct = user_with_type
    token = make_key(user)
    res = api(token).post(
        "/api/v1/runs/",
        {"command": "echo hi", "type": ct.pk, "async": True},
        format="json",
    )
    assert res.status_code == 202, res.content
    body = res.json()
    assert body["status"] == "pending"
    run_id = body["id"]

    # Pollable via GET /runs/{id}
    poll = api(token).get(f"/api/v1/runs/{run_id}/")
    assert poll.status_code == 200
    assert poll.json()["status"] == "pending"


def test_run_worker_executes_pending(api, fake_vm, user_with_type):
    from platform_api.management.commands.run_worker import Command

    user, ct = user_with_type
    token = make_key(user)
    res = api(token).post(
        "/api/v1/runs/",
        {"command": "echo hi", "type": ct.pk, "async": True},
        format="json",
    )
    run_id = res.json()["id"]

    processed = Command().run_once()
    assert processed == 1

    run = Run.objects.get(pk=run_id)
    assert run.status == "succeeded"
    assert run.stdout == "hi\n"
    assert run.container is None


def test_run_requires_exec_scope(api, fake_vm, user_with_type):
    user, ct = user_with_type
    token = make_key(user, scopes=["read"])
    res = api(token).post(
        "/api/v1/runs/", {"command": "echo hi", "type": ct.pk}, format="json"
    )
    assert res.status_code == 403


def test_run_retrieve_other_user_is_404(api, fake_vm, user_with_type):
    from vm_manager.test_utils import create_user

    user, ct = user_with_type
    token = make_key(user)
    res = api(token).post(
        "/api/v1/runs/", {"command": "echo hi", "type": ct.pk}, format="json"
    )
    run_id = res.json()["id"]

    intruder = create_user("intruder2")
    itoken = make_key(intruder)
    poll = api(itoken).get(f"/api/v1/runs/{run_id}/")
    assert poll.status_code == 404


def test_worker_owns_only_async_and_preserves_final_result(monkeypatch, user_with_type):
    from platform_api import runs
    from platform_api.management.commands.run_worker import Command

    user, ct = user_with_type
    sync = Run.objects.create(user=user, command="sync")
    lost = Run.objects.create(
        user=user, command="lost", is_async=True, files=[{"data": "temporary"}]
    )
    done = Run.objects.create(user=user, command="done", is_async=True)

    def fail(run):
        if run.pk == done.pk:
            Run.objects.filter(pk=run.pk).update(status="succeeded")
        raise RuntimeError("worker error")

    monkeypatch.setattr(runs, "execute_run", fail)
    assert Command().run_once() == 2
    sync.refresh_from_db()
    lost.refresh_from_db()
    done.refresh_from_db()
    assert sync.status == "pending"
    assert lost.status == "failed" and lost.finished_at and lost.files == []
    assert done.status == "succeeded"


def test_worker_never_replays_abandoned_command(user_with_type):
    from django.utils import timezone
    from platform_api.management.commands.run_worker import Command

    user, ct = user_with_type
    old = Run.objects.create(
        user=user,
        command="old",
        status="running",
        started_at=timezone.now() - timezone.timedelta(hours=1),
    )
    active = Run.objects.create(
        user=user, command="active", status="running", started_at=timezone.now()
    )
    assert Command().run_once() == 0
    old.refresh_from_db()
    active.refresh_from_db()
    assert old.status == "failed" and old.finished_at
    assert active.status == "running"


def test_cleanup_timeout_preserves_output_and_retry_target(
    api, fake_vm, user_with_type, monkeypatch
):
    import requests
    from unittest.mock import Mock

    user, ct = user_with_type
    monkeypatch.setattr(fake_vm, "delete_vm", Mock(side_effect=requests.Timeout()))
    response = api(make_key(user)).post(
        "/api/v1/runs/", {"command": "echo hi", "type": ct.pk}, format="json"
    )
    assert response.status_code == 200
    run = Run.objects.get(pk=response.json()["id"])
    assert run.status == "succeeded" and run.stdout == "hi\n"
    assert run.container.delete_requested_at
    assert not Container.can_view_container(user, run.container)


@pytest.mark.django_db(transaction=True)
def test_two_workers_can_only_claim_once():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connection, connections
    from platform_api.management.commands.run_worker import Command
    from vm_manager.test_utils import create_user

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")
    run = Run.objects.create(user=create_user(), command="echo hi", is_async=True)
    barrier = Barrier(2)

    def claim():
        try:
            barrier.wait(5)
            row = Command()._claim_one()
            return row.pk if row else None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as workers:
        results = [workers.submit(claim) for _ in range(2)]
        assert {future.result() for future in results} == {run.pk, None}
    run.refresh_from_db()
    assert run.status == "running" and run.started_at


def test_worker_rechecks_quota_before_allocating(api, fake_vm, user_with_type):
    from platform_api.management.commands.run_worker import Command

    user, ct = user_with_type
    result = api(make_key(user)).post(
        "/api/v1/runs/",
        {"type": ct.pk, "async": True, "command": "echo hi"},
        format="json",
    )
    quota = user.quota
    quota.active = False
    quota.save(update_fields=["active"])
    assert Command().run_once() == 1
    run = Run.objects.get(pk=result.json()["id"])
    assert run.status == "failed" and run.error_code == "quota_exceeded"
    assert not Container.objects.filter(user=user).exists()


def test_ready_poll_stays_within_deadline_and_checks_vm_id(monkeypatch):
    from unittest.mock import Mock
    import requests
    from platform_api import runs

    service = Mock()
    service.get_vm.side_effect = [
        requests.Timeout(),
        {"id": "other", "state": "running"},
    ]
    monkeypatch.setattr(runs.orchestration, "get_service", lambda c: service)
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 2, 2, 3]
    monkeypatch.setattr(runs, "time", clock)
    assert not runs._wait_running(Mock(container_id="our-vm"), 3)
    assert [call.args[0] for call in clock.sleep.call_args_list] == [2, 1]
    assert service.get_vm.call_count == 2
