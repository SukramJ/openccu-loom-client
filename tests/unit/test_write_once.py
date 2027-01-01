# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
An ACTION parameter is written once: nothing between the caller and the daemon repeats it.

Two repeats exist: this package's own retry, and aiohttp's second attempt at a
PUT whose connection dropped before the answer. The server here treats an
``Idempotency-Key`` as the daemon does (openccu-loom
``internal/north/rest/middleware/idempotency.go``): a key it has answered is
answered from the first request, a key it is still executing gets 409.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
import pytest

from openccu_loom_client import BearerAuth, LoomConfig
from openccu_loom_client.compat.aiohomematic.model.generic import DpButton, resolve_generic_class
from openccu_loom_client.exceptions import (
    BaseLoomException,
    LoomSupersededError,
    LoomTransportError,
    LoomUpstreamUnavailableError,
    LoomWriteOutcomeUnknownError,
)
from openccu_loom_client.model.device_client import DeviceClient
from openccu_loom_client.operations.datapoints import DataPointsOperations
from openccu_loom_client.operations.editor import EditorOperations
from openccu_loom_client.store import LoomStore
from openccu_loom_client.transport import HttpTransport
from openccu_loom_client.wire.rest import DataPointSummary, EditorRoute
from tests.unit.test_client_bootstrap import _INFO

_ADDRESS = "VCU1"
_CONFLICT = {"type": "https://openccu-loom.dev/errors/conflict", "status": 409, "code": "conflict"}


@dataclass
class _Daemon:
    """Counts what it executes; ``mode`` is what happens to the answer."""

    mode: str = "ok"
    executed: Counter[str] = field(default_factory=Counter)
    arrived: int = 0
    port: int = 0
    _keys: dict[str, bool] = field(default_factory=dict)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.path.endswith("/info"):
            return web.json_response(_INFO)
        await request.read()
        self.arrived += 1
        key = request.headers.get("Idempotency-Key")
        if key in self._keys:
            if not self._keys[key]:
                return web.json_response(
                    {**_CONFLICT, "title": "Request already in flight"},
                    status=409,
                    content_type="application/problem+json",
                )
            return web.Response(status=202, headers={"Idempotent-Replay": "true"})
        self.executed[request.path.rsplit("/", 2)[-2]] += 1
        if key is not None:
            self._keys[key] = self.mode != "drop_running"
        if self.mode in ("drop", "drop_running"):
            assert request.transport is not None
            request.transport.close()
            return web.Response(status=202)
        if self.mode == "hang":
            await asyncio.sleep(1)
        if self.mode == "bad_gateway":
            return web.json_response(
                {
                    "type": "https://openccu-loom.dev/errors/upstream_unavailable",
                    "title": "Set failed",
                    "status": 502,
                    "code": "upstream_unavailable",
                },
                status=502,
                content_type="application/problem+json",
            )
        return web.Response(status=202)


@pytest.fixture
async def daemon() -> AsyncIterator[_Daemon]:
    state = _Daemon()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", state.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, host="127.0.0.1", port=0).start()
    state.port = runner.addresses[0][1]
    yield state
    await runner.cleanup()


@pytest.fixture
async def transport(daemon: _Daemon) -> AsyncIterator[HttpTransport]:
    config = LoomConfig(host="127.0.0.1", port=daemon.port, tls=False, auth=BearerAuth(token="testtoken1234"))
    http = HttpTransport(config=config, backoff_sequence=(0.0, 0.0))
    await http.connect()
    yield http
    await http.close()


def _summary(parameter: str, type_token: str, *, read: bool) -> DataPointSummary:
    return DataPointSummary.model_validate(
        {
            "parameter": parameter,
            "unique_id": f"loom_vcu1_1_{parameter.lower()}",
            "type": type_token,
            "observed": True,
            "operations": {"read": read, "write": True, "event": True},
        }
    )


def _store(transport: HttpTransport) -> LoomStore:
    store = LoomStore(transport=transport)

    def build(*, summary: DataPointSummary, **kwargs: Any) -> Any:
        cls = resolve_generic_class(
            type_token=summary.type, read=summary.operations.read, write=summary.operations.write, has_value_list=False
        )
        return cls(summary=summary, **kwargs)

    store.set_data_point_factory(factory=build)
    store.attach_channel_data_points(
        device_address=_ADDRESS,
        channel_number=1,
        data_points=[_summary("PRESS_SHORT", "ACTION", read=False), _summary("LEVEL", "FLOAT", read=True)],
    )
    return store


async def _press(transport: HttpTransport) -> None:
    button = _store(transport).get_data_point(address=_ADDRESS, channel=1, parameter="PRESS_SHORT")
    assert isinstance(button, DpButton)
    await button.press()


async def _store_write(transport: HttpTransport) -> None:
    await _store(transport).set_value(address=_ADDRESS, channel=1, parameter="PRESS_SHORT", value=True)


def _client(transport: HttpTransport) -> DeviceClient:
    return DeviceClient(transport=transport, device_address=_ADDRESS, store=_store(transport))


async def _client_write(transport: HttpTransport) -> None:
    await _client(transport).set_value(channel_address=f"{_ADDRESS}:1", parameter="PRESS_SHORT", value=True, retry=True)


async def _client_unknown_parameter(transport: HttpTransport) -> None:
    await _client(transport).set_value(channel_address=f"{_ADDRESS}:1", parameter="PRESS_LONG", value=True)


async def _client_caller_refuses_retry(transport: HttpTransport) -> None:
    await _client(transport).set_value(channel_address=f"{_ADDRESS}:1", parameter="LEVEL", value=1.0, retry=False)


async def _client_paramset(transport: HttpTransport) -> None:
    await _client(transport).put_paramset(
        channel_address=f"{_ADDRESS}:1", paramset_key="VALUES", values={"LEVEL": 1.0, "PRESS_SHORT": True}
    )


async def _operations_paramset(transport: HttpTransport) -> None:
    await DataPointsOperations(transport=transport).put_paramset(
        address=f"{_ADDRESS}:1", paramset_key="VALUES", values={"PRESS_SHORT": True}
    )


def _relay(path: str) -> Callable[[HttpTransport], Awaitable[Any]]:
    async def relay(transport: HttpTransport) -> Any:
        editor = EditorOperations(transport=transport, config=transport._config)
        return await editor.relay(
            routes=[EditorRoute.model_validate({"method": "PUT", "prefix": "/devices/*"})],
            method="PUT",
            path=path,
            query=None,
            headers=None,
            body={"value": True},
            central="ccu",
            on_behalf_of=None,
        )

    return relay


_relay_value = _relay("/devices/VCU1/channels/1/data-points/PRESS_SHORT/value")
_relay_paramset = _relay("/devices/VCU1%3A1/paramsets/VALUES")

_ONCE = [
    _press,
    _store_write,
    _client_write,
    _client_unknown_parameter,
    _client_caller_refuses_retry,
    _client_paramset,
    _operations_paramset,
    _relay_value,
    _relay_paramset,
]


@pytest.mark.parametrize("write", _ONCE)
@pytest.mark.parametrize("mode", ["bad_gateway", "drop", "drop_running"])
async def test_the_daemon_executes_the_write_once(
    daemon: _Daemon, transport: HttpTransport, write: Callable[[HttpTransport], Awaitable[Any]], mode: str
) -> None:
    daemon.mode = mode
    raised: BaseLoomException | None = None
    try:
        await asyncio.wait_for(write(transport), timeout=5)
    except BaseLoomException as err:
        raised = err
    # "drop" replays the first answer; the others end in an error, which must
    # not pass for a write a newer one replaced. A relay hands the status on.
    assert (raised is None) is (mode == "drop" or write in (_relay_value, _relay_paramset))
    assert not isinstance(raised, LoomSupersededError)
    assert sum(daemon.executed.values()) == 1


async def test_a_press_still_running_when_the_connection_drops_is_reported(
    daemon: _Daemon, transport: HttpTransport
) -> None:
    daemon.mode = "drop_running"
    with pytest.raises(LoomWriteOutcomeUnknownError):
        await _press(transport)
    assert daemon.arrived == 2  # aiohttp's repeat, answered but not executed


async def test_other_values_are_still_repeated(daemon: _Daemon, transport: HttpTransport) -> None:
    daemon.mode = "bad_gateway"
    client = _client(transport)
    with pytest.raises(LoomUpstreamUnavailableError):
        await _store(transport).set_value(address=_ADDRESS, channel=1, parameter="LEVEL", value=1.0)
    assert daemon.arrived == 3
    with pytest.raises(LoomUpstreamUnavailableError):
        await client.set_value(channel_address=f"{_ADDRESS}:1", parameter="LEVEL", value=1.0)
    assert daemon.arrived == 6
    with pytest.raises(LoomUpstreamUnavailableError):
        await client.put_paramset(channel_address=f"{_ADDRESS}:1", paramset_key="VALUES", values={"LEVEL": 1.0})
    assert daemon.arrived == 9
    with pytest.raises(LoomUpstreamUnavailableError):
        await client.put_paramset(channel_address=f"{_ADDRESS}:1", paramset_key="MASTER", values={"X": 1})
    assert daemon.arrived == 12


async def test_two_presses_are_two_writes(daemon: _Daemon, transport: HttpTransport) -> None:
    await _press(transport)
    await _press(transport)
    assert sum(daemon.executed.values()) == 2


@pytest.mark.parametrize("retry", [False, True])
async def test_an_answer_that_does_not_come_in_time(daemon: _Daemon, retry: bool) -> None:
    """The daemon has the press and may act on it: "timed out" alone reads like an invitation to press again."""
    config = LoomConfig(
        host="127.0.0.1",
        port=daemon.port,
        tls=False,
        auth=BearerAuth(token="testtoken1234"),
        request_timeout_seconds=0.2,
    )
    http = HttpTransport(config=config, backoff_sequence=(0.0,))
    await http.connect()
    daemon.mode = "hang"
    expected = LoomTransportError if retry else LoomWriteOutcomeUnknownError
    try:
        with pytest.raises(expected):
            await DataPointsOperations(transport=http).set_value(
                address=_ADDRESS, channel=1, parameter="PRESS_SHORT", value=True, retry=retry
            )
    finally:
        await http.close()


async def test_a_daemon_that_was_never_reached_did_nothing(transport: HttpTransport, daemon: _Daemon) -> None:
    transport._config = transport._config.__class__(
        host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="testtoken1234")
    )
    with pytest.raises(LoomTransportError):
        await DataPointsOperations(transport=transport).set_value(
            address=_ADDRESS, channel=1, parameter="PRESS_SHORT", value=True, retry=False
        )
    assert daemon.arrived == 0
