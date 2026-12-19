from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import uuid
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse

import isolation
import settings
from implementations import (
    RedisStore,
    Runner,
    create_dir,
    download_file,
    download_folder,
    listening_ports,
    process_status,
    proxy_request,
    proxy_request_stream,
    read_file,
    send_files,
    start_process,
    stop_process,
)
from implementations.read_from_vm import list_dirs
from implementations.ssh_cache import exec_and_close, exec_and_close_status
from implementations.ssh_pool import borrow
from middleware import verify_bearer_token
from qemu_manager.process import DiskInUse, check_disk_idle, pid_alive, read_pid
from models import (
    ElementResponse,
    FileContent,
    ListDirItem,
    ListeningPort,
    ProcessActionResponse,
    ProcessRef,
    ProcessStatusRequest,
    ProcessStatusResponse,
    SearchHit,
    SearchRequest,
    StartProcessRequest,
    StartProcessResponse,
    VMAction,
    VMCreate,
    VMDuplicate,
    VMEnsure,
    VMOut,
    VMPath,
    VMPaths,
    VMProxyRequest,
    VMProxyResponse,
    VMRecord,
    VMSh,
    VMShResponse,
    VMState,
    VMUploadFiles,
)

store = RedisStore(settings.REDIS_URL, settings.REDIS_PREFIX)
runner = Runner(store, settings.NODE_NAME)

vms_router = APIRouter(prefix="/vms", dependencies=[Depends(verify_bearer_token)])


# The node runs one ASGI worker. Keep the lock across the whole shutdown,
# even when SSH closes early and a read already reports "stopped".
_vm_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


async def _serialize_change(vm_id: str):
    async with _vm_locks.setdefault(vm_id, asyncio.Lock()):
        yield


def _get_vm(vm_id: str) -> VMRecord:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError as e:
        raise HTTPException(404, "VM not found") from e
    return vm


# ---- REST Endpoints ----
@vms_router.post("/", response_model=VMOut, status_code=201)
def create_vm(req: VMCreate) -> VMOut:
    vm_id = str(uuid.uuid4())
    wd = runner.workdir(vm_id)
    vm = VMRecord(
        id=vm_id,
        state=VMState.provisioning,
        workdir=wd,
        vcpus=req.vcpus,
        mem_mib=req.mem_mib,
        disk_gib=req.disk_gib,
    )
    runner.start(vm)
    return VMOut.from_record(vm, runner)


@vms_router.post(
    "/{vm_id}/duplicate",
    response_model=VMOut,
    status_code=201,
    dependencies=[Depends(_serialize_change)],
)
def duplicate_vm(vm_id: str, req: VMDuplicate) -> VMOut:
    """Clone an existing VM into a brand-new one.

    Copies the source VM's qcow2 overlay (``disk.qcow2``) verbatim into a fresh
    workdir, so the duplicate boots with the exact same disk state. The copy is a
    thin overlay that keeps backing the shared read-only golden image plus the
    source's delta, so it is cheap and fast.

    The source MUST be stopped: copying a qcow2 while a live QEMU is writing to
    it would produce a corrupt/inconsistent image. ``store.get`` reconciles the
    record (a VM is ``running`` only if its SSH port actually answers), so a
    truly-stopped VM passes even if a stale pidfile is left on disk.
    """
    src_wd = runner.workdir(vm_id)
    isolation.validate_files(src_wd)
    src_disk = os.path.join(src_wd, "disk.qcow2")
    if not os.path.exists(src_disk):
        raise HTTPException(404, "Source VM has no disk to duplicate")

    src: VMRecord | None = None
    try:
        src = store.get(vm_id)
    except KeyError:
        src = None
    if src is not None and src.state in (VMState.running, VMState.provisioning):
        raise HTTPException(409, "Source VM must be stopped before duplicating")

    # Ground-truth liveness: copying a qcow2 that a live QEMU is mid-write on yields
    # a torn/corrupt image. store.get()'s state is inferred from SSH-port reachability
    # (SSH down != QEMU stopped, and 'provisioning' also slips past the check above),
    # so additionally refuse if a QEMU process is actually holding this disk.
    src_pid = read_pid(os.path.join(src_wd, "qemu.pid"))
    if src_pid and pid_alive(src_pid):
        raise HTTPException(
            409, "Source VM is still running; stop it before duplicating"
        )

    try:
        check_disk_idle(src_wd)
    except DiskInUse as exc:
        raise HTTPException(409, str(exc)) from exc

    new_id = str(uuid.uuid4())
    new_wd = runner.workdir(new_id)
    destination = os.path.join(new_wd, "disk.qcow2")
    try:
        shutil.copy2(src_disk, destination)
    except OSError as exc:
        # This directory belongs to this request and has never been published.
        if os.path.exists(destination):
            os.unlink(destination)
        os.rmdir(new_wd)
        raise HTTPException(500, "Failed to copy VM disk") from exc

    vm = VMRecord(
        id=new_id,
        state=VMState.provisioning,
        workdir=new_wd,
        vcpus=req.vcpus,
        mem_mib=req.mem_mib,
        disk_gib=req.disk_gib,
    )
    if req.start:
        runner.start(vm)
    else:
        store.set_status(vm, VMState.stopped)
    return VMOut.from_record(vm, runner)


@vms_router.post(
    "/{vm_id}/ensure", response_model=VMOut, dependencies=[Depends(_serialize_change)]
)
def ensure_vm(vm_id: str, req: VMEnsure) -> VMOut:
    """
    Idempotently guarantee a VMRecord exists for ``vm_id``.

    vm-service keeps VM state in a Redis cache, while the orchestrator (Django)
    holds the durable source of truth. If the record is missing (e.g. Redis was
    restarted without persistence), rebuild it from the caller-provided specs in
    the ``stopped`` state so a follow-up ``start`` action can boot it. The qcow2
    overlay on disk is reused if present, so the VM comes back with its data.
    If the record already exists it is returned unchanged.
    """
    try:
        vm: "VMRecord" = store.get(vm_id)
        return VMOut.from_record(vm, runner)
    except KeyError:
        pass

    wd = runner.workdir(vm_id)
    vm = VMRecord(
        id=vm_id,
        state=VMState.stopped,
        workdir=wd,
        vcpus=req.vcpus,
        mem_mib=req.mem_mib,
        disk_gib=req.disk_gib,
    )
    store.put(vm)
    return VMOut.from_record(vm, runner)


@vms_router.get("/list/{vm_ids}", response_model=list[VMOut])
def get_vms(vm_ids: str) -> list[VMOut]:
    ids = vm_ids.split(",")
    records = store.get_many(ids, skip_invalid=True)
    return [VMOut.from_record(records[key], runner) for key in ids if key in records]


@vms_router.get("/{vm_id}", response_model=VMOut)
def get_vm(vm_id: str) -> VMOut:
    try:
        vm: "VMRecord" = store.get(vm_id)
        return VMOut.from_record(vm, runner)
    except KeyError as e:
        raise HTTPException(404, "VM not found") from e


@vms_router.get("/", response_model=list[VMOut])
def list_vms() -> list[VMOut]:
    return [VMOut.from_record(v, runner) for v in store.all().values()]


@vms_router.post(
    "/{vm_id}/actions", response_model=VMOut, dependencies=[Depends(_serialize_change)]
)
def action_vm(vm_id: str, act: VMAction) -> VMOut:
    vm = _get_vm(vm_id)

    if act.action in ("stop", "reboot"):
        runner.stop(vm, cleanup_disks=act.action == "stop" and bool(act.cleanup_disks))
        if vm.state == VMState.error:
            raise HTTPException(500, "VM shutdown failed")

    if act.action in ("start", "reboot") and vm.state != VMState.running:
        runner.start(vm)

    return VMOut.from_record(vm, runner)


@vms_router.post("/{vm_id}/upload-files", response_model=ElementResponse)
def upload_files(vm_id: str, files: VMUploadFiles) -> ElementResponse:
    vm = _get_vm(vm_id)

    return send_files(
        vm,
        files,
    )


@vms_router.post("/{vm_id}/list-dirs", response_model=list[ListDirItem])
def list_dirs_endpoint(vm_id: str, root: VMPaths) -> list[ListDirItem]:
    vm = _get_vm(vm_id)

    return list_dirs(vm, root.paths, root.depth)


@vms_router.post("/{vm_id}/read-file", response_model=FileContent)
def read_file_endpoint(vm_id: str, path: VMPath) -> FileContent:
    vm = _get_vm(vm_id)

    return read_file(vm, path.path)


@vms_router.post("/{vm_id}/create-dir", response_model=ElementResponse)
def create_dir_endpoint(vm_id: str, path: VMPath) -> ElementResponse:
    vm = _get_vm(vm_id)

    return create_dir(vm, path.path)


@vms_router.delete(
    "/{vm_id}", response_model=VMOut, dependencies=[Depends(_serialize_change)]
)
def delete_vm(vm_id: str) -> VMOut:
    vm = _get_vm(vm_id)
    runner.stop(vm, cleanup_disks=True)
    if vm.state == VMState.error:
        raise HTTPException(500, "VM cleanup failed")
    return VMOut.from_record(vm, runner)


@vms_router.post("/{vm_id}/search", response_model=list[SearchHit])
def search_in_vm(vm_id: str, req: SearchRequest) -> list[SearchHit]:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="VM doesn't exist")
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        raise HTTPException(status_code=400, detail="VM is not running")

    cmd_parts = [
        "grep",
        "-RInI",
    ]  # -R recursive, -I ignore binaries, -n show line numbers
    if req.case_insensitive:
        cmd_parts.append("-i")

    for d in req.exclude_dirs:
        cmd_parts.append(f"--exclude-dir={d}")

    for g in req.include_globs:
        if g.strip() == "*" or g.strip() == "":
            continue
        cmd_parts.append(f"--include={g}")

    cmd_parts.extend(["-e", req.pattern, req.root])
    command = " ".join(shlex.quote(p) for p in cmd_parts)

    try:
        with borrow(vm) as conn:
            # exec_and_close drains the output and CLOSES the channel (no leak).
            out_bytes, _ = exec_and_close(conn.cli, command, req.timeout_seconds)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Remote exec error: {e}")

    results: dict[str, list[str]] = {}
    total = 0

    for raw_line in out_bytes.splitlines():
        try:
            decoded = raw_line.decode("utf-8", errors="replace")
            parts = decoded.split(":", 2)
            if len(parts) < 3:
                continue
            file_path, line_num_txt, content_txt = parts[0], parts[1], parts[2]
            match_str = f"L{line_num_txt}: {content_txt}"
            results.setdefault(file_path, []).append(match_str)

            total += 1
            if req.max_results_total and total >= req.max_results_total:
                break
        except Exception:
            continue

    response: list[SearchHit] = [
        SearchHit(path=path, matchs=lines) for path, lines in results.items()
    ]

    return response


@vms_router.post("/{vm_id}/execute-sh", response_model=VMShResponse)
def execute_sh(vm_id: str, vm_command: VMSh) -> VMShResponse:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return VMShResponse(ok=False, reason="VM doesn't exist")
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return VMShResponse(ok=False, reason="VM is not running")

    import base64

    command = vm_command.command
    try:
        with borrow(vm) as conn:
            # exec_and_close_status applies the timeout to the channel and CLOSES
            # it (freeing the session slot instead of leaking toward MaxSessions)
            # and also captures the command's exit status for the API contract.
            out, err, code = exec_and_close_status(
                conn.cli, command, vm_command.timeout
            )

        try:
            return VMShResponse(
                ok=True, stdout=out.decode(), stderr=err.decode(), exit_code=code
            )
        except:
            out_b64 = base64.b64encode(out).decode("ascii")
            err_txt = err.decode("utf-8", errors="replace")
            return VMShResponse(ok=True, stdout=out_b64, stderr=err_txt, exit_code=code)

    except Exception as e:
        print("Error sending data", e)

    return VMShResponse(ok=False, reason="Something went wrong")


@vms_router.get("/{vm_id}/listening-ports", response_model=list[ListeningPort])
def listening_ports_ep(vm_id: str) -> list[ListeningPort]:
    """List the TCP ports an app is listening on inside the VM (preview autodetect)."""
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail="VM doesn't exist") from e
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        raise HTTPException(status_code=400, detail="VM is not running")

    try:
        return listening_ports(vm)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Remote exec error: {e}") from e


def _preview_vm(vm_id: str, req: VMProxyRequest) -> VMRecord:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail="VM doesn't exist") from e
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        raise HTTPException(status_code=400, detail="VM is not running")
    # SSRF guard: never tunnel to sshd; the channel dest is hard-pinned to the
    # guest's own 127.0.0.1, so it cannot pivot to other VMs or the node host.
    if req.target_port == 22 or not (1 <= req.target_port <= 65535):
        raise HTTPException(status_code=400, detail="Port not allowed")

    return vm


class _PreviewResponse(StreamingResponse):
    """Also release unconsumed streams when the ASGI transport goes away."""

    def __init__(self, result, **kwargs):
        self._close = result.close
        super().__init__(result.body, status_code=result.status, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._close is not None:
                await asyncio.to_thread(self._close)


@vms_router.post("/{vm_id}/proxy", response_model=VMProxyResponse)
def proxy_ep(vm_id: str, req: VMProxyRequest) -> VMProxyResponse:
    """Proxy one HTTP request to an app listening inside the VM (binary-safe)."""
    vm = _preview_vm(vm_id, req)
    return proxy_request(vm, req)


@vms_router.post("/{vm_id}/proxy-stream")
def proxy_stream_ep(vm_id: str, req: VMProxyRequest):
    """Stream one HTTP response from an app in the VM (SSE / long-lived bodies).

    Same contract + SSRF guard as ``/proxy``, but returns a chunked
    ``StreamingResponse`` so Server-Sent Events (AI chatbots, Gradio's queue)
    reach the browser incrementally instead of being buffered until the stream
    closes.
    """
    vm = _preview_vm(vm_id, req)
    result = proxy_request_stream(vm, req)
    if not result.ok or result.body is None:
        raise HTTPException(
            status_code=result.status if result.status >= 400 else 502,
            detail=result.reason or "Preview stream not available",
        )
    # Pull content-type out of the passthrough headers (StreamingResponse owns it
    # via media_type); the rest are relayed verbatim.
    media_type = "application/octet-stream"
    passthrough: dict[str, str] = {}
    for key, value in result.headers:
        if key.lower() == "content-type":
            media_type = value
        else:
            passthrough[key] = value
    return _PreviewResponse(
        result,
        headers=passthrough,
        media_type=media_type,
    )


@vms_router.post("/{vm_id}/start-process", response_model=StartProcessResponse)
def start_process_ep(vm_id: str, req: StartProcessRequest) -> StartProcessResponse:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return StartProcessResponse(ok=False, reason="VM doesn't exist")
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return StartProcessResponse(ok=False, reason="VM is not running")

    try:
        data = start_process(vm, req.command, req.cwd)
    except Exception as e:
        return StartProcessResponse(ok=False, reason=f"Process error: {e}")
    return StartProcessResponse(**data)


@vms_router.post("/{vm_id}/process-status", response_model=ProcessStatusResponse)
def process_status_ep(vm_id: str, req: ProcessStatusRequest) -> ProcessStatusResponse:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return ProcessStatusResponse(
            ok=False, job_id=req.job_id, reason="VM doesn't exist"
        )
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return ProcessStatusResponse(
            ok=False, job_id=req.job_id, reason="VM is not running"
        )

    try:
        data = process_status(vm, req.job_id, req.lines, req.since_bytes, req.wait)
    except Exception as e:
        return ProcessStatusResponse(
            ok=False, job_id=req.job_id, reason=f"Process error: {e}"
        )
    return ProcessStatusResponse(**data)


@vms_router.post("/{vm_id}/stop-process", response_model=ProcessActionResponse)
def stop_process_ep(vm_id: str, req: ProcessRef) -> ProcessActionResponse:
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return ProcessActionResponse(
            ok=False, job_id=req.job_id, reason="VM doesn't exist"
        )
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return ProcessActionResponse(
            ok=False, job_id=req.job_id, reason="VM is not running"
        )

    try:
        data = stop_process(vm, req.job_id)
    except Exception as e:
        return ProcessActionResponse(
            ok=False, job_id=req.job_id, reason=f"Process error: {e}"
        )
    return ProcessActionResponse(**data)


@vms_router.get("/{vm_id}/download-file")
def download_file_ep(
    vm_id: str,
    path: str = Query(..., description="Absolute rute of the file"),
):
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return ElementResponse(ok=False, reason="VM doesn't exist")
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return ElementResponse(ok=False, reason="VM is not running")

    data = download_file(vm, path)
    if not data:
        return ElementResponse(ok=False, reason="Issue with the file")

    return Response(**data)


@vms_router.get("/{vm_id}/download-folder")
def download_folder_ep(
    vm_id: str,
    root: str = Query("/app", description="Dict to download"),
    prefer_fmt: str = Query(
        "zip",
        pattern="^(zip|tar\\.gz)$",
        description="Prefeer format; zip, tar, *.gz",
    ),
):
    try:
        vm: "VMRecord" = store.get(vm_id)
    except KeyError:
        return ElementResponse(ok=False, reason="VM doesn't exist")
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        return ElementResponse(ok=False, reason="VM is not running")

    data = download_folder(vm, root, prefer_fmt)
    if not data:
        return ElementResponse(ok=False, reason="Issue with the file")

    return Response(**data)
