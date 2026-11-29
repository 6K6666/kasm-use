"""Kasm Workspaces desktop control tools — work with any stock Kasm image.

Shared by the MCP server (kasm_use.server) and the Hermes Agent plugin (register() below).

Container desktops use the KasmVNC proxy. Server Workspaces use the optional
Guacamole browser transport for screenshots and input.

Scope: tools control tracked sessions only. A configured pilot may explicitly claim its own
dashboard sessions from one workspace, and an instance that sets KASM_ATTACH may take over any
running session its own Kasm user launched from the dashboard. Two Kasm facts make
that the important boundary:
- A Kasm API key is server-wide. With the permissions kasm-use needs it can list, view and stop any
  user's sessions, and "Users Auth Session" lets it log in on behalf of any user.
- The session_token request_kasm returns is a login token for KASM_USER_ID, not for one session:
  it opens every session that user has.
So kasm-use checks the pilot's owner and workspace before requesting a login link,
never returns tokens or keys to the model, and
doesn't use Kasm's exec or screenshot APIs at all.

Environment settings:
  KASM_API_URL, KASM_API_KEY, KASM_API_KEY_SECRET  - a Kasm API key (see README for permissions)
  KASM_USER_ID       - the Kasm user sessions are created for, so the owner can watch/take over
  KASM_VERIFY_TLS    - "false" to accept a self-signed Kasm certificate (default: verify)
  KASM_WORKSPACE_ALLOW - optional comma-separated workspace names; only these are listed and startable
  KASM_WORKSPACE_ALLOW_FILE - overrides KASM_WORKSPACE_ALLOW with a file read on every list or start.
                       Separate names with commas or newlines. A line that is just * allows all enabled workspaces.
                       An empty file allows none, and an unreadable file returns an error.
  KASM_USE_SCREEN    - optional WIDTHxHEIGHT asked of each new desktop (default: the image's own size)
  KASM_ATTACH        - "true" lets kasm_attach take over sessions KASM_USER_ID launched from the
                       dashboard, and kasm_list show them (default: off). Meant for an account
                       that exists for the agent: every session of that user becomes reachable.
  KASM_PILOT_WORKSPACE_ID, KASM_SESSION_STATUS_DIR - optional; sessions of that one workspace
                       take their readiness from <dir>/<session_id>.json, written by whatever
                       prepares the desktop (see README)
  KASM_STATUS_WORKSPACE_IDS - optional comma-separated image IDs of further such workspaces

Coordinates: every click/scroll uses the coordinate space of the most recent kasm_look image for
that session. The desktop resizes when someone opens the session in their browser, so clicks are
scaled to the size VNC reports on each connection.
"""
from __future__ import annotations

import base64
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
import hashlib
import json
import math
import os
import re
import secrets
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import guac, vnc

TOOLSET = "kasm"
_REQUIRED_ENV = ["KASM_API_URL", "KASM_API_KEY", "KASM_API_KEY_SECRET", "KASM_USER_ID"]
_CTX = (ssl.create_default_context() if os.environ.get("KASM_VERIFY_TLS", "true").lower() not in ("0", "false", "no")
        else ssl._create_unverified_context())

# Sessions started by this process, or restored from its owner-only state file. Tokens remain in
# memory only; the optional state file stores session IDs and display metadata, never login tokens.
_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
_STATE_LOADED = False
_STATE_PATH: str | None = None
# Shared state file bookkeeping: the session IDs last seen in the file, and the ones this process
# stopped (or saw end), which must not be adopted again from a copy another process still holds.
_PERSISTED: set[str] = set()
_STOPPED: set[str] = set()
# Sessions this process started, claimed, or was asked for by ID. A call that names no session
# means one of these, never a session another client process put in the shared state file.
_MINE: set[str] = set()
_STATE_VERSION = 1

# kasm_id -> (image_width, image_height) of the last screenshot shown to the model.
_LAST_SHOT: dict[str, tuple[int, int]] = {}
# Sessions whose desktop has drawn something at least once while this process watched.
_VISIBLE: set[str] = set()
START_READY_SECONDS = 20
# kasm_start answers within this, with state "preparing" when the desktop is not up yet: a public
# proxy cuts a response at 100 s.
# shortcut: only the waits between attempts are bounded; one connection attempt already under way
# may add its 20 s socket timeout. Probe in a thread if a hung desktop ever outlasts the proxy.
START_BUDGET_SECONDS = 60
# Kasm destroys a session whose keepalive runs out (one hour by default), and only a viewer's browser
# renews it. kasm-use renews it for each session it connects to, at most this often.
KEEPALIVE_SECONDS = 300
_KEPT: dict[str, float] = {}
_KEEPALIVE_WARNED: set[str] = set()
STATUS_GRACE_SECONDS = 60  # how long a status-file session may go unreported before it has failed
STATUS_APPEAR_SECONDS = 10  # how long kasm_start waits for a status-file session's first report
STATUS_STALE_SECONDS = 900  # a queued or preparing status nobody has rewritten for this long is a dead controller
SLOW_STEP_FACTOR = 2  # a step this many times longer than usual (plus a minute) is called slow


# ----------------------------------------------------------------------------------- API
def _call(endpoint: str, **payload):
    body = dict(api_key=os.environ["KASM_API_KEY"], api_key_secret=os.environ["KASM_API_KEY_SECRET"], **payload)
    req = urllib.request.Request(
        f"{os.environ['KASM_API_URL'].rstrip('/')}/api/public/{endpoint}",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        data = urllib.request.urlopen(req, timeout=120, context=_CTX).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Kasm {endpoint} HTTP {e.code}: {e.read()[:200]!r}") from None
    parsed = json.loads(data or b"{}")
    if isinstance(parsed, dict) and parsed.get("error_message"):
        raise RuntimeError(f"Kasm {endpoint}: {parsed['error_message']}")
    return parsed


def _web(endpoint: str, **payload):
    """A call Kasm's web client makes as the session's own user, with its login token (not the API key)."""
    req = urllib.request.Request(
        f"{os.environ['KASM_API_URL'].rstrip('/')}/api/{endpoint}",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        reply = json.loads(urllib.request.urlopen(req, timeout=10, context=_CTX).read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Kasm {endpoint} HTTP {e.code}") from None  # never the body: it may echo the token
    if isinstance(reply, dict) and reply.get("error_message"):
        raise RuntimeError(f"Kasm {endpoint} was refused")
    return reply


def _user() -> str:
    return os.environ["KASM_USER_ID"]


def _kid(kasm_id: str) -> str:
    return str(kasm_id).replace("-", "").strip().lower()


def _ok(**fields) -> str:
    return json.dumps({"ok": True, **fields})


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg})


def _session_state_path() -> str | None:
    configured = os.environ.get("KASM_SESSION_STATE_FILE")
    if not configured:
        return None
    path = os.path.abspath(os.path.expanduser(configured))
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    info = os.stat(parent, follow_symlinks=False)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or os.path.realpath(parent) != parent
    ):
        raise RuntimeError("KASM_SESSION_STATE_FILE must be inside an owner-only, non-symlink directory.")
    return path


def _read_state(path: str) -> dict[str, dict]:
    """The session records in the state file, validated. Empty when the file does not exist yet."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    except OSError:
        raise RuntimeError("Kasm session state must be a private regular file.") from None

    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_nlink != 1
            or info.st_size > 1_048_576
        ):
            raise RuntimeError("Kasm session state must be a private regular file.")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            saved = json.load(stream)
    except (OSError, ValueError, TypeError):
        raise RuntimeError("Kasm session state is unreadable or invalid.") from None
    finally:
        if fd >= 0:
            os.close(fd)

    if not isinstance(saved, dict) or saved.get("version") != _STATE_VERSION:
        raise RuntimeError("Kasm session state has an unsupported format.")
    if _kid(saved.get("user_id", "")) != _kid(_user()):
        raise RuntimeError("Kasm session state belongs to a different Kasm user.")
    entries = saved.get("sessions")
    if not isinstance(entries, list) or len(entries) > 1000:
        raise RuntimeError("Kasm session state has an invalid session list.")

    restored = {}
    for entry in entries:
        if (not isinstance(entry, dict)
            or set(entry) - {"transport", "image_id"} != {"session_id", "username", "workspace", "started"}
            or entry.get("transport", "vnc") not in ("vnc", "guac")
            or not isinstance(entry.get("image_id", ""), str) or len(entry.get("image_id", "")) > 200):
            raise RuntimeError("Kasm session state contains invalid session metadata.")
        kid = _kid(entry["session_id"])
        username, workspace, started = entry["username"], entry["workspace"], entry["started"]
        if (
            not re.fullmatch(r"[a-f0-9]{32}", kid)
            or not isinstance(username, str)
            or not username
            or len(username) > 200
            or not isinstance(workspace, str)
            or not workspace
            or len(workspace) > 200
            or isinstance(started, bool)
            or not isinstance(started, (int, float))
            or not math.isfinite(started)
            or started < 0
            or kid in restored
        ):
            raise RuntimeError("Kasm session state contains invalid session metadata.")
        restored[kid] = {
            "username": username,
            "workspace": workspace,
            "started": started,
            "session_token": None,
            "path": None,
            **({"transport": "guac"} if entry.get("transport") == "guac" else {}),
            **({"image_id": entry["image_id"]} if entry.get("image_id") else {}),
        }
    return restored


def _reconcile(on_disk: dict[str, dict]) -> None:
    """Bring this process in line with the state file, which other client processes also write.

    A record on disk that this process does not know was started by another process: adopt it.
    A record this process once saw on disk that is gone was stopped by another process: drop it.
    A record this process stopped is never adopted again.
    """
    with _LOCK:
        gone = [kid for kid in _SESSIONS if kid in _PERSISTED and kid not in on_disk]
        browsers = [kid for kid in gone if _SESSIONS[kid].get("transport") == "guac"]
        for kid in gone:
            _SESSIONS.pop(kid, None)
            _LAST_SHOT.pop(kid, None)
            _VISIBLE.discard(kid)
        for kid, creds in on_disk.items():
            if kid not in _STOPPED:
                _SESSIONS.setdefault(kid, creds)
        _PERSISTED.clear()
        _PERSISTED.update(on_disk)
    for kid in browsers:
        guac.close(kid)


def _state_path() -> str | None:
    """The configured state file. It cannot change while kasm-use is running."""
    global _STATE_LOADED, _STATE_PATH
    path = _session_state_path()
    if _STATE_LOADED and path != _STATE_PATH:
        raise RuntimeError("KASM_SESSION_STATE_FILE cannot change while kasm-use is running.")
    return path


def _load_sessions() -> None:
    """Re-read the state file. Every tool call does, so a session another process started is usable here."""
    global _STATE_LOADED, _STATE_PATH
    with _STATE_LOCK:
        path = _state_path()
        if path is not None:
            _reconcile(_read_state(path))
        _STATE_PATH, _STATE_LOADED = path, True


def _save_sessions() -> None:
    global _STATE_LOADED, _STATE_PATH
    with _STATE_LOCK:
        path = _state_path()
        if path is None:
            _STATE_PATH, _STATE_LOADED = None, True
            return
        # Several client processes share this file. Hold an exclusive lock from the re-read to the
        # replace, so a record another process wrote in between is merged and never overwritten.
        try:
            lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            raise RuntimeError("Could not write private Kasm session state.") from None
        try:
            if fcntl:  # shortcut: no cross-process lock on Windows; use one client process per state file there
                fcntl.flock(lock, fcntl.LOCK_EX)
            _reconcile(_read_state(path))
            _STATE_PATH, _STATE_LOADED = path, True
            with _LOCK:
                sessions = [
                    {
                        "session_id": kid,
                        "username": creds["username"],
                        "workspace": creds["workspace"],
                        "started": creds["started"],
                        **({"transport": "guac"} if creds.get("transport") == "guac" else {}),
                        **({"image_id": creds["image_id"]} if creds.get("image_id") else {}),
                    }
                    for kid, creds in _SESSIONS.items() if not (creds.get("pilot") or creds.get("attached"))
                ]
            payload = {"version": _STATE_VERSION, "user_id": _user(), "sessions": sessions}
            fd, temporary = tempfile.mkstemp(prefix=".sessions-", dir=os.path.dirname(path))
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    fd = -1
                    json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                directory_fd = os.open(os.path.dirname(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except (OSError, TypeError, ValueError):
                if fd >= 0:
                    os.close(fd)
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise RuntimeError("Could not write private Kasm session state.") from None
            with _LOCK:
                _PERSISTED.clear()
                _PERSISTED.update(entry["session_id"] for entry in sessions)
        finally:
            os.close(lock)


def _verify_after(kid: str, result: str, enabled: bool, before: bytes | None = None, opens: bool = False):
    """Return a screenshot of the settled screen with a successful action when requested.

    `before` is the screen as it was just before the input; the screen counts as settled only once it
    has shown something else, so an input the desktop has not reacted to yet is not reported as done.
    `opens` marks an input that often opens a program (an Enter, a double-click): it waits longer."""
    if not enabled:
        return result
    action = json.loads(result)
    if not action.get("ok"):
        return result

    try:
        png, size, blank, settled, changed, waited = _settled_shot(kid, before, VERIFY_OPEN_SECONDS if opens else 0.0)
    except Exception:
        action["verify_after"] = {
            "status": "unavailable",
            "action_may_have_succeeded": True,
            "instruction": "Call kasm_look and inspect before retrying.",
        }
        return json.dumps(action)

    action["verify_after"] = {"status": "screenshot_returned", "input_sent": True, "changed": changed,
                              "settled": settled, "waited_seconds": waited, "screen": list(size)}
    if not changed:
        action["verify_after"]["instruction"] = ("The screen has not changed since the input was sent. The desktop "
                                                 "may still be reacting: call kasm_look before sending it again.")
    elif not settled:
        action["verify_after"]["instruction"] = "The screen was still changing. Call kasm_look to see the final state."
    elif opens:
        # Measured 2026-11-28: macOS Messages and Music drew their windows after 3.6 s of a still screen.
        action["verify_after"]["instruction"] = ("If this opened a program that is not in the picture, it may still be "
                                                 "starting: call kasm_look with wait_seconds 3 before sending the "
                                                 "input again.")
    text = json.dumps(action)
    image_parts = [part for part in _look_result(kid, png, size, blank)["content"] if part.get("type") == "image_url"]
    return {
        "_multimodal": True,
        "content": [{"type": "text", "text": text}, *image_parts],
        "text_summary": text,
    }


def _resolve_session(args: dict) -> str:
    """Resolve a session started by, or restored into, this kasm-use instance."""
    _load_sessions()
    with _LOCK:
        tracked = {kid: creds["started"] for kid, creds in _SESSIONS.items()}
        names = {kid: creds.get("workspace") for kid, creds in _SESSIONS.items()}
    requested = _kid(args.get("session_id") or "")
    if requested:
        if requested not in tracked:
            raise PermissionError(
                "kasm-use only controls sessions tracked by this instance. "
                "That session was not started here or recovered from its private state file.")
        _MINE.add(requested)
        return requested
    if not tracked:
        raise RuntimeError("No session started yet. Start one with kasm_start first.")
    mine = sorted((kid for kid in tracked if kid in _MINE), key=tracked.get)
    if len(mine) > 1:
        # The latest one used to be assumed, and an input meant for one desktop went to another.
        raise RuntimeError(f"You have {len(mine)} sessions, so say which one. Pass session_id: "
                           + ", ".join(f"{kid} ({names[kid]})" for kid in mine) + ".")
    if mine:
        return mine[0]
    if len(tracked) == 1:  # after a client restart there is nothing else the call could mean
        return next(iter(tracked))
    raise RuntimeError("Several sessions are tracked and this client started none of them. "
                       "Pass session_id; kasm_list shows them.")


def _status_workspaces() -> set[str]:
    """Workspaces whose desktop something else prepares (the Windows and macOS controllers)."""
    listed = f"{os.environ.get('KASM_PILOT_WORKSPACE_ID', '')},{os.environ.get('KASM_STATUS_WORKSPACE_IDS', '')}"
    return {_kid(item.strip()) for item in listed.split(",") if item.strip()}


def _status_file(kid: str) -> str | None:
    """Where this session's readiness is published, or None when no status file applies to it."""
    directory = os.environ.get("KASM_SESSION_STATUS_DIR")
    workspaces = _status_workspaces()
    creds = _SESSIONS.get(kid) or {}
    if (not directory or not workspaces or not re.fullmatch(r"[a-f0-9]{32}", kid)
            or not (creds.get("pilot") or _kid(creds.get("image_id") or "") in workspaces)):
        return None
    return os.path.join(directory, f"{kid}.json")


def _unsupported(status: dict) -> dict:
    """What a prepared desktop says it cannot do: tool name -> the sentence to answer with. Whatever
    prepares the desktop knows; kasm-use only passes it on. Anything malformed is ignored whole."""
    listed = status.get("unsupported")
    if (isinstance(listed, dict) and len(listed) <= 12
            and all(isinstance(tool, str) and re.fullmatch(r"kasm_[a-z_]{1,30}", tool)
                    and isinstance(why, str) and 0 < len(why) <= 300 for tool, why in listed.items())):
        return listed
    return {}


def _refuse_unsupported(kid: str, tool: str) -> None:
    why = _session_state(kid).get("unsupported", {}).get(tool) if _status_file(kid) else None
    if why:
        raise RuntimeError(why)


def _progress(status: dict, state: str) -> dict:
    """How far a launch is, from what prepares the desktop: seconds since it began, and while it is
    still preparing, the step, seconds in it, and how long it usually takes. Malformed is ignored whole."""
    def number(key, top):
        value = status.get(key)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        return value if ok and 0 <= value <= top else None

    now = time.time()
    started, updated = number("started", now + 60), number("updated", now + 60)
    if started is None or updated is None:
        return {}
    progress = {"elapsed_seconds": max(0, int(now - started))}
    step, steps, usually = number("step", 50), number("steps", 50), number("usually_seconds", 3600)
    if (state == "preparing" and isinstance(step, int) and isinstance(steps, int) and 1 <= step <= steps
            and usually is not None):
        progress.update(step=f"{step} of {steps}", step_seconds=max(0, int(now - updated)),
                        usually_seconds=int(usually))
    return progress


def _session_state(kid: str) -> dict:
    """{"state": queued|preparing|ready|failed, "detail": str, "typing": ascii|unicode, "progress"?: dict,
    "unsupported"?: dict}."""
    creds = _SESSIONS.get(kid) or {}
    path = _status_file(kid)
    if path is None:
        seen = kid in _VISIBLE or creds.get("transport") == "guac"
        return {"state": "ready" if seen else "preparing", "detail": "", "typing": "unicode"}
    try:
        with open(path, encoding="utf-8") as stream:
            status = json.loads(stream.read(65536))
        state, detail, typing, updated = status["phase"], status["detail"], status["typing"], status["updated"]
        if (status["session_id"] == kid and state in ("queued", "preparing", "ready", "failed")
                and isinstance(detail, str) and typing in ("ascii", "unicode")
                and isinstance(updated, (int, float)) and not isinstance(updated, bool) and math.isfinite(updated)):
            if state in ("queued", "preparing") and time.time() - updated > STATUS_STALE_SECONDS:
                return {"state": "failed", "detail": "The desktop's controller stopped reporting this session.",
                        "typing": typing}
            limits, progress = _unsupported(status), _progress(status, state)
            return {"state": state, "detail": detail, "typing": typing, **({"progress": progress} if progress else {}),
                    **({"unsupported": limits} if limits else {})}
    except (OSError, ValueError, KeyError, TypeError):
        pass  # unreadable or malformed counts as missing
    if time.time() - creds.get("started", 0) < STATUS_GRACE_SECONDS:
        return {"state": "preparing", "detail": "", "typing": "ascii"}
    return {"state": "failed", "detail": "The desktop's controller did not report this session.", "typing": "ascii"}


def _ready_session(args: dict) -> str:
    """Resolve a session for looking or input; refuse one whose status file says it is not ready.

    Only a status file gates. A plain desktop that has drawn nothing yet stays usable, because a
    screen that is legitimately one flat colour would otherwise lock the agent out for good.
    """
    kid = _resolve_session(args)
    if _status_file(kid):
        status = _session_state(kid)
        detail = f": {status['detail'].rstrip('.')}" if status["detail"] else ""
        if status["state"] in ("queued", "preparing"):
            raise RuntimeError(f"Session {kid[:8]} is still preparing (state {status['state']}{detail}). "
                               "Call kasm_wait until its state is ready.")
        if status["state"] == "failed":
            raise RuntimeError(f"Session {kid[:8]} is not usable{detail}. Call kasm_stop, then start a new one.")
    return kid


def _keepalive(kid: str) -> None:
    """Renew the session's keepalive the way an open browser tab would. Best effort: a refusal must
    not fail the caller's action, and it is tried again on the next connection."""
    creds = _SESSIONS.get(kid) or {}
    if not creds.get("session_token") or time.monotonic() - _KEPT.get(kid, -KEEPALIVE_SECONDS) < KEEPALIVE_SECONDS:
        return
    try:
        _web("keepalive", kasm_id=kid, token=creds["session_token"], username=creds["username"])
        _KEPT[kid] = time.monotonic()
    except Exception as e:
        if kid not in _KEEPALIVE_WARNED:  # once per session, on stderr: the operator's log, never the model
            _KEEPALIVE_WARNED.add(kid)
            # Only our own messages are printed; any other exception's text might carry the token.
            reason = str(e) if type(e) is RuntimeError else type(e).__name__
            print(f"kasm-use: could not renew the keepalive of session {kid[:8]} ({reason}). "
                  "Kasm ends a session an hour after its last renewal.", file=sys.stderr, flush=True)


def _session(kid: str) -> vnc.Session | guac.Session:
    session = _connect(kid)
    _keepalive(kid)
    return session


def _connect(kid: str) -> vnc.Session | guac.Session:
    creds = _SESSIONS[kid]
    if creds.get("transport") == "guac":
        cached_url = creds.get("browser_url")
        if not cached_url:
            _refresh_session(kid)
        verify_tls = _CTX.verify_mode != ssl.CERT_NONE
        try:
            return guac.Session(kid, creds["browser_url"], creds["path"], verify_tls)
        except guac.ConnectionError:
            if not cached_url:
                raise
            # Refresh only while attaching, before a caller can send input.
            _refresh_session(kid)
            return guac.Session(kid, creds["browser_url"], creds["path"], verify_tls)
    if not creds.get("path") or not creds.get("session_token"):
        _refresh_session(kid)
    try:
        return vnc.Session(
            os.environ["KASM_API_URL"], creds["path"], creds["username"], creds["session_token"], _CTX
        )
    except vnc.AuthenticationError:
        # The Kasm status API provides a new user login URL. Retry only before the caller has
        # sent any input, and only once, because that URL may invalidate the older login token.
        _refresh_session(kid)
        return vnc.Session(
            os.environ["KASM_API_URL"], creds["path"], creds["username"], creds["session_token"], _CTX
        )


def _refresh_session(kid: str) -> None:
    response = _call("get_kasm_status", kasm_id=kid, user_id=_user())
    _set_connection(kid, _SESSIONS[kid], response)


def _set_connection(kid: str, creds: dict, response: dict) -> None:
    status = response.get("kasm") or {}
    operation_status = (status.get("operational_status") or response.get("operational_status") or "").lower()
    if operation_status and operation_status != "running":
        raise RuntimeError("Kasm session is not running.")

    url = response.get("kasm_url") or ""
    parsed = urllib.parse.urlsplit(url)
    parts = parsed.fragment.strip("/").split("/")
    if (
        len(parts) != 5
        or parts[:2] != ["connect", "kasm"]
        or _kid(parts[2]) != kid
        or _kid(parts[3]) != _kid(_user())
        or not parts[4]
    ):
        raise RuntimeError("Kasm returned a connection link that did not match this session and owner.")

    path = ((status.get("port_map") or {}).get("vnc") or {}).get("path")
    if not path:
        raise RuntimeError("Kasm did not report a VNC path for this session.")
    response_owner = status.get("user_id")
    if response_owner and _kid(response_owner) != _kid(_user()):
        raise RuntimeError("Kasm returned a connection link that did not match this session and owner.")

    if creds.get("transport") == "guac" or creds.get("pilot") or creds.get("attached"):
        relative = path.strip("/").split("/")
        if (parsed.scheme or parsed.netloc or parsed.path not in ("", "/") or parsed.query
                or len(relative) != 3 or relative[::2] != ["desktop", "vnc"]
                or _kid(relative[1]) != kid):
            raise RuntimeError("Kasm returned a connection link that did not match this session and owner.")
        if creds.get("transport") == "guac":
            creds["browser_url"] = urllib.parse.urljoin(os.environ["KASM_API_URL"], url)
    creds["path"] = path
    creds["session_token"] = parts[4]


def _to_desktop(kid: str, x, y, width: int, height: int) -> tuple[int, int]:
    w, h = _LAST_SHOT.get(kid, (0, 0))
    if not w:
        raise RuntimeError("Call kasm_look first so coordinates can be mapped to the screen.")
    x, y = int(x), int(y)
    if not (0 <= x < w and 0 <= y < h):
        raise RuntimeError(f"({x}, {y}) is outside the {w}x{h} screenshot. "
                           "Call kasm_look and use coordinates from that image.")
    return x * width // w, y * height // h


def _screen() -> tuple[int, int] | None:
    """KASM_USE_SCREEN as (width, height), or None when unset."""
    value = os.environ.get("KASM_USE_SCREEN", "")
    if not value:
        return None
    match = re.fullmatch(r"(\d{3,4})[xX](\d{3,4})", value)
    size = (int(match[1]), int(match[2])) if match else (0, 0)
    if not all(640 <= side <= 2560 for side in size):
        raise ValueError("KASM_USE_SCREEN must be WIDTHxHEIGHT with each side from 640 to 2560, like 1280x800.")
    return size


def _apply_screen(kid: str, deadline: float = math.inf) -> None:
    """Ask a new desktop for the configured size, once, right after it starts."""
    size = _screen()
    if not size or _SESSIONS[kid].get("transport") == "guac":
        return
    for _ in range(5):
        if time.monotonic() >= deadline:
            return
        try:
            with _session(kid) as s:
                s.set_desktop_size(*size)
            return
        except Exception:
            time.sleep(1)  # a new desktop may refuse connections for its first seconds
    # A desktop that never took the size keeps its own; kasm_look reports the real one.


def _shot(kid: str) -> tuple[bytes, tuple[int, int], bool]:
    """One live screenshot: PNG, desktop size, and whether the frame was a single flat colour."""
    with _session(kid) as s:
        png, size = s.screenshot(), (s.width, s.height)
        blank = bool(getattr(s, "blank", False))  # the Guacamole transport does not report it
    if not blank:
        _VISIBLE.add(kid)
    return png, size, blank


# A screenshot taken the instant an input is sent shows the screen before it has reacted, or in the
# middle of an animation (measured 2026-11-27). verify_after looks until the screen has changed and
# then held still for VERIFY_STILL_LOOKS looks in a row. One still look (half a second) was too
# few: macOS opening a program pauses 0.5-1.2 s between drawing steps (measured 2026-11-28).
VERIFY_POLL_SECONDS = 0.5
VERIFY_STILL_LOOKS = 2
VERIFY_MAX_SECONDS = 4.0
# After an Enter or a double-click, which often opens a program, the screen is not called settled
# this early. macOS closed Spotlight within 0.9 s, then showed nothing new for 1.2-2.3 s before the
# program's window, 2.0-3.9 s after the Enter (measured 2026-11-28, eight programs).
VERIFY_OPEN_SECONDS = 3.0


def _settled_shot(kid: str, before: bytes | None = None,
                  at_least: float = 0.0) -> tuple[bytes, tuple[int, int], bool, bool, bool, float]:
    """The screen once it stopped changing: PNG, size, blank, settled, changed, seconds waited.

    Sampled on one connection. A sample equal to either of the two before it means nothing is moving;
    comparing with two lets a blinking cursor, which alternates between two pictures, count as still.
    `changed` says whether any sample differed from `before` (always true without one). Nothing is
    settled before `at_least` seconds, and the wait then gives up two seconds later at the earliest.
    """
    began = time.monotonic()
    limit = max(VERIFY_MAX_SECONDS, at_least + 2.0)
    seen: list[bytes] = []
    still, changed = 0, before is None
    with _session(kid) as s:
        while True:
            # One look per interval, counting what the look itself takes: half a second for a
            # 1280x800 desktop, which a fixed sleep would add to every interval.
            time.sleep(max(0.0, began + (len(seen) + 1) * VERIFY_POLL_SECONDS - time.monotonic()))
            png = s.screenshot()
            still = still + 1 if png in seen[-2:] else 0
            changed = changed or png != before
            seen.append(png)
            elapsed = time.monotonic() - began
            settled = changed and still >= VERIFY_STILL_LOOKS and elapsed >= at_least
            if settled or elapsed >= limit:
                break
        size, blank = (s.width, s.height), bool(getattr(s, "blank", False))
    if not blank:
        _VISIBLE.add(kid)
    return png, size, blank, settled, changed, round(time.monotonic() - began, 1)


def _wait_visible(kid: str, seconds: float) -> bool:
    """Poll once a second until the desktop has drawn something. False when it never did."""
    deadline = time.monotonic() + seconds
    for _ in range(max(1, int(seconds))):
        try:
            if not _shot(kid)[2]:
                return True
        except Exception:
            pass  # a new desktop may refuse connections for its first seconds
        if time.monotonic() >= deadline:  # a desktop that cannot be reached costs far more than 1 s per try
            break
        time.sleep(1)
    return False


def _starting(kid: str) -> bool:
    """True while Kasm itself has not finished starting the session."""
    try:
        reply = _call("get_kasm_status", kasm_id=kid, user_id=_user())
    except Exception:
        return False
    status = (reply.get("kasm") or {}).get("operational_status") or reply.get("operational_status")
    return status in ("requested", "provisioning", "assigned", "starting")


def _allowed(images: list) -> list:
    """Filter workspaces against the current file or environment allow-list."""
    path = os.environ.get("KASM_WORKSPACE_ALLOW_FILE")
    if path is not None:
        try:
            contents = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Workspace allow-list file {path} cannot be read: {exc}") from exc
        if any(line.strip() == "*" for line in contents.splitlines()):  # only a whole * line
            return images
        contents = contents.replace("\n", ",")
    else:
        contents = os.environ.get("KASM_WORKSPACE_ALLOW", "")
    names = {name.strip().casefold() for name in contents.split(",") if name.strip()}
    if path is None and not names:
        return images
    return [i for i in images if isinstance(i.get("friendly_name"), str) and i["friendly_name"].strip().casefold() in names]


def _resolve_workspace(images, requested):
    """Pick a Kasm workspace by exact friendly name before any partial match.

    Same-name image versions retain the original newest-tag preference.
    A partial name is accepted only when it resolves to ONE friendly name;
    never silently choose an unrelated image or ambiguous substring.
    """
    if not isinstance(requested, str) or not requested.strip():
        raise ValueError("Workspace name must be a nonempty string")
    wanted = requested.strip().casefold()
    enabled = [i for i in images if i.get("enabled")
               and isinstance(i.get("friendly_name"), str)
               and i.get("friendly_name").strip()]
    exact = [i for i in enabled if i["friendly_name"].strip().casefold() == wanted]
    if exact:
        return sorted(exact, key=lambda i: i.get("name") or "")[-1]
    partial = [i for i in enabled if wanted in i["friendly_name"].casefold()]
    distinct = {i["friendly_name"].strip().casefold() for i in partial}
    if len(distinct) > 1:
        names = sorted({i["friendly_name"] for i in partial})
        raise ValueError("Ambiguous workspace name; use an exact name: " + ", ".join(names))
    if not partial:
        names = sorted({i["friendly_name"] for i in enabled})
        raise ValueError("No matching workspace. Available: " + ", ".join(names))
    return sorted(partial, key=lambda i: i.get("name") or "")[-1]


# --------------------------------------------------------------------------------- tools
def kasm_list(args, **kw):
    try:
        _load_sessions()
        images = [{"workspace": i.get("friendly_name"), "image": i.get("name")}
                  for i in _allowed(_call("get_images").get("images", [])) if i.get("enabled")]
        kasms = _call("get_kasms").get("kasms", [])
        running = {_kid(k["kasm_id"]): k.get("operational_status") for k in kasms}
        with _LOCK:
            before = len(_SESSIONS)
            expired = [k for k in _SESSIONS if k not in running]
            browsers = [k for k in expired if _SESSIONS[k].get("transport") == "guac"]
            for kid in expired:  # stopped elsewhere (e.g. dashboard)
                _SESSIONS.pop(kid, None)
                _LAST_SHOT.pop(kid, None)
                _VISIBLE.discard(kid)
                _STOPPED.add(kid)
            sessions = [{"session_id": kid, "workspace": s["workspace"], "status": running.get(kid),
                         "state": _session_state(kid)["state"]}
                        for kid, s in _SESSIONS.items()]
            removed = len(_SESSIONS) != before
        for kid in browsers:
            guac.close(kid)
        if removed:
            _save_sessions()
        if not _attach_enabled():
            return _ok(workspaces=images, sessions=sessions,
                       note="Only sessions tracked by this kasm-use instance are listed or controllable.")
        attachable = [{"session_id": _kid(k["kasm_id"]), "workspace": (k.get("image") or {}).get("friendly_name")}
                      for k in kasms if _kid(k.get("user_id") or "") == _kid(_user())
                      and k.get("operational_status") == "running" and _kid(k["kasm_id"]) not in _SESSIONS]
        return _ok(workspaces=images, sessions=sessions, attachable=attachable,
                   note="Only sessions tracked by this kasm-use instance are controllable. Those under attachable were "
                        "launched from the Kasm dashboard by this instance's own user: kasm_attach takes one over.")
    except Exception as e:
        return _err(str(e))


def kasm_claim_pilot(args, **kw):
    """Explicitly attach to the selected Kasm owner's group-scoped pilot."""
    try:
        kid = _kid(args.get("session_id", ""))
        image = _kid(os.environ.get("KASM_PILOT_WORKSPACE_ID", ""))
        username = os.environ.get("KASM_PILOT_USERNAME", "")
        if not re.fullmatch(r"[a-f0-9]{32}", image) or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,200}", username):
            return _err("Dashboard pilot attachment is disabled.")
        if not re.fullmatch(r"[a-f0-9]{32}", kid):
            return _err("Supply the exact dashboard session ID.")
        _load_sessions()
        matches = [row for row in _call("get_kasms").get("kasms", [])
                   if _kid(row.get("kasm_id", "")) == kid
                   and _kid(row.get("user_id", "")) == _kid(_user())
                   and _kid(row.get("image_id", "")) == image
                   and row.get("operational_status") == "running"]
        if len(matches) != 1:
            return _err("No running dashboard pilot matches this session and configured owner.")

        response = _call("get_kasm_status", kasm_id=kid, user_id=_user())
        row = response.get("kasm") or {}
        if (_kid(row.get("kasm_id", "")) != kid
                or _kid(row.get("user_id", "")) != _kid(_user())
                or _kid(row.get("image_id", "")) != image
                or row.get("operational_status") != "running"):
            return _err("Kasm could not confirm the dashboard pilot's identity.")
        creds = {"username": username, "workspace": "Windows 11 Dockur Pilot", "started": time.time(), "pilot": True}
        _set_connection(kid, creds, response)
        with _LOCK:
            _SESSIONS.setdefault(kid, creds)
        _MINE.add(kid)
        # A claim is process-local. Restarting this process requires a fresh claim.
        return _ok(session_id=kid, workspace=creds["workspace"])
    except Exception as e:
        return _err(str(e))


def _attach_enabled() -> bool:
    return os.environ.get("KASM_ATTACH", "").lower() in ("1", "true", "yes")


def kasm_attach(args, **kw):
    """Take over a running session this instance's own Kasm user launched from the dashboard."""
    try:
        if not _attach_enabled():
            return _err("Attaching to dashboard sessions is not enabled for this kasm-use instance.")
        kid = _kid(args.get("session_id") or "")
        if not re.fullmatch(r"[a-f0-9]{32}", kid):
            return _err("Give the session_id of an attachable session from kasm_list.")
        _load_sessions()
        with _LOCK:
            creds = _SESSIONS.get(kid)
        if creds is None:
            # Kasm's status call is made for the owner and answers with a login link for the owner;
            # _set_connection refuses a link that names another session or another user.
            response = _call("get_kasm_status", kasm_id=kid, user_id=_user())
            found = response.get("kasm") or {}
            if (_kid(found.get("kasm_id") or "") != kid or _kid(found.get("user_id") or "") != _kid(_user())
                    or found.get("operational_status") != "running"):
                return _err("No running session of this instance's Kasm user has that ID.")
            image = found.get("image") or {}
            if image.get("image_type") not in (None, "Container"):
                return _err("Only container workspaces can be attached.")
            username = found.get("username")
            if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,200}", username):
                return _err("Kasm did not name this session's user.")
            creds = {"username": username, "workspace": image.get("friendly_name") or "Kasm session",
                     "started": time.time(), "transport": "vnc", "attached": True,
                     **({"image_id": found["image_id"]} if isinstance(found.get("image_id"), str) else {})}
            _set_connection(kid, creds, response)
            with _LOCK:
                creds = _SESSIONS.setdefault(kid, creds)
                _STOPPED.discard(kid)
        _MINE.add(kid)
        # An attachment is process-local, like a pilot claim: it is never written to the state file.
        state = _session_state(kid)["state"] if _status_file(kid) else "ready"
        return _ok(session_id=kid, workspace=creds["workspace"], state=state,
                   note="The owner launched this session and may be signed in to things in it: do only what "
                        "they asked. " + ("Call kasm_look next." if state == "ready" else "Call kasm_wait until it is ready.")
                        + " kasm_stop releases it without ending it.")
    except Exception as e:
        return _err(str(e))


def kasm_start(args, **kw):
    workspace = args.get("workspace")
    if not workspace:
        return _err("Give a workspace name from kasm_list.")
    deadline = time.monotonic() + START_BUDGET_SECONDS
    try:
        _load_sessions()
        _save_sessions()  # fail before allocating a Kasm if configured recovery storage is unusable
        # Persistent profiles are opt-in per request on Kasm 1.19. Never
        # expose Reset: it can delete an existing profile and SSH keys.
        mode = args.get("persistent_profile_mode")
        if mode not in (None, "Enabled", "Disabled"):
            return _err("persistent_profile_mode must be Enabled or Disabled")
        images = _call("get_images").get("images", [])
        allowed_images = _allowed(images)
        try:
            img = _resolve_workspace(allowed_images, workspace)
        except ValueError:
            try:
                _resolve_workspace(images, workspace)
            except ValueError:
                pass
            else:
                return _err("That workspace is not enabled for this kasm-use instance.")
            raise  # no such workspace at all: the error names the ones that are allowed
        request = {"image_id": img["image_id"], "user_id": _user(), "enable_sharing": False}
        transport = "vnc"
        if img.get("image_type") in ("Server", "Server Pool"):
            client = img.get("rdp_client_type")
            if client == "RDP_CLIENT":
                return _err("This workspace requires native RDP. Enable the Kasm web client for kasm-use.")
            guac.require_browser()
            transport = "guac"
            if client == "USER_SELECT":
                request["rdp_client_type"] = "GUAC"
        if mode is not None:
            request["persistent_profile_mode"] = mode
        if args.get("github"):
            if transport == "guac" or _kid(img["image_id"]) in _status_workspaces():
                return _err("github works only in Linux desktops, not in Windows or macOS sessions.")
            # Passed as the container's environment at launch: Kasm logs exec commands, not this.
            request["environment"] = _github_environment()
        started = _call("request_kasm", **request)
        kid = _kid(started["kasm_id"])
        if not (started.get("session_token") and started.get("username")):
            try:  # don't leave an uncontrollable session running
                _call("destroy_kasm", kasm_id=kid, user_id=_user())
            except Exception:
                pass
            return _err("Kasm did not return a session login token (needs Kasm 1.19+ and the API key's "
                        "'Users Auth Session' permission), so kasm-use can't control the session.")
        with _LOCK:
            _SESSIONS[kid] = {"username": started["username"], "session_token": started["session_token"],
                              "workspace": img.get("friendly_name"), "started": time.time(), "transport": transport,
                              "image_id": img["image_id"]}
            _MINE.add(kid)
        try:
            _save_sessions()
        except Exception:
            try:
                _call("destroy_kasm", kasm_id=kid, user_id=_user())
            except Exception:
                return _err(
                    f"Kasm session {kid} was created, but its recovery record could not be saved and "
                    "automatic destruction failed. Use kasm_list and stop this exact session; do not start another."
                )
            with _LOCK:
                _SESSIONS.pop(kid, None)
                _LAST_SHOT.pop(kid, None)
                _VISIBLE.discard(kid)
                _STOPPED.add(kid)
            try:
                _save_sessions()
            except Exception:
                pass
            return _err(f"Kasm session {kid} was created but not saved for recovery, so it was destroyed.")
        waiting = dict(session_id=kid, workspace=img.get("friendly_name"), image=img.get("name"),
                       state="preparing", ready=False)
        while (_call("get_kasm_status", kasm_id=kid, user_id=_user()).get("kasm") or {}).get("operational_status") != "running":
            if time.monotonic() + 5 > deadline:
                return _ok(**waiting, note="Kasm is still starting this session. Call kasm_wait.")
            time.sleep(5)
        _apply_screen(kid, deadline)
        detail = {}
        if _status_file(kid):  # whatever prepares this desktop says when it is ready; the viewer's own screen does not
            # Its first report comes on its next pass, seconds after Kasm says "running"; until then a
            # queued session would read as preparing. Counted, not timed: a slow file system must not
            # stretch it.
            for _ in range(STATUS_APPEAR_SECONDS * 2):
                if os.path.exists(_status_file(kid)) or time.monotonic() >= deadline:
                    break
                time.sleep(0.5)
            status = _session_state(kid)
            state, detail = status["state"], {"detail": status["detail"], **status.get("progress", {})}
        elif transport == "guac":
            # shortcut: a Guacamole desktop is reported ready unseen; probing it would open a browser here.
            state = "ready"
        else:
            left = min(START_READY_SECONDS, deadline - time.monotonic())
            state = "ready" if left > 0 and _wait_visible(kid, left) else "preparing"
        ready = state == "ready"
        return _ok(session_id=kid, workspace=img.get("friendly_name"), image=img.get("name"), state=state, ready=ready,
                   **detail,
                   note="Desktop is visible. Call kasm_look next." if ready
                   else "Queued behind another session. Call kasm_wait; it starts when a slot frees." if state == "queued"
                   else "This session is not usable. Call kasm_stop, then start a new one." if state == "failed"
                   else "Desktop is still starting. Call kasm_wait.")
    except Exception as e:
        return _err(str(e))


def kasm_wait(args, **kw):
    try:
        kid = _resolve_session(args)
        timeout = float(args.get("timeout_seconds", 60))
        if not math.isfinite(timeout):
            return _err("timeout_seconds must be finite")
        timeout = int(max(5.0, min(timeout, 90.0)))  # a public proxy cuts idle responses at 100 s
        began = time.monotonic()
        connected, unreachable = False, ""
        for waited in range(timeout + 1):
            if not _status_file(kid) and kid not in _VISIBLE:
                try:
                    _shot(kid)  # a plain desktop is ready once it has drawn something
                    connected = True
                except Exception as e:
                    unreachable = str(e)
            status = _session_state(kid)
            if (status["state"] in ("ready", "failed") or waited == timeout
                    or time.monotonic() - began >= timeout):
                break
            time.sleep(1)
        if not _status_file(kid) and status["state"] == "preparing":
            # Say why, so an agent does not wait forever on a desktop that is gone.
            status = ({"state": "preparing", "detail": "The screen is still blank."} if connected or not unreachable
                      else {"state": "preparing", "detail": "Kasm is still starting the session."} if _starting(kid)
                      else {"state": "failed", "detail": f"Could not reach the desktop: {unreachable}"})
        progress = status.get("progress", {})
        slow = ({"note": "This step is taking much longer than usual. Keep calling kasm_wait: a launch that "
                         "fails says so with state failed."}
                if progress.get("step_seconds", 0) > SLOW_STEP_FACTOR * progress.get("usually_seconds", 0) + 60
                else {})
        return _ok(session_id=kid, state=status["state"], detail=status["detail"], **progress, **slow,
                   waited_seconds=waited)
    except Exception as e:
        return _err(str(e))


def _look_result(kid: str, png: bytes, size: tuple[int, int], blank: bool) -> dict:
    """A screenshot as a tool result; clicks are mapped against its size from here on."""
    _LAST_SHOT[kid] = size
    summary = (f"Screenshot of Kasm session {kid[:8]} ({size[0]}x{size[1]}, live). Give kasm_click / kasm_drag / "
               f"kasm_scroll coordinates in THIS image's pixels.")
    if blank:
        summary += " Screen is blank; the desktop is still starting. Wait and call kasm_look again."
    return {
        "_multimodal": True,
        "content": [
            {"type": "text", "text": summary},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
        ],
        "text_summary": summary,
    }


def kasm_look(args, **kw):
    try:
        kid = _ready_session(args)
        delay = float(args.get("wait_seconds", 2))
        if not math.isfinite(delay):
            return _err("wait_seconds must be finite")
        time.sleep(max(0.0, min(delay, 30.0)))
        return _look_result(kid, *_shot(kid))
    except Exception as e:
        return _err(str(e))


def kasm_click(args, **kw):
    try:
        kid = _ready_session(args)
        button = {"left": 1, "middle": 2, "right": 3}.get(args.get("button", "left"), 1)
        with _session(kid) as s:
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            s.click(*_to_desktop(kid, args["x"], args["y"], s.width, s.height), button,
                    2 if args.get("double") else 1)
        return _verify_after(kid, _ok(session_id=kid, clicked=[args["x"], args["y"]]), args.get("verify_after"),
                             before, opens=bool(args.get("double")))
    except Exception as e:
        return _err(str(e))


def kasm_drag(args, **kw):
    try:
        kid = _ready_session(args)
        button = {"left": 1, "middle": 2, "right": 3}.get(args.get("button", "left"), 1)
        with _session(kid) as s:
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            start = _to_desktop(kid, args["from_x"], args["from_y"], s.width, s.height)
            end = _to_desktop(kid, args["to_x"], args["to_y"], s.width, s.height)
            s.drag(*start, *end, button)
        return _verify_after(
            kid,
            _ok(session_id=kid, dragged=[[args["from_x"], args["from_y"]], [args["to_x"], args["to_y"]]]),
            args.get("verify_after"), before,
        )
    except Exception as e:
        return _err(str(e))


# An application that handles typed text a moment after it arrives ignores an Enter that follows
# the last character at once (XFCE's application finder, measured 2026-11-27).
ENTER_PAUSE_SECONDS = 0.5


def kasm_type(args, **kw):
    text = args.get("text", "")
    if not text:
        return _err("text is required")
    try:
        kid = _ready_session(args)
        if _session_state(kid)["typing"] == "ascii":
            bad = list(dict.fromkeys(ch for ch in text if not (" " <= ch <= "~" or ch in "\n\t")))
            if bad:
                return _err(f"This session cannot type: {' '.join(bad)}. Nothing was typed. "
                            "Use kasm_paste for this text.")
        with _session(kid) as s:
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            s.type(text)
            if args.get("press_enter"):
                time.sleep(ENTER_PAUSE_SECONDS)
                s.combo([vnc.keysym("Return")])
        return _verify_after(
            kid,
            _ok(session_id=kid, typed_chars=len(text), pressed_enter=bool(args.get("press_enter"))),
            args.get("verify_after"), before, opens=bool(args.get("press_enter")) or "\n" in text,
        )
    except Exception as e:
        return _err(str(e))


_KEY_RE = re.compile(r"^[A-Za-z0-9_+]+$")
PASTE_MAX_BYTES = 65536  # shortcut: KasmVNC drops an oversized clipboard silently, raise if a real paste needs more
PASTE_SETTLE_SECONDS = 0.5


def kasm_paste(args, **kw):
    text = args.get("text", "")
    if not text:
        return _err("text is required")
    if len(text.encode("utf-8")) > PASTE_MAX_BYTES:
        return _err(f"text is too large to paste ({PASTE_MAX_BYTES} bytes at most). Paste it in parts.")
    shortcut = args.get("shortcut") or "ctrl+v"
    if not _KEY_RE.match(shortcut):
        return _err("shortcut must be key names joined by +, like ctrl+v or ctrl+shift+v")
    try:
        combo = [vnc.keysym(part) for part in shortcut.split("+") if part]
        kid = _ready_session(args)
        _refuse_unsupported(kid, "kasm_paste")
        with _session(kid) as s:
            if not hasattr(s, "set_clipboard"):
                return _err("This workspace's connection has no clipboard. Use kasm_type.")
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            s.set_clipboard(text)
            time.sleep(PASTE_SETTLE_SECONDS)  # let the desktop see the new clipboard before the shortcut
            s.combo(combo)
            time.sleep(PASTE_SETTLE_SECONDS)  # the paste is served from this connection; keep it open
        return _verify_after(
            kid,
            _ok(session_id=kid, pasted_chars=len(text), shortcut=shortcut,
                **({} if args.get("verify_after") else
                   {"note": "Clipboard set and shortcut sent. The desktop gives no confirmation; check with kasm_look."})),
            args.get("verify_after"), before)
    except Exception as e:
        return _err(str(e))


def kasm_key(args, **kw):
    keys = [k for k in re.split(r"[\s,]+", args.get("keys", "")) if k]
    bad = [k for k in keys if not _KEY_RE.match(k)]
    if not keys or bad:
        return _err(f"keys must be key names like ctrl+l, Return, Tab, Escape, plus (invalid: {bad}). "
                    f"Named keys: {vnc.KEY_NAMES}.")
    try:
        combos = [[vnc.keysym(part) for part in k.split("+") if part] for k in keys]
        kid = _ready_session(args)
        with _session(kid) as s:
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            for combo in combos:
                s.combo(combo)
        return _verify_after(kid, _ok(session_id=kid, keys=keys), args.get("verify_after"), before,
                             opens=any(vnc.keysym("Return") in combo for combo in combos))
    except Exception as e:
        return _err(str(e))


def kasm_scroll(args, **kw):
    try:
        kid = _ready_session(args)
        amount = max(1, min(int(args.get("amount", 5)), 30))
        direction = args.get("direction", "down")
        if direction not in ("up", "down", "left", "right"):
            return _err("direction must be up, down, left or right")
        _refuse_unsupported(kid, "kasm_scroll")
        with _session(kid) as s:
            before = s.screenshot() if args.get("verify_after") else None  # what the input must change
            if "x" in args and "y" in args:
                x, y = _to_desktop(kid, args["x"], args["y"], s.width, s.height)
            else:
                x, y = s.width // 2, s.height // 2
            s.scroll(x, y, direction, amount)
        return _verify_after(
            kid, _ok(session_id=kid, direction=direction, amount=amount), args.get("verify_after"), before
        )
    except Exception as e:
        return _err(str(e))


def kasm_stop(args, **kw):
    try:
        kid = _resolve_session(args)
        if (_SESSIONS.get(kid) or {}).get("attached"):
            # The owner launched it and may have work in it; ending it is theirs to do.
            with _LOCK:
                _SESSIONS.pop(kid, None)
                _LAST_SHOT.pop(kid, None)
                _VISIBLE.discard(kid)
                _MINE.discard(kid)
            return _ok(session_id=kid, stopped=False, released=True,
                       note="The owner launched this session, so it was released, not ended. It is still running; "
                            "the owner can end it from the Kasm dashboard.")
        note = {}
        try:
            _call("destroy_kasm", kasm_id=kid, user_id=_user())
        except RuntimeError:
            # Whatever prepares a desktop may end the Kasm session of a launch that failed. Kasm then
            # refuses the ID; only its own list can say the session is gone and not merely unreachable.
            try:
                kasms = _call("get_kasms")["kasms"]  # a reply without the list says nothing about this session
                listed = {_kid(k.get("kasm_id", "")) for k in kasms} if isinstance(kasms, list) else {kid}
            except Exception:
                listed = {kid}
            if kid in listed:
                raise
            note = {"note": "Kasm had already ended this session."}
        with _LOCK:
            stopped = _SESSIONS.pop(kid, {})
            _LAST_SHOT.pop(kid, None)
            _VISIBLE.discard(kid)
            _STOPPED.add(kid)
        _save_sessions()
        if stopped.get("transport") == "guac":
            guac.close(kid)
        return _ok(session_id=kid, stopped=True, **note)
    except Exception as e:
        return _err(str(e))


# ------------------------------------------------------------- commands and files (Linux desktops)
# Kasm's exec API starts a command in the session's container and returns at once, without its output.
# Results are written to a hidden folder in the session's Downloads and read back through the
# desktop's own KasmVNC web server (it serves ~/Downloads), with the session's login token.
EXEC_DIR = "/home/kasm-user/Downloads/.kasm-exec"
EXEC_URL_DIR = "Downloads/Downloads/.kasm-exec"
EXEC_MAX_SECONDS = 80  # a public proxy cuts a response at 100 s; longer work goes in the background
EXEC_OUTPUT_BYTES = 200_000
EXEC_COMMAND_BYTES = 32_000
FILE_MAX_BYTES = 1_000_000
CHUNK_BYTES = 64_000  # one chunk's base64 stays under Linux's 128 KiB limit for a single argument


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _exec_shell(kid: str, shell: str) -> None:
    """Start a shell line in the session as its own user (UID 1000). Returns at once."""
    if "'" in shell:  # only our own fixed text and base64 ever get here
        raise ValueError("unquoted shell text")
    _call("exec_command_kasm", kasm_id=kid, user_id=_user(), exec_config={
        "cmd": f"bash -c '{shell}'", "user": "1000", "workdir": "/home/kasm-user"})


def _exec_script(kid: str, rid: str, script: str) -> None:
    _exec_shell(kid, f"mkdir -p {EXEC_DIR} && echo {_b64(script.encode())} | base64 -d > {EXEC_DIR}/{rid}.sh"
                     f" && bash {EXEC_DIR}/{rid}.sh")


def _linux_session(args: dict) -> str:
    kid = _ready_session(args)
    creds = _SESSIONS.get(kid) or {}
    if _status_file(kid) or creds.get("transport") == "guac" or creds.get("pilot"):
        raise RuntimeError("Commands and file transfer work only in Linux desktops (Ubuntu Noble and the like), "
                           "not in Windows or macOS sessions. Use the desktop there instead.")
    return kid


def _fetch(kid: str, name: str, limit: int) -> bytes | None:
    """One file from the session's result folder, or None while it does not exist yet."""
    for attempt in (0, 1):
        creds = _SESSIONS[kid]
        if not creds.get("path") or not creds.get("session_token"):
            _refresh_session(kid)
            creds = _SESSIONS[kid]
        url = f"{os.environ['KASM_API_URL'].rstrip('/')}/{creds['path'].strip('/')}/{EXEC_URL_DIR}/{name}"
        req = urllib.request.Request(url, headers={
            "Cookie": f"username={creds['username']}; session_token={creds['session_token']}"})
        try:
            with urllib.request.urlopen(req, timeout=20, context=_CTX) as reply:
                data = reply.read(limit + 1)
            if len(data) > limit:
                raise RuntimeError("The session returned more data than expected.")
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (401, 403) and not attempt:
                _refresh_session(kid)  # a new login token, then once more
                continue
            raise RuntimeError(f"The desktop refused the download (HTTP {e.code}). Downloads may be "
                               "turned off for this workspace in Kasm.") from None
    raise RuntimeError("The desktop refused the download.")


def _wait_for(kid: str, name: str, seconds: float) -> bytes | None:
    deadline = time.monotonic() + seconds
    pause = 0.3
    while True:
        data = _fetch(kid, name, 4096)
        if data is not None or time.monotonic() >= deadline:
            return data
        time.sleep(pause)
        pause = min(pause * 1.5, 1.0)


def _cleanup(kid: str, rid: str) -> None:
    try:
        _exec_shell(kid, f"rm -f {EXEC_DIR}/{rid}.*")
    except Exception:
        pass  # leftovers sit in a hidden folder of a disposable desktop


def _target_path(args: dict) -> str:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip() or "\x00" in path or len(path) > 1024:
        raise ValueError("Give path: a file path in the session (relative paths start in /home/kasm-user).")
    return path


def _github_environment() -> dict:
    """git and the GitHub API inside the session use this instance's token (fine-grained, repo-scoped)."""
    token = os.environ.get("KASM_GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("No GitHub token is configured for this kasm-use instance (KASM_GITHUB_TOKEN).")
    return {
        "GITHUB_TOKEN": token, "GH_TOKEN": token,
        # Configuration through the environment (git 2.31+): no file to write, nothing in an exec command.
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_0": '!f() { echo username=x-access-token; echo "password=$GITHUB_TOKEN"; }; f',
        "GIT_CONFIG_KEY_1": "user.name",
        "GIT_CONFIG_VALUE_1": os.environ.get("KASM_GIT_NAME") or "Kasm agent",
        "GIT_CONFIG_KEY_2": "user.email",
        "GIT_CONFIG_VALUE_2": os.environ.get("KASM_GIT_EMAIL") or "kasm-agent@users.noreply.github.com",
    }


def kasm_exec(args, **kw):
    try:
        kid = _linux_session(args)
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Give command: the shell command to run.")
        if len(command.encode()) > EXEC_COMMAND_BYTES:
            raise ValueError(f"The command is longer than {EXEC_COMMAND_BYTES} bytes; upload a script with "
                             "kasm_upload and run that instead.")
        try:
            timeout = int(args.get("timeout_seconds", 30))
        except (TypeError, ValueError):
            raise ValueError("timeout_seconds must be a number.") from None
        timeout = max(1, min(timeout, EXEC_MAX_SECONDS))
        rid = secrets.token_hex(8)
        script = (f"d={EXEC_DIR}; cd /home/kasm-user\n"
                  f"echo {_b64(command.encode())} | base64 -d > \"$d/{rid}.cmd\"\n"
                  f"timeout -k 5 {timeout} bash \"$d/{rid}.cmd\" > \"$d/{rid}.out\" 2> \"$d/{rid}.err\" < /dev/null\n"
                  "rc=$?\n"
                  f"o=$(stat -c %s \"$d/{rid}.out\"); e=$(stat -c %s \"$d/{rid}.err\")\n"
                  f"truncate -s '<{EXEC_OUTPUT_BYTES}' \"$d/{rid}.out\" \"$d/{rid}.err\"\n"
                  f"echo \"$rc $o $e\" > \"$d/{rid}.rc.t\" && mv \"$d/{rid}.rc.t\" \"$d/{rid}.rc\"\n")
        started = time.monotonic()
        _exec_script(kid, rid, script)
        _keepalive(kid)
        status = _wait_for(kid, f"{rid}.rc", timeout + 15)
        if status is None:
            return _err(f"The command did not report back within {timeout + 15} s. It may still be running; "
                        "check with another kasm_exec (for example: ps -ef).")
        try:
            rc, out_size, err_size = (int(v) for v in status.split())
        except ValueError:
            raise RuntimeError("The session returned a malformed result.") from None
        stdout = _fetch(kid, f"{rid}.out", EXEC_OUTPUT_BYTES) or b""
        stderr = _fetch(kid, f"{rid}.err", EXEC_OUTPUT_BYTES) or b""
        _cleanup(kid, rid)
        result = {"session_id": kid, "exit_code": rc,
                  "stdout": stdout.decode("utf-8", "replace"), "stderr": stderr.decode("utf-8", "replace"),
                  "seconds": round(time.monotonic() - started, 1)}
        if rc in (124, 137) and result["seconds"] >= timeout:
            result["timed_out"] = True
            result["note"] = (f"Stopped after {timeout} s. For longer work start it in the background "
                              "(nohup ... > log 2>&1 &) and check on it with another kasm_exec.")
        for name, size in (("stdout", out_size), ("stderr", err_size)):
            if size > EXEC_OUTPUT_BYTES:
                result[f"{name}_truncated_from_bytes"] = size
        return _ok(**result)
    except Exception as e:
        return _err(str(e))


def kasm_upload(args, **kw):
    try:
        kid = _linux_session(args)
        path = _target_path(args)
        text, encoded = args.get("text"), args.get("content_base64")
        if (text is None) == (encoded is None):
            raise ValueError("Give exactly one of text or content_base64.")
        try:
            data = text.encode() if text is not None else base64.b64decode(encoded, validate=True)
        except (AttributeError, ValueError):
            raise ValueError("content_base64 is not valid base64.") from None
        if len(data) > FILE_MAX_BYTES:
            raise ValueError(f"The file is larger than {FILE_MAX_BYTES} bytes.")
        rid = secrets.token_hex(8)
        chunks = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
        for n, chunk in enumerate(chunks):  # Kasm runs these in any order; each lands whole, then counts
            part = f"{EXEC_DIR}/{rid}.part{n:04d}"
            write = f"echo {_b64(chunk)} | base64 -d > {part}.t" if chunk else f": > {part}.t"
            _exec_shell(kid, f"mkdir -p {EXEC_DIR} && {write} && mv {part}.t {part}")
        digest = hashlib.sha256(data).hexdigest()
        script = (f"d={EXEC_DIR}; cd /home/kasm-user\n"
                  f"t=$(echo {_b64(path.encode())} | base64 -d)\n"
                  f"for i in $(seq 60); do [ $(ls \"$d\"/{rid}.part* 2>/dev/null | grep -vc '\\.t$') -ge {len(chunks)} ] && break; sleep 0.5; done\n"
                  f"cat \"$d\"/{rid}.part[0-9][0-9][0-9][0-9] > \"$d/{rid}.tmp\"\n"
                  f"if [ \"$(sha256sum < \"$d/{rid}.tmp\" | cut -c1-64)\" = {digest} ] && mkdir -p \"$(dirname \"$t\")\""
                  f" && mv \"$d/{rid}.tmp\" \"$t\"; then r=ok; else r=failed; fi\n"
                  f"echo $r > \"$d/{rid}.rc.t\" && mv \"$d/{rid}.rc.t\" \"$d/{rid}.rc\"\n")
        _exec_script(kid, rid, script)
        status = _wait_for(kid, f"{rid}.rc", 45)
        _cleanup(kid, rid)
        if status is None or status.strip() != b"ok":
            raise RuntimeError("The upload did not complete (the path may not be writable for the desktop's user).")
        return _ok(session_id=kid, path=path, bytes=len(data), sha256=digest)
    except Exception as e:
        return _err(str(e))


def kasm_download(args, **kw):
    try:
        kid = _linux_session(args)
        path = _target_path(args)
        rid = secrets.token_hex(8)
        script = (f"d={EXEC_DIR}; cd /home/kasm-user\n"
                  f"t=$(echo {_b64(path.encode())} | base64 -d)\n"
                  "if [ -f \"$t\" ] && [ -r \"$t\" ]; then s=$(stat -c %s \"$t\")\n"
                  f"  [ \"$s\" -le {FILE_MAX_BYTES} ] && cp \"$t\" \"$d/{rid}.bin\"\n"
                  "  r=\"$s $(sha256sum < \"$t\" | cut -c1-64)\"\n"
                  "else r=missing; fi\n"
                  f"echo \"$r\" > \"$d/{rid}.rc.t\" && mv \"$d/{rid}.rc.t\" \"$d/{rid}.rc\"\n")
        _exec_script(kid, rid, script)
        status = _wait_for(kid, f"{rid}.rc", 30)
        try:
            if status is None:
                raise RuntimeError("The desktop did not answer within 30 s.")
            if status.strip() == b"missing":
                raise RuntimeError(f"No readable file at {path}.")
            size, digest = status.split()
            size = int(size)
            if size > FILE_MAX_BYTES:
                raise RuntimeError(f"The file is {size} bytes, more than the {FILE_MAX_BYTES} kasm_download returns. "
                                   "Compress or split it first with kasm_exec.")
            data = _fetch(kid, f"{rid}.bin", FILE_MAX_BYTES) or b""
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest.decode():
                raise RuntimeError("The file changed while it was being read; try again.")
        finally:
            _cleanup(kid, rid)
        try:
            text = data.decode("utf-8")
            if "\x00" in text:
                raise UnicodeDecodeError("utf-8", data, 0, 1, "binary")
            return _ok(session_id=kid, path=path, bytes=size, sha256=digest.decode(), text=text)
        except UnicodeDecodeError:
            return _ok(session_id=kid, path=path, bytes=size, sha256=digest.decode(), content_base64=_b64(data))
    except Exception as e:
        return _err(str(e))


# ------------------------------------------------------------------------------ schemas
_SID = {"session_id": {"type": "string",
                       "description": "A session you started or attached to. May be omitted only while you "
                                      "have a single session."}}

_VERIFY = ("Return a screenshot with the result, taken once the screen has changed and then stayed still for 1 s "
           "(about 4 s at most; after an Enter or a double-click, which often open a program, at least 3 s and "
           "about 5 s at most), and the screen's size. settled only means the screen stopped changing: a "
           "program that is still opening can appear later, so check the picture. changed false means the "
           "desktop showed no reaction yet; call kasm_look before sending the input again.")

_TOOLS = [
    ("kasm_list", kasm_list,
     "List Kasm workspaces you can start, the sessions you control, and (where enabled) the owner's "
     "dashboard sessions you could take over with kasm_attach.",
     {"type": "object", "properties": {}}),
    ("kasm_claim_pilot", kasm_claim_pilot,
     "Attach to a running Windows pilot session launched from the dashboard by this instance's configured owner.",
     {"type": "object", "required": ["session_id"], "properties": {"session_id": {
         "type": "string",
         "description": "The 32-character id of a Windows session the owner launched from the Kasm dashboard."}}}),
    ("kasm_attach", kasm_attach,
     "Take control of a running session that the owner launched from the Kasm dashboard under this instance's "
     "own Kasm user, for example a desktop where they have already signed in to a website. kasm_list shows "
     "these under attachable. The owner can keep using it too. Whatever they are signed in to there is in "
     "your hands: do only what they asked. kasm_stop releases an attached session without ending it.",
     {"type": "object", "required": ["session_id"], "properties": {"session_id": {
         "type": "string", "description": "A session_id listed under attachable by kasm_list."}}}),
    ("kasm_start", kasm_start,
     "Start a session of one of the workspaces kasm_list shows, as the owner, so they can watch it. "
     "Returns the session's state: when it is ready call kasm_look, otherwise call kasm_wait until it is. "
     "Only sessions you start can be controlled.",
     {"type": "object", "required": ["workspace"], "properties": {
         "workspace": {"type": "string", "description": "Workspace name exactly as kasm_list shows it."},
         "persistent_profile_mode": {
             "type": "string", "enum": ["Enabled", "Disabled"],
             "description": "Explicitly enable or disable a workspace persistent profile at launch. "
                            "Defaults to Kasm policy. Reset is intentionally not supported."
         },
         "github": {
             "type": "boolean",
             "description": "Linux desktops only: give the session this instance's GitHub access. git clone, "
                            "commit and push over https://github.com work without a login, and $GITHUB_TOKEN "
                            "is set for the GitHub API, for example to open a pull request: curl -s -H "
                            "\"Authorization: Bearer $GITHUB_TOKEN\" https://api.github.com/repos/OWNER/REPO/pulls "
                            "-d '{\"title\":\"...\",\"head\":\"branch\",\"base\":\"main\"}'. Only the repositories "
                            "the token allows. Never print the token."
         }
     }}),
    ("kasm_wait", kasm_wait,
     "Wait until a session's desktop is ready to look at and use. Returns its state: ready, preparing, queued "
     "or failed, with a detail line. Some desktops take minutes to prepare; while the state is preparing or "
     "queued, call kasm_wait again. Those also report elapsed_seconds since the launch began, the step "
     "(like 4 of 6), step_seconds spent in it and usually_seconds it takes. Each call returns within "
     "timeout_seconds.",
     {"type": "object", "properties": {
         **_SID, "timeout_seconds": {"type": "number", "description": "How long to wait (default 60). Values outside 5-90 "
                                                             "are brought into that range."}}}),
    ("kasm_look", kasm_look,
     "Live screenshot of your Kasm session. Look before clicking. After an action, use verify_after=true "
     "to return a screenshot with the action, or call kasm_look to inspect the result. A program that "
     "takes seconds to open may appear after a verify_after screenshot; call kasm_look for it.",
     {"type": "object", "properties": {**_SID, "wait_seconds": {"type": "number", "description": "Pause before capturing (default 2)."}}}),
    ("kasm_click", kasm_click, "Click at x,y in the coordinate space of the latest kasm_look image.",
     {"type": "object", "required": ["x", "y"], "properties": {
         **_SID, "x": {"type": "integer"}, "y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "double": {"type": "boolean"},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_drag", kasm_drag,
     "Drag with the mouse held down from one point to another, in the coordinate space of the latest "
     "kasm_look image: move menu items, drag windows or tabs, move sliders, select text, drag and drop.",
     {"type": "object", "required": ["from_x", "from_y", "to_x", "to_y"], "properties": {
         **_SID, "from_x": {"type": "integer"}, "from_y": {"type": "integer"},
         "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_type", kasm_type,
     "Type text into the focused field of the Kasm session (click the field first). NEVER type passwords, "
     "MFA codes, or payment details — stop and ask the owner to take over the session for those.",
     {"type": "object", "required": ["text"], "properties": {
         **_SID, "text": {"type": "string"}, "press_enter": {"type": "boolean"},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_paste", kasm_paste,
     "Paste text into the focused field through the clipboard: fast, and exact for any characters. Sets the "
     "session's clipboard, then presses the paste shortcut. Terminals usually need shortcut \"ctrl+shift+v\". "
     "It replaces whatever was on the session's clipboard. If the session does not allow clipboard-in "
     "(Kasm's Allow Clipboard Up), the shortcut pastes the desktop's old clipboard instead, so check the "
     "result. A terminal may ask you to confirm a paste of several lines. A desktop with no clipboard "
     "link (a macOS guest, for one) refuses and tells you to use kasm_type. NEVER paste passwords, "
     "MFA codes, or payment details — stop and ask the owner to take over the session for those.",
     {"type": "object", "required": ["text"], "properties": {
         **_SID, "text": {"type": "string"},
         "shortcut": {"type": "string", "description": "Paste shortcut (default ctrl+v)."},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_key", kasm_key,
     "Press keys or shortcuts in the Kasm session. Join keys held together with + (ctrl+l, ctrl+shift+t, "
     "ctrl+plus) and separate presses with spaces (Tab Tab Return). A single letter or digit is itself. "
     "On a macOS desktop use cmd and option (cmd+space, cmd+q, cmd+c). "
     f"Named keys: {vnc.KEY_NAMES}.",
     {"type": "object", "required": ["keys"], "properties": {
         **_SID, "keys": {"type": "string"},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_scroll", kasm_scroll,
     "Scroll the Kasm session, optionally at x,y from the latest kasm_look image. A desktop that ignores "
     "the wheel (a macOS guest, for one) refuses and tells you which keys to press instead.",
     {"type": "object", "properties": {
         **_SID, "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "amount": {"type": "integer", "description": "Wheel clicks, 1-30 (default 5)"},
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "verify_after": {"type": "boolean", "description": _VERIFY}}}),
    ("kasm_exec", kasm_exec,
     "Run a shell command in your Linux desktop session (Ubuntu Noble and the like, not Windows or macOS) "
     "as the desktop's own non-root user, starting in /home/kasm-user. Returns exit_code, stdout and stderr "
     f"(each up to {EXEC_OUTPUT_BYTES} bytes). Runs with bash; there is no input. A command stops after "
     f"timeout_seconds (default 30, at most {EXEC_MAX_SECONDS}); start longer work in the background "
     "(nohup ... > log 2>&1 &) and check on it later. The desktop does not show it.",
     {"type": "object", "required": ["command"], "properties": {
         **_SID, "command": {"type": "string", "description": "Shell command or short script."},
         "timeout_seconds": {"type": "integer", "description": f"1-{EXEC_MAX_SECONDS}, default 30."}}}),
    ("kasm_upload", kasm_upload,
     f"Write a file (up to {FILE_MAX_BYTES} bytes) into your Linux desktop session, creating folders as "
     "needed. Give text for a text file or content_base64 for any file. Relative paths start in /home/kasm-user.",
     {"type": "object", "required": ["path"], "properties": {
         **_SID, "path": {"type": "string"}, "text": {"type": "string"},
         "content_base64": {"type": "string"}}}),
    ("kasm_download", kasm_download,
     f"Read a file (up to {FILE_MAX_BYTES} bytes) from your Linux desktop session. Returns text when the "
     "file is UTF-8 text, otherwise content_base64. Relative paths start in /home/kasm-user.",
     {"type": "object", "required": ["path"], "properties": {**_SID, "path": {"type": "string"}}}),
    ("kasm_stop", kasm_stop,
     "Stop (destroy) a session you started, when the task is finished or the owner asks. A session you "
     "attached to is released instead and keeps running.",
     {"type": "object", "properties": {**_SID}}),
]


def _available() -> bool:
    return all(os.environ.get(v) for v in _REQUIRED_ENV)


def register(ctx) -> None:
    """Hermes Agent plugin entry point (see hermes-plugin/)."""
    for name, handler, description, params in _TOOLS:
        ctx.register_tool(
            name=name, toolset=TOOLSET,
            schema={"name": name, "description": description, "parameters": params},
            handler=handler, check_fn=_available, requires_env=_REQUIRED_ENV,
            description=description, emoji="🖥️",
        )
