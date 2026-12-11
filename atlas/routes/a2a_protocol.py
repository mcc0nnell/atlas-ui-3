"""A2A 1.0 wire translation for ATLAS run records.

This module has no network, execution, or authentication side effects.
The caller must authorize the run before invoking the projection.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import NAMESPACE_URL, uuid5

PROTOCOL_VERSION = "1.0"
_STATE = {
    "queued": "TASK_STATE_SUBMITTED",
    "running": "TASK_STATE_WORKING",
    "waiting_for_input": "TASK_STATE_INPUT_REQUIRED",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "cancelled": "TASK_STATE_CANCELED",
}


def project_task(run: Mapping[str, Any]) -> dict[str, Any]:
    """Translate a previously authorized run; do not expose internal metadata."""
    run_id = run["run_id"]
    context_id = run["conversation_id"]
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Missing run identity")
    if not isinstance(context_id, str) or not context_id:
        raise ValueError("Missing context identity")
    state = _STATE.get(run["status"])
    if state is None:
        raise ValueError("Unsupported run state")
    status = {"state": state}
    if run.get("updated_at") is not None:
        status["timestamp"] = datetime.fromtimestamp(
            run["updated_at"], tz=timezone.utc
        ).isoformat().replace("+00:00", "Z")
    task: dict[str, Any] = {
        "id": run_id,
        "contextId": context_id,
        "status": status,
    }
    result = run.get("result")
    if (
        state == "TASK_STATE_COMPLETED"
        and run.get("result_status") == "available"
        and isinstance(result, str)
        and result
    ):
        task["artifacts"] = [{
            "artifactId": str(uuid5(NAMESPACE_URL, f"atlas:run:{run_id}:reply")),
            "name": "Final reply",
            "parts": [{"text": result}],
        }]
    return task


def parse_new_message(params: Mapping[str, Any]) -> tuple[str, str]:
    """Validate the text-only pilot envelope, without admitting or executing it.

    Identity, workspace, model, and authorization must come from the trusted
    caller context, never from message fields or metadata.
    """
    if params.get("tenant") or params.get("configuration"):
        raise ValueError("Tenant or configuration not supported by this pilot")
    message = params.get("message")
    if not isinstance(message, dict) or message.get("role") != "ROLE_USER":
        raise ValueError("Expected a user message")
    if message.get("taskId") or message.get("contextId"):
        raise ValueError("Continuation not supported by this pilot")
    message_id = message.get("messageId")
    if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 200:
        raise ValueError("Invalid message identifier")
    parts = message.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
        raise ValueError("Expected text parts")
    texts = []
    for part in parts:
        if not isinstance(part, dict) or set(part) != {"text"}:
            raise ValueError("Only plain text parts are supported")
        if not isinstance(part["text"], str):
            raise ValueError("Invalid text part")
        texts.append(part["text"])
    text = "\n".join(texts)
    if not text.strip() or len(text) > 16000:
        raise ValueError("Invalid message length")
    return message_id, text
