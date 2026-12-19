import logging
from pathlib import Path
import socket
import time
from typing import cast

import paramiko

import settings
from models import VMRecord
from qemu_manager.crypto import load_pkey
from qemu_manager.ssh_peer import VMIdentityMismatch, verify_ssh_peer


logger = logging.getLogger(__name__)

cache_data: dict[
    str, dict[str, paramiko.SSHClient | paramiko.SFTPClient | paramiko.Channel | None]
] = {}


def exec_and_close(
    cli: paramiko.SSHClient, command: str, timeout: float | None = None
) -> tuple[bytes, bytes]:
    """Use the same channel cleanup for commands that ignore the exit code."""
    out, err, _ = exec_and_close_status(cli, command, timeout)
    return out, err


def exec_and_close_status(
    cli: paramiko.SSHClient, command: str, timeout: float | None = None
) -> tuple[bytes, bytes, int]:
    """Drain both streams, read the exit code and always release the channel.

    The status is read with ``channel.recv_exit_status()`` AFTER stdout/stderr are
    fully drained, so the command has already finished and the call returns
    immediately (no extra round-trip). On any error reading the status (e.g. a
    test fake without the method) we fall back to ``-1`` rather than raising, so
    the caller always gets a usable exit code.
    """
    _, stdout, stderr = cli.exec_command(command)
    try:
        if timeout is not None:
            try:
                stdout.channel.settimeout(timeout)
            except Exception:
                pass
        out = stdout.read()
        err = stderr.read()
        try:
            code = int(stdout.channel.recv_exit_status())
        except Exception:
            code = -1
    finally:
        try:
            stdout.channel.close()
        except Exception:
            pass
    return out, err, code


def assert_vm_identity(cli: paramiko.SSHClient, workdir: str) -> None:
    transport = cli.get_transport()
    if transport is None:
        raise VMIdentityMismatch("Cannot verify SSH peer for VM")
    verify_ssh_peer(transport.sock, str(Path(workdir) / "qemu.pid"))


def clear_cache(vm_id: str):
    cached = cache_data.pop(vm_id, {})
    for key in ("chan", "sftp", "cli"):
        resource = cached.get(key)
        if resource is not None:
            try:
                resource.close()
            except Exception:
                logger.debug(
                    "Failed to close cached %s for VM %s", key, vm_id, exc_info=True
                )


def clear_all_cache():
    for vm_id in list(cache_data):
        clear_cache(vm_id)


def finalize_and_cache(container_id: str, cli: paramiko.SSHClient):
    """Legacy cache entry. The caller has already tuned and verified the client."""
    sftp = cli.open_sftp()

    chan = cli.invoke_shell(width=120, height=32)
    chan.settimeout(0.0)

    cache_data[container_id] = {"cli": cli, "sftp": sftp, "chan": chan}

    return cli, sftp, chan


def _connect(ssh_port: int | None, ssh_user: str | None) -> paramiko.SSHClient:
    """Open and TCP-tune a fresh SSH connection (no caching, no channels)."""
    if not ssh_port or not ssh_user:
        raise VMIdentityMismatch("VM has no assigned SSH endpoint")
    # Use the shared multi-format loader (Ed25519/RSA/ECDSA) instead of hardcoding
    # Ed25519Key: prod's VM_SSH_PRIVKEY is not necessarily an ed25519 key, and a
    # hardcoded Ed25519Key.from_private_key_file raises SSHException("Invalid key")
    # for RSA/ECDSA keys. wait_ssh already loads the key via load_pkey, so the pool
    # and the interactive console must do the same to stay consistent.
    key = load_pkey(settings.VM_SSH_PRIVKEY)
    # cloud-init can restart sshd just after the first successful probe.
    # Retry only initial negotiation, before any channel or command exists.
    started = time.monotonic()
    try:
        cli = _handshake(ssh_port, ssh_user, key)
    except (paramiko.AuthenticationException, paramiko.BadHostKeyException):
        raise
    except (ConnectionError, EOFError, paramiko.SSHException):
        if time.monotonic() - started >= 5:
            raise
        time.sleep(0.5)
        cli = _handshake(ssh_port, ssh_user, key)
    try:
        transport = cli.get_transport()
        if transport is not None:
            try:
                transport.set_keepalive(30)
            except Exception:
                pass
            tsock = getattr(transport, "sock", None)
            if tsock is not None:
                tsock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception as e:
        print("Could not tune SSH transport:", e)
    return cli


def _handshake(ssh_port: int, ssh_user: str, key) -> paramiko.SSHClient:
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(
            "127.0.0.1",
            port=ssh_port,
            username=ssh_user,
            pkey=key,
            look_for_keys=False,
            timeout=10,
            banner_timeout=30,
            auth_timeout=30,
        )
    except Exception:
        cli.close()
        raise
    return cli


def _generate_ssh_and_sftp_by_id(
    container_id: str,
    ssh_port: int | None,
    ssh_user: str | None,
):
    print("Generating cache for: ", container_id)
    workdir = Path(settings.VM_BASE_DIR) / "vms" / container_id
    cli = _connect(ssh_port, ssh_user)
    try:
        assert_vm_identity(cli, str(workdir))
        return finalize_and_cache(container_id, cli)
    except Exception:
        cli.close()
        raise


def cache_ssh_and_sftp_by_id(
    container_id: str,
    ssh_port: int | None,
    ssh_user: str | None,
):
    data = cache_data.get(container_id, {})
    cli = cast(paramiko.SSHClient | None, data.get("cli"))
    if cli is not None and data.get("sftp") is not None:
        try:
            transport = cli.get_transport()
            if transport is not None and transport.is_active():
                return data
        except Exception:
            logger.debug("SSH transport is unavailable", exc_info=True)

    clear_cache(container_id)
    _generate_ssh_and_sftp_by_id(container_id, ssh_port, ssh_user)
    return cache_data[container_id]


def cache_ssh_and_sftp(container: VMRecord):
    return cache_ssh_and_sftp_by_id(
        container.id, container.ssh_port, container.ssh_user
    )


def open_ssh(container: VMRecord):
    val = cache_ssh_and_sftp(container)
    return cast(paramiko.SSHClient, val["cli"])


def open_sftp(container: VMRecord):
    val = cache_ssh_and_sftp(container)
    return cast(paramiko.SFTPClient, val["sftp"])


def open_ssh_and_sftp(container: VMRecord):
    val = cache_ssh_and_sftp(container)
    sftp = cast(paramiko.SFTPClient, val["sftp"])
    cli = cast(paramiko.SSHClient, val["cli"])
    return sftp, cli


def generate_console(container: VMRecord):
    """Open a DEDICATED SSH connection for the interactive terminal.

    The terminal must NOT share the cached connection used by the AI/editor file
    & exec operations. A burst of agent tool calls churns channels on that shared
    connection and can exhaust the VM sshd's ``MaxSessions``; once that happens
    every new ``open_channel`` fails with ``ChannelException(2, 'Connect failed')``
    — including the terminal's ``invoke_shell`` (which is exactly how the terminal
    died under AI load). Its own connection gives the terminal an independent
    session budget, so heavy AI activity can never knock it offline.
    """
    cli = _connect(container.ssh_port, container.ssh_user)

    # Never open a terminal onto the wrong VM: if the port hosts a different vm_id
    # (collision), refuse instead of handing the user someone else's machine.
    try:
        assert_vm_identity(cli, container.workdir)
        chan = cli.invoke_shell(width=120, height=32)
        chan.settimeout(0.2)
    except Exception:
        try:
            cli.close()
        except Exception:
            pass
        raise

    return cli, chan
