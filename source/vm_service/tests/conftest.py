# conftest.py
import os
import pathlib
import sys
import time
from typing import Tuple

import pytest
from fastapi.testclient import TestClient

# ----------------------
# Path setup: ensure vm_service package root is importable as top-level
# so imports like `import settings` resolve to vm_service/settings.py
# ----------------------
_THIS_DIR = pathlib.Path(__file__).resolve().parent
_PKG_ROOT = _THIS_DIR.parent  # vm_service/
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

# After adjusting sys.path, import project modules
import main  # noqa: E402
import models  # noqa: E402
import settings  # noqa: E402
from implementations.store import RedisStore  # noqa: E402
from routes import vms  # noqa: E402


# ----------------------
# Test Utilities / Fakes
# ----------------------
class InMemoryStore(RedisStore):
    """Keep the serialization boundary without a live Redis or liveness probe."""

    def __init__(self):
        self._data = {}

    def put(self, vm):
        vm.updated_at = time.time()
        self._data[vm.id] = self._to_dict(vm)

    def get(self, vm_id):
        return self._from_dict(self._data[vm_id])

    def get_many(self, ids, *, skip_invalid=False):
        return {key: self.get(key) for key in ids if key in self._data}

    def all(self):
        return {key: self.get(key) for key in self._data}


@pytest.fixture
def memory_store():
    return InMemoryStore()


class FakeRunner:
    def __init__(self, store: InMemoryStore, node_name: str, base_dir: str):
        self.store = store
        self.node_name = node_name
        self._base_dir = base_dir

    def workdir(self, vm_id: str) -> str:
        wd = os.path.join(self._base_dir, "vms", vm_id)
        os.makedirs(wd, exist_ok=True)
        return wd

    def start(self, vm: models.VMRecord) -> None:
        vm.ssh_port = 2222
        vm.ssh_user = "root"
        vm.proc = models.VMProc(
            workdir=vm.workdir,
            overlay=os.path.join(vm.workdir, "disk.qcow2"),
            seed_iso=os.path.join(vm.workdir, "seed.iso"),
            port_ssh=vm.ssh_port,
            proc=None,
            console_log=os.path.join(vm.workdir, "console.log"),
            pidfile=os.path.join(vm.workdir, "qemu.pid"),
        )
        self.store.set_status(vm, models.VMState.running)

    def stop(
        self,
        vm: models.VMRecord,
        cleanup_disks: bool = False,
        clear_port: bool = True,
    ) -> None:
        if clear_port:
            vm.ssh_port = None
        self.store.set_status(vm, models.VMState.stopped)


class FakeChannel:
    def __init__(self):
        self._timeout = None
        self.closed = False

    def settimeout(self, t):
        self._timeout = t

    def recv(self, n: int) -> bytes:
        return b""

    def send(self, data):
        return None

    def recv_exit_status(self) -> int:
        return 0

    def close(self):
        self.closed = True


class FakeFile:
    def __init__(self, data: bytes):
        self._data = data
        self.channel = FakeChannel()

    def read(self) -> bytes:
        return self._data


class FakeSSHClient:
    def __init__(self, stdout_data: bytes = b"", stderr_data: bytes = b""):
        self._stdout = stdout_data
        self._stderr = stderr_data

    def exec_command(self, command: str):
        return None, FakeFile(self._stdout), FakeFile(self._stderr)


class FakeTTYBridge:
    def __init__(self, ws, vm, loop=None):
        self.ws = ws
        self.vm = vm
        self.loop = loop
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    async def send(self, text: str):
        await self.ws.send_text(f"REMOTE:{text}")

    def close(self):
        self.closed = True


# ----------------------
# Shared Fixtures
# ----------------------
@pytest.fixture(autouse=True)
def patch_auth_token(monkeypatch):
    """
    Ensure AUTH_TOKEN is set for all tests.
    """
    monkeypatch.setattr(settings, "AUTH_TOKEN", "testtoken", raising=False)


@pytest.fixture
def auth_header():
    return {"Authorization": "Bearer testtoken"}


@pytest.fixture
def store_and_runner(
    tmp_path, monkeypatch, memory_store
) -> Tuple[InMemoryStore, FakeRunner, str]:
    """
    Provide an in-memory store and a fake runner patched into the app modules.
    Also set a VM_BASE_DIR in a temp path.
    """
    base_dir = tmp_path / "vm_data"
    os.makedirs(base_dir, exist_ok=True)

    test_store = memory_store
    test_runner = FakeRunner(test_store, "test-node", str(base_dir))

    # patch base dir for any file paths (console, pidfile, etc.)
    monkeypatch.setattr(settings, "VM_BASE_DIR", str(base_dir), raising=False)

    # patch store/runner in API modules
    monkeypatch.setattr(vms, "store", test_store, raising=False)
    monkeypatch.setattr(vms, "runner", test_runner, raising=False)
    monkeypatch.setattr(main, "store", test_store, raising=False)
    return test_store, test_runner, str(base_dir)


@pytest.fixture
def client(store_and_runner, monkeypatch) -> TestClient:
    """
    FastAPI TestClient with the TTY bridge mocked out for deterministic behavior.
    """
    monkeypatch.setattr(main, "TTYBridge", FakeTTYBridge, raising=False)
    return TestClient(main.app)


@pytest.fixture
def fake_ssh_factory():
    """
    Helper factory to create FakeSSHClient instances with custom stdout/stderr.
    """

    def _make(stdout_data: bytes = b"", stderr_data: bytes = b"") -> FakeSSHClient:
        return FakeSSHClient(stdout_data=stdout_data, stderr_data=stderr_data)

    return _make
