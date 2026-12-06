# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``verify_tls`` governs a session the caller hands in, not only one the client builds.

Home Assistant hands every transport its shared session, which verifies
certificates. An openccu-lite box serves a self-signed one, so a connection
with ``verify_tls=False`` must still reach it through that session — and one
with ``verify_tls=True`` must still refuse it. Both directions run against a
real TLS listener with a self-signed certificate, created per test with the
``openssl`` command line tool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
import shutil
import ssl
import subprocess

import aiohttp
from aiohttp import web
import pytest

from openccu_loom_client.auth import BearerAuth
from openccu_loom_client.config import LoomConfig
from openccu_loom_client.exceptions import LoomTransportError
from openccu_loom_client.transport import HttpTransport
from openccu_loom_client.transport.ws import WsTransport
from openccu_loom_client.wire import DAEMON_API_VERSION

_OPENSSL = shutil.which("openssl")
pytestmark = pytest.mark.skipif(_OPENSSL is None, reason="needs the openssl command line tool")

_INFO = {
    "version": "0.112.1",
    "api_version": DAEMON_API_VERSION,
    "commit": "deadbeef",
    "build_date": "2026-12-06T10:00:00Z",
    "addon_build": False,
    "started_at": "2026-12-06T10:01:00Z",
    "uptime": "PT60S",
    "capabilities": ["rest.v1", "ws.broadcasts.v1"],
    "schema_digest": "sha256:test",
    "config_ui_url": "",
}


def _self_signed(directory: Path) -> ssl.SSLContext:
    """Return a server context with a fresh self-signed certificate for 127.0.0.1."""
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(  # noqa: S603 — fixed argv, no shell, test-only
        [
            str(_OPENSSL),
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    return ctx


@pytest.fixture
async def tls_daemon(tmp_path: Path) -> AsyncIterator[int]:
    """Serve ``/api/v1/info`` and ``/api/v1/events`` over TLS with a self-signed certificate."""

    async def info(_request: web.Request) -> web.Response:
        return web.json_response(_INFO)

    async def events(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _msg in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/info", info)
    app.router.add_get("/api/v1/events", events)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=_self_signed(tmp_path))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield port
    finally:
        await runner.cleanup()


def _config(port: int, *, verify_tls: bool) -> LoomConfig:
    return LoomConfig(
        host="127.0.0.1",
        port=port,
        tls=True,
        verify_tls=verify_tls,
        auth=BearerAuth(token="testtoken1234", label="test"),
        request_timeout_seconds=5.0,
    )


class TestHttpThroughACallerSession:
    """REST requests over the caller's certificate-verifying session."""

    async def test_verify_off_reaches_a_self_signed_daemon(self, tls_daemon: int) -> None:
        async with aiohttp.ClientSession() as session:
            transport = HttpTransport(
                config=_config(tls_daemon, verify_tls=False), session=session, backoff_sequence=(0.0,)
            )
            await transport.connect()
            try:
                assert transport.info is not None
                assert transport.info.version == "0.112.1"
            finally:
                await transport.close()

    async def test_verify_on_refuses_a_self_signed_daemon(self, tls_daemon: int) -> None:
        async with aiohttp.ClientSession() as session:
            transport = HttpTransport(
                config=_config(tls_daemon, verify_tls=True), session=session, backoff_sequence=(0.0,)
            )
            with pytest.raises(LoomTransportError, match="CERTIFICATE_VERIFY_FAILED"):
                await transport.connect()
            await transport.close()


class TestWsThroughACallerSession:
    """The event stream over the caller's certificate-verifying session."""

    async def _connected(self, port: int, *, verify_tls: bool) -> bool:
        states: list[bool] = []

        async def on_state(connected: bool) -> None:
            states.append(connected)

        async with aiohttp.ClientSession() as session:
            ws = WsTransport(config=_config(port, verify_tls=verify_tls), session=session, on_connection_state=on_state)
            await ws.start()
            try:
                for _ in range(50):
                    if states:
                        break
                    await asyncio.sleep(0.05)
            finally:
                await ws.stop()
        return True in states

    async def test_verify_off_opens_the_stream_to_a_self_signed_daemon(self, tls_daemon: int) -> None:
        assert await self._connected(tls_daemon, verify_tls=False)

    async def test_verify_on_does_not_open_the_stream(self, tls_daemon: int) -> None:
        assert not await self._connected(tls_daemon, verify_tls=True)
