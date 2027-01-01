# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Devices that come, leave and return while the central runs, a start that is refused halfway, and the stop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from aiohomematic.central.events import DataPointsCreatedEvent, DataPointStateChangedEvent
from aiohttp import web
import pytest

from openccu_loom_client.compat.aiohomematic.central import adapter as adapter_module
from openccu_loom_client.exceptions import LoomInternalError, LoomRateLimitedError
from openccu_loom_client.store import LoomStore
from tests.helpers.mock_daemon import MockDaemon
from tests.unit import test_client_resync as resync
from tests.unit.test_client_resync import _Daemon, _device, _until, daemon  # noqa: F401 — a fixture
from tests.unit.test_compat_central_adapter import _make_config


class _Central:
    """A started central, and the unique ids it announced batch by batch."""

    def __init__(self, central: Any) -> None:
        self.central = central
        self.announced: list[set[str]] = []
        central.event_bus.subscribe(event_type=DataPointsCreatedEvent, event_key=None, handler=self._on_created)

    def _on_created(self, *, event: DataPointsCreatedEvent) -> None:
        points = [point for group in event.new_data_points.values() for point in group]
        self.announced.append({point.unique_id for point in points})
        for point in points:
            # What the entity of Home Assistant does once it is added.
            point.register()

    @property
    def store(self) -> LoomStore:
        store: LoomStore = self.central._client.store
        return store


@pytest.fixture
async def started(daemon: _Daemon) -> AsyncIterator[_Central]:  # noqa: F811
    central = _Central(await _make_config(host="127.0.0.1", port=daemon.port).create_central())
    await central.central.start()
    await _until(lambda: daemon.sockets)
    yield central
    await central.central.stop()


def _push_device(daemon: _Daemon, type_: str, address: str, **extra: Any) -> None:  # noqa: F811
    payload = {"central": "home", "device_address": address, "interface_id": "home:HmIP-RF", "model": "HmIP-PSM"}
    daemon._push(type_, f"device.{address}", {**payload, **extra})


def _unique_ids_of(central: _Central, address: str) -> set[str]:
    return {uid for batch in central.announced for uid in batch if address.lower() in uid.lower()}


@pytest.fixture(autouse=True)
def _own_unique_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the daemon name each device's data points after the device, as the real one does."""
    real = _Daemon.rest

    async def rest(self: _Daemon, request: web.Request) -> web.StreamResponse:
        if request.path.endswith("/data-points"):
            address = request.path.split("/")[4]
            points = [
                {**point, "unique_id": f"loom_{address.lower()}_1_{point['parameter'].lower()}"}
                for point in resync._DATA_POINTS
            ]
            return web.json_response(points)
        return await real(self, request)

    monkeypatch.setattr(_Daemon, "rest", rest)


@pytest.mark.parametrize("event_type", ["device.created", "device.released"])
async def test_a_device_paired_at_runtime_gets_its_entities(
    daemon: _Daemon,  # noqa: F811
    started: _Central,
    event_type: str,
) -> None:
    daemon.devices["VCU0002"] = _device("VCU0002")
    before = len(started.announced)
    _push_device(daemon, event_type, "VCU0002")
    await _until(lambda: _unique_ids_of(started, "VCU0002"))
    assert {"loom_vcu0002_1_state", "loom_vcu0002_1_level"} <= _unique_ids_of(started, "VCU0002")
    # Only the new device is announced, and once.
    assert len(started.announced) == before + 1
    assert all("vcu0002" in uid.lower() for uid in started.announced[-1])


@pytest.mark.parametrize("source", ["NEW", "CACHE"])
async def test_a_device_that_leaves_and_returns_keeps_the_objects_its_entities_hold(
    daemon: _Daemon,  # noqa: F811
    started: _Central,
    source: str,
) -> None:
    """A daemon that reads its devices afresh announces each as removed first."""
    store = started.store
    device = store.get_device(address="VCU0001")
    point = store.get_data_point(address="VCU0001", channel=1, parameter="STATE")
    assert device is not None
    assert point is not None
    batches = len(started.announced)
    pings: list[Any] = []
    started.central.event_bus.subscribe(
        event_type=DataPointStateChangedEvent, event_key=point.unique_id, handler=lambda *, event: pings.append(event)
    )

    _push_device(daemon, "device.removed", "VCU0001")
    await _until(lambda: store.get_device(address="VCU0001") is None)
    assert store.get_data_point(address="VCU0001", channel=1, parameter="STATE") is None
    _push_device(daemon, "device.created", "VCU0001", source=source)
    await _until(lambda: pings)

    assert store.get_device(address="VCU0001") is device
    assert store.get_data_point(address="VCU0001", channel=1, parameter="STATE") is point
    assert store.is_retired(address="VCU0001") is False
    # Nothing Home Assistant already has is offered to it again.
    assert len(started.announced) == batches


async def test_a_device_that_returns_with_a_walk_keeps_its_objects(daemon: _Daemon, started: _Central) -> None:  # noqa: F811
    store = started.store
    point = store.get_data_point(address="VCU0001", channel=1, parameter="STATE")
    last_seen = started.central._last_seen_data_points["VCU0001"]
    batches = len(started.announced)
    _push_device(daemon, "device.removed", "VCU0001")
    await _until(lambda: store.get_device(address="VCU0001") is None)
    started.central._stateful_data_points()
    await started.central._client._rebootstrap_once()
    assert store.get_data_point(address="VCU0001", channel=1, parameter="STATE") is point
    assert started.central._last_seen_data_points["VCU0001"] is last_seen
    assert len(started.announced) == batches


async def test_removed_devices_are_kept_up_to_the_device_cap() -> None:
    from tests.unit.test_parity_round5 import _store_with_device

    store = _store_with_device(address="VCU1")
    store._max_devices = 1
    first = store.get_device(address="VCU1")
    assert first is not None
    store._retire(device=first)
    other = _store_with_device(address="VCU2").get_device(address="VCU2")
    assert other is not None
    store._retire(device=other)
    assert not store.is_retired(address="VCU1")
    assert store.is_retired(address="VCU2")


# ---- refusals during the start ----


async def test_one_broken_device_does_not_cost_the_start_and_is_asked_again(
    daemon: _Daemon,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapter_module, "_HUB_RECONCILE_INTERVAL", 0.05)
    daemon.devices["VCU0002"] = _device("VCU0002")
    daemon.refuse_cdps["VCU0002"] = 2
    central = await _make_config(host="127.0.0.1", port=daemon.port).create_central()
    await central.start()
    try:
        assert caplog.text.count("lack their custom entities") == 1
        await _until(lambda: not central._incomplete_devices)
        assert caplog.text.count("lack their custom entities") == 1
    finally:
        await central.stop()


async def test_a_daemon_that_refuses_every_device_fails_the_start(daemon: _Daemon) -> None:  # noqa: F811
    daemon.devices["VCU0002"] = _device("VCU0002")
    daemon.refuse_cdps.update({"VCU0001": 9, "VCU0002": 9})
    central = await _make_config(host="127.0.0.1", port=daemon.port).create_central()
    with pytest.raises(LoomInternalError):
        await central.start()


async def test_a_rate_limit_is_waited_out(mock_daemon: MockDaemon) -> None:
    from openccu_loom_client import LoomClient

    limited = {"type": "https://openccu-loom.dev/errors/rate_limited", "title": "slow", "status": 429}
    mock_daemon.get("/api/v1/info", payload=resync._INFO)
    async with LoomClient(config=mock_daemon.config) as client:
        for path in ("/api/v1/devices/A/cdps", "/api/v1/devices/A/calc"):
            mock_daemon.get(path, payload=limited, status=429, headers={"Retry-After": "0"})
        mock_daemon.get("/api/v1/devices/A/cdps", payload=[])
        assert await client.custom_data_points.list_for_device(address="A") == []
        # Longer than the time budget, or a call that may not be repeated: reported at once.
        mock_daemon.get("/api/v1/devices/B/cdps", payload=limited, status=429, headers={"Retry-After": "3600"})
        with pytest.raises(LoomRateLimitedError) as refusal:
            await client.custom_data_points.list_for_device(address="B")
        assert refusal.value.retry_after_seconds == 3600
        mock_daemon.post("/api/v1/devices/firmware/refresh", payload=limited, status=429)
        with pytest.raises(LoomRateLimitedError):
            await client.devices.refresh_firmware_data()
        assert sum(request.method == "POST" for request in mock_daemon.requests) == 1


# ---- stop ----


async def test_stop_closes_everything_after_a_background_task_failed(daemon: _Daemon) -> None:  # noqa: F811
    central = await _make_config(host="127.0.0.1", port=daemon.port).create_central()
    await central.start()

    async def _fail() -> None:
        raise ValueError("unreadable")

    central._triggered_motion_task = asyncio.create_task(_fail())
    await asyncio.sleep(0)
    await central.stop()
    assert central._client.connected is False
    assert not [task for task in asyncio.all_tasks() if task.get_name().startswith(("openccu-loom", "loom-"))]


async def test_an_unreadable_detector_answer_is_no_error() -> None:
    from types import SimpleNamespace

    from openccu_loom_client import LoomClient

    async def _invalid() -> Any:
        raise ValueError("does not validate")

    applied: list[Any] = []
    fake = SimpleNamespace(
        alarm=SimpleNamespace(list_triggered_motion=_invalid), _store=SimpleNamespace(apply_triggered_motion=applied)
    )
    await LoomClient.refresh_triggered_motion(fake)  # type: ignore[arg-type]
    assert applied == []


# ---- cost ----


async def test_reading_one_device_costs_what_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model of a large CCU is walked device by device; no step may visit the whole store."""
    from tests.unit.test_parity_round5 import _store_with_device

    class _NoScan(dict[Any, Any]):
        def __iter__(self) -> Any:
            raise AssertionError("the whole store was scanned")

        items = keys = values = __iter__  # type: ignore[assignment]

    store = _store_with_device(address="VCU1")
    monkeypatch.setattr(store, "_channels", _NoScan(store._channels))
    monkeypatch.setattr(store, "_data_points", _NoScan(store._data_points))
    device = store.get_device(address="VCU1")
    assert device is not None
    for channel in device.channels:
        store.attach_channel_data_points(device_address="VCU1", channel_number=channel.number, data_points=[])
        assert list(channel.data_points) == []


async def test_a_cancelled_reader_of_the_stream_leaves_no_task() -> None:
    from openccu_loom_client import BearerAuth, LoomConfig
    from openccu_loom_client.transport.ws import WsTransport

    transport = WsTransport(config=LoomConfig(host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="tok-123456")))
    before = asyncio.all_tasks()

    async def _read() -> None:
        async for _ in transport.events():
            pass

    reader = asyncio.create_task(_read())
    await asyncio.sleep(0.01)
    reader.cancel()
    await asyncio.gather(reader, return_exceptions=True)
    assert asyncio.all_tasks() == before


async def test_the_stop_ends_a_resync_that_is_reading_the_inbox() -> None:
    from types import SimpleNamespace

    from openccu_loom_client.compat.aiohomematic.central.held_devices import HeldDeviceAnnouncer

    announcer = HeldDeviceAnnouncer(client=SimpleNamespace(), ha_bus=SimpleNamespace())  # type: ignore[arg-type]
    reading = asyncio.Event()

    async def _never() -> Any:
        reading.set()
        await asyncio.Event().wait()

    announcer.held_addresses = _never  # type: ignore[method-assign]
    announcer._resync_delay_seconds = 0
    announcer._schedule_resync()
    await asyncio.wait_for(reading.wait(), 1)
    await announcer.aclose()
    assert not [task for task in asyncio.all_tasks() if task.get_name() == "loom-held-devices-resync"]
