# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
A control write a newer one overtook (409) is no failure; a locked channel (423) still is.

For a lock and a garage door the overtaken write is a failure as well: whoever
sent "lock" must learn that the door was not locked by it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiohomematic.exceptions import BaseHomematicException
import pytest

from openccu_loom_client.exceptions import LoomConflictError, LoomSupersededError, http_error_from_problem
from openccu_loom_client.model.device_client import DeviceClient
from openccu_loom_client.operations.custom_data_points import CustomDataPointsOperations
from openccu_loom_client.operations.datapoints import DataPointsOperations
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.rest import CustomDPSummary, Problem

_ADDRESS = "VCU1"


class _RefusingTransport:
    """Answers every request with the daemon's problem type ``conflict`` and one status."""

    def __init__(self, *, status: int) -> None:
        self._status = status
        self.paths: list[str] = []

    async def request(self, *, method: str, path: str, **_kwargs: Any) -> Any:
        self.paths.append(path)
        problem = Problem.model_validate(
            {
                "type": "https://openccu-loom.dev/errors/conflict",
                "title": "refused",
                "status": self._status,
                "code": "conflict",
            }
        )
        raise http_error_from_problem(status=self._status, problem=problem, raw_body=None, method=method, url=path)


def _store(*, transport: _RefusingTransport, category: str = "light", kind: str | None = "light_dimmer") -> LoomStore:
    store = LoomStore(transport=transport)  # type: ignore[arg-type]
    store.attach_custom_data_points(
        device_address=_ADDRESS,
        cdps=[
            CustomDPSummary.model_validate(
                {
                    "name": "LEVEL@1",
                    "category": category,
                    "channel_no": 1,
                    "supported_operations": ["set_level"],
                    "kind": kind,
                    "channels": [1],
                    "capabilities": {},
                    "unique_id": "loom_test_level",
                }
            )
        ],
    )
    return store


async def _set_value(transport: _RefusingTransport) -> None:
    await _store(transport=transport).set_value(address=_ADDRESS, channel=1, parameter="LEVEL", value=0.5)


async def _invoke(transport: _RefusingTransport) -> None:
    cdp = _store(transport=transport).get_custom_data_point(address=_ADDRESS, name="LEVEL@1")
    assert cdp is not None
    await cdp.invoke(operation="set_level", params={"level": 0.5})


async def _client_set_value(transport: _RefusingTransport) -> None:
    client = DeviceClient(transport=transport, device_address=_ADDRESS)  # type: ignore[arg-type]
    await client.set_value(channel_address=f"{_ADDRESS}:1", parameter="LEVEL", value=0.5)


async def _client_put_paramset(transport: _RefusingTransport) -> None:
    client = DeviceClient(transport=transport, device_address=_ADDRESS)  # type: ignore[arg-type]
    await client.put_paramset(channel_address=f"{_ADDRESS}:1", paramset_key="VALUES", values={"LEVEL": 0.5})


_CONTROL_WRITES = [_set_value, _invoke, _client_set_value, _client_put_paramset]


@pytest.mark.parametrize("write", _CONTROL_WRITES)
async def test_an_overtaken_control_write_is_no_error(write: Callable[[_RefusingTransport], Awaitable[None]]) -> None:
    transport = _RefusingTransport(status=409)
    await write(transport)
    assert len(transport.paths) == 1


@pytest.mark.parametrize("write", _CONTROL_WRITES)
async def test_a_locked_channel_is_still_an_error(write: Callable[[_RefusingTransport], Awaitable[None]]) -> None:
    with pytest.raises(LoomConflictError) as err:
        await write(_RefusingTransport(status=423))
    assert not isinstance(err.value, LoomSupersededError)


async def test_the_operations_name_the_overtaken_write() -> None:
    transport = _RefusingTransport(status=409)
    datapoints = DataPointsOperations(transport=transport)  # type: ignore[arg-type]
    cdps = CustomDataPointsOperations(transport=transport)  # type: ignore[arg-type]
    with pytest.raises(LoomSupersededError):
        await datapoints.set_value(address=_ADDRESS, channel=1, parameter="LEVEL", value=0.5)
    with pytest.raises(LoomSupersededError):
        await datapoints.put_paramset(address=f"{_ADDRESS}:1", paramset_key="MASTER", values={"A": 1})
    with pytest.raises(LoomSupersededError):
        await cdps.invoke(address=_ADDRESS, name="LEVEL@1", operation="set_level")


_ENTRANCES = [("lock", "lock"), ("lock", None), ("cover", "cover_garage")]


@pytest.mark.parametrize(("category", "kind"), _ENTRANCES)
async def test_an_overtaken_command_to_an_entrance_is_an_error(category: str, kind: str | None) -> None:
    transport = _RefusingTransport(status=409)
    store = _store(transport=transport, category=category, kind=kind)
    client = DeviceClient(transport=transport, device_address=_ADDRESS, store=store)  # type: ignore[arg-type]
    cdp = store.get_custom_data_point(address=_ADDRESS, name="LEVEL@1")
    assert cdp is not None
    with pytest.raises(LoomSupersededError):
        await cdp.invoke(operation="set_level")
    with pytest.raises(LoomSupersededError):
        await store.set_value(address=_ADDRESS, channel=1, parameter="LEVEL", value=0.5)
    with pytest.raises(LoomSupersededError):
        await client.set_value(channel_address=f"{_ADDRESS}:1", parameter="LEVEL", value=0.5)
    with pytest.raises(LoomSupersededError):
        await client.put_paramset(channel_address=f"{_ADDRESS}:1", paramset_key="VALUES", values={"LEVEL": 0.5})
    # Another channel of the same device drives no door.
    await client.set_value(channel_address=f"{_ADDRESS}:2", parameter="LEVEL", value=0.5)


async def test_the_integration_can_show_the_overtaken_command() -> None:
    """homematicip_local turns a BaseHomematicException into the error a user sees, with its text."""
    store = _store(transport=_RefusingTransport(status=409), category="lock", kind="lock")
    cdp = store.get_custom_data_point(address=_ADDRESS, name="LEVEL@1")
    assert cdp is not None
    with pytest.raises(BaseHomematicException, match="refused"):
        await cdp.invoke(operation="lock")
