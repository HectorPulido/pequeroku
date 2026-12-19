import signal
import subprocess
from unittest.mock import MagicMock, Mock, call

import psutil
import pytest

from qemu_manager import boot, process, ssh_ready, vm


@pytest.mark.parametrize("outcome", ["exited", "changed", "timeout"])
def test_shutdown_rechecks_owner_and_confirms_exit(monkeypatch, outcome):
    proc = Mock()
    proc.wait.side_effect = [
        psutil.TimeoutExpired(5),
        psutil.TimeoutExpired(5) if outcome == "timeout" else None,
    ]
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    monkeypatch.setattr(
        process.isolation, "matches_vm", Mock(side_effect=[True, outcome != "changed"])
    )
    kill = Mock()
    monkeypatch.setattr(process.os, "killpg", kill)
    if outcome == "exited":
        process.stop_process(200, "test.pid")
    else:
        error: type[Exception] = (
            RuntimeError if outcome == "changed" else psutil.TimeoutExpired
        )
        with pytest.raises(error):
            process.stop_process(200, "test.pid")
    expected = [call(200, signal.SIGTERM)]
    if outcome != "changed":
        expected.append(call(200, signal.SIGKILL))
    assert kill.call_args_list == expected


def test_terminate_child_waits_after_escalation():
    child = Mock()
    child.poll.return_value = None
    child.wait.side_effect = [subprocess.TimeoutExpired("qemu", 5), 0]
    boot.terminate_child(child)
    assert child.method_calls == [
        call.poll(),
        call.terminate(),
        call.wait(timeout=5),
        call.kill(),
        call.wait(timeout=5),
    ]


@pytest.mark.parametrize("outcome", ["unreadable", "timeout", "not-ready"])
def test_transient_adoption_failure_does_not_replace_live_guest(
    monkeypatch, tmp_path, outcome
):
    (tmp_path / "qemu.pid").write_text("234")
    monkeypatch.setattr(vm.isolation, "check_policy", Mock())
    monkeypatch.setattr(vm.isolation, "matches_vm", lambda pid, path: True)
    monkeypatch.setattr(vm, "pid_alive", lambda pid: True)
    proc = Mock()
    if outcome == "unreadable":
        proc.cmdline.side_effect = psutil.AccessDenied()
    else:
        proc.cmdline.return_value = [
            "qemu",
            "-netdev",
            "user,hostfwd=tcp:127.0.0.1:1111-:80,hostfwd=tcp:127.0.0.1:2222-:22",
        ]
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    wait = Mock(
        side_effect=TimeoutError() if outcome == "timeout" else None, return_value=False
    )
    monkeypatch.setattr(vm, "wait_ssh", wait)
    stop, launch = Mock(), Mock()
    monkeypatch.setattr(vm, "stop_process", stop)
    monkeypatch.setattr(vm, "_launch", launch)
    errors: dict[str, type[Exception]] = {
        "unreadable": psutil.AccessDenied,
        "timeout": TimeoutError,
        "not-ready": RuntimeError,
    }
    with pytest.raises(errors[outcome]):
        vm.start_vm(str(tmp_path), 1, 512, 5)
    if outcome != "unreadable":
        assert wait.call_args.kwargs["port"] == 2222
    stop.assert_not_called()
    launch.assert_not_called()
    assert (tmp_path / "qemu.pid").read_text() == "234"


def test_ssh_wait_checks_identity_after_transient_failure(monkeypatch):
    sock = MagicMock()
    open_socket = Mock(side_effect=[ConnectionRefusedError(), sock])
    verify = Mock()
    monkeypatch.setattr(ssh_ready.socket, "create_connection", open_socket)
    monkeypatch.setattr(ssh_ready.paramiko, "SSHClient", MagicMock())
    monkeypatch.setattr(ssh_ready, "verify_ssh_peer", verify)
    monkeypatch.setattr(ssh_ready, "load_pkey", Mock())
    monkeypatch.setattr(ssh_ready.time, "sleep", Mock())
    assert ssh_ready.wait_ssh(2222, 10, "root", "test.pid", lambda: True)
    verify.assert_called_once_with(sock.__enter__.return_value, "test.pid")
    assert not ssh_ready.wait_ssh(2222, 10, "root", "test.pid", lambda: False)
    with pytest.raises(TimeoutError):
        ssh_ready.wait_ssh(2222, 0, "root", "test.pid")
    assert open_socket.call_count == 2
