# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""What the client takes from an answer: its size, its JSON, and where a URL may point."""

from __future__ import annotations

import gzip
from typing import Any

import aiohttp
import pytest

from openccu_loom_client import (
    BaseLoomException,
    BoxIngressConfig,
    LoomConfig,
    LoomHttpError,
    LoomTransportError,
    NoAuth,
    parse_txt_record,
    probe_daemon,
    start_box_pairing,
    start_pairing,
)
from openccu_loom_client.exceptions import http_error_from_problem, parse_problem
from openccu_loom_client.transport import HttpTransport, http as http_module
from tests.helpers.mock_daemon import MockDaemon
from tests.helpers.raw_server import RawAnswer, raw_server

_INFO = {"version": "1", "api_version": "21.0.0", "capabilities": []}

# Bodies json.loads refuses with something else than JSONDecodeError, or takes
# although JSON has no such value.
_UNUSABLE = [
    pytest.param(b"[" * 400_000, id="nested"),
    pytest.param(b"9" * 5000, id="long-integer"),
    pytest.param(b'{"value": NaN}', id="nan"),
    pytest.param(b'{"value": -Infinity}', id="infinity"),
    pytest.param(b'{"value": 1e999}', id="overflowing-float"),
]


def _transport(*, port: int, **kwargs: Any) -> HttpTransport:
    config = LoomConfig(host="127.0.0.1", port=port, tls=False, auth=NoAuth(), request_timeout_seconds=20.0)
    return HttpTransport(config=config, backoff_sequence=(0.0, 0.0), **kwargs)


async def _open(transport: HttpTransport) -> None:
    """Open the session without the ``/info`` handshake."""
    transport._session = aiohttp.ClientSession()


class TestSize:
    async def test_the_probe_stops_at_a_small_limit_counted_after_decompression(self) -> None:
        body = gzip.compress(b" " * (64 << 20))
        assert len(body) < 1 << 20
        answer = RawAnswer(body=body, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
        async with raw_server(handler=lambda _r: answer) as server:
            with pytest.raises(LoomTransportError, match="larger than"):
                await probe_daemon(host="127.0.0.1", port=server.port, tls=False)

    async def test_a_rest_answer_past_the_limit_is_refused_and_not_asked_for_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(http_module, "MAX_JSON_BYTES", 1000, raising=False)
        async with raw_server(handler=lambda _r: RawAnswer(body=b'"' + b"x" * 2000 + b'"')) as server:
            transport = _transport(port=server.port)
            await _open(transport)
            try:
                for call in (transport.request, transport.request_with_status):
                    server.requests.clear()
                    with pytest.raises(LoomTransportError, match="larger than"):
                        await call(method="GET", path="/snapshot")
                    assert len(server.requests) == 1
            finally:
                await transport.close()

    async def test_a_snapshot_of_a_big_installation_fits(self) -> None:
        """The daemon's notes put the snapshot of 80 000 data points at 60 MB."""
        assert http_module.MAX_JSON_BYTES >= 4 * 60_000_000

    async def test_an_error_keeps_its_status_and_a_bounded_body(self) -> None:
        async with raw_server(handler=lambda _r: RawAnswer(status=400, body=b"x" * (3 << 20))) as server:
            transport = _transport(port=server.port)
            await _open(transport)
            try:
                for call in (transport.request, transport.request_bytes):
                    with pytest.raises(LoomHttpError) as err:
                        await call(method="GET", path="/x")
                    assert err.value.status == 400
                    assert len(err.value.raw_body or b"") <= 1 << 20
                status, text = await transport.request_with_status(method="GET", path="/x")
                assert status == 400
                assert len(text) <= 1 << 20
            finally:
                await transport.close()


class TestJson:
    @pytest.mark.parametrize("body", _UNUSABLE)
    async def test_unusable_json_is_this_packages_error_and_not_asked_for_again(self, body: bytes) -> None:
        async with raw_server(handler=lambda _r: RawAnswer(body=body)) as server:
            transport = _transport(port=server.port)
            await _open(transport)
            try:
                for call in (transport.request, transport.request_with_status):
                    server.requests.clear()
                    with pytest.raises(LoomTransportError):
                        await call(method="GET", path="/x")
                    assert len(server.requests) == 1
            finally:
                await transport.close()

    @pytest.mark.parametrize("body", _UNUSABLE)
    async def test_an_error_answer_with_unusable_json_keeps_its_status(self, body: bytes) -> None:
        async with raw_server(handler=lambda _r: RawAnswer(status=409, body=body)) as server:
            transport = _transport(port=server.port)
            await _open(transport)
            try:
                with pytest.raises(LoomHttpError) as err:
                    await transport.request(method="GET", path="/x")
            finally:
                await transport.close()
        assert err.value.status == 409

    @pytest.mark.parametrize("body", _UNUSABLE)
    async def test_the_probe_reports_unusable_json_as_a_transport_error(self, body: bytes) -> None:
        async with raw_server(handler=lambda _r: RawAnswer(body=body)) as server:
            with pytest.raises(LoomTransportError):
                await probe_daemon(host="127.0.0.1", port=server.port, tls=False)

    async def test_a_body_that_is_no_json_keeps_its_reading(self, mock_daemon: MockDaemon) -> None:
        mock_daemon.get("/api/v1/x", body=b"plain", content_type="text/plain")
        transport = HttpTransport(config=mock_daemon.config)
        await _open(transport)
        try:
            assert await transport.request(method="GET", path="/x") is None
            assert await transport.request_with_status(method="GET", path="/x") == (200, "plain")
        finally:
            await transport.close()


_FOREIGN_PATHS = [
    "@127.0.0.1:{port}/api/v1",
    "api/v1",
    "//api/v1",
    "/api/v1?x=",
    "/api/v1#x",
    "/api/../v1",
    "/api/%2e%2e/v1",
    "/api\\v1",
    "/api /v1",
    "/x@y",
]


class TestUrls:
    @pytest.mark.parametrize("path", _FOREIGN_PATHS)
    async def test_a_base_path_never_changes_where_a_request_goes(self, path: str) -> None:
        async with raw_server(handler=lambda _r: RawAnswer.of_json(_INFO)) as server:
            where = {"host": "127.0.0.1", "port": server.port, "tls": False}
            base_path = path.format(port=server.port)
            with pytest.raises(LoomTransportError):
                await probe_daemon(**where, base_path=base_path)
            with pytest.raises(LoomTransportError):
                await start_pairing(**where, base_path=base_path, app="a", role="viewer")
            assert server.requests == []

    @pytest.mark.parametrize("path", _FOREIGN_PATHS)
    def test_a_record_with_such_a_path_has_no_path(self, path: str) -> None:
        parsed = parse_txt_record(properties={"path": path, "ingress": path, "instance": "x"})
        assert parsed.path is None
        assert parsed.ingress is None
        assert parsed.instance == "x"

    @pytest.mark.parametrize("path", ["/api/v1", "/addons/loom/", "/api/hassio_ingress/a-b_c~1/api/v1"])
    def test_a_record_keeps_an_ordinary_path(self, path: str) -> None:
        assert parse_txt_record(properties={"path": path}).path == path

    @pytest.mark.parametrize(
        "host", ["", "x@127.0.0.1", "127.0.0.1/x", "a b", "a?b", "a#b", "a\\b", "a\tb", "[x]", "a:1"]
    )
    async def test_a_host_is_a_host_only(self, host: str) -> None:
        with pytest.raises(LoomTransportError):
            await probe_daemon(host=host, tls=False)
        with pytest.raises(LoomTransportError):
            await start_box_pairing(host=host, tls=False, app="a")
        with pytest.raises(LoomTransportError):
            _ = LoomConfig(host=host, auth=NoAuth()).ws_url

    @pytest.mark.parametrize(
        ("host", "written"),
        [
            ("[::1]", "[::1]"),
            ("::1", "[::1]"),
            ("[fe80::1%en0]", "[fe80::1%en0]"),
            ("fe80::1%en0", "[fe80::1%en0]"),
            ("loom.local", "loom.local"),
            ("my_box", "my_box"),
            ("münchen.local", "münchen.local"),
        ],
    )
    def test_addresses_and_names_are_kept(self, host: str, written: str) -> None:
        config = LoomConfig(host=host, auth=NoAuth())
        assert config.http_base_url == f"https://{written}:8119/api/v1"
        assert config.ws_url == f"wss://{written}:8119/api/v1/events"
        assert config.create_central_url() == f"https://{written}:8119"

    def test_the_ingress_prefix_is_checked_too(self) -> None:
        config = LoomConfig(
            host="box", auth=NoAuth(), box_ingress=BoxIngressConfig(token="t", path_prefix="@evil/loom")
        )
        with pytest.raises(LoomTransportError):
            _ = config.http_base_url
        with pytest.raises(LoomTransportError):
            _ = config.create_central_url()

    async def test_a_request_path_starts_with_a_slash(self, mock_daemon: MockDaemon) -> None:
        config = mock_daemon.config
        config.base_path = ""
        transport = HttpTransport(config=config)
        await _open(transport)
        try:
            for call in (transport.request, transport.request_with_status, transport.request_bytes):
                with pytest.raises(BaseLoomException):
                    await call(method="GET", path="@127.0.0.1/x")
            with pytest.raises(BaseLoomException):
                await transport.request_origin_bytes(path="@127.0.0.1/x")
        finally:
            await transport.close()
        assert mock_daemon.requests == []


def test_a_problem_title_is_one_short_line_in_the_message() -> None:
    payload = {
        "type": "https://openccu-loom.dev/errors/not_found",
        "title": "first\nsecond\r\x1b[31m" + "x" * 5000,
        "status": 404,
    }
    problem = parse_problem(payload=payload)
    error = http_error_from_problem(status=404, problem=problem, raw_body=None, method="GET", url="https://x/y")
    assert problem is not None
    assert len(str(error)) < 400
    assert str(error).isprintable()
    assert "first second" in str(error)
