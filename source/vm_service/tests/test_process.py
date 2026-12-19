from contextlib import nullcontext
from unittest.mock import MagicMock, Mock

import pytest

from implementations import process


@pytest.fixture
def guest(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(process, "borrow", lambda vm: nullcontext(conn))
    monkeypatch.setattr(process, "_new_job_id", lambda: "job")
    return conn


@pytest.mark.parametrize("response", [OSError("connection lost"), ("", "")])
def test_recover_job_without_launching_it_twice(guest, monkeypatch, response):
    run = Mock(side_effect=[("", ""), response, ("123\n", "")])
    monkeypatch.setattr(process, "_run", run)
    job = process.start_process(Mock(), "echo first\necho second", "/some dir")
    assert job["ok"] and job["pid"] == 123
    commands = [c.args[1] for c in run.call_args_list]
    assert sum("setsid" in c for c in commands) == 1
    assert commands[1].startswith("cd '/some dir' || exit 1; setsid")
    assert commands[-1].startswith("cat /app/.pequenin/jobs/job.pid")
    guest.sftp.file.return_value.__enter__.return_value.write.assert_called_once_with(
        "#!/usr/bin/env bash\necho first\necho second\n"
    )


def test_failed_recovery_preserves_original_error(guest, monkeypatch):
    monkeypatch.setattr(
        process, "_run", Mock(side_effect=[OSError("link down"), OSError()])
    )
    job = process.start_process(Mock(), "echo ok")
    assert not job["ok"] and job["pid"] is None and "link down" in str(job["reason"])


@pytest.mark.parametrize("output", ["", "0", "1", "-1", "unknown"])
def test_no_valid_pid(output):
    assert process._parse_pid(output) is None


def test_process_endpoints_and_delta_log(client, auth_header, guest, monkeypatch):
    execute = Mock(
        side_effect=[
            (b"", b""),
            (b"123\n", b""),
            (b"STATUS running 123\nSIZE 7\n---LOG---\nabc\n", b""),
            (b"STOPPED\n", b""),
            (b"STATUS exited 123\nSIZE 7\n---LOG---\n12\nabc\n", b""),
            (b"NOJOB\n", b""),
        ]
    )
    monkeypatch.setattr(process, "exec_and_close", execute)

    def post(path, **data):
        response = client.post("/vms/" + path, headers=auth_header, json=data)
        response.raise_for_status()
        return response.json()

    vm = post("", vcpus=1, mem_mib=512, disk_gib=5)["id"] + "/"
    job = post(vm + "start-process", command="echo abc")
    assert job["ok"] and job["pid"] == 123
    ref = dict(job_id=job["job_id"])
    status = post(vm + "process-status", **ref, since_bytes=3, wait=500)
    assert status["status"] == "running" and status["log"] == "abc"
    assert status["log_size"] == 7
    assert "tail -c +4 " in execute.call_args.args[1]
    assert execute.call_args.args[2] == 255
    assert post(vm + "stop-process", **ref)["ok"]
    status = post(vm + "process-status", **ref, lines=2)
    assert status["status"] == "exited" and status["log"] == "12\nabc"
    assert "tail -n 2 " in execute.call_args.args[1]
    assert not post(vm + "stop-process", **ref)["ok"]

    post(vm + "actions", action="stop")
    for route, body in [
        ("start-process", {"command": "test"}),
        ("process-status", ref),
        ("stop-process", ref),
    ]:
        assert not post(vm + route, **body)["ok"]
        assert not post("missing/" + route, **body)["ok"]
    assert execute.call_count == 6
