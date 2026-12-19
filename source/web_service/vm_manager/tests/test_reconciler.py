# Add tests for reconciler: batch reconciliation transitions, audit logs, dry-run behavior, and command handle flows
import io
import pytest
from django.core.management import call_command

from internal_config.models import AuditLog
from vm_manager.management.commands.reconcile_containers import Reconciler
from vm_manager.test_utils import (
    create_user,
    create_node,
    create_container,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def observed_statuses(monkeypatch):
    monkeypatch.setattr(
        Reconciler,
        "_observations",
        lambda self, objs, **kw: {c.container_id: c.status for c in objs},
    )


class FakeClient:
    def __init__(self):
        self.actions = []

    def action_vm(self, vm_id, action):
        # action is a VMAction instance, we only care about action.action
        act = getattr(action, "action", None)
        self.actions.append((vm_id, act))
        return {"ok": True}


class ErrorClient:
    def action_vm(self, vm_id, action):
        raise RuntimeError("boom")


def _make_two_containers_for_transitions():
    user = create_user(username="recon_user")
    node = create_node()
    # c1 should be started: desired running, currently stopped
    c1 = create_container(user=user, node=node, container_id="vm-1")
    c1.desired_state = "running"
    c1.status = "stopped"
    c1.save()

    # c2 should be stopped: desired stopped, currently running
    c2 = create_container(user=user, node=node, container_id="vm-2")
    c2.desired_state = "stopped"
    c2.status = "running"
    c2.save()

    return c1, c2


def test_reconcile_batch_transitions_and_audits(monkeypatch, observed_statuses):
    c1, c2 = _make_two_containers_for_transitions()

    client = FakeClient()

    # Avoid external sync and vm-client instantiation
    monkeypatch.setattr(Reconciler, "_service_for", lambda self, c: client)

    r = Reconciler(stdout=io.StringIO(), stderr=io.StringIO())
    actions, updated = r.reconcile_batch([c1, c2])

    assert actions == 2
    assert updated == 2

    # In-memory state transitions should be applied
    assert c1.status == "provisioning"
    assert c2.status == "stopped"

    # DB should be updated as well (bulk_update at the end)
    c1.refresh_from_db()
    c2.refresh_from_db()
    assert c1.status == "provisioning"
    assert c2.status == "stopped"

    # Audits for both actions
    on_log = AuditLog.objects.filter(action="container.power_on").first()
    off_log = AuditLog.objects.filter(action="container.power_off").first()
    assert on_log is not None
    assert off_log is not None
    assert on_log.success is True
    assert off_log.success is True


def test_reconcile_batch_handles_action_error_audits_error(
    monkeypatch, observed_statuses
):
    user = create_user(username="recon_err_user")
    node = create_node()
    c = create_container(user=user, node=node, container_id="vm-err")
    c.desired_state = "running"
    c.status = "stopped"
    c.save()

    # No external sync
    # Client that raises on action
    monkeypatch.setattr(Reconciler, "_service_for", lambda self, c: ErrorClient())

    r = Reconciler(stdout=io.StringIO(), stderr=io.StringIO())
    actions, updated = r.reconcile_batch([c])

    assert actions == 0
    assert updated == 0

    log = AuditLog.objects.filter(action="container.real_status").first()
    assert log is not None
    assert log.success is False
    assert isinstance(log.metadata, dict)
    assert log.metadata.get("container_id") == "vm-err"
    assert log.metadata.get("desired") == "running"
    assert log.metadata.get("status") == "stopped"


def test_command_dry_run_counts_actions_without_updates(
    monkeypatch, capsys, observed_statuses
):
    c1, c2 = _make_two_containers_for_transitions()

    # Run management command with dry-run
    call_command("reconcile_containers", "--dry-run")

    out = capsys.readouterr().out
    assert "[reconciler]" in out
    assert "actions=2" in out
    assert "local_updates=0" in out

    # Ensure DB statuses remain unchanged (no updates in dry run)
    c1.refresh_from_db()
    c2.refresh_from_db()
    assert c1.status == "stopped"
    assert c2.status == "running"


@pytest.mark.django_db(transaction=True)
def test_loop_mode_runs_pass_then_sleeps(monkeypatch, observed_statuses):
    user = create_user(username="recon_loop_user")
    node = create_node()
    c = create_container(user=user, node=node, container_id="vm-loop")
    c.desired_state = "running"
    c.status = "stopped"
    c.save()

    client = FakeClient()
    monkeypatch.setattr(Reconciler, "_service_for", lambda self, c: client)

    import vm_manager.management.commands.reconcile_containers as cmd_mod

    class _StopLoop(Exception):
        pass

    # Break out of the otherwise-infinite loop on the first sleep.
    def _fake_sleep(_seconds):
        raise _StopLoop()

    monkeypatch.setattr(cmd_mod.time, "sleep", _fake_sleep)

    with pytest.raises(_StopLoop):
        call_command("reconcile_containers", "--loop", "--interval", "1")

    # The pass before the (intercepted) sleep must have started the VM.
    assert client.actions == [("vm-loop", "start")]
    c.refresh_from_db()
    assert c.status == "provisioning"


def test_loop_mode_survives_a_failing_pass(monkeypatch):
    import vm_manager.management.commands.reconcile_containers as cmd_mod

    class _StopLoop(Exception):
        pass

    # First pass blows up; the loop must log it and reach the sleep (i.e. not die).
    def _boom(self):
        raise RuntimeError("kaboom")

    def _fake_sleep(_seconds):
        raise _StopLoop()

    monkeypatch.setattr(Reconciler, "reconcile_once", _boom)
    monkeypatch.setattr(cmd_mod.time, "sleep", _fake_sleep)

    with pytest.raises(_StopLoop):
        call_command("reconcile_containers", "--loop", "--interval", "1")


def test_command_with_container_ids_executes_only_one(
    monkeypatch, capsys, observed_statuses
):
    user = create_user(username="recon_one_user")
    node = create_node()
    c = create_container(user=user, node=node, container_id="vm-one")
    c.desired_state = "running"
    c.status = "stopped"
    c.save()

    client = FakeClient()
    monkeypatch.setattr(Reconciler, "_service_for", lambda self, obj: client)

    call_command("reconcile_containers", "--container-ids", str(c.pk))

    out = capsys.readouterr().out
    # Should mention container mode, and one action/update
    assert "container_ids=" in out
    assert "actions=1" in out
    assert "local_updates=1" in out

    # Audit recorded
    log = AuditLog.objects.filter(action="container.power_on").first()
    assert log is not None
    assert log.success is True

    # Status should have been updated in DB
    c.refresh_from_db()
    assert c.status == "provisioning"


def test_command_with_multiple_container_ids_does_not_crash(
    monkeypatch, capsys, observed_statuses
):
    """Regression: passing several ids used to hit get(pk__in=[...]) ->
    MultipleObjectsReturned. It must now reconcile all of them."""
    user = create_user(username="recon_multi_user")
    node = create_node()
    c1 = create_container(user=user, node=node, container_id="vm-m1")
    c2 = create_container(user=user, node=node, container_id="vm-m2")
    for c in (c1, c2):
        c.desired_state = "running"
        c.status = "stopped"
        c.save()

    client = FakeClient()
    monkeypatch.setattr(Reconciler, "_service_for", lambda self, obj: client)

    call_command("reconcile_containers", "--container-ids", f"{c1.pk},{c2.pk}")

    out = capsys.readouterr().out
    assert "container_ids=" in out
    assert "actions=2" in out


def test_partial_observation_requires_confirmation_and_fresh_intent(monkeypatch):
    import requests
    from unittest.mock import Mock
    from vm_manager.models import Container

    node = create_node()
    rows = [
        create_container(
            node=node,
            user=create_user(f"obs{i}"),
            container_id=str(i),
            status="stopped",
        )
        for i in range(5)
    ]
    client = Mock()
    rec = Reconciler(None, None)
    monkeypatch.setattr(rec, "_get_service_by_node", lambda n: client)
    monkeypatch.setattr(rec, "_service_for", lambda c: client)
    client.get_vms.side_effect = requests.Timeout()
    assert rec.reconcile_batch(rows) == (0, 0)
    client.get_vms.side_effect = None
    client.get_vms.return_value = {
        "data": [
            {"id": "0", "state": "running"},
            {"id": "1", "state": "stopped"},
            {"id": "2", "state": "bogus"},
        ]
    }
    response = requests.Response()
    response.status_code = 404
    client.get_vm.side_effect = [
        requests.HTTPError(response=response),
        requests.Timeout(),
    ]
    client.action_vm.return_value = {"id": "3", "state": "provisioning"}
    client.ensure_vm.return_value = {"state": "stopped", "id": "3"}
    Container.objects.filter(pk=rows[1].pk).update(desired_state="stopped")
    assert rec.reconcile_batch(rows) == (1, 1)
    assert client.action_vm.call_args.args[0] == "3"
    assert client.ensure_vm.call_count == 1
    assert list(
        Container.objects.filter(node=node)
        .order_by("pk")
        .values_list("status", flat=True)
    ) == ["running", "stopped", "stopped", "provisioning", "stopped"]


def test_malformed_inventory_does_not_trigger_recovery():
    from unittest.mock import Mock
    from vm_manager.observations import read_batch

    svc = Mock()
    svc.get_vms.return_value = {"error": "unavailable"}
    assert read_batch(svc, ["vm-1"], confirm_missing=True) == {}
    svc.get_vm.assert_not_called()


def test_dry_run_does_not_write_health_or_status(monkeypatch):
    from unittest.mock import Mock
    from vm_manager.vm_client import VMServiceClient

    c = create_container(status="stopped")
    previous = c.node.heartbeat_at

    def fetch(self, keys):
        self.set_healthy(True)
        return [{"id": c.container_id, "state": "running"}]

    monkeypatch.setattr(VMServiceClient, "get_vms", fetch)
    action = Mock()
    monkeypatch.setattr(VMServiceClient, "action_vm", action)
    call_command("reconcile_containers", "--dry-run")
    c.refresh_from_db()
    assert c.status == "stopped" and c.node.heartbeat_at == previous
    action.assert_not_called()
