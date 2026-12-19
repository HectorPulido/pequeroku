"""Bounded per-VM SSH connections. File operations and previews own distinct pools."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

import paramiko

from models import VMRecord
from .ssh_cache import _connect, assert_vm_identity

logger = logging.getLogger(__name__)


@dataclass
class _Connection:
    cli: paramiko.SSHClient
    sftp: paramiko.SFTPClient | None = None

    def alive(self) -> bool:
        try:
            transport = self.cli.get_transport()
            return transport is not None and transport.is_active()
        except Exception:
            return False

    def close(self) -> None:
        for resource in (self.sftp, self.cli):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    logger.debug("Failed to close SSH resource", exc_info=True)


@dataclass
class _Group:
    slots: threading.BoundedSemaphore
    idle: list[_Connection] = field(default_factory=list)


class SSHPool:
    """Each group lives for one VM session. Drop invalidates outstanding loans too."""

    def __init__(self, size: int, *, with_sftp: bool):
        self._size = size
        self._with_sftp = with_sftp
        self._groups: dict[str, _Group] = {}
        self._guard = threading.Lock()

    def _open(self, vm: VMRecord) -> _Connection:
        conn = _Connection(_connect(vm.ssh_port, vm.ssh_user))
        try:
            assert_vm_identity(conn.cli, vm.workdir)
            if self._with_sftp:
                conn.sftp = conn.cli.open_sftp()
            return conn
        except Exception:
            conn.close()
            raise

    def _check_current(self, vm_id: str, group: _Group) -> None:
        if self._groups.get(vm_id) is not group:
            raise ConnectionError("VM session ended while acquiring SSH connection")

    @contextmanager
    def borrow(self, vm: VMRecord) -> Iterator[_Connection]:
        with self._guard:
            group = self._groups.get(vm.id)
            if group is None:
                group = _Group(threading.BoundedSemaphore(self._size))
                self._groups[vm.id] = group

        with group.slots:
            with self._guard:
                self._check_current(vm.id, group)
                conn = group.idle.pop() if group.idle else None
            if conn is not None and not conn.alive():
                conn.close()
                conn = None
            if conn is None:
                conn = self._open(vm)

            returned = False
            try:
                with self._guard:
                    self._check_current(vm.id, group)
                yield conn
                if conn.alive():
                    with self._guard:
                        if self._groups.get(vm.id) is group:
                            group.idle.append(conn)
                            returned = True
            finally:
                if not returned:
                    conn.close()

    def drop(self, vm_id: str) -> None:
        with self._guard:
            group = self._groups.pop(vm_id, None)
        if group:
            for conn in group.idle:
                conn.close()


# Each operation owns both its SSH client and SFTP channel for the whole loan.
_files = SSHPool(4, with_sftp=True)


def borrow(container: VMRecord):
    return _files.borrow(container)


def drop_pool(vm_id: str) -> None:
    _files.drop(vm_id)
