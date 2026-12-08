#!/usr/bin/env python3
"""Pi harness plugin for sijba — standalone, no dependency on
sijba-agent-controller's own code, same shape as sijba-cursor-plugin.

"pi" here means the real Pi Coding Agent (https://pi.dev,
npm:@earendil-works/pi-coding-agent) — a full agent CLI with its own
read/bash/edit/write tools, session management and multi-provider model
support. This plugin is a thin wrapper around that CLI (shelling out to
`pi -p --mode json`, one invocation per turn), the same relationship
sijba-cursor-plugin has to the `cursor-agent` CLI — it is NOT a bespoke
from-scratch agent loop.

Runs in Docker (see Dockerfile) rather than a shared venv/PATH, since pi is
a whole Node.js toolchain with its own global install, not a lightweight
Python dependency — isolating it avoids clashing with anything else on the
host and matches how a "real" external tool should be packaged.

Plugin contract (documented in sijba-agent-controller/README.md):
  - read SIJBA_URL / SIJBA_TOKEN / PROJECT_NAME / WORK_DIR / REGISTRY_FILE
    from the environment
  - self-register exactly one sijba channel over its own WebSocket connection
  - handle /archive and /pause locally: write REGISTRY_FILE's own status
    entry directly (no shared import — see _set_registry_status below) and
    exit with the reserved code (90 archived / 91 paused) *before* the
    process actually stops, so the controller can tell "stopped on
    purpose" apart from "crashed" purely from the exit code
  - handle /log [n] locally from an in-memory ring buffer

Environment variables
----------------------
SIJBA_URL       sijba WebSocket URL (required) — e.g. wss://<account>.sijba.eu
SIJBA_TOKEN     Auth token (required)
PROJECT_NAME    Registry key / trigger word (required) — e.g. "sijba-web"
WORK_DIR        Working directory for pi's tools (required) — mounted at
                /work in the docker catalog entry; pi's own $HOME is also
                pointed here (see Dockerfile) so session state survives a
                container restart
REGISTRY_FILE   Path to the controller's registry.json (required)
AI_API_URL      Unused by this plugin (pi talks to providers directly, not
                a single fixed base URL) — kept required anyway so a
                missing api= on the catalog entry fails loudly, same as
                AI_API_KEY below
AI_API_KEY      API key for AI_API_NAME's provider (required) — mapped to
                the provider-specific env var pi expects, e.g.
                AI_API_NAME=openrouter -> OPENROUTER_API_KEY
AI_API_NAME     Provider name (required) — passed to pi as --provider, and
                used to pick the *_API_KEY env var name from
                docs/providers.md's table (see _provider_env_var)
PI_MODEL        Default model id (default: openai/gpt-4o-mini) — a per-project
                override in WORK_DIR/.pi.json ("model" key) wins if present;
                set/read it live from the channel with /model [name]
PI_CMD          pi CLI command (default: pi)
"""
from __future__ import annotations

import asyncio
import collections
import fcntl
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import websockets

# Exit-code contract with the controller — see sijba-agent-controller/exit_codes.py.
EXIT_ARCHIVED = 90
EXIT_PAUSED = 91

PLUGIN_NAME = "pi"  # this repo *is* the pi plugin — no TOOL switch needed

SIJBA_URL = os.environ.get("SIJBA_URL", "")
if not SIJBA_URL:
    print("ERROR: SIJBA_URL environment variable required (e.g. wss://<account>.sijba.eu)", file=sys.stderr)
    sys.exit(1)

SIJBA_TOKEN = os.environ.get("SIJBA_TOKEN", "")
PROJECT_NAME = os.environ.get("PROJECT_NAME", "")
WORK_DIR = Path(os.environ.get("WORK_DIR", ""))
REGISTRY_FILE = os.environ.get("REGISTRY_FILE", "")
AI_API_KEY = os.environ.get("AI_API_KEY", "")
AI_API_NAME = os.environ.get("AI_API_NAME", "")
DEFAULT_MODEL = os.environ.get("PI_MODEL", "openai/gpt-4o-mini")
PI_CMD = os.environ.get("PI_CMD", "pi")

# Per-project model override, read fresh on every turn (see current_model())
# — PI_MODEL is a catalog-level env var, shared by every project running the
# pi plugin. A model choice is naturally per-project/per-channel instead
# (one research project might want a cheap model, another a stronger one),
# so it lives in the project's own WORK_DIR rather than the shared catalog
# entry — a config file, not an env var, is the right shape for "settable
# per channel". JSON kept minimal (just `model` today) but is a dict so it
# can grow (e.g. temperature) without a format change.
CONFIG_PATH = WORK_DIR / ".pi.json"


def _load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        _log(f"ignoring unreadable {CONFIG_PATH}: {exc}")
        return {}


def _save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


# The pi session this project continues (--session-id) and whether it was already told how to show an
# image. Kept in CONFIG_PATH so a restart of the plugin picks the same session up again: the default
# name is stable, but /reset moves to a new name, which would otherwise be forgotten on restart.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def saved_session() -> tuple[str | None, bool]:
    cfg = _load_config()
    sid = cfg.get("session_id")
    return (sid if isinstance(sid, str) and _SESSION_ID_RE.match(sid) else None), bool(cfg.get("hinted"))


def save_session(session_id: str, hinted: bool) -> None:
    try:
        cfg = _load_config()
        cfg["session_id"], cfg["hinted"] = session_id, hinted
        _save_config(cfg)
    except OSError as exc:
        _log(f"could not save session to {CONFIG_PATH}: {exc}")


def current_model() -> str:
    return _load_config().get("model") or DEFAULT_MODEL


def _provider_env_var(name: str) -> str:
    """Matches the "Environment Variable" column of pi's own
    docs/providers.md table (e.g. openrouter -> OPENROUTER_API_KEY,
    anthropic -> ANTHROPIC_API_KEY) — works for every provider in that
    table since they all follow this exact pattern."""
    return f"{name.upper().replace('-', '_')}_API_KEY"


if not SIJBA_TOKEN:
    print("ERROR: SIJBA_TOKEN environment variable required", file=sys.stderr)
    sys.exit(1)
if not PROJECT_NAME:
    print("ERROR: PROJECT_NAME environment variable required", file=sys.stderr)
    sys.exit(1)
if not WORK_DIR.is_dir():
    print(f"ERROR: WORK_DIR {WORK_DIR} does not exist", file=sys.stderr)
    sys.exit(1)
if not REGISTRY_FILE:
    print("ERROR: REGISTRY_FILE environment variable required", file=sys.stderr)
    sys.exit(1)
if not AI_API_KEY or not AI_API_NAME:
    print(
        "ERROR: AI_API_KEY/AI_API_NAME required — register this plugin in the "
        "controller's catalog with an api= reference (see apis.py / "
        "'controller apis list'), or set AI_API_KEY/AI_API_NAME directly "
        "for standalone runs (AI_API_NAME must be a provider pi knows, e.g. "
        "'openrouter' — see docs/providers.md in the pi package).",
        file=sys.stderr,
    )
    sys.exit(1)

PLUGIN_ID = f"{PLUGIN_NAME}-{PROJECT_NAME}"
CHANNEL_ID = f"{PLUGIN_NAME}:{PROJECT_NAME}"

_LOG_BUFFER: collections.deque[str] = collections.deque(maxlen=200)


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"{ts} [{PROJECT_NAME}] {msg}"
    _LOG_BUFFER.append(line)
    print(line, flush=True)


def _set_registry_status(name: str, status: str) -> None:
    """Read-modify-write REGISTRY_FILE directly — same JSON shape as
    sijba-agent-controller/registry.py, but no import of it: this repo has
    to stand on its own, same as any other git-sourced plugin would."""
    path = Path(REGISTRY_FILE)
    with open(path, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            raw = f.read().strip()
            data = json.loads(raw) if raw else {"roots": [], "projects": {}}
            data.setdefault("projects", {}).setdefault(name, {})["status"] = status
            data["projects"][name]["status_changed_at"] = time.time()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
            os.replace(tmp, path)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Pi backend — one `pi -p --mode json` invocation per turn, streamed. Same
# "fresh process per turn, resumed via a stable id" shape as
# sijba-cursor-plugin's CursorSession, but pi's own --session-id (rather
# than a session id we'd have to remember from a prior response) lets us
# pick the id ourselves — PROJECT_NAME by default, bumped by /reset.
# ---------------------------------------------------------------------------

MAX_CHARS_TO_UI = 8000


def _truncate(text: str, limit: int = MAX_CHARS_TO_UI) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated, {len(text) - limit} more chars]"


async def _iter_json_lines(stream: asyncio.StreamReader):
    """Yield complete newline-delimited lines with no hard size limit — see
    sijba-cursor-plugin/main.py's identical helper for why plain
    `readline()` (64KiB buffer, raises on overrun) isn't safe here: a
    tool-call event embedding a large file read/diff can exceed that
    before hitting its own newline."""
    buf = bytearray()
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            if buf:
                yield bytes(buf)
            return
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                break
            yield bytes(buf[:idx])
            del buf[: idx + 1]


def _http_base() -> str:
    return SIJBA_URL.replace("wss://", "https://").replace("ws://", "http://")


# ---- images the agent wants to show: it marks them, we upload them and attach them to the reply ----
#
# Two explicit markers (nothing is guessed from the file system):
#   ```sijba-attach            one image path per line
#   path/to/image.png
#   ```
#   ![caption](path/to/image.png)        markdown image with a local path
# Markers inside code (a fenced block or `inline code`) are examples and are left alone. The files are
# uploaded to Core (/api/upload); only an id travels with the reply, the app fetches the picture itself.

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}  # no svg: the app cannot show it inline
MAX_IMAGES_PER_REPLY = 6
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # Core refuses uploads over 25 MB
_ATTACH_BLOCK_RE = re.compile(r"```sijba-attach[ \t]*\n(.*?)\n?```[ \t]*\n?", re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CODE_RE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)
SESSION_HINT = (
    "[sijba] To show the user an image, put its path (inside the project folder) in a block:\n"
    "```sijba-attach\npath/to/image.png\n```\n"
    "or use a markdown image with a local path. Do not paste image data.\n\n"
)


def _resolve_image(raw: str, work_dir: Path) -> Path | None:
    """The file `raw` names, if it is an image inside work_dir (symlinks resolved) and small enough."""
    raw = raw.strip().strip("'\"")
    if not raw or "://" in raw:
        return None
    root = work_dir.resolve()
    cand = Path(os.path.expanduser(raw))
    try:
        real = (cand if cand.is_absolute() else root / cand).resolve()
        if (real.suffix.lower() in IMAGE_EXTS and real.is_file() and root in real.parents
                and 0 < real.stat().st_size <= MAX_IMAGE_BYTES):
            return real
    except (OSError, ValueError):
        pass
    return None


def _extract_images(text: str, work_dir: Path) -> tuple[str, list[Path]]:
    """(text without the sijba-attach blocks and the attached markdown images, the images to upload)."""
    raw: list[str] = []
    for m in _ATTACH_BLOCK_RE.finditer(text or ""):
        raw += [ln for ln in m.group(1).splitlines() if ln.strip()]
    text = _ATTACH_BLOCK_RE.sub("", text or "")
    seen: dict[Path, None] = {}
    for r in raw:
        p = _resolve_image(r, work_dir)
        if p:
            seen.setdefault(p)

    def _md(m: re.Match) -> str:  # a markdown image that became an attachment leaves the text
        p = _resolve_image(m.group(1), work_dir)
        if p:
            seen.setdefault(p)
            return ""
        return m.group(0)

    parts = _CODE_RE.split(text)  # odd entries are the code segments
    text = "".join(part if i % 2 else _MD_IMAGE_RE.sub(_md, part) for i, part in enumerate(parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, list(seen)[:MAX_IMAGES_PER_REPLY]


def _upload_image(path: Path) -> dict:
    """POST the file to Core's /api/upload (multipart, stdlib only). Returns Core's JSON."""
    import mimetypes
    import uuid
    boundary = uuid.uuid4().hex
    name = re.sub(r'["\r\n]', "_", path.name)
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{_http_base()}/api/upload", data=body, method="POST",
        headers={"Authorization": f"Bearer {SIJBA_TOKEN}", "User-Agent": "sijba-pi-plugin/1.0",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


async def _upload_images(paths: list[Path]) -> list[dict]:
    attachments = []
    for path in paths:
        try:
            res = await asyncio.to_thread(_upload_image, path)
            attachments.append({"id": res["id"]})
            _log(f"image attached: {path.name} ({res.get('size')} bytes)")
        except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
            _log(f"image upload failed ({path.name}): {exc}")
    return attachments


class PiSession:
    def __init__(self, work_dir: Path):
        self.work_dir = work_dir
        saved_id, saved_hinted = saved_session()
        self.session_id = saved_id or f"sijba-{PROJECT_NAME}"
        self.current_proc: asyncio.subprocess.Process | None = None
        self._hinted = saved_hinted  # has this conversation been told how to show an image yet?
        if saved_id:
            _log(f"Pi session: resuming saved session {saved_id}")

    async def reset(self) -> None:
        """No API call to "clear" a pi session — start a differently-named
        one instead, so --session-id creates it fresh on the next turn
        while the old session file is simply abandoned (still on disk,
        inspectable, just never --session-id'd again)."""
        self.session_id = f"sijba-{PROJECT_NAME}-{int(time.time())}"
        self._hinted = False
        save_session(self.session_id, False)
        _log(f"Pi session reset -> {self.session_id}")

    async def kill(self) -> bool:
        """Abort whatever turn is currently running, then reset — same
        effect as /reset, plus actually terminating a still-running pi
        invocation instead of waiting it out. Returns whether anything was
        actually running to kill."""
        proc = self.current_proc
        killed = bool(proc and proc.returncode is None)
        if killed:
            proc.kill()
        await self.reset()
        return killed

    async def send(self, text: str, on_chunk=None) -> dict:
        """Returns {"text", "model", "usage"}. `usage` is pi's own shape
        ({input, output, cacheRead, cacheWrite, totalTokens, cost}), not
        OpenAI's {prompt_tokens, ...} — see the channel_update call site
        below for the field name this maps to."""
        model = current_model()
        cmd = [
            PI_CMD, "-p", "--mode", "json",
            "--provider", AI_API_NAME, "--model", model,
            "--session-id", self.session_id,
            "--", text if self._hinted else SESSION_HINT + text,
        ]
        if not self._hinted:
            self._hinted = True
            save_session(self.session_id, True)
        env = dict(os.environ)
        env[_provider_env_var(AI_API_NAME)] = AI_API_KEY

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=self.work_dir, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            self.current_proc = proc
            final_text = ""
            model_used = model
            usage: dict = {}
            model_error = ""
            stderr_buf = bytearray()

            async def _pump_stdout() -> None:
                nonlocal final_text, model_used, usage, model_error
                async for line in _iter_json_lines(proc.stdout):
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    etype = event.get("type")
                    if etype == "message_update":
                        ev = event.get("assistantMessageEvent") or {}
                        ev_type = ev.get("type")
                        if ev_type == "text_delta" and on_chunk:
                            await on_chunk(_truncate(ev.get("delta", "")))
                        elif ev_type == "thinking_end" and on_chunk:
                            # One notice per reasoning block, not one per
                            # token — thinking_delta used to fall into the
                            # generic branch below and fire on every single
                            # delta (found live: hundreds of "_[thinking_
                            # delta]_" chunks flooding one turn). thinking_end
                            # carries the whole block in `content`, same
                            # shape as text_end, so a short preview here is
                            # free — no need to buffer deltas ourselves.
                            preview = _truncate(ev.get("content", "").strip(), 280)
                            if preview:
                                await on_chunk(f"\n_[thinking: {preview}]_\n")
                        elif ev_type not in (
                            "text_start", "text_delta", "text_end",
                            "thinking_start", "thinking_delta", "thinking_end",
                        ) and on_chunk:
                            # Tool calls and anything else pi's schema adds
                            # later surface here too — better a generic
                            # notice than silently dropping activity the
                            # channel would otherwise show nothing for.
                            await on_chunk(f"\n_[{ev_type or 'event'}]_\n")
                    elif etype == "turn_end":
                        msg = event.get("message") or {}
                        final_text = "".join(
                            b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text"
                        )
                        final_text = _truncate(final_text)
                        model_used = msg.get("model", model_used)
                        usage = msg.get("usage") or {}
                        # A failed model call (bad API key, no credit, unknown
                        # model) ends the turn with stopReason "error" and no
                        # content; pi still exits 0. Without this the user got
                        # "(no output)" and no hint why.
                        if msg.get("stopReason") == "error":
                            model_error = str(msg.get("errorMessage") or "model call failed")

            async def _pump_stderr() -> None:
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_buf.extend(chunk)

            await asyncio.wait_for(asyncio.gather(_pump_stdout(), _pump_stderr()), timeout=600)
            await proc.wait()

            stderr_text = bytes(stderr_buf).decode(errors="replace").strip()
            if stderr_text:
                _log(f"stderr: {stderr_text}")
            _log(
                f"usage model={model_used} in={usage.get('input', 0)} "
                f"cacheRead={usage.get('cacheRead', 0)} out={usage.get('output', 0)}"
            )

            if proc.returncode != 0 and not final_text:
                detail = stderr_text or f"exited {proc.returncode}, no output"
                _log(f"invocation failed (exit {proc.returncode})")
                return {"text": f"Error: pi failed — {_truncate(detail, 800)}"}

            if model_error and not final_text:
                _log(f"model error: {model_error}")
                return {"text": f"Error: the model call failed ({model_used}) — {_truncate(model_error, 500)}"}

            return {"text": final_text or "(no output)", "model": model_used, "usage": usage}
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.kill()
            return {"text": "Error: pi timeout (600s)"}
        except Exception as exc:
            if proc and proc.returncode is None:
                proc.kill()
            return {"text": f"Error: {exc}"}
        finally:
            self.current_proc = None

    async def close(self) -> None:
        _log("Pi session closed")


# ---------------------------------------------------------------------------
# sijba plugin protocol (single project channel, self-registered) — same
# shape as sijba-cursor-plugin/main.py's PluginClient.
# ---------------------------------------------------------------------------

def _strip_trigger(text: str) -> str:
    for trigger in (PROJECT_NAME, CHANNEL_ID):
        if text.lower().startswith(trigger.lower()):
            return text[len(trigger):].strip()
    return text.strip()


def _is_kill_command(text: str) -> bool:
    stripped = _strip_trigger(text)
    if not stripped.startswith("/"):
        return False
    cmd, _, _ = stripped[1:].partition(" ")
    return cmd.lower().strip() == "kill"


def _project_description() -> str:
    """The channel hint: what this project is about. sijba's router tells
    channels apart by it, so it has to be specific to the project — generic
    plugin text would read the same on every channel. The controller's
    per-project description (PROJECT_DESCRIPTION, `describe` command) wins,
    else the first paragraph of the project's README.md, else just the
    project name. Not CLAUDE.md / AGENTS.md: those are instructions to the
    agent (personas, internal URLs), not a description of the project."""
    desc = os.environ.get("PROJECT_DESCRIPTION", "").strip()
    if desc:
        return desc
    for name in ("README.md",):
        try:
            text = (WORK_DIR / name).read_text(errors="replace")
        except OSError:
            continue
        para: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "![", "[![", "<", "---", "```", "|", ">")):
                if para:
                    break
                continue
            para.append(line)
        if para:
            text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", " ".join(para))   # [text](url) -> text
            text = re.sub(r"[*_`]", "", text).strip()
            if text:
                return text[:300] + ("…" if len(text) > 300 else "")
    return f"Project {PROJECT_NAME}"


class PluginClient:
    def __init__(self):
        self.ws = None
        self.session = PiSession(WORK_DIR)
        self.shutdown_event = asyncio.Event()
        self.exit_code = 0
        self._reconnect_backoff = 5
        self._msg_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._inflight: dict[str, asyncio.Event] = {}
        self._completed_replies: dict[str, str] = {}

    async def connect(self):
        ws_url = SIJBA_URL.replace("https://", "wss://").replace("http://", "ws://")
        ws_url = f"{ws_url}/api/plugin/ws"
        _log(f"Connecting to {ws_url} as {PLUGIN_ID}")
        self.ws = await websockets.connect(
            ws_url, ping_interval=30, ping_timeout=60, close_timeout=5,
            additional_headers={"Authorization": f"Bearer {SIJBA_TOKEN}"},
        )
        _log("Connected!")

        await self.ws.send(json.dumps({
            "type": "register",
            "plugin_id": PLUGIN_ID,
            "capabilities": ["conversation", "tools", "files", "code", "agent"],
            "channels": {
                CHANNEL_ID: {
                    "label": f"Pi: {PROJECT_NAME}",
                    "hint": _project_description(),
                    "triggers": [f"@{PROJECT_NAME}", f"@{CHANNEL_ID}"],
                    "capabilities": ["code", "analysis", "debugging", "files", "terminal", "refactor", "test"],
                    "metadata": {"plugin": PLUGIN_NAME, "project": PROJECT_NAME, "working_dir": str(WORK_DIR),
                                 "model": f"{current_model()} via {AI_API_NAME}"},
                }
            },
        }))
        self._reconnect_backoff = 5
        self._worker_task = asyncio.create_task(self._message_worker())
        try:
            await self.message_loop()
        finally:
            if self._worker_task is not None:
                self._worker_task.cancel()
                try:
                    await self._worker_task
                except asyncio.CancelledError:
                    pass
                self._worker_task = None

    async def _message_worker(self) -> None:
        while True:
            msg = await self._msg_queue.get()
            try:
                await self.handle_message(msg)
            except Exception as exc:
                _log(f"handle_message error: {exc}")
            finally:
                self._msg_queue.task_done()

    async def message_loop(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "registered":
                    _log(f"Plugin registered: {msg['plugin_id']}")
                elif mtype == "channel_registered":
                    _log(f"Channel registered: {msg['channel_id']} (ok={msg.get('ok')})")
                elif mtype == "message":
                    if _is_kill_command(msg["payload"]["text"]):
                        # Bypasses _msg_queue on purpose: the one-turn-at-a-
                        # time worker would otherwise queue /kill behind the
                        # very turn it's meant to abort, making it useless
                        # against a stuck/looping agent. Runs concurrently
                        # with whatever the worker is currently doing.
                        asyncio.create_task(self._handle_kill(msg))
                    else:
                        await self._msg_queue.put(msg)
                elif mtype == "ping":
                    await self.ws.send(json.dumps({"type": "pong"}))
                elif mtype == "error":
                    _log(f"Server error: {msg.get('message')}")
        except websockets.ConnectionClosed:
            _log("Connection closed")
        except Exception as exc:
            _log(f"Message loop error: {exc}")

    def _remember_reply(self, envelope_id: str, text: str) -> None:
        self._completed_replies[envelope_id] = text
        while len(self._completed_replies) > 50:
            oldest = next(iter(self._completed_replies))
            self._completed_replies.pop(oldest, None)

    async def _reply(self, channel_id: str, envelope_id: str, text: str, attachments: list | None = None) -> None:
        try:
            await self.ws.send(json.dumps({
                "type": "reply", "channel": channel_id, "envelope_id": envelope_id,
                "text": text, "continue": True,
                **({"attachments": attachments} if attachments else {}),
            }))
        except Exception as exc:
            _log(f"Failed to send reply: {exc}")

    async def _handle_kill(self, msg: dict) -> None:
        """See message_loop — runs outside _msg_queue so it takes effect
        immediately against a running turn instead of waiting behind it."""
        channel_id = msg["channel"]
        envelope_id = msg["payload"]["envelope_id"]
        killed = await self.session.kill()
        reply = (
            f"{PROJECT_NAME}: killed running turn, session reset — next message starts fresh."
            if killed else
            f"{PROJECT_NAME}: nothing running, session reset anyway."
        )
        _log(f"killed via /kill (had_running_turn={killed})")
        self._remember_reply(envelope_id, reply)
        await self._reply(channel_id, envelope_id, reply)

    async def _handle_local_command(self, channel_id: str, envelope_id: str, text: str) -> bool:
        cmd, _, rest = text[1:].partition(" ")
        cmd = cmd.lower().strip()

        if cmd == "log":
            n = 10
            if rest.strip().isdigit():
                n = min(int(rest.strip()), len(_LOG_BUFFER) or 10)
            reply = "\n".join(list(_LOG_BUFFER)[-n:]) or "(no logs yet)"
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            return True

        if cmd == "model":
            new_model = rest.strip()
            if not new_model:
                cfg_model = _load_config().get("model")
                source = f"set for this project ({CONFIG_PATH.name})" if cfg_model else f"default (PI_MODEL={DEFAULT_MODEL})"
                reply = f"Current model: {current_model()} — {source}"
            else:
                cfg = _load_config()
                cfg["model"] = new_model
                _save_config(cfg)
                reply = f"Model for {PROJECT_NAME} set to {new_model} (next turn uses it)."
                _log(f"model changed to {new_model!r} via /model")
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            return True

        if cmd in ("archive", "pause"):
            status = "archived" if cmd == "archive" else "paused"
            code = EXIT_ARCHIVED if cmd == "archive" else EXIT_PAUSED
            try:
                _set_registry_status(PROJECT_NAME, status)
            except Exception as exc:
                reply = f"Error updating registry: {exc}"
                self._remember_reply(envelope_id, reply)
                await self._reply(channel_id, envelope_id, reply)
                return True
            reply = f"{PROJECT_NAME} {status}. Stopping."
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            _log(f"{status} via /{cmd} — shutting down (exit {code})")
            self.exit_code = code
            self.shutdown_event.set()
            await self.ws.close()
            return True

        if cmd == "session":
            arg = rest.strip()
            sid = self.session.session_id
            if not arg:
                reply = f"Session {sid} (kept in {CONFIG_PATH.name}, survives restarts)."
            elif _SESSION_ID_RE.match(arg):
                self.session.session_id = arg
                self.session._hinted = False  # unknown conversation: tell it once
                save_session(arg, False)
                reply = f"Session set to {arg} - the next message continues it (created if it does not exist)."
            else:
                reply = "Usage: /session [<name>] - letters, digits, . _ - (up to 80)."
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            return True

        if cmd == "reset":
            await self.session.reset()
            reply = f"{PROJECT_NAME} reset — next message starts a fresh pi session, no prior context."
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            return True

        if cmd:
            reply = "Unsupported here: /archive, /pause, /reset, /kill, /session [name], /model [name], /log [n]. Anything else — just plain text."
            self._remember_reply(envelope_id, reply)
            await self._reply(channel_id, envelope_id, reply)
            return True
        return False

    async def handle_message(self, msg: dict):
        channel_id = msg["channel"]
        payload = msg["payload"]
        envelope_id = payload["envelope_id"]
        text = payload["text"]

        if envelope_id in self._completed_replies:
            _log(f"redelivery of completed envelope={envelope_id} — resending reply")
            await self._reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return
        if envelope_id in self._inflight:
            _log(f"redelivery of in-flight envelope={envelope_id} — waiting")
            await self._inflight[envelope_id].wait()
            if envelope_id in self._completed_replies:
                await self._reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return

        done = asyncio.Event()
        self._inflight[envelope_id] = done
        try:
            await self._handle_message_inner(channel_id, envelope_id, text)
        finally:
            done.set()
            self._inflight.pop(envelope_id, None)

    async def _handle_message_inner(self, channel_id: str, envelope_id: str, text: str) -> None:
        text = _strip_trigger(text)
        if not text:
            self._remember_reply(envelope_id, "")
            await self._reply(channel_id, envelope_id, "")
            return

        if text.lstrip().startswith("/"):
            if await self._handle_local_command(channel_id, envelope_id, text.lstrip()):
                return

        async def _on_chunk(delta: str) -> None:
            try:
                await self.ws.send(json.dumps({
                    "type": "reply_chunk", "channel": channel_id, "envelope_id": envelope_id, "text": delta,
                }))
            except Exception as exc:
                _log(f"Failed to send reply_chunk: {exc}")

        _log(f"handling envelope={envelope_id} text={text[:120]!r}")
        try:
            response = await self.session.send(text, on_chunk=_on_chunk)
        except Exception as exc:
            response = {"text": f"Error: {exc}"}
        reply_text = response.get("text", "")

        if response.get("model"):
            try:
                await self.ws.send(json.dumps({
                    "type": "channel_update", "channel_id": channel_id,
                    "metadata": {
                        "model": response["model"],
                        "context_tokens": (response.get("usage") or {}).get("input", 0),
                    },
                }))
            except Exception as exc:
                _log(f"Failed to send channel_update: {exc}")

        reply_text, image_paths = _extract_images(reply_text, WORK_DIR)
        images = await _upload_images(image_paths)
        self._remember_reply(envelope_id, reply_text)
        await self._reply(channel_id, envelope_id, reply_text, images)

    async def run_forever(self):
        loop = asyncio.get_event_loop()

        def _request_shutdown() -> None:
            self.shutdown_event.set()
            if self.ws is not None:
                asyncio.ensure_future(self.ws.close())

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_shutdown)
            except NotImplementedError:
                pass

        while not self.shutdown_event.is_set():
            try:
                await self.connect()
            except Exception as exc:
                _log(f"Connection failed: {exc}")
            if self.shutdown_event.is_set():
                break
            _log(f"Reconnecting in {self._reconnect_backoff}s...")
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=self._reconnect_backoff)
            except asyncio.TimeoutError:
                pass
            self._reconnect_backoff = min(self._reconnect_backoff * 2, 300)

        await self.session.close()
        _log("Shutdown complete")


async def main() -> int:
    client = PluginClient()
    await client.run_forever()
    return client.exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
