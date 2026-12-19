import logging
import os
import platform
import re
import subprocess
from typing import TypedDict

import psutil

import isolation
import settings
from models import VMProc

from .boot import BootAttempt, terminate_child
from .ports import pick_free_port, release_port
from .process import check_disk_idle, pid_alive, read_pid, stop_process
from .qemu_args import vm_qemu_arm64_args, vm_qemu_x86_args
from .seed import make_overlay, make_seed_iso
from .ssh_ready import wait_ssh

logger = logging.getLogger(__name__)

# Extracts the forwarded SSH port from a QEMU "-netdev user,...,hostfwd=tcp:IP:PORT-:22" arg.
_HOSTFWD_PORT_RE = re.compile(r"hostfwd=tcp:[^:]*:(\d+)-:22(?:,| |$)")


def _ensure_paths_for_vm(run_uid: int, run_gid: int, workdir: str, files: list[str]):
    os.chmod(workdir, 0o700)
    os.chown(workdir, run_uid, run_gid)
    for path in files:
        if os.path.exists(path):
            with open(
                path,
                "rb",
                opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW),
            ) as f:
                os.fchmod(f.fileno(), 0o600)
                os.fchown(f.fileno(), run_uid, run_gid)


def _remove_pidfile(pidfile: str) -> None:
    try:
        os.remove(pidfile)
    except FileNotFoundError:
        pass


def _port_from_cmdline(pid: int) -> int | None:
    """An unreadable command line must not trigger a destructive relaunch."""
    try:
        cmdline = " ".join(psutil.Process(pid).cmdline())
    except psutil.NoSuchProcess:
        return None
    if not cmdline:
        raise RuntimeError("Cannot read QEMU command line")
    m = _HOSTFWD_PORT_RE.search(cmdline)
    return int(m.group(1)) if m else None


def _adopt_running_vm(
    pid: int,
    workdir: str,
    overlay: str,
    console_log: str,
    pidfile: str,
    user: str,
    attempt: BootAttempt,
) -> VMProc | None:
    """
    A QEMU is already running for this VM (it holds the pidfile lock — e.g. it
    survived a vm_service restart as an orphan). Launching a second QEMU here
    would fail with "cannot create PID file: Resource temporarily unavailable"
    and the VM would be retried forever. Instead, recover the live process's SSH
    port and adopt it if reachable. Returns a VMProc on success, or None if the
    process is unusable (the caller then kills it and starts fresh).
    """
    port = _port_from_cmdline(pid)
    if not port:
        return None
    logger.info("Adopting QEMU pid=%d on port %d", pid, port)
    probe_timeout = min(int(settings.VM_TIMEOUT_BOOT_S or "100"), 30)
    try:
        ok = wait_ssh(
            port=port,
            timeout=probe_timeout,
            user=user,
            is_vm_alive=lambda: not attempt.cancelled.is_set() and pid_alive(pid),
            pidfile=pidfile,
        )
    except TimeoutError:
        # A transient SSH outage is not permission to destroy a live guest.
        if pid_alive(pid):
            raise
        return None
    if not ok:
        if pid_alive(pid):
            raise RuntimeError("Existing QEMU is not ready for SSH")
        return None
    return VMProc(
        workdir=workdir,
        overlay=overlay,
        seed_iso="",
        port_ssh=port,
        proc=None,
        console_log=console_log,
        pidfile=pidfile,
    )


class _Credentials(TypedDict, total=False):
    user: int
    group: int
    extra_groups: list[int]


def _launch(workdir: str, vcpus: int, mem_mib: int, disk_gib: int, port: int) -> VMProc:
    """Prepare this attempt's disk and start its unprivileged process."""
    overlay = os.path.join(workdir, "disk.qcow2")
    seed_iso = os.path.join(workdir, "seed.iso")
    console_log = os.path.join(workdir, "console.log")
    pidfile = os.path.join(workdir, "qemu.pid")
    vm_base_image: str = settings.VM_BASE_IMAGE or ""
    vm_ssh_user: str = settings.VM_SSH_USER or ""
    vm_ssh_privkey: str = settings.VM_SSH_PRIVKEY or ""

    use_cloud_init = bool(getattr(settings, "VM_USE_CLOUD_INIT", True))

    make_overlay(vm_base_image, overlay, disk_gib=disk_gib)
    if use_cloud_init:
        make_seed_iso(
            seed_iso,
            vm_ssh_user,
            vm_ssh_privkey + ".pub",
            os.path.basename(workdir),
        )
    else:
        # Pre-baked golden image already contains the user, SSH key and sshd
        # config; no cloud-init seed is attached (see scripts/build-golden.sh).
        seed_iso = ""

    run_uid, run_gid = settings.VM_RUN_AS_UID, settings.VM_RUN_AS_GID
    if settings.VM_PRIVATE_UIDS:
        run_uid = run_gid = isolation.reserve_uid(workdir)
    if os.geteuid() == 0 and not (run_uid and run_gid):
        raise RuntimeError("Refusing to launch QEMU as root")
    credentials: _Credentials = {}

    if run_uid is not None and run_gid is not None:
        credentials = _Credentials(
            user=run_uid, group=run_gid, extra_groups=isolation.kvm_groups()
        )
        managed = [overlay, console_log] + ([seed_iso] if seed_iso else [])
        _ensure_paths_for_vm(run_uid, run_gid, workdir, files=managed)

    build_args = (
        vm_qemu_arm64_args
        if platform.machine() in ("aarch64", "arm64")
        else vm_qemu_x86_args
    )
    args = build_args(
        vcpus=vcpus,
        mem_mib=mem_mib,
        console_log=console_log,
        port=port,
        overlay=overlay,
        seed_iso=seed_iso,
        pidfile=pidfile,
    )
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        umask=0o077,
        env=isolation.child_env(),
        **credentials,
    )
    return VMProc(
        workdir=workdir,
        overlay=overlay,
        seed_iso=seed_iso,
        port_ssh=port,
        proc=proc,
        console_log=console_log,
        pidfile=pidfile,
    )


def _log_failure(vm: VMProc) -> None:
    if vm.console_log:
        try:
            tail = subprocess.run(
                ["tail", "-n", "120", vm.console_log],
                capture_output=True,
                text=True,
                check=True,
            )
            logger.debug("Guest console tail: %s", tail.stdout)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            logger.debug("Console unavailable", exc_info=True)
    if vm.proc is not None and vm.proc.stdout is not None:
        logger.warning(
            "QEMU exited: %s", vm.proc.stdout.read().decode(errors="replace")
        )


def start_vm(
    workdir: str,
    vcpus: int,
    mem_mib: int,
    disk_gib: int,
    *,
    attempt: BootAttempt | None = None,
) -> VMProc:
    """Start or adopt QEMU. Stop can cancel either SSH wait without touching a later boot."""
    attempt = attempt or BootAttempt()
    pidfile = os.path.join(workdir, "qemu.pid")
    with attempt.active():
        isolation.check_policy()
        isolation.validate_files(workdir)
        os.makedirs(workdir, mode=0o700, exist_ok=True)
        existing_pid = read_pid(pidfile)
        if existing_pid and not pid_alive(existing_pid):
            _remove_pidfile(pidfile)
            existing_pid = None
        if existing_pid and not isolation.matches_vm(existing_pid, pidfile):
            raise RuntimeError("Cannot confirm ownership of the QEMU process")

    if existing_pid and pid_alive(existing_pid):
        adopted = _adopt_running_vm(
            existing_pid,
            workdir,
            os.path.join(workdir, "disk.qcow2"),
            os.path.join(workdir, "console.log"),
            pidfile,
            settings.VM_SSH_USER or "",
            attempt,
        )
        if adopted is not None:
            return adopted
        with attempt.active():
            stop_process(existing_pid, pidfile)
            _remove_pidfile(pidfile)

    port = pick_free_port()
    try:
        with attempt.active():
            check_disk_idle(workdir)
            vm = _launch(workdir, vcpus, mem_mib, disk_gib, port)
            proc = vm.proc
            assert proc is not None
            attempt.child = proc
        try:
            if not wait_ssh(
                port=port,
                timeout=int(settings.VM_TIMEOUT_BOOT_S or "100"),
                user=settings.VM_SSH_USER or "",
                is_vm_alive=lambda: not attempt.cancelled.is_set()
                and proc.poll() is None,
                pidfile=pidfile,
            ):
                raise TimeoutError("SSH not ready (returned False early)")
        except Exception:
            with attempt.active():
                terminate_child(proc)
                _log_failure(vm)
            raise
    finally:
        release_port(port)
    return vm
