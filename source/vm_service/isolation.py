"""Host-side QEMU policy. No guest image or Redis schema changes."""

import fcntl
import os
import platform
import pwd
import grp
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import psutil

import settings

# Also passed to the firewall by the container entrypoint.
UID_MIN, UID_MAX = 20000, 59999


def accelerator() -> str:
    if os.path.exists("/dev/kvm"):
        return "kvm"
    if platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"):
        return "hvf"
    return "tcg"


def child_env() -> dict[str, str]:
    # No node bearer token, Redis credentials, SSH agent or application config.
    return {
        k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ
    }


def check_policy(*, startup: bool = False) -> None:
    if settings.VM_ISOLATION != "shared":
        return
    if accelerator() != "kvm" or not settings.VM_MANAGED:
        raise RuntimeError("Shared nodes require the Linux entrypoint and KVM")
    if not settings.VM_RUN_AS_UID or not settings.VM_RUN_AS_GID:
        raise RuntimeError("Missing unprivileged VM identity")
    if not startup and not settings.VM_PRIVATE_UIDS:
        raise RuntimeError("Shared nodes require private storage")
    status = Path("/proc/self/status").read_text().splitlines()
    if not any(line.split() == ["Seccomp:", "2"] for line in status):
        raise RuntimeError("Shared nodes require a seccomp filter")


def kvm_groups() -> list[int]:
    if not os.path.exists("/dev/kvm"):
        return []
    device = os.stat("/dev/kvm")
    gid = device.st_gid
    if device.st_mode & 0o006 == 0o006:
        return []
    if gid == 0:
        raise RuntimeError("KVM needs a dedicated non-root group")
    return [gid]


def private_storage(base: Path) -> bool:
    """Some macOS file shares accept chown but map every UID to the same owner."""
    with tempfile.TemporaryDirectory(dir=base) as scratch:
        try:
            os.chown(scratch, UID_MIN, UID_MIN)
        except PermissionError:
            return False
        if os.stat(scratch).st_uid != UID_MIN:
            return False
        denied = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import os,sys; sys.exit(int(os.access(sys.argv[1], os.X_OK)))",
                scratch,
            ],
            user=UID_MIN + 1,
            group=UID_MIN + 1,
            extra_groups=[],
            env=child_env(),
            timeout=5,
        )
        return denied.returncode == 0


def prepare_node() -> bool:
    check_policy(startup=True)
    if accelerator() == "tcg":
        print("WARNING: TCG emulation is for trusted workloads only", flush=True)
    if not settings.VM_MANAGED:
        return False
    if os.geteuid() != 0 or not settings.VM_RUN_AS_UID or not settings.VM_RUN_AS_GID:
        raise RuntimeError(
            "The VM entrypoint needs root and an unprivileged vmnet user"
        )
    if settings.VM_ISOLATION == "shared":
        # Check KVM_GET_API_VERSION as a guest process, including device permissions.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import fcntl,os,sys; fd=os.open('/dev/kvm',os.O_RDWR); "
                "sys.exit(fcntl.ioctl(fd,0xAE00,0) != 12)",
            ],
            user=UID_MIN,
            group=UID_MIN,
            extra_groups=kvm_groups(),
            env=child_env(),
            check=True,
            timeout=5,
        )
    base = Path(settings.VM_BASE_DIR) / "vms"
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink():
        raise RuntimeError("The VM root cannot be a symlink")
    private = private_storage(base)
    if not private:
        if settings.VM_ISOLATION == "shared":
            raise RuntimeError("Shared VM storage must enforce POSIX ownership")
        print(
            "WARNING: VM storage maps UIDs together. Using vmnet for trusted local workloads only.",
            file=sys.stderr,
        )
        return False
    if (
        base.stat().st_uid == settings.VM_RUN_AS_UID
        or UID_MIN <= base.stat().st_uid <= UID_MAX
    ):
        raise RuntimeError("The VM root must not be writable by a guest process")
    base.chmod(0o711)
    # Cover stopped disks created by earlier versions before launching any guests.
    for path in base.iterdir():
        if path.is_dir() and not path.is_symlink() and (path / "disk.qcow2").exists():
            path.chmod(0o700)
    return True


def reserve_uid(workdir: str) -> int:
    """Persist the allocation in the directory owner, also across node upgrades."""
    directory = Path(workdir)
    root = Path(settings.VM_BASE_DIR) / "vms"
    if (
        directory.parent != root
        or directory.is_symlink()
        or directory.name in ("", ".", "..")
    ):
        raise ValueError("Invalid VM directory")
    with open(
        root / ".uid.lock",
        "a",
        opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600),
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        used = {p.lstat().st_uid for p in root.iterdir() if p != directory}
        used.update(account.pw_uid for account in pwd.getpwall())
        used.update(group.gr_gid for group in grp.getgrall())
        used.update(kvm_groups())
        uid = directory.stat().st_uid
        if uid in used or not UID_MIN <= uid <= UID_MAX:
            uid = next((n for n in range(UID_MIN, UID_MAX + 1) if n not in used), 0)
        if not uid:
            raise RuntimeError("No free QEMU identities")
        directory.chmod(0o700)
        os.chown(directory, uid, uid)
        if directory.stat().st_uid != uid:
            raise RuntimeError("VM storage must preserve POSIX ownership")
        return uid


def matches_vm(pid: int, pidfile: str) -> bool:
    """Ignore stale PIDs, including PIDs reused after a container restart."""
    if pid <= 1:
        return False
    try:
        proc = psutil.Process(pid)
        args = proc.cmdline()
        if args[args.index("-pidfile") + 1] != pidfile or os.getpgid(pid) != pid:
            return False
        if settings.VM_PRIVATE_UIDS:
            owner = os.stat(Path(pidfile).parent).st_uid
            # Decorated bound method. Pyrefly infers an unbound callable.
            # pyrefly: ignore [missing-argument]
            if not UID_MIN <= owner <= UID_MAX or proc.uids().effective != owner:
                return False
        return proc.is_running()
    except (IndexError, ValueError, ProcessLookupError, psutil.NoSuchProcess):
        return False


VM_FILES = (
    "disk.qcow2.new",
    "seed.iso.new",
    "disk.qcow2",
    "console.log",
    "seed.iso",
    "seed.iso.spec",
    "user-data",
    "meta-data",
    "qemu.pid",
)


def validate_files(workdir: str) -> None:
    if os.path.islink(workdir):
        raise ValueError("VM directory cannot be a symlink")
    for name in VM_FILES:
        try:
            info = os.lstat(os.path.join(workdir, name))
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe VM file: {name}")
