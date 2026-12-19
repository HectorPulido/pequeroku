import os
from pathlib import Path

import pytest

import isolation
import settings
from qemu_manager import qemu_args


def test_minimal_env(monkeypatch):
    for name in (
        "AUTH_TOKEN",
        "BASE_NODE_AUTH_TOKEN",
        "SSH_AUTH_SOCK",
        "REDIS_URL",
        "VM_SSH_PRIVKEY",
    ):
        monkeypatch.setenv(name, "private")
    assert "private" not in isolation.child_env().values()


def test_shared_refuses_emulation(monkeypatch):
    monkeypatch.setattr(settings, "VM_ISOLATION", "shared")
    monkeypatch.setattr(settings, "VM_MANAGED", True)
    monkeypatch.setattr(isolation, "accelerator", lambda: "tcg")
    with pytest.raises(RuntimeError, match="KVM"):
        isolation.check_policy()


def test_shared_refuses_missing_seccomp_or_private_storage(monkeypatch):
    monkeypatch.setattr(settings, "VM_ISOLATION", "shared")
    monkeypatch.setattr(settings, "VM_MANAGED", True)
    monkeypatch.setattr(settings, "VM_RUN_AS_UID", 999)
    monkeypatch.setattr(settings, "VM_RUN_AS_GID", 999)
    monkeypatch.setattr(isolation, "accelerator", lambda: "kvm")
    monkeypatch.setattr(settings, "VM_PRIVATE_UIDS", False)
    with pytest.raises(RuntimeError, match="private storage"):
        isolation.check_policy()
    monkeypatch.setattr(settings, "VM_PRIVATE_UIDS", True)
    monkeypatch.setattr(Path, "read_text", lambda self: "Seccomp:\t0\n")
    with pytest.raises(RuntimeError, match="seccomp"):
        isolation.check_policy()
    monkeypatch.setattr(Path, "read_text", lambda self: "Seccomp:\t2\n")
    isolation.check_policy()


def test_mac_file_share_compatibility(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "VM_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "VM_MANAGED", True)
    monkeypatch.setattr(settings, "VM_RUN_AS_UID", 999)
    monkeypatch.setattr(settings, "VM_RUN_AS_GID", 999)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    monkeypatch.setattr(isolation, "check_policy", lambda **kwargs: None)
    monkeypatch.setattr(isolation, "kvm_groups", lambda: [])
    monkeypatch.setattr(isolation.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(settings, "VM_ISOLATION", "auto")
    assert not isolation.prepare_node()
    monkeypatch.setattr(settings, "VM_ISOLATION", "shared")
    with pytest.raises(RuntimeError, match="POSIX"):
        isolation.prepare_node()


def test_offline_preserves_ssh(monkeypatch):
    monkeypatch.setattr(settings, "VM_NETWORK", "offline")
    assert (
        qemu_args._user_network(2345)
        == "user,id=n0,restrict=on,hostfwd=tcp:127.0.0.1:2345-:22"
    )


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_links_not_reassigned(tmp_path, link):
    disk = tmp_path / "disk.qcow2"
    other = tmp_path / "other"
    other.touch()
    if link == "symlink":
        disk.symlink_to(other)
    else:
        disk.hardlink_to(other)
    with pytest.raises(ValueError, match="Unsafe VM file"):
        isolation.validate_files(str(tmp_path))


def test_private_storage_allocation_is_stable_and_unique(tmp_path, monkeypatch):
    if os.geteuid() != 0:
        pytest.skip("Real UID allocation requires container root")
    monkeypatch.setattr(settings, "VM_BASE_DIR", str(tmp_path))
    a, b = tmp_path / "vms" / "a", tmp_path / "vms" / "b"
    a.mkdir(parents=True)
    b.mkdir()
    first = isolation.reserve_uid(str(a))
    second = isolation.reserve_uid(str(b))
    assert first != second
    assert first == isolation.reserve_uid(str(a))
    assert a.stat().st_mode & 0o777 == 0o700
    assert b.stat().st_mode & 0o777 == 0o700


def test_stale_process_never_matches_current_controller(tmp_path):
    assert not isolation.matches_vm(os.getpid(), str(tmp_path / "qemu.pid"))
    assert not isolation.matches_vm(-1, str(tmp_path / "qemu.pid"))
