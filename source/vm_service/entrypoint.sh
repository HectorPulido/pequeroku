#!/usr/bin/env bash
set -euo pipefail

id vmnet >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin vmnet
export PEQUEROKU_MANAGED=1
export VM_NETWORK="$(printf '%s' "${VM_NETWORK:-internet}" | tr '[:upper:]' '[:lower:]')"
case "$VM_NETWORK" in
  offline|internet) ;;
  *) echo "Invalid VM_NETWORK" >&2; exit 1 ;;
esac
bash "$(dirname "$0")/scripts/egress.sh"

# The guest process gets the device's numeric supplementary group at launch.
if [ -e /dev/kvm ] && [ "$(stat -c '%g' /dev/kvm)" != 0 ]; then
  chmod g+rw /dev/kvm
fi

# Keep startup diagnostics visible and only export the storage probe result.
PEQUEROKU_PRIVATE_UIDS="$(python -c 'import contextlib, sys
with contextlib.redirect_stdout(sys.stderr):
    from isolation import prepare_node
    enabled = prepare_node()
print(int(enabled))')"
export PEQUEROKU_PRIVATE_UIDS

# Make sure a bootable base image exists (auto-download a Debian cloud image on a
# clean machine unless VM_AUTODOWNLOAD_IMAGE=false). Never overwrites an existing one.
bash "$(dirname "$0")/scripts/ensure-base-image.sh"

# Resolve the VM SSH key. A provided key (mounted or baked at VM_SSH_PRIVKEY)
# always wins and may be of any type load_pkey supports. Only when no key is
# present do we generate an ed25519 one into the persistent vm_data volume so a
# clean machine works with zero key setup.
VM_SSH_PRIVKEY="${VM_SSH_PRIVKEY:-/root/.ssh/id_vm_pequeroku}"
if [ -f "$VM_SSH_PRIVKEY" ]; then
  echo "[vm_service] Using provided VM SSH key: $VM_SSH_PRIVKEY"
else
  GEN_KEY="/app/vm_data/keys/id_vm_pequeroku"
  if [ ! -f "$GEN_KEY" ]; then
    echo "[vm_service] No key at $VM_SSH_PRIVKEY; generating one at $GEN_KEY"
    mkdir -p "$(dirname "$GEN_KEY")"
    ssh-keygen -t ed25519 -N "" -C "pequeroku-vm" -f "$GEN_KEY"
    chmod 600 "$GEN_KEY"
  else
    echo "[vm_service] Reusing generated VM SSH key: $GEN_KEY"
  fi
  export VM_SSH_PRIVKEY="$GEN_KEY"
fi
export VM_SSH_PRIVKEY

exec setpriv --bounding-set=-net_admin --no-new-privs python main.py
