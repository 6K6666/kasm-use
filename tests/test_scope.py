"""Scope rules: tools act only on sessions this process started. No Kasm server needed."""
import json
import os

os.environ.setdefault("KASM_API_URL", "https://kasm.invalid")
os.environ.setdefault("KASM_API_KEY", "k")
os.environ.setdefault("KASM_API_KEY_SECRET", "s")
os.environ.setdefault("KASM_USER_ID", "u")

import pytest

from kasm_use import tools


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("KASM_SESSION_STATE_FILE", raising=False)
    tools._SESSIONS.clear()
    tools._LAST_SHOT.clear()
    tools._STATE_LOADED = False
    tools._STATE_PATH = None
    calls = []
    monkeypatch.setattr(tools, "_call", lambda ep, **kw: calls.append((ep, kw)) or {})
    monkeypatch.setattr(tools, "_session", lambda kid: pytest.fail("must not open VNC for a foreign session"))
    yield calls
    tools._STATE_LOADED = False
    tools._STATE_PATH = None


FOREIGN = "1b1a2009-c172-439f-9c0a-13110a5d9098"


@pytest.mark.parametrize("tool,args", [
    (tools.kasm_look, {"wait_seconds": 0}),
    (tools.kasm_click, {"x": 1, "y": 1}),
    (tools.kasm_drag, {"from_x": 1, "from_y": 1, "to_x": 2, "to_y": 2}),
    (tools.kasm_type, {"text": "hi"}),
    (tools.kasm_key, {"keys": "Return"}),
    (tools.kasm_scroll, {}),
    (tools.kasm_stop, {}),
])
def test_foreign_session_refused(clean, tool, args):
    out = json.loads(tool({**args, "session_id": FOREIGN}))
    assert out["ok"] is False and "only controls sessions tracked" in out["error"]
    assert not any(ep == "destroy_kasm" for ep, _ in clean)  # nothing was stopped


def test_no_sessions_means_nothing_to_act_on(clean):
    out = json.loads(tools.kasm_stop({}))
    assert out["ok"] is False and "kasm_start" in out["error"]
    assert not clean


def test_own_session_is_resolved_with_or_without_dashes():
    tools._SESSIONS["1b1a2009c172439f9c0a13110a5d9098"] = {"started": 1, "workspace": "Chrome"}
    assert tools._resolve_session({"session_id": FOREIGN}) == "1b1a2009c172439f9c0a13110a5d9098"
    assert tools._resolve_session({}) == "1b1a2009c172439f9c0a13110a5d9098"


def test_with_two_sessions_of_its_own_a_call_must_say_which():
    """Until 0.5.9 the later one was assumed; an input meant for one desktop went to the other."""
    tools._SESSIONS["aaa"] = {"started": 1, "workspace": "Chrome"}
    tools._SESSIONS["bbb"] = {"started": 2, "workspace": "Terminal"}
    tools._MINE.update(tools._SESSIONS)  # both started by this process
    with pytest.raises(RuntimeError, match=r"You have 2 sessions, so say which one\. Pass session_id: aaa \(Chrome\), bbb \(Terminal\)\."):
        tools._resolve_session({})
    assert tools._resolve_session({"session_id": "bbb"}) == "bbb"


def test_no_screenshot_api_or_xdotool_left():
    src = open(tools.__file__).read()
    for gone in ("get_kasm_screenshot", "xdotool getdisplaygeometry"):
        assert gone not in src


def test_exec_api_is_used_only_through_one_non_root_helper():
    src = open(tools.__file__).read()
    # 0.6.0 brings exec back for kasm_exec/upload/download, through _exec_shell only, as UID 1000.
    assert src.count('"exec_command_kasm"') == 1
    assert '"user": "1000"' in src
