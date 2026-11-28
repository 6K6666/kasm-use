"""kasm_exec, kasm_upload and kasm_download against a fake desktop that runs the shell locally."""
import base64
import json
import os
import shlex
import subprocess

import pytest

from kasm_use import tools

SID = "c" * 32


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    exec_dir = tmp_path / "exec"
    calls = []
    monkeypatch.delenv("KASM_SESSION_STATE_FILE", raising=False)
    monkeypatch.delenv("KASM_SESSION_STATUS_DIR", raising=False)
    monkeypatch.setenv("KASM_USER_ID", "owner")
    monkeypatch.setattr(tools, "_STATE_LOADED", True)
    monkeypatch.setattr(tools, "_SESSIONS", {SID: {"started": 1.0, "workspace": "Ubuntu Noble", "image_id": "i" * 32,
                                                   "username": "u", "session_token": "t", "path": "desktop/x/vnc"}})
    monkeypatch.setattr(tools, "EXEC_DIR", str(exec_dir))
    monkeypatch.setattr(tools, "_keepalive", lambda kid: None)

    def call(endpoint, **payload):
        assert endpoint == "exec_command_kasm"
        assert payload["kasm_id"] == SID and payload["user_id"] == "owner"
        assert payload["exec_config"]["user"] == "1000"  # never root
        argv = shlex.split(payload["exec_config"]["cmd"])
        assert argv[:2] == ["bash", "-c"] and len(argv) == 3
        calls.append(argv[2])
        subprocess.run(argv, cwd=tmp_path, timeout=60, check=False)
        return {"kasm": {}}

    def fetch(kid, name, limit):
        f = exec_dir / name
        if not f.exists():
            return None
        data = f.read_bytes()
        if len(data) > limit:
            raise RuntimeError("too much")
        return data

    monkeypatch.setattr(tools, "_call", call)
    monkeypatch.setattr(tools, "_fetch", fetch)
    return {"dir": exec_dir, "calls": calls, "tmp": tmp_path}


def run(fn, **args):
    return json.loads(fn({"session_id": SID, **args}))


def test_exec_returns_output_and_exit_code_and_cleans_up(desktop):
    r = run(tools.kasm_exec, command="echo 'it''s' $((1+2)); echo err >&2; exit 3")
    assert r["ok"] and r["exit_code"] == 3
    assert r["stdout"] == "its 3\n" and r["stderr"] == "err\n"
    assert not [f for f in os.listdir(desktop["dir"]) if not f.endswith(".sh")]


def test_exec_truncates_long_output_and_reports_the_size(desktop, monkeypatch):
    monkeypatch.setattr(tools, "EXEC_OUTPUT_BYTES", 10)
    r = run(tools.kasm_exec, command="printf '%050d' 0")
    assert r["stdout"] == "0" * 10 and r["stdout_truncated_from_bytes"] == 50


def test_exec_stops_at_its_timeout(desktop):
    r = run(tools.kasm_exec, command="sleep 20", timeout_seconds=1)
    assert r["ok"] and r["exit_code"] == 124 and r["timed_out"] is True


def test_exec_refuses_windows_and_macos_desktops(desktop, monkeypatch, tmp_path):
    tools._SESSIONS[SID]["transport"] = "guac"
    assert "only in Linux desktops" in run(tools.kasm_exec, command="id")["error"]
    del tools._SESSIONS[SID]["transport"]
    monkeypatch.setattr(tools, "_status_file", lambda kid: str(tmp_path / "s.json"))
    monkeypatch.setattr(tools, "_ready_session", lambda args: SID)
    assert "only in Linux desktops" in run(tools.kasm_exec, command="id")["error"]


def test_exec_refuses_a_session_it_does_not_control(desktop):
    r = json.loads(tools.kasm_exec({"session_id": "d" * 32, "command": "id"}))
    assert not r["ok"] and "only controls sessions tracked" in r["error"]


@pytest.mark.parametrize("data", [b"", b"hello\n", bytes(range(256)) * 700])
def test_upload_then_download_round_trips(desktop, monkeypatch, data):
    monkeypatch.setattr(tools, "CHUNK_BYTES", 50_000)  # several parts for the large case
    target = str(desktop["tmp"] / "work" / "sub" / "f.bin")
    up = run(tools.kasm_upload, path=target, content_base64=base64.b64encode(data).decode())
    assert up["ok"] and up["bytes"] == len(data)
    with open(target, "rb") as f:
        assert f.read() == data
    down = run(tools.kasm_download, path=target)
    assert down["ok"] and down["bytes"] == len(data)
    got = down["text"].encode() if "text" in down else base64.b64decode(down["content_base64"])
    assert got == data


def test_upload_text_and_argument_checks(desktop):
    target = str(desktop["tmp"] / "notes.txt")
    assert run(tools.kasm_upload, path=target, text="héllo 'quoted' $HOME\n")["ok"]
    assert open(target, encoding="utf-8").read() == "héllo 'quoted' $HOME\n"
    assert not run(tools.kasm_upload, path=target)["ok"]
    assert not run(tools.kasm_upload, path=target, text="a", content_base64="YQ==")["ok"]
    assert not run(tools.kasm_upload, path=target, content_base64="not base64!")["ok"]


def test_download_missing_or_too_large(desktop, monkeypatch):
    assert "No readable file" in run(tools.kasm_download, path=str(desktop["tmp"] / "nope"))["error"]
    big = desktop["tmp"] / "big"
    big.write_bytes(b"x" * 100)
    monkeypatch.setattr(tools, "FILE_MAX_BYTES", 50)
    assert "more than the 50" in run(tools.kasm_download, path=str(big))["error"]


def test_exec_shell_refuses_quotes():
    with pytest.raises(ValueError):
        tools._exec_shell(SID, "echo 'x'")
