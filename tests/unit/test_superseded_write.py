# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""A control write a newer one overtook (409) is no failure; a locked channel (423) still is."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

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


def _store(*, transport: _RefusingTransport) -> LoomStore:
    store = LoomStore(transport=transport)  # type: ignore[arg-type]
    store.attach_custom_data_points(
        device_address=_ADDRESS,
        cdps=[
            CustomDPSummary.model_validate(
                {
                    "name": "LEVEL@1",
                    "category": "light",
                    "channel_no": 1,
                    "supported_operations": ["set_level"],
                    "kind": "light_dimmer",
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
