# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
WS-transport tests using a real aiohttp TestServer as the daemon side.

aiohttp.test_utils gives us a full-fidelity server (handshake, frame
parsing, close) without mocking — we control the daemon's responses
directly and can assert on every client frame it receives.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import dataclasses
import json

import aiohttp
from aiohttp import web
import pytest

from openccu_loom_client import BearerAuth, LoomConfig
from openccu_loom_client.exceptions import LoomTransportError
from openccu_loom_client.transport import WsTransport
import openccu_loom_client.transport.ws as ws_module


def _envelope(*, seq: int, value: float = 0.0) -> str:
    """Return a minimal valid value-changed envelope as a JSON string."""
    return json.dumps(
        {
            "topic": "device.0001.channels.1.data_points.LEVEL",
            "type": "datapoint.value_changed",
            "ts": "2026-05-24T08:42:13Z",
            "seq": seq,
            "kind": "change",
            "payload": {
                "central": "home",
                "device_address": "0001",
                "channel": 1,
                "parameter": "LEVEL",
                "paramset_key": "VALUES",
                "value": value,
                "modified_at": "2026-05-24T08:42:13Z",
            },
        }
    )


# Helper to build a daemon-side handler that records every client
# frame and lets the test script-send back canned frames.

FakeDaemonScript = Callable[[web.WebSocketResponse, list[dict]], Awaitable[None]]


def _make_app(script: FakeDaemonScript, received_frames: list[dict]) -> web.Application:
    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        # Drain client frames into received_frames in the background
        # so the script can interleave reads + writes.
        async def reader() -> None:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    received_frames.append(json.loads(msg.data))
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    return

        reader_task = asyncio.create_task(reader())
        try:
            await script(ws, received_frames)
        finally:
            reader_task.cancel()
            await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/events", handler)
    return app


@pytest.fixture
async def fake_daemon() -> AsyncIterator[Callable[[FakeDaemonScript], Awaitable[tuple[LoomConfig, list[dict]]]]]:
    """
    Spawn a fresh fake-daemon WS server per test.

    Returns a config bound to its address and a list collecting every
    frame the client sent.
    """
    runners: list[web.AppRunner] = []
    received: list[list[dict]] = []

    async def boot(script: FakeDaemonScript) -> tuple[LoomConfig, list[dict]]:
        rx: list[dict] = []
        received.append(rx)
        app = _make_app(script, rx)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        runners.append(runner)
        cfg = LoomConfig(
            host="127.0.0.1",
            port=port,
            tls=False,
            auth=BearerAuth(token="t"),
            request_timeout_seconds=2.0,
        )
        return cfg, rx

    yield boot
    for r in runners:
        await r.cleanup()


class TestSubscribeAndReceive:
    async def test_initial_subscribe_sent_with_topics(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.2)  # let the client send first

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*", "hub.*"]):
            await asyncio.sleep(0.3)

        subs = [f for f in rx if f.get("op") == "subscribe"]
        assert len(subs) == 1
        assert sorted(subs[0]["topics"]) == ["device.*", "hub.*"]
        assert "since" not in subs[0]
        # Default off — a client that never asked for inline classification
        # must not opt the whole connection in.
        assert "classify" not in subs[0]

    async def test_classify_opt_in_rides_every_subscribe_frame(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.4)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"], classify=True) as ws:
            await asyncio.sleep(0.1)
            await ws.subscribe(topics=["hub.*"])
            await asyncio.sleep(0.15)

        subs = [f for f in rx if f.get("op") == "subscribe"]
        # Initial + incremental — both carry the opt-in (daemon api ≥ 5.34.0
        # sends category/data_point_type on value payloads in return).
        assert len(subs) == 2
        assert all(f.get("classify") is True for f in subs)

    async def test_envelope_arrives_and_seq_is_tracked(self, fake_daemon) -> None:
        envelope = {
            "topic": "device.0001.channels.1.data_points.LEVEL",
            "type": "datapoint.value_changed",
            "ts": "2026-05-24T08:42:13Z",
            "seq": 42,
            "kind": "change",
            "payload": {
                "central": "home",
                "device_address": "0001",
                "channel": 1,
                "parameter": "LEVEL",
                "paramset_key": "VALUES",
                "value": 0.5,
                "previous": 0.0,
                "modified_at": "2026-05-24T08:42:13Z",
            },
        }

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps(envelope))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as ws:
            it = ws.events()
            env = await asyncio.wait_for(anext(it), timeout=1.0)
            assert env.seq == 42
            assert ws.last_seq == 42

    async def test_ping_is_answered_with_pong(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "ping"}))
            await asyncio.sleep(0.2)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(0.3)

        pongs = [f for f in rx if f.get("op") == "pong"]
        assert len(pongs) == 1


class TestReplayLost:
    async def test_replay_lost_invokes_handler(self, fake_daemon) -> None:
        captured: list[int] = []

        async def on_lost(oldest: int) -> None:
            captured.append(oldest)

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "replay_lost", "oldest_seq": 901}))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"], on_replay_lost=on_lost):
            await asyncio.sleep(0.3)

        assert captured == [901]

    async def test_replay_lost_without_oldest_seq_still_invokes_handler(self, fake_daemon) -> None:
        """B2: a malformed replay_lost (no oldest_seq) must still trigger the resync."""
        captured: list[int] = []

        async def on_lost(oldest: int) -> None:
            captured.append(oldest)

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "replay_lost"}))  # no oldest_seq field
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"], on_replay_lost=on_lost):
            await asyncio.sleep(0.3)

        # Sentinel -1 → callback fired despite the missing field (no silent skip).
        assert captured == [-1]

    async def test_replay_lost_re_anchors_the_resume_cursor(self, fake_daemon) -> None:
        """
        G1: after `replay_lost` the cursor adopts the anchor the daemon named.

        Without this the cursor only ever grows, so a daemon restart (whose seq
        space restarts at 0) leaves it stuck above every live seq: the next
        reconnect re-sends the stale `since`, the daemon answers `Lost` again,
        and the client re-walks the whole snapshot on every reconnect for good.
        """

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            # A cursor from a previous daemon lifetime is far above the new
            # daemon's top; it answers replay_lost with its own anchor.
            await ws.send_str(json.dumps({"op": "replay_lost", "oldest_seq": 7}))
            await asyncio.sleep(0.05)
            # Live traffic in the *new* seq space — well below the old cursor.
            await ws.send_str(_envelope(seq=8))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as transport:
            transport._last_seq = 50_000
            await asyncio.sleep(0.3)
            # Re-anchored on the daemon's value, then advanced by live traffic.
            assert transport.last_seq == 8

    async def test_replay_lost_without_anchor_drops_the_cursor(self, fake_daemon) -> None:
        """G1: a malformed anchor clears the cursor rather than keeping a dead one."""

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "replay_lost"}))  # no oldest_seq
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as transport:
            transport._last_seq = 50_000
            await asyncio.sleep(0.3)
            assert transport.last_seq is None

    async def test_queue_overflow_keeps_the_cursor(self, fake_daemon, monkeypatch) -> None:
        """
        G1 boundary: the overflow resync shares the callback but not the anchor.

        Overflow means the local consumer fell behind, not that the daemon's
        seq space moved — the cursor is still valid and must survive, or the
        -1 sentinel would corrupt what replay_lost handling repairs.
        """
        monkeypatch.setattr(ws_module, "_ENVELOPE_QUEUE_MAXSIZE", 1)

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            for seq in (11, 12, 13):
                await ws.send_str(_envelope(seq=seq))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as transport:
            await asyncio.sleep(0.3)
            # Highest seq seen on the wire, not the -1 the overflow path passes
            # to the resync callback.
            assert transport.last_seq == 13


class TestHeartbeatLatency:
    """The daemon times the round trip; the client only has to echo."""

    async def test_pong_echoes_the_token(self, fake_daemon) -> None:
        """
        Without the echo the daemon has nothing to time and never reports one.

        A bare pong stays a valid heartbeat by contract — which is exactly why
        this went unnoticed: the connection worked, it just carried no rtt.
        """

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "ping", "echo": "tok-42"}))
            await asyncio.sleep(0.2)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(0.25)
        pongs = [f for f in rx if f.get("op") == "pong"]
        assert pongs, "no pong sent"
        assert pongs[0].get("echo") == "tok-42"

    async def test_pong_without_a_token_stays_bare(self, fake_daemon) -> None:
        """An older daemon sends no token; inventing one would be noise."""

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "ping"}))
            await asyncio.sleep(0.2)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(0.25)
        pongs = [f for f in rx if f.get("op") == "pong"]
        assert pongs and "echo" not in pongs[0]

    async def test_rtt_is_read_and_reported(self, fake_daemon) -> None:
        seen: list[float] = []

        async def on_heartbeat(rtt: float) -> None:
            seen.append(rtt)

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "ping", "echo": "t1"}))
            await asyncio.sleep(0.05)
            # The round trip of the PREVIOUS heartbeat rides the next ping.
            await ws.send_str(json.dumps({"op": "ping", "echo": "t2", "rtt_ms": 12.5}))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"], on_heartbeat=on_heartbeat) as transport:
            await asyncio.sleep(0.3)
            assert transport.last_rtt_ms == 12.5
        assert seen == [12.5]

    async def test_no_rtt_before_the_daemon_times_one(self, fake_daemon) -> None:
        """The first ping of a connection has no preceding pong to measure."""

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.05)
            await ws.send_str(json.dumps({"op": "ping", "echo": "t1"}))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as transport:
            await asyncio.sleep(0.25)
            assert transport.last_rtt_ms is None


class TestReleasedOnlySubscribe:
    """The onboarding filter is per connection, so it must ride every subscribe."""

    async def test_initial_subscribe_carries_released_only(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.2)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(0.15)
        assert rx and rx[0]["op"] == "subscribe"
        assert rx[0].get("released_only") is True

    async def test_runtime_subscribe_carries_it_too(self, fake_daemon) -> None:
        """
        A topic added later opens a second subscribe frame.

        The daemon applies the option per connection, but a frame that omits it
        is the one that would look like an opt-out.
        """

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.3)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as transport:
            await asyncio.sleep(0.1)
            await transport.subscribe(topics=["hub.*"])
            await asyncio.sleep(0.1)
        frames = [f for f in rx if f.get("op") == "subscribe"]
        assert len(frames) == 2
        assert all(f.get("released_only") is True for f in frames)

    async def test_opt_out_sends_no_field(self, fake_daemon) -> None:
        """Off must mean absent, not `false` — an older daemon reads neither."""

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.2)

        cfg, rx = await fake_daemon(script)
        cfg = dataclasses.replace(cfg, released_only=False)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(0.15)
        assert rx and "released_only" not in rx[0]


class TestReconnectBackoff:
    def test_jitter_stays_within_share_of_the_ladder_step(self) -> None:
        """G7: jitter spreads arrivals without breaking the ladder's guarantee."""
        share = ws_module._RECONNECT_JITTER_SHARE
        for attempt, step in enumerate(ws_module._RECONNECT_BACKOFF):
            delays = [WsTransport._backoff_delay(attempt=attempt) for _ in range(200)]
            assert min(delays) >= step * (1 - share)
            assert max(delays) <= step * (1 + share)
            # Actually random, not a constant dressed up as one.
            assert len(set(delays)) > 1

    def test_ladder_clamps_past_its_last_step(self) -> None:
        """G7: the steady state stays the final step, jitter included."""
        last = ws_module._RECONNECT_BACKOFF[-1]
        share = ws_module._RECONNECT_JITTER_SHARE
        for attempt in (len(ws_module._RECONNECT_BACKOFF), 50, 5_000):
            delay = WsTransport._backoff_delay(attempt=attempt)
            assert last * (1 - share) <= delay <= last * (1 + share)


class TestRuntimeSubscriptions:
    async def test_subscribe_sends_only_new_topics(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.4)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as ws:
            await asyncio.sleep(0.1)
            # Existing topic — should be no-op.
            await ws.subscribe(topics=["device.*"])
            # New topic — should send a fresh subscribe frame.
            await ws.subscribe(topics=["hub.*"])
            await asyncio.sleep(0.15)

        subs = [f for f in rx if f.get("op") == "subscribe"]
        # Two subscribes total: initial + the "hub.*" addition.
        assert len(subs) == 2
        assert subs[1]["topics"] == ["hub.*"]

    async def test_unsubscribe_drops_topic_locally_and_on_wire(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.3)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*", "hub.*"]) as ws:
            await asyncio.sleep(0.1)
            await ws.unsubscribe(topics=["hub.*"])
            await asyncio.sleep(0.1)
            assert "hub.*" not in ws.subscriptions
            assert "device.*" in ws.subscriptions

        unsubs = [f for f in rx if f.get("op") == "unsubscribe"]
        assert len(unsubs) == 1
        assert unsubs[0]["topics"] == ["hub.*"]


class TestResilience:
    """N4: reconnect/resume, heartbeat-timeout, reauth ack/failure, queue overflow."""

    async def test_reconnect_resumes_with_since_cursor(self, fake_daemon) -> None:
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, rx: list[dict]) -> None:
            conns["n"] += 1
            if conns["n"] == 1:
                await asyncio.sleep(0.15)  # let the client subscribe
                await ws.send_str(_envelope(seq=42))  # advances last_seq
                await asyncio.sleep(0.1)  # then the handler returns → daemon closes
            else:
                await asyncio.sleep(0.4)  # keep the resumed connection open

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(1.3)  # 1st conn (~0.25s) + 0.5s backoff + 2nd conn

        subs = [f for f in rx if f.get("op") == "subscribe"]
        assert len(subs) >= 2, f"expected a reconnect subscribe, got {subs}"
        assert "since" not in subs[0]
        assert subs[1].get("since") == 42  # resume from the last seen seq

    async def test_inbound_ping_timeout_forces_reconnect(self, fake_daemon, monkeypatch) -> None:
        monkeypatch.setattr(ws_module, "_INBOUND_PING_DEADLINE_SECONDS", 0.3)
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            conns["n"] += 1
            # Stay silent past the deadline on the first connection → the client
            # treats the socket as dead and reconnects.
            await asyncio.sleep(0.5 if conns["n"] == 1 else 0.4)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(1.4)

        assert conns["n"] >= 2, "silent socket past the deadline should have reconnected"

    async def test_reauth_ok_mirrors_token_to_config(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, rx: list[dict]) -> None:
            for _ in range(100):
                if any(f.get("op") == "reauth" for f in rx):
                    await ws.send_str(json.dumps({"op": "reauth_ok"}))
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        transport = WsTransport(config=cfg)
        async with transport:
            await asyncio.sleep(0.1)
            await transport.reauth(token="rotated-token")
        assert isinstance(cfg.auth, BearerAuth)
        assert cfg.auth.token == "rotated-token"  # mirrored for reconnects

    async def test_reauth_failed_raises_and_fires_callback(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, rx: list[dict]) -> None:
            for _ in range(100):
                if any(f.get("op") == "reauth" for f in rx):
                    await ws.send_str(json.dumps({"op": "reauth_failed"}))
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        auth_failed: list[bool] = []

        async def on_auth_failed() -> None:
            auth_failed.append(True)

        transport = WsTransport(config=cfg, on_auth_failed=on_auth_failed)
        async with transport:
            await asyncio.sleep(0.1)
            with pytest.raises(LoomTransportError):
                await transport.reauth(token="bad-token")
            await asyncio.sleep(0.05)
        assert auth_failed == [True]
        assert isinstance(cfg.auth, BearerAuth)
        assert cfg.auth.token == "t"  # NOT mirrored on rejection

    async def test_queue_overflow_forces_resync(self, fake_daemon, monkeypatch) -> None:
        monkeypatch.setattr(ws_module, "_ENVELOPE_QUEUE_MAXSIZE", 3)
        resyncs: list[int] = []

        async def on_replay_lost(oldest_seq: int) -> None:
            resyncs.append(oldest_seq)

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.15)
            # No consumer drains the queue → maxsize=3 fills, the rest overflow.
            for i in range(8):
                await ws.send_str(_envelope(seq=i))
            await asyncio.sleep(0.3)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, on_replay_lost=on_replay_lost):
            await asyncio.sleep(0.7)

        # Exactly one resync for the whole overflow episode: the latch keeps a
        # sustained flood from re-firing the resync (and flooding the log) once
        # per dropped event. This is the regression guard for the log storm.
        assert resyncs == [-1]  # the overflow sentinel, fired once

    async def test_queue_overflow_latch_rearms_after_drain(self, monkeypatch) -> None:
        """
        A drained overflow latch re-arms so the next episode resyncs again.

        A sustained overflow resyncs once; after the consumer drains the queue
        back below the low-watermark the latch re-arms, so a *fresh* overflow
        episode forces another resync. Driven deterministically through
        ``_handle_text`` / ``events()`` — no server, no sleeps.
        """
        monkeypatch.setattr(ws_module, "_ENVELOPE_QUEUE_MAXSIZE", 3)
        monkeypatch.setattr(ws_module, "_ENVELOPE_QUEUE_LOW_WATER", 1)
        resyncs: list[int] = []

        async def on_replay_lost(oldest_seq: int) -> None:
            resyncs.append(oldest_seq)

        cfg = LoomConfig(host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="t"))
        transport = WsTransport(config=cfg, on_replay_lost=on_replay_lost)

        # Fill (3) then overflow (2 more) with no consumer draining.
        for i in range(5):
            await transport._handle_text(raw=_envelope(seq=i))
        assert resyncs == [-1]
        assert transport._overflowing is True

        # Drain through the public iterator until below the low-watermark.
        events = transport.events()
        await events.__anext__()  # qsize 3 → 2, still latched
        await events.__anext__()  # qsize 2 → 1 (≤ low-water) → latch clears
        assert transport._overflowing is False
        # What was dropped after the first report is newer than its snapshot.
        assert resyncs == [-1, -1]

        # A brand-new overflow must force another resync.
        for i in range(5, 10):
            await transport._handle_text(raw=_envelope(seq=i))
        assert resyncs == [-1, -1, -1]
        assert transport._overflowing is True

        await events.aclose()


class TestAuthRejection:
    """A permanently-rejected handshake credential must stop the reconnect loop, not spin forever."""

    async def test_handshake_401_fires_callback_and_ends_stream(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.Response(status=401, text="Unauthorized")

        app = web.Application()
        app.router.add_get("/api/v1/events", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        cfg = LoomConfig(host="127.0.0.1", port=port, tls=False, auth=BearerAuth(token="dead"))

        auth_failures: list[bool] = []

        async def on_auth_failed() -> None:
            auth_failures.append(True)

        try:
            transport = WsTransport(config=cfg, on_auth_failed=on_auth_failed)
            await transport.start()
            # The reconnect loop must terminate (not spin) on the 401; the
            # read task ends and the stopped event is set.
            async for _ in transport.events():
                pass
            assert auth_failures == [True]
            assert transport._stopped.is_set()  # the loop ended, didn't spin
        finally:
            await transport.stop()
            await runner.cleanup()


class TestEnvelopeParsing:
    """_parse_envelope forward-compatibility and malformed-frame handling."""

    def _frame(self, *, kind: str) -> dict:
        return {
            "topic": "device.0001.channels.1.data_points.LEVEL",
            "type": "datapoint.value_changed",
            "ts": "2026-05-24T08:42:13Z",
            "seq": 7,
            "kind": kind,
            "payload": {
                "central": "home",
                "device_address": "0001",
                "channel": 1,
                "parameter": "LEVEL",
                "paramset_key": "VALUES",
                "value": 1.0,
                "modified_at": "2026-05-24T08:42:13Z",
            },
        }

    def test_unknown_kind_survives_as_the_raw_value(self) -> None:
        # A daemon that introduces a new `kind` must not blackhole the frame —
        # its payload/type are still actionable. It must also not be relabelled:
        # this used to be coerced to "change", which handed every consumer a
        # kind the daemon never sent. The generated enums tolerate an unseen
        # value now, so the raw one arrives intact.
        envelope = WsTransport._parse_envelope(self._frame(kind="snapshot"))
        assert envelope is not None
        assert envelope.kind.value == "snapshot"
        assert envelope.seq == 7
        assert envelope.type == "datapoint.value_changed"

    def test_known_kind_is_preserved(self) -> None:
        envelope = WsTransport._parse_envelope(self._frame(kind="refresh"))
        assert envelope is not None
        assert envelope.kind.value == "refresh"

    def test_structurally_malformed_frame_is_dropped(self) -> None:
        # A frame broken beyond an unknown kind (missing required seq) is
        # dropped: enum tolerance covers an unseen value, not a missing field.
        bad = self._frame(kind="snapshot")
        del bad["seq"]
        assert WsTransport._parse_envelope(bad) is None


class TestLoggingAndMemoryHardening:
    """Audit fixes F4 (bounded malformed-frame logging) and F5 (byte-budgeted queue)."""

    def test_short_frame_truncates_large_repr(self) -> None:
        big = {"payload": "A" * 100_000}
        out = WsTransport._short_frame(big)
        assert len(out) < ws_module._MAX_FRAME_LOG_CHARS + 40
        assert out.endswith("chars)")

    def test_malformed_frame_warning_is_truncated(self, caplog) -> None:
        # A malformed but huge frame must not be echoed verbatim into the log.
        bad = {
            "topic": "device.0001.channels.1.data_points.LEVEL",
            "type": "datapoint.value_changed",
            "ts": "2026-05-24T08:42:13Z",
            "kind": "snapshot",  # forces the coerce path…
            "junk": "Z" * 100_000,  # …then re-validation fails (no seq/payload)
        }
        with caplog.at_level("WARNING", logger=ws_module._LOGGER.name):
            assert WsTransport._parse_envelope(bad) is None
        warnings = [r.getMessage() for r in caplog.records if "malformed WS envelope" in r.getMessage()]
        assert warnings, "expected a malformed-frame warning"
        # The 100k-char junk must not have been rendered in full.
        assert all(len(msg) < 1000 for msg in warnings)
        assert not any("Z" * 1000 in msg for msg in warnings)

    async def test_queue_overflows_on_byte_budget_before_count(self, monkeypatch) -> None:
        # F5: a burst of large valid frames trips the aggregate-byte ceiling
        # long before the 4096-item count cap, forcing a resync.
        monkeypatch.setattr(ws_module, "_ENVELOPE_QUEUE_MAX_BYTES", 20_000)
        resyncs: list[int] = []

        async def on_replay_lost(oldest_seq: int) -> None:
            resyncs.append(oldest_seq)

        cfg = LoomConfig(host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="t"))
        transport = WsTransport(config=cfg, on_replay_lost=on_replay_lost)

        # Each frame carries a ~5k-char string; a handful blow the 20k budget
        # well under the item-count cap (which stays at its 4096 default).
        pad = "x" * 5_000
        for seq in range(1, 21):
            frame = json.loads(_envelope(seq=seq))
            frame["payload"]["pad"] = pad
            await transport._handle_text(raw=json.dumps(frame))

        assert resyncs == [-1]
        assert transport._overflowing is True
        # The queue never reached the item-count cap — bytes tripped first.
        assert transport._envelope_queue.qsize() < ws_module._ENVELOPE_QUEUE_MAXSIZE

    async def test_queued_bytes_tally_decrements_on_drain(self) -> None:
        # The byte tally must fall back as the consumer drains, so a transient
        # burst doesn't permanently wedge the queue in the overflow state.
        cfg = LoomConfig(host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="t"))
        transport = WsTransport(config=cfg)
        # seq is 1-based on the wire (seq=0 fails validation), so start at 1.
        for seq in (1, 2, 3):
            await transport._handle_text(raw=_envelope(seq=seq))
        assert transport._queued_bytes > 0
        assert transport._envelope_queue.qsize() == 3
        events = transport.events()
        for _ in range(3):
            await events.__anext__()
        assert transport._queued_bytes == 0
        await events.aclose()


class TestRelayingMode:
    """``on_frame``: frames reach the handler as decoded; heartbeat and resume stay in the transport."""

    async def test_broadcasts_and_replay_lost_reach_the_handler_unvalidated(self, fake_daemon) -> None:
        # A frame the envelope model would reject (no ``ts``) and a field it
        # does not know must both arrive untouched: the consumer parses them.
        odd = {"topic": "device.0001.lifecycle", "type": "device.future_kind", "seq": 5, "extra": [1, 2]}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.15)
            await ws.send_str(json.dumps({"op": "ping", "echo": "e1"}))
            await ws.send_str(_envelope(seq=4, value=0.5))
            await ws.send_str(json.dumps(odd))
            await ws.send_str(json.dumps({"op": "replay_done", "seq": 5}))
            await ws.send_str(json.dumps({"op": "replay_lost", "oldest_seq": 3}))
            await asyncio.sleep(0.3)

        cfg, rx = await fake_daemon(script)
        frames: list[dict] = []
        transport = WsTransport(config=cfg, initial_subscriptions=["*"], on_frame=frames.append)
        async with transport:
            await asyncio.sleep(0.6)

        assert [f.get("type") or f.get("op") for f in frames] == [
            "datapoint.value_changed",
            "device.future_kind",
            "replay_lost",
        ]
        assert frames[0] == json.loads(_envelope(seq=4, value=0.5))
        assert frames[1] == odd
        assert frames[2] == {"op": "replay_lost", "oldest_seq": 3}
        # The heartbeat is still answered here, not by the handler.
        assert {"op": "pong", "echo": "e1"} in rx
        # Nothing was queued for events() — the relay owns the frames.
        assert transport._envelope_queue.qsize() == 0

    async def test_reconnect_resumes_from_the_relayed_cursor(self, fake_daemon) -> None:
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            conns["n"] += 1
            if conns["n"] == 1:
                await asyncio.sleep(0.15)
                await ws.send_str(_envelope(seq=42))
                await asyncio.sleep(0.1)
            else:
                await asyncio.sleep(0.4)

        cfg, rx = await fake_daemon(script)
        frames: list[dict] = []
        async with WsTransport(config=cfg, initial_subscriptions=["*"], on_frame=frames.append):
            await asyncio.sleep(1.3)

        subs = [f for f in rx if f.get("op") == "subscribe"]
        assert len(subs) >= 2, f"expected a reconnect subscribe, got {subs}"
        assert subs[1].get("since") == 42
        # A reconnect with a cursor leaves the gap to the daemon's replay.
        assert all(f.get("op") != "replay_lost" for f in frames)

    async def test_reconnect_without_a_cursor_signals_replay_lost(self, fake_daemon) -> None:
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            conns["n"] += 1
            await asyncio.sleep(0.15 if conns["n"] == 1 else 0.4)

        cfg, _rx = await fake_daemon(script)
        frames: list[dict] = []
        async with WsTransport(config=cfg, initial_subscriptions=["*"], on_frame=frames.append):
            await asyncio.sleep(0.1)
            assert frames == []  # the first connect has nothing to have missed
            await asyncio.sleep(1.1)

        assert conns["n"] >= 2
        assert frames == [{"op": "replay_lost"}]

    async def test_a_failing_handler_does_not_end_the_stream(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await asyncio.sleep(0.15)
            await ws.send_str(_envelope(seq=1))
            await ws.send_str(_envelope(seq=2))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        seen: list[int] = []

        def handler(frame: dict) -> None:
            seen.append(frame["seq"])
            if frame["seq"] == 1:
                raise RuntimeError("consumer bug")

        async with WsTransport(config=cfg, initial_subscriptions=["*"], on_frame=handler):
            await asyncio.sleep(0.5)

        assert seen == [1, 2]


class TestResumeEpoch:
    """The cursor carries the daemon lifetime it was read under (``hello`` → ``since_epoch``)."""

    async def test_resume_sends_the_epoch_the_cursor_was_read_under(self, fake_daemon) -> None:
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            conns["n"] += 1
            await ws.send_str(json.dumps({"op": "hello", "epoch": f"life-{conns['n']}"}))
            if conns["n"] == 1:
                await asyncio.sleep(0.15)
                await ws.send_str(_envelope(seq=42))
                await asyncio.sleep(0.1)
            else:
                await asyncio.sleep(0.4)

        cfg, rx = await fake_daemon(script)
        transport = WsTransport(config=cfg, initial_subscriptions=["device.*"])
        async with transport:
            await asyncio.sleep(1.3)
            assert transport.epoch == "life-2"  # the new connection's lifetime is adopted

        subs = [f for f in rx if f.get("op") == "subscribe"]
        assert len(subs) >= 2, f"expected a reconnect subscribe, got {subs}"
        assert "since_epoch" not in subs[0]
        assert subs[1].get("since") == 42
        assert subs[1].get("since_epoch") == "life-1"

    async def test_a_daemon_without_hello_gets_no_epoch(self, fake_daemon) -> None:
        conns = {"n": 0}

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            conns["n"] += 1
            if conns["n"] == 1:
                await asyncio.sleep(0.15)
                await ws.send_str(_envelope(seq=42))
                await asyncio.sleep(0.1)
            else:
                await asyncio.sleep(0.4)

        cfg, rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]):
            await asyncio.sleep(1.3)

        subs = [f for f in rx if f.get("op") == "subscribe"]
        assert subs[1].get("since") == 42
        assert "since_epoch" not in subs[1]

    async def test_replay_lost_anchors_the_cursor_in_its_epoch(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await ws.send_str(json.dumps({"op": "hello", "epoch": "old"}))
            await asyncio.sleep(0.1)
            await ws.send_str(json.dumps({"op": "replay_lost", "oldest_seq": 9, "epoch": "new"}))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        transport = WsTransport(config=cfg, initial_subscriptions=["device.*"])
        async with transport:
            await asyncio.sleep(0.4)
            assert (transport.last_seq, transport.epoch) == (9, "new")

    async def test_hello_is_not_relayed(self, fake_daemon) -> None:
        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            await ws.send_str(json.dumps({"op": "hello", "epoch": "e"}))
            await asyncio.sleep(0.1)
            await ws.send_str(_envelope(seq=1))
            await asyncio.sleep(0.2)

        cfg, _rx = await fake_daemon(script)
        frames: list[dict] = []
        transport = WsTransport(config=cfg, initial_subscriptions=["*"], on_frame=frames.append)
        async with transport:
            await asyncio.sleep(0.4)
            assert transport.epoch == "e"

        assert [f.get("op") or f.get("type") for f in frames] == ["datapoint.value_changed"]


class TestUnusableFrames:
    """A frame the client cannot use is skipped: the connection and the next frame stay."""

    @pytest.mark.parametrize(
        "bad",
        [
            "not json",
            "[1]",
            "[" * 400_000,
            '{"op": "ping", "rtt_ms": ' + "9" * 5000 + "}",
            '{"op": "ping", "rtt_ms": ' + "9" * 4000 + "}",
            '{"op": "ping", "rtt_ms": 1e999}',
            '{"op": "ping", "rtt_ms": NaN}',
            '{"op": "ping", "echo": ' + "[" * 100_000 + "]" * 100_000 + "}",
            '{"op": {"a": 1}}',
            '{"seq": 2}',
        ],
        ids=[
            "text",
            "list",
            "nested",
            "long-integer",
            "huge-rtt",
            "overflowing-rtt",
            "nan-rtt",
            "nested-echo",
            "op-type",
            "envelope",
        ],
    )
    async def test_the_next_frame_of_the_connection_arrives(self, fake_daemon, bad: str) -> None:
        connections = 0

        async def script(ws: web.WebSocketResponse, _rx: list[dict]) -> None:
            nonlocal connections
            connections += 1
            await ws.send_str(bad)
            await ws.send_str(_envelope(seq=7))
            await asyncio.sleep(0.5)

        cfg, _rx = await fake_daemon(script)
        async with WsTransport(config=cfg, initial_subscriptions=["device.*"]) as ws, asyncio.timeout(3):
            async for envelope in ws.events():
                assert envelope.seq == 7
                break
        assert connections == 1

    async def test_a_frame_past_the_size_limit_does_not_come_back_with_every_reconnect(
        self, fake_daemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The replay after a reconnect starts at the cursor, so it would hold the same frame again."""
        monkeypatch.setattr(ws_module, "_RECONNECT_BACKOFF", (0.01,))
        resyncs: list[int] = []
        subscribes: list[dict] = []

        async def on_replay_lost(oldest_seq: int) -> None:
            resyncs.append(oldest_seq)

        async def script(ws: web.WebSocketResponse, rx: list[dict]) -> None:
            while len(rx) <= len(subscribes):  # noqa: ASYNC110 — the fake daemon only offers a list
                await asyncio.sleep(0.01)
            subscribes.append(rx[-1])
            if len(subscribes) == 1 or "since" in rx[-1]:
                await ws.send_str(_envelope(seq=5))
                await ws.send_str("x" * (ws_module._MAX_WS_MSG_SIZE + 1))
            else:
                await ws.send_str(_envelope(seq=9))
            await asyncio.sleep(0.5)

        cfg, _rx = await fake_daemon(script)
        seen: list[int] = []
        async with (
            WsTransport(config=cfg, initial_subscriptions=["device.*"], on_replay_lost=on_replay_lost) as ws,
            asyncio.timeout(3),
        ):
            async for envelope in ws.events():
                seen.append(envelope.seq)
                if envelope.seq == 9:
                    break
        assert seen == [5, 9]
        assert "since" not in subscribes[1]
        assert resyncs == [-1]

    async def test_many_unusable_frames_are_one_short_line_per_kind(self, caplog: pytest.LogCaptureFixture) -> None:
        cfg = LoomConfig(host="x", auth=BearerAuth(token="t"))
        transport = WsTransport(config=cfg)
        with caplog.at_level("DEBUG", logger=ws_module._LOGGER.name):
            for _ in range(200):
                await transport._handle_text(raw="x" * 50_000)
                await transport._handle_text(raw="[1]")
                await transport._handle_text(raw="[" * 400_000)
                await transport._handle_text(raw='{"topic": "' + "y\\n" * 50_000 + '"}')
                await transport._handle_text(raw=json.dumps({"op": "replay_lost", "oldest_seq": "z" * 50_000}))
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 5
        assert all(len(line) < 1000 and "\n" not in line for line in lines)

    async def test_the_line_returns_after_a_minute_and_counts_what_was_left_out(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1000.0
        monkeypatch.setattr(ws_module, "monotonic", lambda: now)
        transport = WsTransport(config=LoomConfig(host="x", auth=BearerAuth(token="t")))
        with caplog.at_level("WARNING", logger=ws_module._LOGGER.name):
            for _ in range(4):
                await transport._handle_text(raw="x")
            now += 61
            await transport._handle_text(raw="x")
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 2
        assert "3 more" in lines[1]

    async def test_control_frames_are_short_in_the_debug_log(self, caplog: pytest.LogCaptureFixture) -> None:
        transport = WsTransport(config=LoomConfig(host="x", auth=BearerAuth(token="t")))
        with caplog.at_level("DEBUG", logger=ws_module._LOGGER.name):
            for op in ("pong", "z" * 50_000):
                await transport._handle_text(raw=json.dumps({"op": op, "x": "y" * 50_000}))
        assert len(caplog.records) == 2
        assert all(len(r.getMessage()) < 1000 for r in caplog.records)


class TestUpgradeRedirect:
    """The upgrade stays with the configured daemon."""

    @pytest.mark.parametrize("own_session", [True, False])
    async def test_a_redirected_upgrade_is_not_followed(self, own_session: bool) -> None:
        reached: list[str] = []

        async def target(request: web.Request) -> web.WebSocketResponse:
            reached.append(request.path)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await asyncio.sleep(1)
            return ws

        async def away(_request: web.Request) -> web.Response:
            reached.append("daemon")
            return web.Response(status=307, headers={"Location": "/elsewhere"})

        app = web.Application()
        app.router.add_get("/api/v1/events", away)
        app.router.add_get("/elsewhere", target)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        cfg = LoomConfig(host="127.0.0.1", port=runner.addresses[0][1], tls=False, auth=BearerAuth(token="t"))
        states: list[bool] = []

        async def on_state(connected: bool) -> None:
            states.append(connected)

        try:
            async with aiohttp.ClientSession() as session:
                async with WsTransport(
                    config=cfg, session=None if own_session else session, on_connection_state=on_state
                ):
                    await asyncio.sleep(0.3)
                assert not session.closed
        finally:
            await runner.cleanup()
        assert reached == ["daemon"]
        assert states == []
