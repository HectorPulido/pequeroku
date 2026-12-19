from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import re

import uvicorn
from starlette.websockets import WebSocketState
from fastapi import (
    Depends,
    FastAPI,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse

import isolation
import settings
from implementations import TTYBridge
from middleware.security import verify_websocket_bearer_token
from models import (
    VMRecord,
    VMState,
)
from routes.vms import store, vms_router

# ===== FastAPI app =====
app = FastAPI(title="vm-service", version="0.1.0")


@app.get("/health")
async def health():
    isolation.check_policy()
    return JSONResponse(
        {
            "ok": "True",
            "accelerator": isolation.accelerator(),
            "isolation": settings.VM_ISOLATION,
            "network": settings.VM_NETWORK,
            "private_uids": settings.VM_PRIVATE_UIDS,
        }
    )


async def _terminal_input(bridge: TTYBridge, data: str) -> None:
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raw = data

    # Consume even malformed control messages, including before SSH is ready.
    payload = raw.encode() if isinstance(raw, str) else raw
    if payload.startswith(b"__RESIZE__"):
        numbers = re.findall(rb"[0-9]+", payload[:64])
        if len(numbers) >= 2:
            width, height = map(int, numbers[:2])
            if 0 < width <= 65535 and 0 < height <= 65535:
                await bridge.resize(width, height)
        return
    await bridge.send(raw)


@app.websocket(
    "/vms/{vm_id}/tty", dependencies=[Depends(verify_websocket_bearer_token)]
)
async def tty_ws(websocket: WebSocket, vm_id: str):
    await websocket.accept()
    try:
        vm: VMRecord = await asyncio.to_thread(store.get, vm_id)
    except KeyError:
        await websocket.send_text("VM not found")
        await websocket.close()
        return
    if vm.state != VMState.running or not vm.ssh_port or not vm.ssh_user:
        await websocket.send_text("VM not running")
        await websocket.close()
        return

    bridge = TTYBridge(
        websocket,
        vm=vm,
        loop=asyncio.get_running_loop(),
    )
    bridge.start()

    try:
        while True:
            await _terminal_input(bridge, await websocket.receive_text())
    except WebSocketDisconnect:
        pass
    except Exception:
        logging.getLogger(__name__).warning(
            "Terminal failed for %s", vm_id, exc_info=True
        )
        if websocket.application_state == WebSocketState.CONNECTED:
            await websocket.close(code=1011)
    finally:
        bridge.close()


app.include_router(vms_router)

# ===== Entrypoint =====
if __name__ == "__main__":
    os.makedirs(os.path.join(settings.VM_BASE_DIR, "vms"), exist_ok=True)
    uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=False)
