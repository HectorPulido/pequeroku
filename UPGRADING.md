# Upgrading & SSH key notes

Details that used to live in the README's Quick Start. None of this is needed
for a fresh install — `start.sh` handles everything.

## VM isolation and capacity

Use the default `auto` profile for trusted development. The existing setup command
keeps service secrets and SSH keys. It restores Docker's default seccomp profile
only for an exact copy of the old generated KVM override. Check any warning about
a custom override. [QEMU's isolation guarantees](https://www.qemu.org/docs/master/system/security.html)
exclude TCG software emulation.

For machines shared by mutually untrusted users, upgrade one node at a time.

1. Schedule a maintenance window for that node. Recreating the controller stops
   its QEMU processes. Keep the existing VM data, backing images and SSH keys.
   Backups must be able to read private directories and retain numeric owners.
   The standalone Compose variant accepts `VM_SSH_KEY` as the path to the existing
   node key, with the public key alongside it. Its legacy default is retained.
2. Set `VM_ISOLATION=shared` in the VM service environment. The managed Linux
   entrypoint checks the [KVM API](https://docs.kernel.org/virt/kvm/api.html),
   seccomp and POSIX storage ownership. It installs outbound filters, then drops
   network administration privileges. Reserve numeric IDs 20000–59999 for QEMU
   on the VM volume. Stopped disk directories become private at startup. Each VM
   receives its own UID on its next boot. No disk conversion or key rotation is
   required. A filesystem that maps owners together, including some macOS bind
   mounts, works in `auto` with a warning and the legacy vmnet user.
3. Check the node's internal `GET /health` response for `ok="True"`,
   `accelerator="kvm"`, `isolation="shared"` and `private_uids=true`. Verify
   an existing VM and a fresh one before enabling admissions. After upgrading
   all eligible nodes, set `VM_REQUIRE_SHARED_NODES=true` in the web service.
   This applies to new assignments, the warm pool and starts. It leaves running
   sessions alone. Keep the node API on a private, authenticated network.
4. Leave `VM_NETWORK=internet` for public package downloads. The Docker policy
   rejects new connections to local addresses and selected internal ranges,
   with an exception for Docker DNS. Use `VM_NETWORK=offline` for workloads
   without Internet access. Explicit SSH forwarding remains enabled. Apply the
   setting in the VM service environment. Verify site-specific routes, including
   public addresses that reach internal services, at your network boundary.

The normal web entrypoint applies Django migration `0017_node_capacity_reservations`.
It adds a temporary reservation table and an optional per-node disk budget.
Requests without an eligible node now receive HTTP 503. Check the configured
CPU and memory capacities and warm pool targets before rollout. Already reserved
running VMs keep their slots. Prewarmed VMs also occupy slots. Disk accounting
uses declared GiB, including stopped VMs, and defaults to unlimited. This is
admission control. Host quotas, QEMU overhead and free physical space still
require monitoring. An interrupted request may leave a reservation for five
minutes. Reconcile actual node inventory after a network timeout.

The web service accepts optional `VM_POOL_RESERVE_VCPUS` and
`VM_POOL_RESERVE_MEMORY_MB` settings. Both default to zero. Each sets a
per-node minimum to leave free when adding warm VMs. Increasing these values
does not evict existing VMs. A normal user request may use that capacity.
The prewarm log reports ready, preparing, failed and total matching VMs.
Unconfirmed pool allocations still pause replenishment of the affected plan.

## Isolated browser previews and runtime secrets

To enable browser previews, set the following in `source/.env`:

```dotenv
PREVIEW_ORIGIN_TEMPLATE=https://{preview}.preview.example.com
```

Point wildcard DNS for `*.preview.example.com` at the PequeRoku ingress and
use a TLS certificate covering those hosts. Preserve the original Host and
forward the HTTPS scheme. Use a separate HTTPS panel hostname on the same site,
for example `panel.example.com`. Each VM and port gets its own preview origin and
host-only cookie. Browser previews require this configuration. API clients can
still fetch the raw response with their Bearer key against the usual endpoint.

Run `source/setup.sh` before rebuilding. It generates or adopts the token for
the local base node and passes it separately to Django and the node at runtime.
Keep distinct tokens for remote nodes in their runtime configuration. The
Compose files use optional `env_file` entries (Docker Compose 2.24 or later).
Rebuild images that previously included service `.env` files, and rotate the
credentials from any copy that was shared. For a suspected preview incident,
review previously registered service workers on the panel origin in affected
browsers. Moving previews to a new origin leaves existing registrations in
place until they are removed.

## Bring your own SSH key

`vm_service` generates its own SSH keypair in the persistent `vm_data` volume,
so VMs work with zero key setup. To bring your own key instead, set `VM_SSH_KEY`
to an absolute path in `source/.env` and uncomment the key mounts in
`docker-compose.yaml`.

## Golden image internals

`./vm_service/scripts/build-golden.sh` writes a self-describing `*.meta.json`
sidecar next to the image; `vm_service` detects it automatically, so no env
edits are needed. `--force` replaces the auto-downloaded base image.

## Upgrading a checkout that predates `start.sh`

The main compose file no longer hard-mounts a host SSH key. Both Compose
variants now honor explicit `VM_USE_CLOUD_INIT` values in `vm_service/.env`.
The standalone node previously forced `false`, even for a stock cloud image.
Check that setting before updating a standalone node. To keep its old behavior
for an older golden with a baked-in key, explicitly set `VM_USE_CLOUD_INIT=false`.
With the variable unset or blank, a boolean `golden: true` in the adjacent
`*.meta.json` disables the seed. Missing or invalid metadata enables the seed
so a plain cloud image can receive its SSH key. The installer keeps existing
environment files and base images.

But that golden baked a specific public key, so keep using the matching private
key — otherwise `vm_service` generates a new one and existing VMs/goldens become
unreachable. Drop your key into the persistent volume (no compose edits needed):

```bash
mkdir -p source/vm_data/keys
cp ~/.ssh/id_ed25519     source/vm_data/keys/id_vm_pequeroku
cp ~/.ssh/id_ed25519.pub source/vm_data/keys/id_vm_pequeroku.pub
chmod 600 source/vm_data/keys/id_vm_pequeroku
```

Or set `VM_SSH_KEY` to the key's absolute path in `source/.env` and uncomment
the key mounts in `docker-compose.yaml`.
