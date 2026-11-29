"""Exercise the live workspace allow-list and its public error responses."""
import errno
import json
import os

os.environ.setdefault("KASM_API_URL", "https://kasm.invalid")
os.environ.setdefault("KASM_API_KEY", "k")
os.environ.setdefault("KASM_API_KEY_SECRET", "s")
os.environ.setdefault("KASM_USER_ID", "u")

import pytest
from kasm_use import tools


IMAGES = [
    {"friendly_name": name, "enabled": True}
    for name in ("Ubuntu Noble", "Browser QA", "Windows 11 Disposable")
]


@pytest.fixture
def allow_file(tmp_path, monkeypatch):
    path = tmp_path / "allow"
    monkeypatch.setenv("KASM_WORKSPACE_ALLOW_FILE", str(path))
    monkeypatch.delenv("KASM_WORKSPACE_ALLOW", raising=False)
    return path


def test_allow_file_lists_names(allow_file):
    allow_file.write_text(" ubuntu noble \nBrowser QA\n")
    assert tools._allowed(IMAGES) == IMAGES[:2]


def test_allow_file_reread_each_call(allow_file):
    allow_file.write_text("Ubuntu Noble")
    assert tools._allowed(IMAGES) == [IMAGES[0]]
    replacement = allow_file.with_name("replacement")
    replacement.write_text("Browser QA, Windows 11 Disposable")
    replacement.replace(allow_file)
    assert tools._allowed(IMAGES) == IMAGES[1:]


def test_allow_file_star_allows_all(allow_file):
    allow_file.write_text("*\n")
    assert tools._allowed(IMAGES) == IMAGES
    allow_file.write_text("*\nBrowser QA")  # a * line wins over names beside it
    assert tools._allowed(IMAGES) == IMAGES
    allow_file.write_text("Browser QA,*")  # * inside a comma list is not the wildcard
    assert tools._allowed(IMAGES) == [IMAGES[1]]


def test_env_star_is_not_a_wildcard(monkeypatch):
    monkeypatch.delenv("KASM_WORKSPACE_ALLOW_FILE", raising=False)
    monkeypatch.setenv("KASM_WORKSPACE_ALLOW", "Browser QA,*")
    assert tools._allowed(IMAGES) == [IMAGES[1]]


def test_allow_file_empty_allows_nothing(allow_file):
    allow_file.write_text("")
    assert tools._allowed(IMAGES) == []


def test_allow_file_missing_fails_closed(allow_file):
    with pytest.raises(ValueError) as exc:
        tools._allowed(IMAGES)
    assert str(exc.value).startswith(f"Workspace allow-list file {allow_file} cannot be read: ")
    assert os.strerror(errno.ENOENT) in str(exc.value)


def test_allow_file_overrides_env(allow_file, monkeypatch):
    allow_file.write_text("Browser QA")
    monkeypatch.setenv("KASM_WORKSPACE_ALLOW", "Ubuntu Noble")
    assert tools._allowed(IMAGES) == [IMAGES[1]]


@pytest.mark.parametrize(("handler", "args"), [
    (tools.kasm_list, {}),
    (tools.kasm_start, {"workspace": "Ubuntu Noble"}),
])
def test_missing_allow_file_returns_tool_error(allow_file, monkeypatch, handler, args):
    monkeypatch.delenv("KASM_SESSION_STATE_FILE", raising=False)
    monkeypatch.setattr(tools, "_call", lambda endpoint, **kwargs: {"get_images": {"images": IMAGES}}[endpoint])
    result = json.loads(handler(args))
    assert result["ok"] is False
    assert result["error"].startswith(f"Workspace allow-list file {allow_file} cannot be read: ")
