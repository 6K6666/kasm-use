"""Kasm 1.19 explicit persistent-profile launch request tests. No live API."""
import json
import os
import pytest

os.environ.setdefault("KASM_API_URL", "https://kasm.invalid")
os.environ.setdefault("KASM_API_KEY", "k")
os.environ.setdefault("KASM_API_KEY_SECRET", "s")
os.environ.setdefault("KASM_USER_ID", "u")
from kasm_use import tools


IMAGES = [{"image_id": "dev", "name": "homelab/ubuntu-noble-desktop:1.19.0-ca1",
           "friendly_name": "AI Agent Development", "enabled": True}]


@pytest.fixture
def launch(monkeypatch):
    calls = []
    def fake_call(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        if endpoint == "get_images":
            return {"images": IMAGES}
        if endpoint == "request_kasm":
            return {"kasm_id": "a" * 32, "session_token": "offline-token",
                    "username": "test-only"}
        if endpoint == "get_kasm_status":
            return {"kasm": {"operational_status": "running"}}
        return {}
    monkeypatch.setattr(tools, "_call", fake_call)
    monkeypatch.setattr(tools, "_user", lambda: "test-user")
    tools._SESSIONS.clear()
    yield calls
    tools._SESSIONS.clear()


def _request(calls):
    rows = [kw for op, kw in calls if op == "request_kasm"]
    assert len(rows) == 1
    return rows[0]


def test_explicit_enabled_is_sent_to_kasm(launch):
    result = json.loads(tools.kasm_start({
        "workspace": "AI Agent Development", "persistent_profile_mode": "Enabled"}))
    assert result["ok"] is True
    req = _request(launch)
    assert req == {"image_id": "dev", "user_id": "test-user",
                   "enable_sharing": False, "persistent_profile_mode": "Enabled"}


def test_explicit_disabled_is_supported(launch):
    result = json.loads(tools.kasm_start({
        "workspace": "AI Agent Development", "persistent_profile_mode": "Disabled"}))
    assert result["ok"] is True
    assert _request(launch)["persistent_profile_mode"] == "Disabled"


def test_omitted_mode_preserves_legacy_call(launch):
    result = json.loads(tools.kasm_start({"workspace": "AI Agent Development"}))
    assert result["ok"] is True
    assert "persistent_profile_mode" not in _request(launch)


@pytest.mark.parametrize("mode", ["Reset", "enabled", "", True, 1, [], {}])
def test_reset_and_invalid_modes_never_reach_api(launch, mode):
    out = json.loads(tools.kasm_start({
        "workspace": "AI Agent Development", "persistent_profile_mode": mode}))
    assert out["ok"] is False
    assert "persistent_profile_mode" in out["error"]
    assert not any(op == "request_kasm" for op, _ in launch)


def test_schema_never_offers_reset():
    row = next(x for x in tools._TOOLS if x[0] == "kasm_start")
    schema = row[3]
    assert schema["properties"]["persistent_profile_mode"]["enum"] == [
        "Enabled", "Disabled"]
    assert "Reset" not in schema["properties"]["persistent_profile_mode"]["enum"]


# ------------------------------------------------------------ github: true (0.7.0)
def test_github_passes_the_token_and_git_config_as_launch_environment(launch, monkeypatch):
    monkeypatch.setenv("KASM_GITHUB_TOKEN", "ghp_test")
    monkeypatch.setenv("KASM_GIT_NAME", "Claude agent")
    result = json.loads(tools.kasm_start({"workspace": "AI Agent Development", "github": True}))
    assert result["ok"] is True
    env = _request(launch)["environment"]
    assert env["GITHUB_TOKEN"] == env["GH_TOKEN"] == "ghp_test"
    assert env["GIT_CONFIG_COUNT"] == "3" and env["GIT_CONFIG_VALUE_1"] == "Claude agent"
    # The token never appears in a command Kasm would log: only the launch environment carries it.
    assert all("ghp_test" not in json.dumps(kw) for op, kw in launch if op != "request_kasm")


def test_github_without_a_configured_token_refuses_before_launching(launch, monkeypatch):
    monkeypatch.delenv("KASM_GITHUB_TOKEN", raising=False)
    result = json.loads(tools.kasm_start({"workspace": "AI Agent Development", "github": True}))
    assert result["ok"] is False and "KASM_GITHUB_TOKEN" in result["error"]
    assert not [op for op, _ in launch if op == "request_kasm"]


def test_github_is_refused_for_a_controller_prepared_desktop(launch, monkeypatch):
    monkeypatch.setenv("KASM_GITHUB_TOKEN", "ghp_test")
    monkeypatch.setenv("KASM_STATUS_WORKSPACE_IDS", "dev")
    result = json.loads(tools.kasm_start({"workspace": "AI Agent Development", "github": True}))
    assert result["ok"] is False and "only in Linux desktops" in result["error"]


def test_github_environment_makes_git_answer_with_the_token(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setenv("KASM_GITHUB_TOKEN", "ghp_test")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **tools._github_environment()}
    out = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                         capture_output=True, text=True, env=env, timeout=10).stdout
    assert "username=x-access-token" in out and "password=ghp_test" in out
    name = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True, env=env).stdout
    assert name.strip() == "Kasm agent"
