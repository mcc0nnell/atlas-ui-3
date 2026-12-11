"""Offline peer boundary tests for the observation pilot."""
import hashlib
import unittest
from unittest.mock import AsyncMock

from atlas.routes.a2a_pilot import Peer, agent_card, authenticate, dispatch


def peer(name, token, tasks):
    return Peer(name, hashlib.sha256(token.encode()).digest(), frozenset(tasks))


def request(task_id="shared", **params):
    return {"jsonrpc": "2.0", "id": 1, "method": "GetTask",
            "params": {"id": task_id, **params}}


class TestPeer(unittest.TestCase):
    def test_token_is_scoped(self):
        a = peer("a", "a" * 32, {"shared"})
        b = peer("b", "b" * 32, {"other"})
        self.assertEqual(authenticate("Bearer " + "a" * 32, (a, b)), a)
        self.assertEqual(authenticate("Bearer " + "b" * 32, (a, b)), b)
        for value in ("", "Basic " + "a" * 32, "Bearer wrong",
                      "Bearer " + "c" * 32, "Bearer " + "é" * 32):
            self.assertIsNone(authenticate(value, (a, b)))
        self.assertIsNone(authenticate("Bearer " + "a" * 32, (a, a)))

    def test_card_reports_actual_pilot_scope(self):
        card = agent_card("https://atlas.example.invalid/a2a", "0.1.0")
        self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"], "1.0")
        self.assertFalse(card["capabilities"]["streaming"])
        self.assertFalse(card["capabilities"]["pushNotifications"])
        self.assertEqual(card["securityRequirements"], [{"peerBearer": []}])
        for url in ("http://example.invalid", "https://user@example.invalid",
                    "https://example.invalid/?x=y", "/a2a"):
            with self.assertRaises(ValueError):
                agent_card(url, "0.1.0")


class TestDispatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peer = peer("a", "a" * 32, {"shared", "missing"})
        self.lookup = AsyncMock(return_value={
            "run_id": "shared", "conversation_id": "context",
            "status": "completed", "updated_at": 0,
            "result_status": "available", "result": "private",
            "user": "private@example.invalid",
        })

    async def test_shared_status_only(self):
        reply = await dispatch(request(), self.peer, self.lookup)
        self.assertEqual(reply["result"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(set(reply["result"]), {"id", "contextId", "status"})
        self.lookup.assert_awaited_once_with("shared")

    async def test_unshared_id_never_looked_up(self):
        denied = await dispatch(request("other"), self.peer, self.lookup)
        self.lookup.assert_not_awaited()
        self.lookup.return_value = None
        absent = await dispatch(request("missing"), self.peer, self.lookup)
        self.assertEqual(denied, absent)
        self.assertEqual(denied["error"]["code"], -32001)

    async def test_execution_methods_not_enabled(self):
        for method in ("SendMessage", "CancelTask", "ListTasks", "SubscribeToTask"):
            reply = await dispatch({**request(), "method": method}, self.peer, self.lookup)
            self.assertEqual(reply["error"]["code"], -32601)
        self.lookup.assert_not_awaited()

    async def test_invalid_requests_never_looked_up(self):
        for bad in (request(historyLength=-1), request(historyLength=True),
                    request(tenant="other"), request(""), [], {"id": True}):
            reply = await dispatch(bad, self.peer, self.lookup)
            self.assertIn("error", reply)
        self.lookup.assert_not_awaited()

    async def test_inconsistent_record_refused(self):
        self.lookup.return_value["run_id"] = "different"
        reply = await dispatch(request(), self.peer, self.lookup)
        self.assertEqual(reply["error"]["code"], -32001)
