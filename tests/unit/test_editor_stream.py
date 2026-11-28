# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""The editor's event stream: its own subscription, central scoping, credential refusal."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import json

import aiohttp
from aiohttp import web
import pytest

from openccu_loom_client import BearerAuth, LoomConfig
from openccu_loom_client.exceptions import LoomEditorCentralUnresolvedError
from openccu_loom_client.operations.editor import EditorOperations
from openccu_loom_client.transport.http import HttpTransport

Script = Callable[[web.WebSocketResponse], Awaitable[None]]


def _frame(*, seq: int, central: str | None, type_: str = "datapoint.value_changed") -> dict:
    payload: dict[str, object] = {"device_address": "BidCoS-RF", "channel": 1, "parameter": "PRESS_SHORT"}
    if central is not None:
        payload["central"] = central
    return {
        "topic": "device.BidCoS-RF.channels.1.data_points.PRESS_SHORT",
        "type": type_,
        "seq": seq,
        "payload": payload,
    }


@pytest.fixture
async def daemon() -> AsyncIterator[Callable[..., Awaitable[tuple[LoomConfig, list[dict]]]]]:
    runners: list[web.AppRunner] = []

    async def boot(script: Script | None = None, *, status: int | None = None) -> tuple[LoomConfig, list[dict]]:
        received: list[dict] = []

        async def handler(request: web.Request) -> web.StreamResponse:
            if status is not None:
                return web.Response(status=status, text="refused")
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            async def reader() -> None:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        received.append(json.loads(msg.data))  # noqa: PERF401 — read while the test runs, not at close

            task = asyncio.create_task(reader())
            try:
                if script is not None:
                    await script(ws)
            finally:
                task.cancel()
                await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/api/v1/events", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        port = site._server.sockets[0].getsockname()[1]
        # released_only keeps its ecosystem default (True): the stream must
        # drop it on its own connection.
        cfg = LoomConfig(host="127.0.0.1", port=port, tls=False, auth=BearerAuth(token="t"))
        return cfg, received

    yield boot
    for runner in runners:
        await runner.cleanup()


def _editor(cfg: LoomConfig) -> EditorOperations:
    # open_stream never touches the HTTP transport; it is unconnected here.
    return EditorOperations(transport=HttpTransport(config=cfg), config=cfg)


async def test_stream_subscribes_to_everything_without_the_onboarding_filter(daemon) -> None:
    async def script(ws: web.WebSocketResponse) -> None:
        await asyncio.sleep(0.3)

    cfg, received = await daemon(script)
    assert cfg.released_only is True
    stream = await _editor(cfg).open_stream(central="home", on_frame=lambda _f: None)
    try:
        await asyncio.sleep(0.2)
    finally:
        await stream.stop()

    subs = [f for f in received if f.get("op") == "subscribe"]
    assert subs == [{"op": "subscribe", "topics": ["*"]}]
    # The consumer's own config is left as it was.
    assert cfg.released_only is True


async def test_stream_drops_frames_of_another_central(daemon) -> None:
    async def script(ws: web.WebSocketResponse) -> None:
        await asyncio.sleep(0.15)
        await ws.send_str(json.dumps(_frame(seq=1, central="home")))
        await ws.send_str(json.dumps(_frame(seq=2, central="garage")))
        await ws.send_str(json.dumps(_frame(seq=3, central=None, type_="system.pairing")))
        await ws.send_str(json.dumps({"op": "replay_lost", "oldest_seq": 1}))
        await asyncio.sleep(0.2)

    cfg, _received = await daemon(script)
    frames: list[dict] = []
    stream = await _editor(cfg).open_stream(central="home", on_frame=frames.append)
    try:
        await asyncio.sleep(0.5)
    finally:
        await stream.stop()

    assert frames == [
        _frame(seq=1, central="home"),
        _frame(seq=3, central=None, type_="system.pairing"),
        {"op": "replay_lost", "oldest_seq": 1},
    ]
    assert stream.central == "home"


async def test_stream_reports_a_refused_credential(daemon) -> None:
    cfg, _received = await daemon(status=403)
    rejected = asyncio.Event()
    stream = await _editor(cfg).open_stream(central="home", on_frame=lambda _f: None, on_rejected=rejected.set)
    try:
        await asyncio.wait_for(rejected.wait(), timeout=2.0)
    finally:
        await stream.stop()


async def test_stream_needs_a_central(daemon) -> None:
    cfg, received = await daemon()
    with pytest.raises(LoomEditorCentralUnresolvedError):
        await _editor(cfg).open_stream(central="", on_frame=lambda _f: None)
    assert received == []
