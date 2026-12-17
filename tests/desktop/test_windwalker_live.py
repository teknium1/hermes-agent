"""Exercise the Live transport across accelerated, local-only WebSocket handoffs."""

import asyncio
import json
import time
import unittest
from unittest.mock import patch

import websockets

from apps.desktop.scripts import windwalker as worker, windwalker_live as live
from apps.desktop.scripts.windwalker_intent import IntentGate


class Bench(worker.Session, IntentGate):
    actions_seen: list[str]

    async def video(self):
        self.live = True
        await self.stop.wait()

    async def audio(self):
        await self.stop.wait()

    async def execute(self, call):
        self.actions_seen.append(call["id"])
        return {"delivered": 1}


class Failures(unittest.TestCase):
    def test_local_and_service_faults_are_not_blamed_on_the_network(self):
        from types import SimpleNamespace

        def http(code):
            exc = OSError("refused")
            exc.response = SimpleNamespace(status_code=code)
            return exc

        network = live.failure_message(OSError("reset"))
        self.assertEqual(
            live.failure_message(RuntimeError("Live connection ended")), network
        )
        specific = {
            live.failure_message(exc)
            for exc in (
                RuntimeError("Microphone stopped"),
                RuntimeError("Connection unstable"),
                PermissionError("Subscription could not be confirmed"),
                *map(http, (401, 402, 403, 429, 503)),
            )
        }
        self.assertEqual(len(specific), 8)
        self.assertNotIn(network, specific)


class Transport(unittest.IsolatedAsyncioTestCase):
    async def test_direct_reconnect_no_replay(self):
        session = Bench()
        session.actions_seen = []
        setups, replies = [], []
        deadline = time.monotonic() + 124

        async def google(socket):
            setup = json.loads(await socket.recv())["setup"]
            self.assertEqual(socket.request.headers["x-goog-api-key"], "loopback")
            self.assertEqual(setup["model"], "models/gemini-live-1")
            setups.append(setup.get("sessionResumption", {}).get("handle"))
            await socket.send(json.dumps({"setupComplete": {}}))
            # Replay the same call on every socket. No duplicate effect or
            # duplicate response, even though the old turn is in context.
            await socket.send(
                json.dumps(
                    {
                        "toolCall": {
                            "functionCalls": [{"id": "call-a", "name": "desktop"}]
                        }
                    }
                )
            )
            if len(setups) == 1:
                replies.append(json.loads(await socket.recv()))
            await socket.send(
                json.dumps(
                    {
                        "sessionResumptionUpdate": {
                            "resumable": True,
                            "newHandle": str(len(setups)),
                        }
                    }
                )
            )
            if len(setups) == 4:
                session.stop.set()
                return
            if len(setups) == 2:
                session.duplex.last_speech = time.monotonic()
                await socket.send('{"goAway":{"timeLeft":"10s"}}')
                await asyncio.wait_for(session.go_away.wait(), 3)
                await socket.close(1000)
                return
            if len(setups) == 3:
                await socket.close(1011, "early retirement")
                return
            await socket.send(json.dumps({"goAway": {"timeLeft": "5s"}}))
            await socket.wait_closed()

        async with websockets.serve(google, "127.0.0.1", 0) as server:
            endpoint = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/"
            with (
                patch.object(live, "ENDPOINT", endpoint),
                patch.object(live, "DETACH_SECONDS", 0),
                patch.object(worker, "emit"),
            ):
                await asyncio.wait_for(
                    live.stream(session, "loopback", worker.session_spec(), deadline, worker.emit, worker.log), 12
                )
        self.assertEqual(setups, [None, "1", "2", "3"])
        self.assertEqual(session.actions_seen, ["call-a"])
        self.assertEqual(len(replies), 1)
        self.assertFalse(session.live)
        self.assertFalse(session.turn_text)
        self.assertTrue(session.queue.empty())

    async def test_active_expiry_and_planned_context_rotation(self):
        from websockets.frames import Close

        session = Bench()
        session.receive = session.stop.wait
        session.resume_handle = "stale"
        now = time.monotonic()
        window = live.Window(9, now + 540, now + 600)

        async def expired():
            raise websockets.ConnectionClosedError(
                Close(1008, "session not found or expired"), None
            )

        session.audio = expired
        self.assertTrue(await live.pump(session, window, now + 7200, worker.log))
        self.assertIsNone(session.resume_handle)

        async def denied():
            raise websockets.ConnectionClosedError(
                Close(1008, "Policy violation"), None
            )

        session.audio = denied
        with self.assertRaises(websockets.ConnectionClosedError):
            await live.pump(session, window, now + 7200, worker.log)
        self.assertTrue(live.refresh_due(window, now - 3580, now + 2400))
        self.assertFalse(live.refresh_due(window, now - 2100, now + 2400))
        self.assertFalse(live.refresh_due(window, now - 3100, now + 30))

    async def test_goaway_grace_and_unrelated_policy_refusal(self):
        session = Bench()
        session.duplex.last_speech = time.monotonic()
        session.connection_update({"goAway": {"timeLeft": "10.5s"}})
        now = time.monotonic()
        self.assertGreater(session.retire_at, now + 7)
        rotation = asyncio.create_task(
            live.until_rotation(
                session, live.Window(1, now + 100, now + 160), now + 600
            )
        )
        await asyncio.sleep(0)
        self.assertFalse(rotation.done())
        session.connection_update({"goAway": {"timeLeft": "0s"}})
        await asyncio.wait_for(rotation, 3)
        self.assertLess(time.monotonic() - now, 1)
        from websockets.frames import Close

        for reason in (
            "Policy violation",
            "Session closed due to client inactivity.",
            "Access denied",
        ):
            exc = websockets.ConnectionClosedError(Close(1008, reason), None)
            self.assertFalse(live.expired_resume(exc))

