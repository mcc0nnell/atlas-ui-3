"""Inbound A2A 1.0 (JSON-RPC binding) over the agent-runs machinery.

``GET /.well-known/agent-card.json`` serves the Agent Card and ``POST /a2a``
takes JSON-RPC 2.0 requests. Both are off (404) unless ``FEATURE_A2A_ENABLED``
and the agent-runs API ground (``FEATURE_AGENT_RUNS_API_ENABLED``, chat
history, agent mode) are on.

Each peer is provisioned by the operator in ``A2A_PEERS_FILE`` with its own
bearer token (stored only as a SHA-256 hash), and a fixed ATLAS user,
workspace and model. Nothing in a request -- message fields, metadata,
tenant -- can choose identity or scope. A peer reaches only tasks it created
here (or ids the operator granted it explicitly, status-only).

Implemented: SendMessage (new task, or follow-up through ``contextId``),
GetTask, CancelTask, ListTasks, SendStreamingMessage and SubscribeToTask (SSE), and
push-notification configs with delivery to operator-allowlisted callback hosts.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from atlas.core.agent_runs_paths import A2A_CARD_PATH, A2A_RPC_PATH
from atlas.routes import a2a_signing
from atlas.routes.a2a_limits import RateLimiter
from atlas.routes.a2a_protocol import (
    ACCEPTED_INPUT_MODES,
    DEFAULT_MAX_PART_BYTES,
    PROTOCOL_VERSION,
    SETTLED_RUN_STATES,
    TERMINAL_RUN_STATES,
    ContentTypeError,
    parse_message,
    project_artifact,
    project_status,
    project_task,
    reply_artifact_id,
    version_supported,
)
from atlas.routes.a2a_push import PushConfigError, PushPolicy, parse_allowed_hosts, valid_id
from atlas.routes.a2a_tokens import TokenFeed

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

# JSON-RPC / A2A error codes (spec 5.4).
INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = -32600, -32601, -32602, -32603
PARSE_ERROR = -32700
TASK_NOT_FOUND, TASK_NOT_CANCELABLE, PUSH_NOT_SUPPORTED = -32001, -32002, -32003
UNSUPPORTED_OPERATION, CONTENT_TYPE_NOT_SUPPORTED, VERSION_NOT_SUPPORTED = -32004, -32005, -32009
# Implementation-defined server error: ATLAS refused to admit or continue the run.
RUN_REFUSED = -32050
RATE_LIMITED = -32051
LAUNCH_METHODS = frozenset({"SendMessage", "SendStreamingMessage"})

# A2A 0.3 method names, accepted for callers that still use them. Only the
# names are mapped: requests and replies keep the 1.0 wire format, and the
# A2A-Version header must still say 1.0.
METHOD_ALIASES = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
    "tasks/pushNotificationConfig/set": "CreateTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/get": "GetTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/list": "ListTaskPushNotificationConfigs",
    "tasks/pushNotificationConfig/delete": "DeleteTaskPushNotificationConfig",
    "agent/getAuthenticatedExtendedCard": "GetExtendedAgentCard",
}


def canonical_method(name: Any) -> Any:
    return METHOD_ALIASES.get(name, name) if isinstance(name, str) else name


_UNSUPPORTED = {
    "GetExtendedAgentCard": UNSUPPORTED_OPERATION,
}


# ---------------------------------------------------------------------------
# Peers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Peer:
    """Operator-provisioned peer: one credential, one fixed ATLAS scope."""

    name: str
    token_sha256: bytes
    task_ids: frozenset[str] = frozenset()
    user: str = ""
    workspace: str = ""
    model: str = ""
    compliance_level: Optional[str] = None
    allow_approval_pause: bool = False
    rate_limit_per_minute: Optional[int] = None
    max_streams: Optional[int] = None

    @property
    def can_launch(self) -> bool:
        return bool(self.user and self.workspace and self.model)


def authenticate(authorization: str, peers: tuple[Peer, ...]) -> Peer | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not 32 <= len(token) <= 512:
        return None
    if not token.isascii() or any(c.isspace() for c in token):
        return None
    digest = hashlib.sha256(token.encode("ascii")).digest()
    matches = [peer for peer in peers if hmac.compare_digest(peer.token_sha256, digest)]
    return matches[0] if len(matches) == 1 else None


def parse_peers(document: Any) -> tuple[Peer, ...]:
    """Validate ``{"peers": [...]}``; any defect rejects the whole file."""
    if not isinstance(document, dict) or not isinstance(document.get("peers"), list):
        raise ValueError("Expected an object with a 'peers' list")
    peers, names, digests = [], set(), set()
    allowed = {"name", "token_sha256", "task_ids", "user", "workspace", "model",
               "compliance_level", "allow_approval_pause", "rate_limit_per_minute",
               "max_streams"}
    for entry in document["peers"]:
        if not isinstance(entry, dict) or set(entry) - allowed:
            raise ValueError("Invalid peer entry")
        name = entry.get("name")
        digest = str(entry.get("token_sha256", "")).lower()
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            raise ValueError("Invalid peer name")
        if not _HEX64.match(digest):
            raise ValueError(f"Peer {name}: token_sha256 must be 64 hex characters")
        if name in names or digest in digests:
            raise ValueError("Peer names and tokens must be unique")
        task_ids = entry.get("task_ids") or []
        if not isinstance(task_ids, list) or not all(isinstance(t, str) and t for t in task_ids):
            raise ValueError(f"Peer {name}: task_ids must be a list of ids")
        scope = [entry.get(k) or "" for k in ("user", "workspace", "model")]
        if any(not isinstance(v, str) for v in scope) or (any(scope) and not all(scope)):
            raise ValueError(f"Peer {name}: user, workspace and model are set together")
        level = entry.get("compliance_level")
        if level is not None and not isinstance(level, str):
            raise ValueError(f"Peer {name}: invalid compliance_level")
        limits = {}
        for key in ("rate_limit_per_minute", "max_streams"):
            value = entry.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"Peer {name}: {key} must be a non-negative integer")
            limits[key] = value
        names.add(name)
        digests.add(digest)
        peers.append(Peer(
            name=name, token_sha256=bytes.fromhex(digest), task_ids=frozenset(task_ids),
            user=scope[0], workspace=scope[1], model=scope[2], compliance_level=level,
            allow_approval_pause=bool(entry.get("allow_approval_pause", False)),
            **limits,
        ))
    return tuple(peers)


_peer_cache: dict[str, tuple[float, tuple[Peer, ...]]] = {}


def load_peers(path: Optional[str]) -> tuple[Peer, ...]:
    """Peers from the configured file, reloaded when it changes."""
    if not path:
        raise ValueError("A2A_PEERS_FILE is not set")
    mtime = os.stat(path).st_mtime
    cached = _peer_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(path, encoding="utf-8") as handle:
        peers = parse_peers(json.load(handle))
    _peer_cache[path] = (mtime, peers)
    return peers


# ---------------------------------------------------------------------------
# Grants and context aliases
# ---------------------------------------------------------------------------


@dataclass
class A2AStore:
    """Which peer created which task, and each peer's context aliases.

    Persisted as JSON (mode 600) when ``path`` is set, so grants survive a
    restart; process-local otherwise.
    """

    path: Optional[str] = None
    tasks: dict[str, dict[str, str]] = field(default_factory=dict)
    contexts: dict[str, dict[str, str]] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)
    texts: dict[str, dict[str, str]] = field(default_factory=dict)
    push: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    loaded: bool = False

    @staticmethod
    def _key(*parts: str) -> str:
        return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if self.loaded:
            return
        self.loaded = True
        if self.path and os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            self.tasks = dict(data.get("tasks") or {})
            self.contexts = dict(data.get("contexts") or {})
            self.messages = dict(data.get("messages") or {})
            self.texts = dict(data.get("texts") or {})
            self.push = dict(data.get("push") or {})

    def _save(self) -> None:
        if not self.path:
            return
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".a2a-state-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"tasks": self.tasks, "contexts": self.contexts,
                           "messages": self.messages, "texts": self.texts,
                           "push": self.push}, handle)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def task(self, peer: Peer, task_id: str) -> Optional[dict[str, str]]:
        self._load()
        grant = self.tasks.get(task_id)
        return grant if grant and grant.get("peer") == peer.name else None

    def context(self, peer: Peer, alias: str) -> Optional[dict[str, str]]:
        self._load()
        return self.contexts.get(self._key(peer.name, alias))

    def message(self, peer: Peer, message_id: str) -> Optional[str]:
        self._load()
        return self.messages.get(self._key(peer.name, message_id))

    def push_configs(self, task_id: str) -> dict[str, dict[str, Any]]:
        self._load()
        return dict(self.push.get(task_id) or {})

    def set_push(self, task_id: str, config_id: str, config: dict[str, Any]) -> None:
        self._load()
        self.push.setdefault(task_id, {})[config_id] = config
        self._save()

    def delete_push(self, task_id: str, config_id: str) -> bool:
        self._load()
        removed = self.push.get(task_id, {}).pop(config_id, None) is not None
        if not self.push.get(task_id, True):
            del self.push[task_id]
        if removed:
            self._save()
        return removed

    def meta(self, task_id: str) -> Optional[dict[str, str]]:
        """The peer's own message that started the task (kept for task history)."""
        self._load()
        return self.texts.get(task_id)

    def tasks_of(self, peer: Peer) -> list[tuple[str, dict[str, str]]]:
        """Tasks this peer created, newest first."""
        self._load()
        return [(tid, grant) for tid, grant in reversed(list(self.tasks.items()))
                if grant.get("peer") == peer.name]

    def record(self, peer: Peer, *, task_id: str, alias: str, conversation_id: str,
               message_id: str, text: str = "") -> None:
        self._load()
        if text:
            self.texts[task_id] = {"message_id": message_id, "text": text}
        self.tasks[task_id] = {"peer": peer.name, "context": alias}
        self.contexts[self._key(peer.name, alias)] = {
            "conversation_id": conversation_id, "latest_task": task_id}
        self.messages[self._key(peer.name, message_id)] = task_id
        self._save()


_stores: dict[Optional[str], A2AStore] = {}


def get_store(path: Optional[str]) -> A2AStore:
    if path not in _stores:
        _stores[path] = A2AStore(path=path)
    return _stores[path]


# ---------------------------------------------------------------------------
# Agent Card
# ---------------------------------------------------------------------------


def agent_card(endpoint: str, version: str, *, allow_http: bool = False,
               name: str = "ATLAS", push: bool = False) -> dict[str, Any]:
    """Build the card from an explicitly configured endpoint URL.

    HTTPS is required unless the operator allows plain HTTP for an internal
    network (``A2A_ALLOW_HTTP_URL``).
    """
    url = urlsplit(endpoint)
    schemes = ("https", "http") if allow_http else ("https",)
    if (url.scheme not in schemes or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("A configured HTTPS endpoint is required")
    return {
        "name": name,
        "description": (
            "ATLAS agent runs over A2A. Each authenticated peer runs text tasks as "
            "its operator-assigned ATLAS user, in a fixed workspace and model, and "
            "receives the final reply as a text artifact."
        ),
        "version": version,
        "supportedInterfaces": [{
            "url": endpoint, "protocolBinding": "JSONRPC",
            "protocolVersion": PROTOCOL_VERSION,
        }],
        "capabilities": {"streaming": True, "pushNotifications": push,
                         "extendedAgentCard": False},
        "defaultInputModes": list(ACCEPTED_INPUT_MODES),
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"peerBearer": {
            "httpAuthSecurityScheme": {"scheme": "Bearer"},
        }},
        "securityRequirements": [{"schemes": {"peerBearer": {"list": []}}}],
        # Pre-1.0 form of the same requirement: clients that predate
        # securityRequirements (for example Hermes' a2a_discover) read this
        # field to tell whether the agent needs credentials.
        "security": [{"peerBearer": []}],
        "skills": [{
            "id": "atlas-agent-run", "name": "ATLAS agent run",
            "description": (
                "Run a plain-text task as an ATLAS agent and return its final reply. "
                "Send a later message with the same contextId to continue the "
                "conversation. Tasks can be polled with GetTask and cancelled."
            ),
            "tags": ["agent", "atlas"],
        }],
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def rpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


@dataclass
class Backend:
    """The agent-runs operations the dispatcher may call (substitutable in tests)."""

    get_run: Callable[[str], Awaitable[Mapping[str, Any]]]
    launch: Callable[..., Awaitable[Mapping[str, Any]]]
    follow_up: Callable[..., Awaitable[Mapping[str, Any]]]
    cancel: Callable[[str], Awaitable[Mapping[str, Any]]]
    store: A2AStore
    blocking_timeout: float = 60.0
    poll_interval: float = 0.5
    stream_timeout: float = 600.0
    max_part_bytes: int = DEFAULT_MAX_PART_BYTES
    push: PushPolicy = field(default_factory=PushPolicy)
    limiter: RateLimiter = field(default_factory=RateLimiter)
    rate_limit_per_minute: int = 120
    launch_limit_per_minute: int = 20
    max_streams: int = 4
    watch_interval: float = 2.0
    token_source: Optional[Callable[..., Any]] = None
    chunk_interval: float = 0.1
    push_watch_max: float = 3600.0
    keepalive_interval: float = 15.0


def _refusal(exc: Exception) -> RpcError:
    code = getattr(exc, "code", "launch_refused")
    if code == "run_not_found":
        return RpcError(TASK_NOT_FOUND, "Task not found")
    if code == "invalid_request":
        return RpcError(INVALID_PARAMS, str(exc))
    if code in ("conversation_busy", "waiting_for_input", "not_continuable"):
        return RpcError(UNSUPPORTED_OPERATION, str(exc), {"reason": code})
    return RpcError(RUN_REFUSED, str(exc), {"reason": code})


def _idempotency_key(peer: Peer, message_id: str) -> str:
    return "a2a-" + hashlib.sha256(f"{peer.name}\x00{message_id}".encode()).hexdigest()[:48]


async def _read_run(backend: Backend, run_id: str) -> Mapping[str, Any]:
    try:
        run = await backend.get_run(run_id)
    except Exception as exc:  # LaunchRefused and friends
        raise _refusal(exc) from exc
    if not run or run.get("run_id") != run_id:
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    return run


async def _authorized_run(peer: Peer, backend: Backend, task_id: Any):
    """(run, alias, include_result) for a task this peer may see, else TaskNotFound."""
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 200:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    grant = backend.store.task(peer, task_id)
    if grant is None and task_id not in peer.task_ids:
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    run = await _read_run(backend, task_id)
    if grant is not None:
        if peer.user and run.get("user") and run["user"].lower() != peer.user.lower():
            raise RpcError(TASK_NOT_FOUND, "Task not found")
        return run, grant["context"], True
    # Operator-granted observation: status only, no conversation text.
    return run, None, False


def _project(run: Mapping[str, Any], alias: Optional[str], include_result: bool, *,
             history_length: int = 0, backend: Optional[Backend] = None,
             include_artifacts: bool = True) -> dict:
    user_message = backend.store.meta(run["run_id"]) if backend and history_length else None
    try:
        return project_task(
            {k: run[k] for k in ("run_id", "conversation_id", "status", "updated_at",
                                 "result", "result_status") if k in run},
            context_id=alias, include_result=include_result, history_length=history_length,
            user_message=user_message, include_artifacts=include_artifacts,
        )
    except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise RpcError(INTERNAL, "Internal error") from exc


async def _get_task(params: Any, peer: Peer, backend: Backend) -> dict:
    if not isinstance(params, dict) or set(params) - {"id", "historyLength"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    history = params.get("historyLength", 0)
    if type(history) is not int or history < 0:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    return _project(run, alias, include, history_length=history, backend=backend)


async def _wait_settled(backend: Backend, run: Mapping[str, Any]) -> Mapping[str, Any]:
    deadline = time.monotonic() + backend.blocking_timeout
    while run.get("status") not in SETTLED_RUN_STATES and time.monotonic() < deadline:
        await asyncio.sleep(backend.poll_interval)
        run = await _read_run(backend, run["run_id"])
    return run


@dataclass
class _Admitted:
    """A message the store and the agent-runs layer accepted (or replayed)."""

    run_id: str
    alias: str
    include: bool = True
    return_immediately: bool = False
    history_length: int = 0
    replay: bool = False
    snapshot: Optional[Mapping[str, Any]] = None  # the launch handle of a new run


async def _admit(params: Any, peer: Peer, backend: Backend) -> _Admitted:
    if not isinstance(params, dict) or set(params) - {"message", "configuration", "metadata"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    config = params.get("configuration") or {}
    if not isinstance(config, dict) or set(config) - {
            "acceptedOutputModes", "historyLength", "returnImmediately",
            "taskPushNotificationConfig"}:
        raise RpcError(INVALID_PARAMS, "Invalid configuration")
    inline_push = None
    if config.get("taskPushNotificationConfig"):
        inline_push = await _checked_push_config(backend, config["taskPushNotificationConfig"])
    modes = config.get("acceptedOutputModes")
    if modes is not None and (not isinstance(modes, list) or (
            modes and not {"text/plain", "text/*", "*/*"} & set(modes))):
        raise RpcError(CONTENT_TYPE_NOT_SUPPORTED, "This agent replies in text/plain only")
    return_immediately = config.get("returnImmediately", False)
    history_length = config.get("historyLength", 0)
    if (not isinstance(return_immediately, bool) or type(history_length) is not int
            or history_length < 0):
        raise RpcError(INVALID_PARAMS, "Invalid configuration")
    try:
        msg = parse_message(params.get("message"), max_part_bytes=backend.max_part_bytes)
    except ContentTypeError as exc:
        raise RpcError(CONTENT_TYPE_NOT_SUPPORTED, str(exc)) from exc
    except ValueError as exc:
        raise RpcError(INVALID_PARAMS, str(exc)) from exc
    if not peer.can_launch:
        raise RpcError(UNSUPPORTED_OPERATION, "This peer may only observe granted tasks")

    store = backend.store
    async with store.lock:
        replay = store.message(peer, msg["message_id"])
        if replay is not None:
            run, alias, include = await _authorized_run(peer, backend, replay)
            return _Admitted(run["run_id"], alias, include, return_immediately,
                             history_length, replay=True)
        if msg["task_id"] is not None:
            run, alias, _ = await _authorized_run(peer, backend, msg["task_id"])
            if alias is None:
                raise RpcError(TASK_NOT_FOUND, "Task not found")
            if msg["context_id"] is not None and msg["context_id"] != alias:
                raise RpcError(INVALID_PARAMS, "contextId does not match the task")
            if run.get("status") in TERMINAL_RUN_STATES:
                raise RpcError(UNSUPPORTED_OPERATION,
                               "Task is in a terminal state; send with its contextId to continue")
            raise RpcError(UNSUPPORTED_OPERATION,
                           "ATLAS does not accept messages into a running task")
        key = _idempotency_key(peer, msg["message_id"])
        alias = msg["context_id"]
        existing = store.context(peer, alias) if alias else None
        try:
            if existing is not None:
                handle = await backend.follow_up(
                    existing["latest_task"], message=msg["text"],
                    allow_approval_pause=peer.allow_approval_pause, idempotency_key=key)
            else:
                alias = alias or str(uuid.uuid4())
                handle = await backend.launch(
                    user_email=peer.user, workspace=peer.workspace, model=peer.model,
                    message=msg["text"], compliance_level=peer.compliance_level,
                    allow_approval_pause=peer.allow_approval_pause, idempotency_key=key)
        except RpcError:
            raise
        except Exception as exc:
            raise _refusal(exc) from exc
        run_id = handle.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise RpcError(INTERNAL, "Internal error")
        store.record(peer, task_id=run_id, alias=alias,
                     conversation_id=str(handle.get("conversation_id") or ""),
                     message_id=msg["message_id"], text=msg["summary"])
        logger.info("A2A peer %s started task %s", peer.name, run_id)
        if inline_push is not None:
            store.set_push(run_id, inline_push[0], inline_push[1])
            _ensure_watch(backend, run_id, alias, str(handle.get("status") or ""))
    return _Admitted(run_id, alias, True, return_immediately, history_length, snapshot=handle)


async def _send_message(params: Any, peer: Peer, backend: Backend) -> dict:
    admitted = await _admit(params, peer, backend)
    run = await _read_run(backend, admitted.run_id)
    if not admitted.replay and not admitted.return_immediately:
        run = await _wait_settled(backend, run)
    return {"task": _project(run, admitted.alias, admitted.include,
                             history_length=admitted.history_length, backend=backend)}


# ---------------------------------------------------------------------------
# Streaming (SSE)
# ---------------------------------------------------------------------------


@dataclass
class StreamReply:
    """A validated streaming request: the HTTP layer turns events into SSE frames."""

    request_id: Any
    events: AsyncIterator[Optional[dict]]
    keepalive: bool = True


def _context_for(run: Mapping[str, Any], alias: Optional[str]) -> str:
    return alias if alias is not None else str(run.get("conversation_id") or "")


def _transition_events(run: Mapping[str, Any], alias: Optional[str], include: bool) -> list[dict]:
    """Events for a state change: the final artifact (if any), then the status update."""
    context = _context_for(run, alias)
    events: list[dict] = []
    try:
        if run.get("status") in SETTLED_RUN_STATES and include:
            artifact = project_artifact({k: run.get(k) for k in (
                "run_id", "status", "result", "result_status")})
            if artifact is not None:
                events.append({"artifactUpdate": {
                    "taskId": run["run_id"], "contextId": context,
                    "artifact": artifact, "lastChunk": True}})
        events.append({"statusUpdate": {
            "taskId": run["run_id"], "contextId": context,
            "status": project_status(run, context_id=context, include_result=include)}})
    except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise RpcError(INTERNAL, "Internal error") from exc
    return events


def _chunk_event(run: Mapping[str, Any], context: str, chunk: Any) -> dict:
    artifact: dict[str, Any] = {"artifactId": reply_artifact_id(run["run_id"]),
                                "parts": [{"text": chunk.text}]}
    if not chunk.append:
        artifact["name"] = "Final reply"
    return {"artifactUpdate": {"taskId": run["run_id"], "contextId": context,
                               "artifact": artifact, "append": chunk.append,
                               "lastChunk": False}}


def _finish_events(run: Mapping[str, Any], alias: Optional[str], include: bool,
                   feed: Optional[TokenFeed]) -> list[dict]:
    """The closing events of a stream whose artifact was sent as token chunks.

    The artifact the client holds is the sum of the chunks. When that equals the
    completed answer, a ``lastChunk`` marker with no text closes it; when it does
    not (a segment that never streamed, a dropped token, a truncated or edited
    result), the full answer follows as a non-append artifact so the client ends
    with exactly the completed answer. A run that did not complete closes its
    artifact as partial.
    """
    events = _transition_events(run, alias, include)
    if feed is None or not feed.sent_any:
        return events
    context = _context_for(run, alias)
    base = {"taskId": run["run_id"], "contextId": context}
    final = events[0].get("artifactUpdate") if len(events) > 1 else None
    if final is not None:
        answer = final["artifact"]["parts"][0]["text"]
        if feed.matches(answer):
            closing = {**base, "artifact": {"artifactId": final["artifact"]["artifactId"],
                                            "parts": [{"text": ""}]},
                       "append": True, "lastChunk": True}
            return [{"artifactUpdate": closing}, events[-1]]
        return events
    closing = {**base, "artifact": {"artifactId": reply_artifact_id(run["run_id"]),
                                    "parts": [{"text": ""}]},
               "append": True, "lastChunk": True, "metadata": {"partial": True}}
    return [{"artifactUpdate": closing}, events[-1]]


async def _follow_run(backend: Backend, run: Mapping[str, Any], alias: Optional[str],
                      include: bool) -> AsyncIterator[Optional[dict]]:
    """Task snapshot, then updates until the run settles or the stream time limit passes.

    With a token source the reply arrives as ``artifactUpdate`` chunks while the
    run is still working (see ``_finish_events``); otherwise ATLAS exposes the
    reply only when the run completes, and it arrives as one artifact just before
    the closing status update. ``None`` is a keepalive tick.
    """
    yield {"task": _project(run, alias, include)}
    feed = None
    if include and backend.token_source is not None and run.get("status") not in SETTLED_RUN_STATES:
        candidate = TokenFeed()
        if candidate.attach(backend.token_source, run["run_id"]):
            feed = candidate
    context = _context_for(run, alias)
    try:
        seen = run.get("status")
        started = last_event = time.monotonic()
        next_poll = started + backend.poll_interval
        while run.get("status") not in SETTLED_RUN_STATES:
            now = time.monotonic()
            if now - started >= backend.stream_timeout:
                return
            wait = max(0.0, next_poll - now)
            if feed is not None:
                if await feed.wait(wait) and backend.chunk_interval:
                    await asyncio.sleep(backend.chunk_interval)  # let a burst coalesce
                chunk = feed.drain()
                if chunk is not None:
                    last_event = time.monotonic()
                    yield _chunk_event(run, context, chunk)
                if time.monotonic() < next_poll:
                    continue
            else:
                await asyncio.sleep(wait)
            next_poll = time.monotonic() + backend.poll_interval
            run = await _read_run(backend, run["run_id"])
            if run.get("status") != seen:
                seen = run.get("status")
                last_event = time.monotonic()
                if feed is not None and seen in SETTLED_RUN_STATES:
                    chunk = feed.drain()  # tokens that arrived while the status was read
                    if chunk is not None:
                        yield _chunk_event(run, context, chunk)
                    events = _finish_events(run, alias, include, feed)
                else:
                    events = _transition_events(run, alias, include)
                for event in events:
                    yield event
            elif time.monotonic() - last_event >= backend.keepalive_interval:
                last_event = time.monotonic()
                yield None
    finally:
        if feed is not None:
            feed.close()


async def _send_streaming(params: Any, peer: Peer, backend: Backend):
    admitted = await _admit(params, peer, backend)
    if admitted.snapshot is not None:
        run: Mapping[str, Any] = {"run_id": admitted.run_id, "conversation_id": "",
                                  **admitted.snapshot}
        run = {**run, "status": admitted.snapshot.get("status") or "queued"}
    else:
        run = await _read_run(backend, admitted.run_id)
    return _follow_run(backend, run, admitted.alias, admitted.include)


async def _subscribe(params: Any, peer: Peer, backend: Backend):
    if not isinstance(params, dict) or set(params) - {"id"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    if run.get("status") in SETTLED_RUN_STATES:
        raise RpcError(UNSUPPORTED_OPERATION, "Task is not running; use GetTask")
    return _follow_run(backend, run, alias, include)


_STREAMERS = {"SendStreamingMessage": _send_streaming, "SubscribeToTask": _subscribe}


def sse_frame(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n\n"


async def sse_stream(reply: StreamReply, on_open: Optional[Callable[[], None]] = None,
                     on_close: Optional[Callable[[], None]] = None) -> AsyncIterator[bytes]:
    if on_open:
        on_open()
    try:
        async for event in reply.events:
            if event is None:
                yield b": keepalive\n\n"
            else:
                yield sse_frame({"jsonrpc": "2.0", "id": reply.request_id, "result": event})
    except RpcError as exc:
        yield sse_frame(rpc_error(reply.request_id, exc.code, exc.message, exc.data))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("A2A stream failed")
        yield sse_frame(rpc_error(reply.request_id, INTERNAL, "Internal error"))
    finally:
        if on_close:
            on_close()


# ---------------------------------------------------------------------------
# ListTasks
# ---------------------------------------------------------------------------

LIST_DEFAULT_PAGE, LIST_MAX_PAGE, LIST_MAX_SCAN = 50, 100, 500
_TASK_STATES = frozenset({
    "TASK_STATE_UNSPECIFIED", "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING",
    "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED", "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED",
})


def _page_offset(token: Any) -> int:
    if token in (None, ""):
        return 0
    try:
        if not isinstance(token, str) or not token.startswith("o"):
            raise ValueError
        offset = int(token[1:])
        if offset < 0 or offset > 10**7:
            raise ValueError
        return offset
    except ValueError:
        raise RpcError(INVALID_PARAMS, "Invalid pageToken") from None


def _parse_timestamp(value: Any) -> float:
    if not isinstance(value, str):
        raise RpcError(INVALID_PARAMS, "Invalid statusTimestampAfter")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RpcError(INVALID_PARAMS, "Invalid statusTimestampAfter") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


async def _list_tasks(params: Any, peer: Peer, backend: Backend) -> dict:
    params = params if params is not None else {}
    if not isinstance(params, dict) or set(params) - {
            "contextId", "status", "pageSize", "pageToken", "historyLength",
            "statusTimestampAfter", "includeArtifacts"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    context = params.get("contextId") or None
    if context is not None and not isinstance(context, str):
        raise RpcError(INVALID_PARAMS, "Invalid contextId")
    status = params.get("status") or None
    if status is not None and status not in _TASK_STATES:
        raise RpcError(INVALID_PARAMS, "Invalid status")
    if status == "TASK_STATE_UNSPECIFIED":
        status = None
    size = params.get("pageSize", LIST_DEFAULT_PAGE)
    if type(size) is not int or not 1 <= size <= LIST_MAX_PAGE:
        raise RpcError(INVALID_PARAMS, f"pageSize must be 1-{LIST_MAX_PAGE}")
    history = params.get("historyLength", 0)
    if type(history) is not int or history < 0:
        raise RpcError(INVALID_PARAMS, "Invalid historyLength")
    artifacts = params.get("includeArtifacts", False)
    if not isinstance(artifacts, bool):
        raise RpcError(INVALID_PARAMS, "Invalid includeArtifacts")
    after = (_parse_timestamp(params["statusTimestampAfter"])
             if params.get("statusTimestampAfter") else None)
    offset = _page_offset(params.get("pageToken"))

    # Only tasks this peer created: observation grants are status-only, per task.
    candidates = [tid for tid, grant in backend.store.tasks_of(peer)
                  if context is None or grant.get("context") == context]
    run_filter = status is not None or after is not None

    async def fetch(task_id: str) -> Optional[Mapping[str, Any]]:
        try:
            return await _read_run(backend, task_id)
        except RpcError as exc:
            if exc.code == TASK_NOT_FOUND:
                return None  # reaped from the runs layer
            raise

    def matches(run: Mapping[str, Any]) -> bool:
        if status is not None and project_status(
                run, context_id="x", include_result=False)["state"] != status:
            return False
        return after is None or (run.get("updated_at") is not None
                                 and run["updated_at"] > after)

    selected: list[tuple[str, Mapping[str, Any]]] = []
    next_token = ""
    if run_filter:
        found = []
        for task_id in candidates[:LIST_MAX_SCAN]:
            run = await fetch(task_id)
            if run is not None and matches(run):
                found.append((task_id, run))
        total = len(found)
        selected = found[offset:offset + size]
        if offset + size < total:
            next_token = f"o{offset + size}"
    else:
        total = len(candidates)
        for task_id in candidates[offset:offset + size]:
            run = await fetch(task_id)
            if run is not None:
                selected.append((task_id, run))
        if offset + size < total:
            next_token = f"o{offset + size}"
    tasks = []
    for task_id, run in selected:
        grant = backend.store.tasks[task_id]
        tasks.append(_project(run, grant["context"], True, history_length=history,
                              backend=backend, include_artifacts=artifacts))
    return {"tasks": tasks, "nextPageToken": next_token, "pageSize": size, "totalSize": total}


# ---------------------------------------------------------------------------
# Push notifications
# ---------------------------------------------------------------------------

_watchers: dict[str, asyncio.Task] = {}


def _require_push(backend: Backend) -> PushPolicy:
    if not backend.push.enabled:
        raise RpcError(PUSH_NOT_SUPPORTED, "Push notifications are not supported")
    return backend.push


async def _checked_push_config(backend: Backend, raw: Any) -> tuple[str, dict[str, Any]]:
    """(config id, storable config) after the URL passed the destination policy."""
    policy = _require_push(backend)
    config_id = raw.get("id") if isinstance(raw, dict) else None
    if config_id is not None and valid_id(config_id) is None:
        raise RpcError(INVALID_PARAMS, "Invalid push notification config id")
    try:
        config = policy.parse_config(raw)
        await policy.check_destination(config["url"])
    except PushConfigError as exc:
        raise RpcError(INVALID_PARAMS, str(exc)) from exc
    return config_id or uuid.uuid4().hex, config


def _push_view(task_id: str, config_id: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """The config as the peer sees it: never the token or credentials it supplied."""
    view: dict[str, Any] = {"id": config_id, "taskId": task_id, "url": config["url"]}
    auth = config.get("authentication")
    if auth:
        view["authentication"] = {"scheme": auth["scheme"]}
    return view


def _ensure_watch(backend: Backend, task_id: str, alias: Optional[str], seen: str) -> None:
    running = _watchers.get(task_id)
    if running is not None and not running.done():
        return
    _watchers[task_id] = asyncio.get_running_loop().create_task(
        _watch_run(backend, task_id, alias, seen))


async def _watch_run(backend: Backend, task_id: str, alias: Optional[str], seen: str) -> None:
    """Deliver each later state change of a task to its registered callbacks."""
    deadline = time.monotonic() + backend.push_watch_max
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(backend.watch_interval)
            configs = backend.store.push_configs(task_id)
            if not configs:
                return
            try:
                run = await _read_run(backend, task_id)
                if run.get("status") != seen:
                    seen = run.get("status")
                    for event in _transition_events(run, alias, True):
                        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
                        for config in configs.values():
                            await backend.push.deliver(config, body)
            except RpcError:
                return
            if run.get("status") in TERMINAL_RUN_STATES:
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("A2A push watcher failed")
    finally:
        if _watchers.get(task_id) is asyncio.current_task():
            del _watchers[task_id]


async def _push_task(params: Any, peer: Peer, backend: Backend, allowed: set[str]):
    _require_push(backend)
    if not isinstance(params, dict) or set(params) - allowed:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, _ = await _authorized_run(peer, backend, params.get("taskId"))
    if alias is None:  # observation grants never configure callbacks
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    return run, alias


async def _create_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, alias = await _push_task(
        params, peer, backend, {"tenant", "id", "taskId", "url", "token", "authentication"})
    task_id = run["run_id"]
    config_id, config = await _checked_push_config(backend, params)
    existing = backend.store.push_configs(task_id)
    if config_id not in existing and len(existing) >= backend.push.max_configs_per_task:
        raise RpcError(INVALID_PARAMS, "Too many push notification configs for this task")
    backend.store.set_push(task_id, config_id, config)
    if run.get("status") not in TERMINAL_RUN_STATES:
        _ensure_watch(backend, task_id, alias, str(run.get("status") or ""))
    return _push_view(task_id, config_id, config)


def _config_id(params: Mapping[str, Any]) -> str:
    config_id = valid_id(params.get("id"))
    if config_id is None:
        raise RpcError(INVALID_PARAMS, "Invalid push notification config id")
    return config_id


async def _get_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "id"})
    config_id = _config_id(params)
    config = backend.store.push_configs(run["run_id"]).get(config_id)
    if config is None:
        raise RpcError(TASK_NOT_FOUND, "Push notification config not found")
    return _push_view(run["run_id"], config_id, config)


async def _list_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "pageSize", "pageToken"})
    size = params.get("pageSize", LIST_DEFAULT_PAGE)
    if type(size) is not int or not 1 <= size <= LIST_MAX_PAGE:
        raise RpcError(INVALID_PARAMS, f"pageSize must be 1-{LIST_MAX_PAGE}")
    offset = _page_offset(params.get("pageToken"))
    items = list(backend.store.push_configs(run["run_id"]).items())
    page = items[offset:offset + size]
    return {"configs": [_push_view(run["run_id"], cid, cfg) for cid, cfg in page],
            "nextPageToken": f"o{offset + size}" if offset + size < len(items) else ""}


async def _delete_push(params: Any, peer: Peer, backend: Backend) -> dict:
    run, _ = await _push_task(params, peer, backend, {"tenant", "taskId", "id"})
    if not backend.store.delete_push(run["run_id"], _config_id(params)):
        raise RpcError(TASK_NOT_FOUND, "Push notification config not found")
    return {}


async def _cancel_task(params: Any, peer: Peer, backend: Backend) -> dict:
    if not isinstance(params, dict) or set(params) - {"id", "metadata"}:
        raise RpcError(INVALID_PARAMS, "Invalid params")
    run, alias, include = await _authorized_run(peer, backend, params.get("id"))
    if alias is None:
        # Observation grants never control a task.
        raise RpcError(TASK_NOT_FOUND, "Task not found")
    if run.get("status") in TERMINAL_RUN_STATES:
        raise RpcError(TASK_NOT_CANCELABLE, "Task is not cancelable")
    try:
        answer = await backend.cancel(run["run_id"])
    except Exception as exc:
        raise _refusal(exc) from exc
    if not answer.get("ok"):
        raise RpcError(RUN_REFUSED, answer.get("message") or "Cancel was not confirmed; retry",
                       {"reason": answer.get("code") or "unavailable"})
    run = await _read_run(backend, run["run_id"])
    return _project(run, alias, include)


_METHODS = {"GetTask": _get_task, "SendMessage": _send_message, "CancelTask": _cancel_task,
            "ListTasks": _list_tasks,
            "CreateTaskPushNotificationConfig": _create_push,
            "GetTaskPushNotificationConfig": _get_push,
            "ListTaskPushNotificationConfigs": _list_push,
            "DeleteTaskPushNotificationConfig": _delete_push}


async def dispatch(payload: Any, peer: Peer, backend: Backend) -> dict[str, Any] | StreamReply:
    """Handle one JSON-RPC request after transport authentication."""
    if not isinstance(payload, dict):
        return rpc_error(None, INVALID_REQUEST, "Invalid Request")
    request_id = payload.get("id")
    if (payload.get("jsonrpc") != "2.0" or "id" not in payload
            or type(request_id) not in (str, int, type(None))
            or not isinstance(payload.get("method"), str)):
        return rpc_error(None, INVALID_REQUEST, "Invalid Request")
    method = canonical_method(payload["method"])
    params = payload.get("params")
    if isinstance(params, dict) and params.get("tenant"):
        return rpc_error(request_id, INVALID_PARAMS, "Tenant not supported")
    if isinstance(params, dict):
        params = {k: v for k, v in params.items() if k != "tenant"}
    if method in _UNSUPPORTED:
        return rpc_error(request_id, _UNSUPPORTED[method], f"{method} is not supported")
    streamer = _STREAMERS.get(method)
    if streamer is not None:
        try:
            return StreamReply(request_id, await streamer(params, peer, backend))
        except RpcError as exc:
            return rpc_error(request_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.exception("A2A %s failed", method)
            return rpc_error(request_id, INTERNAL, "Internal error")
    handler = _METHODS.get(method)
    if handler is None:
        return rpc_error(request_id, METHOD_NOT_FOUND, "Method not found")
    try:
        result = await handler(params, peer, backend)
    except RpcError as exc:
        return rpc_error(request_id, exc.code, exc.message, exc.data)
    except Exception:
        logger.exception("A2A %s failed", method)
        return rpc_error(request_id, INTERNAL, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def get_factory() -> Any:
    from atlas.routes.agent_run_routes import get_factory as runs_factory

    return runs_factory()


def a2a_enabled(settings: Any) -> bool:
    from atlas.application.chat.runs.external_runs import agent_runs_api_enabled

    return bool(getattr(settings, "feature_a2a_enabled", False)) and agent_runs_api_enabled(settings)


def _settings(factory: Any) -> Any:
    return getattr(factory.get_config_manager(), "app_settings", None)


def _limit(peer_value: Optional[int], default: int) -> int:
    return default if peer_value is None else peer_value


def _rate_limited(wait: int, request_id: Any = None, message: str = "Rate limit exceeded"):
    body = rpc_error(request_id if type(request_id) in (str, int) else None, RATE_LIMITED, message,
                     {"retryAfterSeconds": wait})
    return _json(429, body, {"Retry-After": str(wait)})


def _json(status: int, body: dict, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status, content=body, headers=headers)


def _not_found() -> JSONResponse:
    return _json(404, {"detail": "Not Found"})


_LIMITER = RateLimiter()


def registry_token_source(run_id: str, listener: Callable[[str, bool, bool], None]):
    """(open token segment, unsubscribe) for a live run on this replica, else None."""
    from atlas.application.chat.runs.registry import get_run_registry

    registry = get_run_registry()
    record = registry.get(run_id)
    if record is None or record.is_terminal:
        return None
    return record.stream.text(), registry.add_token_listener(run_id, listener)


def default_backend(factory: Any, settings: Any) -> Backend:
    from atlas.application.chat.runs.commands import cancel_api_run_addressed
    from atlas.application.chat.runs.external_runs import (
        follow_up_api_run,
        get_api_run_anywhere,
        launch_api_run,
    )

    async def launch(**kwargs):
        return await launch_api_run(factory, **kwargs)

    async def follow_up(run_id, **kwargs):
        return await follow_up_api_run(factory, run_id, **kwargs)

    timeout = float(getattr(settings, "a2a_blocking_timeout_seconds", 60) or 0)
    return Backend(
        get_run=get_api_run_anywhere, launch=launch, follow_up=follow_up,
        cancel=cancel_api_run_addressed,
        store=get_store(getattr(settings, "a2a_state_file", None) or None),
        blocking_timeout=max(0.0, min(timeout, 600.0)),
        limiter=_LIMITER,
        rate_limit_per_minute=int(getattr(settings, "a2a_rate_limit_per_minute", 120) or 0),
        launch_limit_per_minute=int(getattr(settings, "a2a_launch_limit_per_minute", 20) or 0),
        max_streams=int(getattr(settings, "a2a_max_streams_per_peer", 4) or 0),
        stream_timeout=max(1.0, min(float(getattr(settings, "a2a_stream_max_seconds", 600) or 600),
                                    3600.0)),
        token_source=registry_token_source if getattr(settings, "a2a_stream_tokens", True) else None,
        push=PushPolicy(allowed_hosts=parse_allowed_hosts(
            getattr(settings, "a2a_push_allowed_hosts", None))),
        max_part_bytes=int(getattr(settings, "a2a_max_part_bytes", DEFAULT_MAX_PART_BYTES)
                           or DEFAULT_MAX_PART_BYTES),
    )


def get_backend_builder() -> Callable[[Any, Any], Backend]:
    """A dependency so tests can substitute the agent-runs operations."""
    return default_backend


router = APIRouter(tags=["a2a"])


@router.get(A2A_CARD_PATH, include_in_schema=False)
async def get_agent_card(factory: Any = Depends(get_factory)):
    settings = _settings(factory)
    if not a2a_enabled(settings):
        return _not_found()
    from atlas.version import VERSION

    try:
        card = agent_card(
            getattr(settings, "a2a_public_url", None) or "", VERSION,
            allow_http=bool(getattr(settings, "a2a_allow_http_url", False)),
            push=bool(parse_allowed_hosts(getattr(settings, "a2a_push_allowed_hosts", None))))
    except ValueError:
        logger.error("A2A is enabled but A2A_PUBLIC_URL is missing or not allowed")
        return _json(503, {"detail": "A2A is not configured"})
    key_file = getattr(settings, "a2a_card_signing_key_file", None)
    if key_file:
        try:
            card = a2a_signing.load_signer(key_file).sign(card)
        except (OSError, ValueError, TypeError):
            logger.error("A2A card signing is configured but the key is not usable")
            return _json(503, {"detail": "A2A is not configured"})
    return JSONResponse(card, media_type="application/a2a+json")


@router.post(A2A_RPC_PATH, include_in_schema=False)
async def a2a_rpc(
    request: Request,
    factory: Any = Depends(get_factory),
    build_backend: Callable[[Any, Any], Backend] = Depends(get_backend_builder),
):
    settings = _settings(factory)
    if not a2a_enabled(settings):
        return _not_found()
    try:
        peers = load_peers(getattr(settings, "a2a_peers_file", None))
    except (OSError, ValueError) as exc:
        logger.error("A2A peers are not usable: %s", type(exc).__name__)
        return _json(503, {"detail": "A2A is not configured"})
    peer = authenticate(request.headers.get("authorization", ""), peers)
    if peer is None:
        logger.warning("A2A request with a missing or invalid peer token")
        return _json(401, {"detail": "A valid bearer token is required."},
                     {"WWW-Authenticate": "Bearer"})
    backend = build_backend(factory, settings)
    wait = backend.limiter.check(
        peer.name, "all", _limit(peer.rate_limit_per_minute, backend.rate_limit_per_minute))
    if wait:
        return _rate_limited(wait)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return _json(413, {"detail": "Request too large"})
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _json(200, rpc_error(None, PARSE_ERROR, "Parse error"))
    version = request.headers.get("a2a-version") or request.query_params.get("A2A-Version")
    if not version_supported(version):
        request_id = payload.get("id") if isinstance(payload, dict) else None
        return _json(200, rpc_error(request_id, VERSION_NOT_SUPPORTED,
                                    "Only A2A protocol version 1.0 is supported",
                                    {"supported": [PROTOCOL_VERSION]}))
    if isinstance(payload, dict) and canonical_method(payload.get("method")) in LAUNCH_METHODS:
        wait = backend.limiter.check(peer.name, "launch", backend.launch_limit_per_minute)
        if wait:
            return _rate_limited(wait, payload.get("id"))
    reply = await dispatch(payload, peer, backend)
    if isinstance(reply, StreamReply):
        cap = _limit(peer.max_streams, backend.max_streams)
        if cap and backend.limiter.streams_open(peer.name) >= cap:
            return _rate_limited(5, payload.get("id"), "Too many open streams")
        return StreamingResponse(
            sse_stream(reply, lambda: backend.limiter.stream_opened(peer.name),
                       lambda: backend.limiter.stream_closed(peer.name)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
    return JSONResponse(reply, media_type="application/a2a+json")
