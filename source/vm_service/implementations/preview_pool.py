"""Keep HTTP preview traffic independent of file transfers and terminal sessions."""

from contextlib import contextmanager
from typing import Iterator

import paramiko

from models import VMRecord
from .ssh_pool import SSHPool

# Browsers normally make up to six concurrent requests per origin.
_previews = SSHPool(6, with_sftp=False)


@contextmanager
def borrow_preview(container: VMRecord) -> Iterator[paramiko.SSHClient]:
    with _previews.borrow(container) as connection:
        yield connection.cli


def drop_preview_pool(vm_id: str) -> None:
    _previews.drop(vm_id)
