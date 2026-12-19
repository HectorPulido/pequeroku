import os
import time
from unittest.mock import Mock

import pytest

import models
import settings
from implementations.runner import Runner


def wait_until(predicate, timeout=2.0, interval=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(interval)
    return False


@pytest.fixture
def base_env(tmp_path, monkeypatch):
    base_dir = tmp_path / "vm_data"
    os.makedirs(base_dir, exist_ok=True)
    monkeypatch.setattr(settings, "VM_BASE_DIR", str(base_dir), raising=False)
    monkeypatch.setattr(settings, "VM_SSH_USER", "testuser", raising=False)
    return str(base_dir)


@pytest.fixture
def store_and_runner(base_env, memory_store):
    store = memory_store
    runner = Runner(store, node_name="test-node")
    return store, runner


def _make_vm(runner: Runner, vm_id: str = "vm-1") -> models.VMRecord:
    wd = runner.workdir(vm_id)
    return models.VMRecord(
        id=vm_id,
        state=models.VMState.provisioning,
        workdir=wd,
        vcpus=2,
        mem_mib=512,
        disk_gib=10,
    )


def test_workdir_creates_directory(store_and_runner, base_env):
    store, runner = store_and_runner
    vm_id = "workdir-test"
    wd = runner.workdir(vm_id)
    assert wd.startswith(base_env)
    assert os.path.isdir(wd)


def test_start_success_sets_running_and_ports(monkeypatch, store_and_runner):
    store, runner = store_and_runner

    def fake_start_vm(workdir, vcpus, mem_mib, disk_gib, *, attempt):
        return models.VMProc(
            workdir=workdir,
            overlay=os.path.join(workdir, "disk.qcow2"),
            seed_iso=os.path.join(workdir, "seed.iso"),
            port_ssh=2222,
            console_log=os.path.join(workdir, "console.log"),
            pidfile=os.path.join(workdir, "qemu.pid"),
        )

    # speed up and avoid real waiting; start_vm already waits for SSH internally.
    monkeypatch.setattr("implementations.runner.start_vm", fake_start_vm)

    vm = _make_vm(runner, "vm-start-ok")
    store.put(vm)
    t0 = time.time()
    runner.start(vm)

    assert wait_until(lambda: vm.state == models.VMState.running, timeout=2.0)
    assert vm.ssh_port == 2222
    assert vm.ssh_user == "testuser"
    assert vm.proc is not None and vm.proc.port_ssh == 2222
    assert vm.booted_at >= t0
    assert vm.ssh_ready_at is not None and vm.ssh_ready_at >= vm.booted_at
    assert store.get(vm.id).ssh_ready_at == vm.ssh_ready_at


def test_start_failure_sets_error(monkeypatch, store_and_runner):
    store, runner = store_and_runner

    def fake_start_vm_fail(workdir, vcpus, mem_mib, disk_gib, *, attempt):
        raise RuntimeError("boom-start")

    monkeypatch.setattr("implementations.runner.start_vm", fake_start_vm_fail)

    vm = _make_vm(runner, "vm-start-fail")
    vm.ssh_ready_at = time.time() - 10
    store.put(vm)
    runner.start(vm)

    assert wait_until(lambda: vm.state == models.VMState.error, timeout=2.0)
    assert "boom-start" in (vm.error_reason or "")
    assert store.get(vm.id).ssh_ready_at is None


def test_stop_with_pidfile_kills_and_removes_pidfile(
    monkeypatch, store_and_runner, base_env
):
    store, runner = store_and_runner
    vm = _make_vm(runner, "vm-stop-pid")
    store.put(vm)

    # Prepare VM as running with proc and pidfile
    pidfile_path = os.path.join(base_env, "vms", vm.id, "qemu.pid")
    os.makedirs(os.path.dirname(pidfile_path), exist_ok=True)
    with open(pidfile_path, "w", encoding="utf-8") as f:
        f.write("12345")

    vm.proc = models.VMProc(
        workdir=vm.workdir,
        overlay=os.path.join(vm.workdir, "disk.qcow2"),
        seed_iso=os.path.join(vm.workdir, "seed.iso"),
        port_ssh=2222,
        console_log=os.path.join(vm.workdir, "console.log"),
        pidfile=pidfile_path,
    )
    vm.state = models.VMState.running

    calls = []

    def fake_killpg(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr("isolation.matches_vm", lambda pid, path: True)
    from unittest.mock import Mock

    process = Mock()
    monkeypatch.setattr("qemu_manager.process.psutil.Process", lambda pid: process)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    runner.stop(vm, cleanup_disks=False)

    assert wait_until(lambda: vm.state == models.VMState.stopped, timeout=2.0)
    # Should have tried to kill the pid via os.killpg at least once
    assert any(pid == 12345 for pid, _ in calls)
    # pidfile should be removed
    assert not os.path.exists(pidfile_path)


def test_stop_without_pidfile_uses_popen(monkeypatch, store_and_runner, base_env):
    store, runner = store_and_runner
    vm = _make_vm(runner, "vm-stop-popen")
    store.put(vm)

    fp = Mock()
    fp.poll.return_value = None
    vm.proc = models.VMProc(
        workdir=vm.workdir,
        overlay=os.path.join(vm.workdir, "disk.qcow2"),
        seed_iso=os.path.join(vm.workdir, "seed.iso"),
        port_ssh=2222,
        proc=fp,
        console_log=os.path.join(vm.workdir, "console.log"),
        pidfile=os.path.join(vm.workdir, "qemu.pid"),
    )
    vm.state = models.VMState.running

    # Ensure pidfile path that _try_to_get_pid will check does not exist (no pid)
    pidfile_check = os.path.join(base_env, "vms", vm.id, "qemu.pid")
    if os.path.exists(pidfile_check):
        os.remove(pidfile_check)

    runner.stop(vm, cleanup_disks=False)

    assert wait_until(lambda: vm.state == models.VMState.stopped, timeout=2.0)
    fp.terminate.assert_called_once()
    # kill shouldn't be necessary if wait returns promptly
    fp.kill.assert_not_called()


def test_stop_with_cleanup_removes_vm_files(monkeypatch, store_and_runner, base_env):
    store, runner = store_and_runner
    vm = _make_vm(runner, "vm-cleanup")
    store.put(vm)

    # Create files that _clean_up will remove
    target_files = [
        os.path.join(vm.workdir, "disk.qcow2"),
        os.path.join(vm.workdir, "seed.iso"),
        os.path.join(vm.workdir, "console.log"),
        os.path.join(vm.workdir, "qemu.pid"),
        os.path.join(vm.workdir, "user-data"),
        os.path.join(vm.workdir, "meta-data"),
        os.path.join(vm.workdir, "seed.iso.spec"),
    ]
    for p in target_files:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x")

    vm.proc = models.VMProc(
        workdir=vm.workdir,
        overlay=target_files[0],
        seed_iso=target_files[1],
        port_ssh=2222,
        console_log=target_files[2],
        pidfile=target_files[3],
    )
    vm.state = models.VMState.running

    vm.proc.proc = Mock()
    vm.proc.proc.poll.return_value = None
    os.remove(target_files[3])

    runner.stop(vm, cleanup_disks=True)

    assert wait_until(lambda: vm.state == models.VMState.stopped, timeout=2.0)
    # All target files should be gone
    for p in target_files:
        assert not os.path.exists(p)


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_late_boot_cannot_overwrite_replacement(store_and_runner, monkeypatch, outcome):
    from threading import Event
    from types import SimpleNamespace

    store, runner = store_and_runner
    first = _make_vm(runner)
    entered, resume = Event(), Event()

    def launch(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert resume.wait(3)
            if outcome == "failure":
                raise RuntimeError("obsolete boot")
            return SimpleNamespace(port_ssh=2200)
        return SimpleNamespace(port_ssh=2201)

    monkeypatch.setattr("implementations.runner.start_vm", launch)
    old = runner.start(first)
    try:
        assert entered.wait(2)
        assert runner.start(_make_vm(runner)) is None
        runner.stop(_make_vm(runner))
        replacement = runner.start(_make_vm(runner))
        replacement.join(2)
    finally:
        resume.set()
    old.join(2)
    assert not old.is_alive()
    current = store.get(first.id)
    assert current.state == models.VMState.running
    assert current.ssh_port == 2201


def test_disk_failure_can_be_retried(store_and_runner, monkeypatch):
    store, runner = store_and_runner
    vm = _make_vm(runner)
    disk = os.path.join(vm.workdir, "disk.qcow2")
    with open(disk, "wb") as f:
        f.write(b"data")
    with monkeypatch.context() as m:

        def fail(_):
            raise PermissionError("simulated")

        m.setattr(os, "remove", fail)
        runner.stop(vm, cleanup_disks=True)
    assert store.get(vm.id).state == models.VMState.error
    assert os.path.exists(disk)
    runner.stop(vm, cleanup_disks=True)
    assert not os.path.exists(vm.workdir)
    assert store.get(vm.id).state == models.VMState.stopped


@pytest.mark.parametrize("owned", [True, False])
def test_uncertain_shutdown_preserves_disk(store_and_runner, monkeypatch, owned):
    from pathlib import Path
    from unittest.mock import Mock

    store, runner = store_and_runner
    vm = _make_vm(runner)
    wd = Path(vm.workdir)
    (wd / "qemu.pid").write_text("134")
    (wd / "disk.qcow2").write_bytes(b"data")
    proc = Mock()
    monkeypatch.setattr("qemu_manager.process.psutil.Process", lambda pid: proc)
    monkeypatch.setattr("isolation.matches_vm", lambda *a: owned)
    kill = Mock(side_effect=PermissionError("refused"))
    monkeypatch.setattr(os, "killpg", kill)
    runner.stop(vm, cleanup_disks=True)
    assert store.get(vm.id).state == models.VMState.error
    assert (wd / "disk.qcow2").read_bytes() == b"data"
    assert (wd / "qemu.pid").exists()
    assert kill.call_count == int(owned)


def test_locked_disk_without_pidfile_is_preserved(store_and_runner):
    import subprocess
    import sys
    from pathlib import Path

    store, runner = store_and_runner
    vm = _make_vm(runner)
    disk = Path(vm.workdir) / "disk.qcow2"
    disk.write_bytes(b"data")
    # POSIX record locks are process-wide. Hold one in a separate process.
    holder = """
import fcntl, sys
with open(sys.argv[1], 'r+b') as disk:
    fcntl.lockf(disk, fcntl.LOCK_EX)
    print("ready", flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-c", holder, str(disk)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None
        assert child.stdout.readline() == b"ready\n"
        runner.stop(vm, cleanup_disks=True)
        assert store.get(vm.id).state == models.VMState.error
        assert disk.read_bytes() == b"data"
    runner.stop(vm, cleanup_disks=True)
    assert not disk.exists()


def test_parent_reaps_guest_after_external_shutdown(monkeypatch, store_and_runner):
    import signal
    import subprocess
    import sys
    from types import SimpleNamespace

    store, runner = store_and_runner
    vm = _make_vm(runner, "vm-self-exit")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
    )

    def launch(*args, attempt):
        attempt.child = child
        return SimpleNamespace(port_ssh=2233)

    monkeypatch.setattr("implementations.runner.start_vm", launch)
    try:
        worker = runner.start(vm)
        assert wait_until(lambda: vm.state == models.VMState.running)
        os.kill(child.pid, signal.SIGTERM)
        worker.join(3)
        assert not worker.is_alive()
        # poll() or wait() here would mask the zombie regression.
        assert child.returncode == -signal.SIGTERM
        assert child.stdout is not None and child.stdout.closed
    finally:
        child.kill()
        child.wait()
