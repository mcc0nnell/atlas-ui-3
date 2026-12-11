"""Unmounted, read-only A2A pilot. No live agent admission or tool execution."""
from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from atlas.routes.a2a_protocol import PROTOCOL_VERSION, project_task


@dataclass(frozen=True)
class Peer:
    """Operator-provisioned peer with an explicit task grant."""

    name: str
    token_sha256: bytes
    task_ids: frozenset[str]


def authenticate(authorization: str, peers: tuple[Peer, ...]) -> Peer | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not 32 <= len(token) <= 512:
        return None
    if not token.isascii() or any(c.isspace() for c in token):
        return None
    digest = hashlib.sha256(token.encode("ascii")).digest()
    matches = [peer for peer in peers if hmac.compare_digest(peer.token_sha256, digest)]
    return matches[0] if len(matches) == 1 else None


def agent_card(endpoint: str, version: str) -> dict[str, Any]:
    """Build a pilot card from an explicitly configured HTTPS URL."""
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("A configured HTTPS endpoint is required")
    return {
        "name": "ATLAS task observation pilot",
        "description": "Read-only observation of explicitly shared pilot tasks.",
        "version": version,
        "supportedInterfaces": [{
            "url": endpoint, "protocolBinding": "JSONRPC",
            "protocolVersion": PROTOCOL_VERSION,
        }],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"peerBearer": {
            "httpAuthSecurityScheme": {"scheme": "Bearer"},
        }},
        "securityRequirements": [{"peerBearer": []}],
        "skills": [{
            "id": "task-observation", "name": "Task observation",
            "description": "Retrieve explicitly granted task status.",
            "tags": ["status"],
        }],
    }


Lookup = Callable[[str], Awaitable[Mapping[str, Any] | None]]


def rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": code, "message": message}}


async def dispatch(payload: Any, peer: Peer, lookup: Lookup) -> dict[str, Any]:
    """Handle a read-only JSON-RPC request after transport authentication.

    Grant checks precede lookup. Unknown and unauthorized IDs produce the
    same response. This pilot does not advertise or implement task execution.
    """
    if not isinstance(payload, dict):
        return rpc_error(None, -32600, "Invalid Request")
    request_id = payload.get("id")
    if (payload.get("jsonrpc") != "2.0" or "id" not in payload
            or type(request_id) not in (str, int, type(None))
            or not isinstance(payload.get("method"), str)):
        return rpc_error(None, -32600, "Invalid Request")
    if payload["method"] != "GetTask":
        return rpc_error(request_id, -32601, "Method not found")
    params = payload.get("params")
    if not isinstance(params, dict) or set(params) - {"id", "historyLength"}:
        return rpc_error(request_id, -32602, "Invalid params")
    task_id = params.get("id")
    history = params.get("historyLength", 0)
    if (not isinstance(task_id, str) or not 1 <= len(task_id) <= 200
            or type(history) is not int or history < 0):
        return rpc_error(request_id, -32602, "Invalid params")
    if task_id not in peer.task_ids:
        return rpc_error(request_id, -32001, "Task not found")
    run = await lookup(task_id)
    if run is None or run.get("run_id") != task_id:
        return rpc_error(request_id, -32001, "Task not found")
    try:
        # Status-only pilot: no conversation text or artifacts leave ATLAS.
        projection = project_task({
            k: run[k] for k in ("run_id", "conversation_id", "status", "updated_at")
            if k in run
        })
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return rpc_error(request_id, -32603, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": projection}
