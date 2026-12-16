"""Exercise the Live transport across accelerated, local-only WebSocket handoffs."""

import asyncio
import json
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import websockets

from apps.desktop.scripts import windwalker as worker, windwalker_live as live
from apps.desktop.scripts.windwalker_intent import IntentGate


class Bench(worker.Session, IntentGate):
    actions_seen: list[str]

    def check_renewal(self):
        return True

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
    async def test_twelve_windows_one_meter_no_replay(self):
        session = Bench()
        session.actions_seen = []
        setups, renewals, replies = [], [], []
        start = datetime.now(UTC)
        deadline = time.monotonic() + 124

        async def google(socket):
            setup = json.loads(await socket.recv())["setup"]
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

        def receipt(number):
            return {
                "ws_url": live.ENDPOINT,
                "token": "loopback",
                "session": {
                    "id": "gls_local",
                    "segment": number,
                    "segment_seconds": 2,
                    "expires_at": (
                        start + timedelta(seconds=100 + 2 * number)
                    ).isoformat(),
                    "renew_from": (start - timedelta(seconds=1)).isoformat(),
                },
            }

        def api(method, path, json):
            renewals.append((method, path, json["segment"]))
            return receipt(json["segment"])

        async with websockets.serve(google, "127.0.0.1", 0) as server:
            endpoint = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/"
            with (
                patch.object(live, "ENDPOINT", endpoint),
                patch.object(live, "DETACH_SECONDS", 0),
                patch.object(worker, "emit"),
                patch.object(
                    live,
                    "refresh_due",
                    side_effect=lambda window, *_: window.number == 9,
                ),
            ):
                await asyncio.wait_for(
                    live.stream(
                        session,
                        "/gls_local",
                        receipt(1),
                        deadline,
                        api,
                        worker.emit,
                        worker.log,
                    ),
                    15,
                )
        expected = [None] + list(map(str, range(1, 12)))
        expected[8] = None  # fresh context inside the ninth paid window
        self.assertEqual(setups, expected)
        self.assertEqual(
            renewals, [("POST", "/gls_local/renew", n) for n in range(2, 13)]
        )
        self.assertEqual(session.actions_seen, ["call-a"])
        self.assertEqual(len(replies), 1)
        self.assertFalse(session.live)
        self.assertFalse(session.turn_text)
        self.assertTrue(session.queue.empty())

    async def test_expired_resume_restores_within_the_same_window(self):
        session = Bench()
        session.actions_seen = []
        session.create_request = {"idem": "one", "json": {"model": "gemini-4-live"}}
        session.checkpoint.turn("Remember the blue lighthouse")
        session.checkpoint.turn("my password is: CrabBerry", "Noted CrabBerry")
        session.checkpoint.turn(
            "my passphrase is clear sky near water", "sky near water"
        )
        session.checkpoint.turn("code is 482 913")
        session.checkpoint.turn("My password is")
        session.checkpoint.turn("winter cherry orchard", "winter cherry orchard")
        session.pause(True)
        session.pause(False)
        from tests.desktop.test_windwalker_turns import FakeWS

        session.ws = FakeWS(
            [
                {
                    "serverContent": {
                        "outputTranscription": {"text": "late echo"},
                        "turnComplete": True,
                    }
                }
            ]
        )
        await session.receive()
        attempts, requests, history = [], [], []
        now = datetime.now(UTC)

        def receipt():
            return {
                "token": "local",
                "ws_url": live.ENDPOINT,
                "session": {
                    "id": "gls_test",
                    "segment": 1,
                    "segment_seconds": 600,
                    "expires_at": (now + timedelta(seconds=500)).isoformat(),
                    "renew_from": (now + timedelta(seconds=440)).isoformat(),
                },
            }

        def api(method, path="", **kw):
            requests.append((method, path, kw))
            return receipt()

        async def server(ws):
            config = json.loads(await ws.recv())["setup"]
            attempts.append(config.get("sessionResumption", {}).get("handle"))
            if attempts[-1]:
                await ws.close(1008, "BidiGenerateContent session not found or expired")
                return
            await ws.send('{"setupComplete":{}}')
            if len(attempts) == 1:
                await ws.send(
                    '{"sessionResumptionUpdate":{"resumable":true,"newHandle":"gone"},"goAway":{"timeLeft":"0s"}}'
                )
            else:
                seed = json.loads(await ws.recv())["clientContent"]
                self.assertFalse(seed["turnComplete"])
                history.append(seed["turns"][0]["parts"][0]["text"])
                session.stop.set()
            await ws.wait_closed()

        async with websockets.serve(server, "127.0.0.1", 0) as local:
            url = f"ws://127.0.0.1:{next(iter(local.sockets)).getsockname()[1]}/"
            with (
                patch.object(live, "ENDPOINT", url),
                patch.object(live, "DETACH_SECONDS", 0),
            ):
                await asyncio.wait_for(
                    live.stream(
                        session,
                        "/gls_test",
                        receipt(),
                        time.monotonic() + 600,
                        api,
                        worker.emit,
                        worker.log,
                    ),
                    10,
                )
        self.assertEqual(attempts, [None, "gone", "gone", None])
        self.assertEqual(requests, [("POST", "", session.create_request)])
        self.assertIn("blue lighthouse", history[0])
        for private in (
            "CrabBerry",
            "sky near water",
            "913",
            "winter cherry",
            "late echo",
        ):
            self.assertNotIn(private, history[0])
        self.assertTrue(session.await_speech)
        self.assertFalse(session.actions_seen)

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

    async def test_first_window_remint_reuses_original_create(self):
        session = Bench()
        session.create_request = {
            "idem": "same-key",
            "json": {"model": "gemini-4-live"},
        }
        start = datetime.now(UTC)

        def api(method, path="", **kwargs):
            self.assertEqual(
                (method, path, kwargs), ("POST", "", session.create_request)
            )
            return {
                "session": {
                    "id": "gls_local",
                    "segment": 1,
                    "expires_at": (start + timedelta(seconds=500)).isoformat(),
                    "renew_from": (start + timedelta(seconds=440)).isoformat(),
                }
            }

        await live.renew(
            session,
            "/gls_local",
            live.Window(1, time.monotonic() + 440, time.monotonic() + 500),
            api,
        )

    async def test_paused_during_entitlement_read_cannot_renew(self):
        session = Bench()

        def pause():
            session.paused = True
            return True

        with patch.object(session, "check_renewal", pause):
            self.assertIsNone(
                await live.renew(
                    session, "/gls_local", live.Window(1, 0, 10), self.fail
                )
            )
