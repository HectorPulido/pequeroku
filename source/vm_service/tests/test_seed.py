import json
import subprocess
from pathlib import Path

import pytest

import qemu_manager.seed as seed

GOLDEN_BYTES = 10 * 1024**3


def _fake_run_factory(calls):
    """subprocess.run fake: answers `qemu-img info` with a 10 GiB golden."""

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if "info" in args:
            return subprocess.CompletedProcess(
                args, 0, stdout=json.dumps({"virtual-size": GOLDEN_BYTES})
            )
        Path(args[-2]).write_bytes(b"overlay")
        return subprocess.CompletedProcess(args, 0)

    return fake_run


def _create_size_arg(calls):
    create = next(c for c in calls if "create" in c)
    return create[-1]  # size is the last positional arg to qemu-img create


def test_make_overlay_floors_smaller_request_to_backing(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seed.subprocess, "run", _fake_run_factory(calls))

    overlay = str(tmp_path / "disk.qcow2")  # does not exist yet
    seed.make_overlay("/base/golden.qcow2", overlay, disk_gib=5)

    # 5 GiB request < 10 GiB golden -> overlay floored to the golden size so the
    # guest's root partition (PARTUUID) is not truncated.
    assert _create_size_arg(calls) == str(GOLDEN_BYTES)


def test_make_overlay_keeps_larger_request(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seed.subprocess, "run", _fake_run_factory(calls))

    overlay = str(tmp_path / "disk.qcow2")
    seed.make_overlay("/base/golden.qcow2", overlay, disk_gib=25)

    # 25 GiB > 10 GiB golden -> request kept as-is (extra space grows later).
    assert _create_size_arg(calls) == str(25 * 1024**3)


def test_make_overlay_noop_when_overlay_exists(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seed.subprocess, "run", _fake_run_factory(calls))

    overlay = tmp_path / "disk.qcow2"
    overlay.write_text("already here")
    seed.make_overlay("/base/golden.qcow2", str(overlay), disk_gib=5)

    assert calls == []  # nothing created, nothing inspected


def test_failed_disk_build_does_not_publish_partial_overlay(tmp_path, monkeypatch):
    disk = tmp_path / "disk.qcow2"

    def fail(args, **kwargs):
        Path(args[-2]).write_bytes(b"partial")
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(seed, "_virtual_size_bytes", lambda path: GOLDEN_BYTES)
    monkeypatch.setattr(seed.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        seed.make_overlay("/base/golden.qcow2", str(disk), 5)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("backend", ["cloud-localds", "genisoimage", "mkisofs"])
def test_seed_cached_only_when_build_succeeds(tmp_path, monkeypatch, backend):
    iso = tmp_path / "seed.iso"
    key = tmp_path / "key.pub"
    key.write_text("key-a")
    spec = tmp_path / "seed.iso.spec"
    calls = []

    def build(args, check):
        assert check and args[0] == backend
        dest = args[1 if backend == "cloud-localds" else 2]
        dest.write_bytes(args[-2].read_bytes())
        calls.append(dest)
        if len(calls) == 2:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(
        seed.shutil, "which", lambda name: name if name == backend else None
    )
    monkeypatch.setattr(seed.subprocess, "run", build)
    args = str(iso), "root", str(key), "instance"
    seed.make_seed_iso(*args)
    old = spec.read_text()
    seed.make_seed_iso(*args)
    assert len(calls) == 1
    key.write_text("key-b")
    with pytest.raises(subprocess.CalledProcessError):
        seed.make_seed_iso(*args)
    assert spec.read_text() == old
    assert b"key-a" in iso.read_bytes()
    assert not calls[-1].exists()
    seed.make_seed_iso(*args)
    assert len(calls) == 3
    assert b"key-b" in iso.read_bytes()
    assert spec.read_text() != old
