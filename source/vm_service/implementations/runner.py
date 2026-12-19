from __future__ import annotations

import logging
import os
import threading
import time
from typing import TYPE_CHECKING

import isolation
import settings
from models import VMRecord, VMState
from qemu_manager.boot import BootAttempt, terminate_child
from qemu_manager.process import check_disk_idle, read_pid, stop_process
from qemu_manager.vm import start_vm

if TYPE_CHECKING:
    from implementations import RedisStore


logger = logging.getLogger(__name__)


class Runner:
    # pyrefly: ignore  # unknown-name
    def __init__(self, store: "RedisStore", node_name: str) -> None:
        self.node_name = node_name
        self.store = store
        self._boots: dict[str, BootAttempt] = {}
        self._registry = threading.Lock()

    def workdir(self, vm_id: str) -> str:
        base = os.path.join(settings.VM_BASE_DIR, "vms")
        os.makedirs(base, exist_ok=True)
        if not vm_id or vm_id in (".", "..") or os.path.basename(vm_id) != vm_id:
            raise ValueError("Invalid VM id")
        wd = os.path.join(base, vm_id)
        if os.path.islink(wd):
            raise ValueError("Invalid VM directory")
        os.makedirs(wd, mode=0o700, exist_ok=True)
        return wd

    def _forget(self, vm_id: str, attempt: BootAttempt) -> None:
        with self._registry:
            if self._boots.get(vm_id) is attempt:
                del self._boots[vm_id]

    def start(self, vm: VMRecord) -> threading.Thread | None:
        """Coalesce retries while the same VM is still booting."""
        attempt = BootAttempt()
        with self._registry:
            if vm.id in self._boots:
                return None
            self._boots[vm.id] = attempt

        try:
            vm.booted_at = time.time()
            vm.ssh_ready_at = None
            vm.ssh_port = None
            self.store.set_status(vm, VMState.provisioning)
            thread = threading.Thread(
                target=self._boot, args=(vm, attempt), daemon=True, name=f"boot-{vm.id}"
            )
            thread.start()
            return thread
        except Exception:
            self._forget(vm.id, attempt)
            raise

    def _boot(self, vm: VMRecord, attempt: BootAttempt) -> None:
        child = None
        try:
            proc = start_vm(
                vm.workdir, vm.vcpus, vm.mem_mib, vm.disk_gib, attempt=attempt
            )
            with attempt.active():
                child = attempt.child
                vm.proc = proc
                vm.ssh_port = proc.port_ssh
                vm.ssh_user = settings.VM_SSH_USER
                vm.ssh_ready_at = time.time()
                self.store.set_status(vm, VMState.running)
        except Exception as exc:
            with attempt.lock:
                if not attempt.cancelled.is_set():
                    logger.exception("Boot failed for VM %s", vm.id)
                    self.store.set_status(vm, VMState.error, error_reason=str(exc))
        finally:
            self._forget(vm.id, attempt)
            if child is not None:
                # Only the parent can reap QEMU when the guest powers off or
                # another process stops it. Drain the pipe outside all locks.
                # A late exit must never write to a replacement VM's record.
                with child:
                    if child.stdout is not None:
                        while child.stdout.read(65536):
                            pass

    def _cancel_boot(self, vm_id: str) -> None:
        with self._registry:
            attempt = self._boots.get(vm_id)
        if attempt is not None:
            child = attempt.cancel()
            self._forget(vm_id, attempt)
            if child is not None:
                terminate_child(child)

    @staticmethod
    def _clean_up(vm: VMRecord):
        for name in isolation.VM_FILES:
            try:
                os.remove(os.path.join(vm.workdir, name))
            except FileNotFoundError:
                continue
        try:
            os.rmdir(vm.workdir)
        except FileNotFoundError:
            pass

    @staticmethod
    def _drop_ssh_state(vm_id: str) -> None:
        """Best-effort close of cached SSH connections/pools for a VM.

        Without this, a connection cached against a stopped VM stays
        ``transport.is_active()`` and would be reused for whatever VM later binds
        the same loopback port — making a port collision persist even after it is
        corrected. Lazy-imported to avoid an import cycle with ``implementations``.
        """
        from implementations import preview_pool, ssh_cache, ssh_pool

        for drop in (
            ssh_pool.drop_pool,
            preview_pool.drop_preview_pool,
            ssh_cache.clear_cache,
        ):
            try:
                drop(vm_id)
            except Exception:
                logger.warning(
                    "SSH cleanup failed for %s in %s",
                    vm_id,
                    drop.__name__,
                    exc_info=True,
                )

    def stop(
        self, vm: VMRecord, cleanup_disks: bool = False, clear_port: bool = True
    ) -> None:
        """Finish cleanup before the API permits a new boot of this VM."""
        try:
            self._cancel_boot(vm.id)
            expected = os.path.join(settings.VM_BASE_DIR, "vms", vm.id)
            if (
                vm.workdir != expected
                or os.path.basename(vm.id) != vm.id
                or vm.id in ("", ".", "..")
            ):
                raise ValueError("Invalid VM directory")
            isolation.validate_files(expected)
            pidfile = os.path.join(expected, "qemu.pid")
            pid = read_pid(pidfile)
            if pid is not None:
                stop_process(pid, pidfile)
            elif vm.proc and vm.proc.proc is not None:
                terminate_child(vm.proc.proc)

            check_disk_idle(expected)
            self._drop_ssh_state(vm.id)
            if clear_port:
                vm.ssh_port = None
            if cleanup_disks:
                self._clean_up(vm)
            else:
                try:
                    os.remove(pidfile)
                except FileNotFoundError:
                    pass
            self.store.set_status(vm, VMState.stopped)
        except Exception as exc:
            logger.exception("Shutdown failed for VM %s", vm.id)
            self.store.set_status(vm, VMState.error, error_reason=str(exc))
