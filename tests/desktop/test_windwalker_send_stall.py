"""A Live peer that stops reading must not wedge the microphone and screen senders.

Uses a real localhost WebSocket whose handler never reads: once its queue and the
kernel buffers fill, ``ws.send`` waits on drain with no end of its own.
"""

import asyncio
import socket
import time
import unittest
from unittest.mock import patch

import websockets

from apps.desktop.scripts import windwalker as worker, windwalker_live as live
from apps.desktop.scripts.windwalker_intent import IntentGate

CHUNK = "x" * (16 * 1024)


class Bench(worker.Session, IntentGate):
    async def video(self):
        await self.stop.wait()

    async def actions(self):
        await self.stop.wait()


async def stalled_peer():
    accepted = asyncio.Event()

    async def handler(ws):
        accepted.set()
        await ws.wait_closed()  # never reads: backpressure reaches the client

    # Small kernel buffers so backpressure arrives after a few frames, not megabytes.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    sock.bind(("127.0.0.1", 0))
    server = await websockets.serve(handler, sock=sock, compression=None, max_queue=1, max_size=None, close_timeout=1)
    url = f"ws://127.0.0.1:{sock.getsockname()[1]}/"
    return server, url, accepted


class SendStall(unittest.IsolatedAsyncioTestCase):
    async def test_send_to_a_peer_that_stopped_reading_fails_within_bound(self):
        server, url, _ = await stalled_peer()
        try:
            async with websockets.connect(url, max_size=None, close_timeout=1) as ws:
                session = Bench()
                session.ws = ws
                started = time.monotonic()
                with patch.object(worker, "SEND_TIMEOUT", 0.5, create=True):
                    with self.assertRaises(websockets.ConnectionClosedError):
                        await asyncio.wait_for(self._flood(session), 20)
                # Bounded: buffers fill in well under a second on loopback.
                self.assertLess(time.monotonic() - started, 20)
        finally:
            server.close()
            await server.wait_closed()

    async def test_pump_reports_a_lost_socket_instead_of_hanging(self):
        server, url, _ = await stalled_peer()
        events = []
        try:
            async with websockets.connect(url, max_size=None, close_timeout=1) as ws:
                session = Bench()
                session.ws = ws
                session.audio = lambda: self._flood(session)
                now = time.monotonic()
                window = live.Window(1, now + 540, now + 600)
                with patch.object(worker, "SEND_TIMEOUT", 0.5, create=True):
                    resumed = await asyncio.wait_for(
                        live.pump(session, window, now + 7200, lambda k, **kw: events.append((k, kw))), 30
                    )
                # Same path as an unannounced socket loss: resume, not a dead session.
                self.assertTrue(resumed)
                self.assertIn("socket_lost", [k for k, _ in events])
        finally:
            server.close()
            await server.wait_closed()

    async def test_healthy_peer_is_unaffected(self):
        got = []
        received = asyncio.Event()

        async def handler(ws):
            async for message in ws:
                got.append(len(message))
                if len(got) == 20:
                    received.set()

        server = await websockets.serve(handler, "127.0.0.1", 0, max_size=None)
        url = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/"
        try:
            async with websockets.connect(url, max_size=None, close_timeout=1) as ws:
                session = Bench()
                session.ws = ws
                with patch.object(worker, "SEND_TIMEOUT", 0.5, create=True):
                    for _ in range(20):
                        await session.send(realtimeInput={"video": {"data": CHUNK}})
                await asyncio.wait_for(received.wait(), 5)
        finally:
            server.close()
            await server.wait_closed()
        self.assertEqual(len(got), 20)

    async def _flood(self, session):
        sock = session.ws.transport.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        while True:
            await session.send(realtimeInput={"video": {"mimeType": "image/jpeg", "data": CHUNK}})


if __name__ == "__main__":
    unittest.main()
