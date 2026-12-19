import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from redis.client import Redis

from models import VMRecord, VMState


# Shared across simultaneous list requests. Individual actions always probe directly.
_PROBES = ThreadPoolExecutor(max_workers=8, thread_name_prefix="vm-status")
_BATCH_SIZE = 100


class RedisStore:
    def __init__(
        self,
        url: str | None = None,
        namespace: str = "vmservice",
        provisioning_grace_s: int = 900,  # 15 mins default
    ) -> None:
        if not url:
            return

        self.r: Redis = Redis.from_url(
            url,
            decode_responses=True,
        )
        self.ns: str = namespace
        self.ids_key: str = f"{self.ns}:vms"
        self.provisioning_grace_s: int = provisioning_grace_s

    # ---- Keys ----
    def _key(self, vm_id: str) -> str:
        return f"{self.ns}:vm:{vm_id}"

    # ---- (de)Deserialization ----
    def _to_dict(self, vm: VMRecord) -> dict[str, object]:
        state = vm.state.value if hasattr(vm.state, "value") else str(vm.state)
        if state.startswith("VMState."):
            state = state.split(".", 1)[1]
        return {
            "id": vm.id,
            "state": state,
            "workdir": vm.workdir,
            "vcpus": int(vm.vcpus),
            "mem_mib": int(vm.mem_mib),
            "disk_gib": int(vm.disk_gib),
            "ssh_port": (None if vm.ssh_port is None else int(vm.ssh_port)),
            "ssh_user": vm.ssh_user,
            "key_ref": vm.key_ref,
            "error_reason": vm.error_reason,
            "booted_at": float(vm.booted_at),
            "ssh_ready_at": vm.ssh_ready_at,
            "created_at": float(vm.created_at),
            "updated_at": float(vm.updated_at),
        }

    def _from_dict(self, d: dict[str, object]):
        state_str = str(d["state"])
        if state_str.startswith("VMState."):
            state_str = state_str.split(".", 1)[1]
        return VMRecord(
            id=str(d["id"]),
            state=VMState(state_str),
            workdir=str(d["workdir"]),
            vcpus=int(str(d["vcpus"])),
            mem_mib=int(str(d["mem_mib"])),
            disk_gib=int(str(d["disk_gib"])),
            ssh_port=(
                None
                if d.get("ssh_port")
                in (
                    None,
                    "",
                )
                else int(str(d["ssh_port"]))
            ),
            ssh_user=(
                None if d.get("ssh_user") in (None, "") else str(d.get("ssh_user"))
            ),
            key_ref=(None if d.get("key_ref") in (None, "") else str(d.get("key_ref"))),
            error_reason=(
                None
                if d.get("error_reason") in (None, "")
                else str(d.get("error_reason"))
            ),
            booted_at=float(str(d.get("booted_at") or d["created_at"])),
            ssh_ready_at=(
                float(str(d["ssh_ready_at"]))
                if d.get("ssh_ready_at") is not None
                else None
            ),
            created_at=float(str(d["created_at"])),
            updated_at=float(str(d["updated_at"])),
        )

    # ---- Liveness ----
    @staticmethod
    def _ssh_alive(port: int | None, timeout: float = 1.5) -> bool:
        if not port:
            return False
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                return True
        except Exception:
            return False

    def _reconcile(self, vm: VMRecord):
        if (
            vm.state == VMState.running
            and vm.ssh_port is not None
            and not self._ssh_alive(vm.ssh_port)
        ):
            # Return an observation only. A slow probe must never write a stale
            # snapshot over a newer start, stop, or deletion.
            vm.state = VMState.stopped
            vm.ssh_port = None
            vm.error_reason = "reconciled: ssh port not reachable"
        return vm

    # ---- API compatible ----
    def put(self, vm: VMRecord) -> None:
        vm.updated_at = time.time()
        data = self._to_dict(vm)
        key = self._key(vm.id)
        p = self.r.pipeline()
        p.set(key, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        p.sadd(self.ids_key, vm.id)
        p.execute()

    def _decode(self, vm_id: str, raw: object) -> VMRecord:
        # Only a missing Redis key means "not found". A malformed record must
        # never cause ensure() to reconstruct a VM or select a different VM.
        if not isinstance(raw, (str, bytes)):
            raise ValueError("Unexpected VM record type")
        try:
            vm = self._from_dict(json.loads(raw))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Unreadable VM record") from exc
        if vm.id != vm_id:
            raise ValueError("VM record does not match its key")
        return vm

    def get(self, vm_id: str) -> VMRecord:
        raw = self.r.get(self._key(vm_id))
        if raw is None:
            raise KeyError(vm_id)
        return self._reconcile(self._decode(vm_id, raw))

    def get_many(
        self, ids: list[str], *, skip_invalid: bool = False
    ) -> dict[str, VMRecord]:
        """Read each requested VM once. Missing records stay absent."""
        ordered = list(dict.fromkeys(ids))
        result: dict[str, VMRecord] = {}
        for start in range(0, len(ordered), _BATCH_SIZE):
            batch = ordered[start : start + _BATCH_SIZE]
            pipeline = self.r.pipeline()
            for vm_id in batch:
                pipeline.get(self._key(vm_id))
            live = []
            for vm_id, raw in zip(batch, pipeline.execute(), strict=True):
                if raw is None:
                    continue
                try:
                    vm = self._decode(vm_id, raw)
                except ValueError:
                    if skip_invalid:
                        continue
                    raise
                result[vm_id] = vm
                if vm.state == VMState.running and vm.ssh_port is not None:
                    live.append(vm)
            # Each probe only mutates its own in-memory observation, never Redis.
            if len(live) == 1:
                self._reconcile(live[0])
            elif live:
                list(_PROBES.map(self._reconcile, live))
        return result

    def all(self) -> dict[str, VMRecord]:
        # pyrefly: ignore  # no-matching-overload
        ids = sorted(self.r.smembers(self.ids_key))
        return self.get_many(ids, skip_invalid=True)

    def reconcile_all(self) -> int:
        return len(self.all())

    def set_status(
        self,
        vm: VMRecord,
        status: VMState,
        error_reason: str | None = None,
    ):
        vm.state = status
        vm.error_reason = error_reason
        self.put(vm)
