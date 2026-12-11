# Inbound A2A (Agent2Agent) endpoint

ATLAS can accept tasks from other agents over the
[A2A protocol](https://a2a-protocol.org) **1.0**, JSON-RPC binding. Each A2A
task is an ordinary agent run from the agent-runs API (#1105). It is saved in
the configured user's history and governed by that user's workspace, model
and tool access.

## What is implemented

| A2A feature | Status |
| --- | --- |
| Agent Card at `GET /.well-known/agent-card.json` | Implemented (public, no secrets) |
| `SendMessage` (new task; blocking by default, `returnImmediately` honoured) | Implemented |
| Follow-up: `SendMessage` with a previous `contextId` | Implemented (calls the agent-runs follow-up) |
| `GetTask` | Implemented |
| `CancelTask` | Implemented |
| `A2A-Version` header (or query parameter) | Required: `1.0`; anything else (including a missing header, which means 0.3) returns `VersionNotSupportedError` (-32009) |
| Text parts (`text/plain`) | Implemented; other part types return -32005 |
| Status message on unfinished or failed tasks | A fixed, generic `ROLE_AGENT` text in `status.message` (for clients that read only that field); run errors are never exposed |
| Truncated results (`available_truncated`) | Returned as an artifact with `metadata.truncated: true` |
| Streaming, `SubscribeToTask` | Not implemented; card says `streaming: false`; -32004 |
| Push notifications | Not implemented; card says `pushNotifications: false`; -32003 |
| `ListTasks`, extended card, gRPC, HTTP+JSON | Not implemented; -32004 |
| Messages into a running task (`taskId`) | Refused (-32004). ATLAS continues a conversation with a new task, so send with the `contextId` instead |

## Configuration

| Variable | Meaning |
| --- | --- |
| `FEATURE_A2A_ENABLED` | Turns the two routes on. They also need `FEATURE_AGENT_RUNS_API_ENABLED`, chat history and agent mode; otherwise both routes return 404. A2A does not use `AGENT_RUNS_API_KEY`. |
| `A2A_PUBLIC_URL` | The `/a2a` URL put in the card. It must be HTTPS. |
| `A2A_ALLOW_HTTP_URL` | Allows an `http://` URL, for a private Docker or loopback network only. |
| `A2A_PEERS_FILE` | JSON file of peers (below). Reloaded when it changes. A missing or invalid file makes `/a2a` return 503. |
| `A2A_STATE_FILE` | Where task grants and context aliases are saved (written with mode 600). If unset they are kept in process memory and lost on restart. |
| `A2A_BLOCKING_TIMEOUT_SECONDS` | How long a blocking `SendMessage` waits for the run to finish or pause (default 60, at most 600). After that, the task is returned in its current state. |

Peers file:

```json
{"peers": [
  {"name": "hermes",
   "token_sha256": "<sha256 hex of the peer's bearer token>",
   "user": "someone@example.com",
   "workspace": "A2A",
   "model": "yeti-qwen4",
   "compliance_level": null,
   "allow_approval_pause": false},
  {"name": "observer", "token_sha256": "<...>", "task_ids": ["<run id>"]}
]}
```

- Only the **hash** of each token is stored. Generate a token with
  `openssl rand -hex 32` and hash it with `tr -d '\n' < token | sha256sum`.
- `user`, `workspace` and `model` are set together. They are the peer's
  whole scope. Message text, `metadata` and `tenant` never choose identity,
  workspace or model.
- A peer can see and cancel only the tasks it created through A2A.
  `task_ids` adds operator grants that show **status only** and cannot be
  cancelled. A peer without `user`/`workspace`/`model` can only observe.
- `contextId` values belong to each peer. A client-supplied `contextId` is
  kept as-is and maps to one ATLAS conversation for that peer. The ATLAS
  conversation id is never exposed.
- A retry with the same `messageId` returns the same task.

Set `A2A_BLOCKING_TIMEOUT_SECONDS` a little below the peer's HTTP timeout, so a
blocking `SendMessage` returns before the peer gives up. For example, use 280 for a peer that waits 300 seconds.

## Known gaps (follow-ups)

- A2A 0.3 compatibility (`message/send`, `tasks/get` and so on, or a missing `A2A-Version`)
- Streaming (`SendStreamingMessage`, `SubscribeToTask` over SSE)
- Push notifications
- `ListTasks`
- Task `history` (`historyLength` is accepted, but no history is returned)
- File and data parts
- Per-peer rate limits (the global ATLAS rate limiter still applies)
- A signed or extended Agent Card

## Security

- `/a2a` and the card bypass the browser authentication middleware, like
  `/api/agent-runs`. `/a2a` accepts only a peer bearer token. Identity
  headers, the proxy secret and OIDC sessions are not credentials there.
- Request bodies over 256 KiB are refused (413).
- ATLAS refusals (for example no authorized tools or approval required)
  come back as JSON-RPC error -32050 with `data.reason` set to the
  agent-runs refusal code.
- Approval-mandatory tools are never auto-approved. Without
  `allow_approval_pause`, launches that need them are refused.
- Serve `/a2a` only on loopback or private networks, or behind TLS.

## Testing

```bash
pytest atlas/tests/test_a2a_routes.py atlas/tests/test_a2a_protocol.py
uv sync --dev --group a2a-interop   # dev-only: official a2a-sdk client
pytest atlas/tests/test_a2a_interop.py
```
