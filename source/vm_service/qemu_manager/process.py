"""Identify a guest process and confirm exit before releasing its disk."""

import fcntl
import os
import signal
from pathlib import Path

import psutil

import isolation


def read_pid(pidfile: str) -> int | None:
    try:
        value = Path(pidfile).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    pid = int(value)
    if pid <= 1:
        raise ValueError("Invalid QEMU PID")
    return pid


def pid_alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def stop_process(pid: int, pidfile: str) -> None:
    """Recheck ownership before escalation. Never continue cleanup on an uncertain exit."""
    try:
        process = psutil.Process(pid)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return
            if not isolation.matches_vm(pid, pidfile):
                raise RuntimeError("Cannot confirm ownership of the QEMU process")
            os.killpg(pid, sig)
            try:
                process.wait(timeout=5)
                return
            except psutil.TimeoutExpired:
                if sig == signal.SIGKILL:
                    raise
    except (psutil.NoSuchProcess, ProcessLookupError):
        return


class DiskInUse(RuntimeError):
    pass


def check_disk_idle(workdir: str) -> None:
    """Probe QEMU's POSIX image locks even if its pidfile disappeared.

    The caller serializes lifecycle operations until copy or removal completes.
    Never wait on a live guest or silently accept an unsupported lock operation.
    """
    try:
        disk = open(
            Path(workdir) / "disk.qcow2",
            "r+b",
            opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW),
        )
    except FileNotFoundError:
        return
    with disk:
        try:
            fcntl.lockf(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise DiskInUse("VM disk is still in use") from exc
