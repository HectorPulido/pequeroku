import types
from unittest.mock import Mock
import pytest

import models
import implementations.ssh_cache as sc


class FakeChannel:
    def __init__(self):
        self.closed = False
        self._timeout = None

    def settimeout(self, t):
        self._timeout = t


class FakeSFTPClient:
    pass


class FakeTransport:
    def __init__(self, active=True):
        self.active = active
        self.keepalive = None
        self.sock = None

    def is_active(self):
        return self.active

    def set_keepalive(self, interval):
        self.keepalive = interval


class FakeSSHClient:
    def __init__(self):
        self._policy = None
        self.connected = False
        self.connect_args = {}
        self.exec_calls = []
        self.raise_on_exec = False
        self.channels_created = 0
        self._sftp = FakeSFTPClient()
        self._transport = FakeTransport(active=True)

    def get_transport(self):
        return self._transport

    def set_missing_host_key_policy(self, policy):
        self._policy = policy

    def connect(self, hostname, port, username, pkey, look_for_keys, **timeouts):
        self.connected = True
        self.connect_args = {
            "hostname": hostname,
            "port": port,
            "username": username,
            "pkey": pkey,
            "look_for_keys": look_for_keys,
        }

    def open_sftp(self):
        return self._sftp

    def exec_command(self, command: str):
        self.exec_calls.append(command)
        if self.raise_on_exec:
            raise RuntimeError("boom")
        # Minimal tuple-like expected by callers; they don't use the streams here
        return None, None, None

    def invoke_shell(self, width=120, height=32):
        self.channels_created += 1
        ch = FakeChannel()
        return ch

    def close(self):
        self.connected = False


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    # Reset cache per test to isolate
    cache = {}
    monkeypatch.setattr(sc, "cache_data", cache)
    return cache


@pytest.fixture
def fake_paramiko(monkeypatch):
    class DummyEd25519:
        @staticmethod
        def from_private_key_file(path):
            # any opaque object is fine
            return object()

    class DummyPolicy:
        pass

    monkeypatch.setattr(sc.paramiko, "Ed25519Key", DummyEd25519, raising=True)
    monkeypatch.setattr(
        sc.paramiko, "AutoAddPolicy", lambda: DummyPolicy(), raising=True
    )
    monkeypatch.setattr(sc.paramiko, "SSHClient", FakeSSHClient, raising=True)
    monkeypatch.setattr(sc, "verify_ssh_peer", lambda sock, pidfile: None)
    return FakeSSHClient


@pytest.fixture
def vm_record():
    return models.VMRecord(
        id="vm-1",
        state=models.VMState.running,
        workdir="/tmp",
        vcpus=1,
        mem_mib=256,
        disk_gib=5,
        ssh_port=2222,
        ssh_user="root",
    )


def test_cache_generate_by_id(monkeypatch, fake_paramiko):
    # Ensure key path exists logically (we don't read it)
    monkeypatch.setattr(sc.settings, "VM_SSH_PRIVKEY", "/fake/key", raising=False)

    out = sc.cache_ssh_and_sftp_by_id("abc", 2222, "root")
    assert "abc" in sc.cache_data
    assert isinstance(out.get("cli"), FakeSSHClient)
    assert isinstance(out.get("sftp"), FakeSFTPClient)
    assert isinstance(out.get("chan"), FakeChannel)

    cli: FakeSSHClient = out["cli"]  # type: ignore[assignment]
    assert cli.connected is True
    assert cli.connect_args["hostname"] == "127.0.0.1"
    assert cli.connect_args["port"] == 2222
    assert cli.connect_args["username"] == "root"
    # A channel was created as part of initial generation
    assert cli.channels_created == 1


def test_cache_reuse_when_valid(reset_cache, monkeypatch, fake_paramiko):
    # Preload cache with valid entries
    cli = FakeSSHClient()
    sftp = FakeSFTPClient()
    reset_cache["id1"] = {"cli": cli, "sftp": sftp}

    # If generator is called, raise to detect unexpected regeneration
    def _unexpected(*args, **kwargs):
        raise AssertionError("Generator should not be called for valid cache")

    monkeypatch.setattr(sc, "_generate_ssh_and_sftp_by_id", _unexpected, raising=True)

    data = sc.cache_ssh_and_sftp_by_id("id1", 22, "root")
    assert data["cli"] is cli
    assert data["sftp"] is sftp
    # Validity check is local (transport state); it must not run a remote command.
    assert cli.exec_calls == []


@pytest.mark.parametrize("failure", ["cli", "sftp", "inactive"])
def test_cache_regeneration_closes_old_client(reset_cache, fake_paramiko, failure):
    previous = FakeSSHClient()
    previous.connected = True
    previous._transport.active = failure != "inactive"
    entry = {"cli": previous, "sftp": FakeSFTPClient()}
    if failure in entry:
        del entry[failure]
    reset_cache["vm"] = entry
    data = sc.cache_ssh_and_sftp_by_id("vm", 2222, "root")
    assert data["cli"] is not previous
    assert isinstance(data["sftp"], FakeSFTPClient)
    assert isinstance(data["chan"], FakeChannel)
    if failure != "cli":
        assert not previous.connected


def test_open_helpers_and_generate_console(monkeypatch, fake_paramiko, vm_record):
    monkeypatch.setattr(sc.settings, "VM_SSH_PRIVKEY", "/fake/key", raising=False)

    # First call will generate and populate cache
    cli = sc.open_ssh(vm_record)
    sftp = sc.open_sftp(vm_record)
    assert isinstance(cli, FakeSSHClient)
    assert isinstance(sftp, FakeSFTPClient)

    # After generation, initial channel was created
    assert cli.channels_created == 1

    # open_ssh_and_sftp returns the same instances in order (sftp, cli)
    s, c = sc.open_ssh_and_sftp(vm_record)
    assert s is sftp
    assert c is cli

    # generate_console now opens its OWN dedicated connection (isolated from the
    # cached one used by file/exec ops), so the terminal can't be starved by AI
    # channel churn. It must NOT reuse the cached cli.
    c2, chan = sc.generate_console(vm_record)
    assert c2 is not cli
    assert isinstance(c2, FakeSSHClient)
    assert c2.connected is True
    assert isinstance(chan, FakeChannel)
    assert c2.channels_created == 1  # its own shell channel
    assert cli.channels_created == 1  # cached cli left untouched
    assert chan._timeout == 0.2  # generate_console sets a small blocking timeout


def test_console_rejects_unverified_peer_before_opening_shell(monkeypatch, vm_record):
    cli = FakeSSHClient()
    cli.connected = True
    monkeypatch.setattr(sc, "_connect", lambda port, user: cli)

    def reject_peer(sock, pidfile):
        assert pidfile == "/tmp/qemu.pid"
        raise sc.VMIdentityMismatch("Cannot verify SSH peer for VM")

    monkeypatch.setattr(sc, "verify_ssh_peer", reject_peer)
    with pytest.raises(sc.VMIdentityMismatch):
        sc.generate_console(vm_record)
    assert cli.channels_created == 0
    assert cli.connected is False


def test_exec_and_close_status_returns_exit_code():
    """exec_and_close_status drains stdout/stderr, returns the exit code, closes."""

    cli = Mock()
    stdout, stderr = Mock(), Mock()
    stdout.read.return_value, stderr.read.return_value = b"out", b"err"
    stdout.channel.recv_exit_status.return_value = 7
    cli.exec_command.return_value = None, stdout, stderr
    assert sc.exec_and_close_status(cli, "false", timeout=3) == (b"out", b"err", 7)
    stdout.channel.close.assert_called_once()
    stdout.channel.settimeout.assert_called_once_with(3)
    stdout.channel.recv_exit_status.side_effect = OSError()
    assert sc.exec_and_close_status(cli, "noop")[-1] == -1
    assert stdout.channel.close.call_count == 2


def test_clear_cache_and_clear_all(reset_cache, monkeypatch, fake_paramiko):
    # Populate some entries
    reset_cache["x"] = {"cli": FakeSSHClient(), "sftp": FakeSFTPClient()}
    reset_cache["y"] = {"cli": FakeSSHClient(), "sftp": FakeSFTPClient()}

    sc.clear_cache("x")
    assert "x" not in sc.cache_data

    sc.clear_all_cache()
    assert sc.cache_data == {}


def test_console_retries_only_early_disconnect(monkeypatch, vm_record):
    first, second = Mock(), Mock()
    first.connect.side_effect = sc.paramiko.SSHException(
        "Error reading SSH protocol banner"
    )
    clients = Mock(side_effect=[first, second])
    monkeypatch.setattr(sc.paramiko, "SSHClient", clients)
    monkeypatch.setattr(sc, "load_pkey", Mock())
    monkeypatch.setattr(sc.time, "sleep", Mock())
    verify = Mock()
    monkeypatch.setattr(sc, "assert_vm_identity", verify)
    cli, _ = sc.generate_console(vm_record)
    assert cli is second
    first.close.assert_called_once()
    first.invoke_shell.assert_not_called()
    verify.assert_called_once_with(second, vm_record.workdir)
    second.invoke_shell.assert_called_once()


@pytest.mark.parametrize("failure", [sc.paramiko.AuthenticationException(), EOFError()])
def test_handshake_retries_at_most_once_and_never_on_bad_credentials(
    monkeypatch, failure
):
    attempt = Mock(side_effect=failure)
    monkeypatch.setattr(sc, "_handshake", attempt)
    monkeypatch.setattr(sc, "load_pkey", Mock())
    monkeypatch.setattr(sc.time, "sleep", Mock())
    with pytest.raises(type(failure)):
        sc._connect(2222, "root")
    assert attempt.call_count == (2 if isinstance(failure, EOFError) else 1)
