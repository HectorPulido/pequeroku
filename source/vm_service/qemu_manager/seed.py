import json
import os
import shutil
import subprocess
from pathlib import Path

import settings

from .crypto import spec_hash


def _virtual_size_bytes(image: str) -> int | None:
    """Virtual size of an image in bytes, or None if it can't be read."""
    try:
        out = subprocess.run(
            ["qemu-img", "info", "--output=json", image],
            check=True,
            capture_output=True,
            text=True,
        )
        return int(json.loads(out.stdout)["virtual-size"])
    except Exception as e:
        print("Could not read virtual size of", image, e)
        return None


def make_overlay(base_image: str, overlay: str, disk_gib: int) -> None:
    """
    Create a qcow2 overlay disk if it doesn't already exist.

    The overlay is floored to the backing image's virtual size: a qcow2 overlay
    must never be smaller than its backing image. The backing's partition table
    references blocks past a too-small overlay's end, so the root partition (and
    its PARTUUID) is truncated and the guest can't boot ("PARTUUID ... does not
    exist"). Larger is fine — the extra space stays unallocated until growpart.
    """
    if os.path.exists(overlay):
        return

    size_bytes = int(disk_gib) * 1024**3
    backing_bytes = _virtual_size_bytes(base_image)
    if backing_bytes is not None and backing_bytes > size_bytes:
        print(
            f"Requested disk {disk_gib} GiB is smaller than the backing image "
            f"({backing_bytes / 1024**3:.0f} GiB); flooring the overlay to the "
            "backing size so the guest can boot."
        )
        size_bytes = backing_bytes

    pending = Path(overlay + ".new")
    args = [
        "qemu-img",
        "create",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        base_image,
        str(pending),
        str(size_bytes),
    ]
    try:
        subprocess.run(args, check=True)
        pending.replace(overlay)
    finally:
        pending.unlink(missing_ok=True)


def _build_iso(output: Path, ud: Path, md: Path) -> None:
    cloud_localds = shutil.which("cloud-localds")
    if cloud_localds:
        subprocess.run([cloud_localds, output, ud, md], check=True)
        return
    geniso = shutil.which("genisoimage") or shutil.which("mkisofs")
    if not geniso:
        raise FileNotFoundError("Install cloud-localds, genisoimage or mkisofs")
    subprocess.run(
        [geniso, "-output", output, "-volid", "cidata", "-joliet", "-rock", ud, md],
        check=True,
    )


def make_seed_iso(seed_iso: str, user: str, pubkey_path: str, instance_id: str) -> None:
    """Reuse the original spec format. Only a completed ISO can be cached."""
    iso = Path(seed_iso)
    spec = Path(seed_iso + ".spec")
    want = spec_hash(user, pubkey_path)
    if (
        iso.is_file()
        and spec.is_file()
        and spec.read_text(encoding="utf-8").strip() == want
    ):
        return
    pubkey = Path(pubkey_path).read_text(encoding="utf-8").strip()

    user_data = f"""#cloud-config
disable_root: false
ssh_pwauth: false

users:
  - name: {settings.VM_SSH_USER}   # e.g., ubuntu if you keep using that
    sudo: ALL=(ALL) NOPASSWD:ALL
    groups: sudo,docker
    ssh_authorized_keys:
      - {pubkey}
  - name: root
    ssh_authorized_keys:
      - {pubkey}

write_files:
  - path: /etc/ssh/sshd_config.d/pequeroku.conf
    owner: root:root
    permissions: '0644'
    content: |
      PermitRootLogin yes
      PasswordAuthentication no

"""

    meta_data = f"""instance-id: {instance_id}
local-hostname: {instance_id}
"""
    ud = iso.parent / "user-data"
    md = iso.parent / "meta-data"
    ud.write_text(user_data, encoding="utf-8")
    md.write_text(meta_data, encoding="utf-8")

    pending = Path(seed_iso + ".new")
    pending.unlink(missing_ok=True)
    try:
        _build_iso(pending, ud, md)
        # Invalidate the previous hash first, even if the process is interrupted
        # between replacing the ISO and publishing the new hash.
        spec.unlink(missing_ok=True)
        pending.replace(iso)
        spec.write_text(want, encoding="utf-8")
    finally:
        pending.unlink(missing_ok=True)
