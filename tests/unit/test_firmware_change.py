# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
A device's firmware record change reaches its Home Assistant update entity.

The entity subscribes to ``DataPointStateChangedEvent`` keyed by the update
data point's unique id. Two paths change the record in the store: the
daemon's ``device.firmware_changed`` broadcast (re-read through the refresh
bridge) and the entity's own ``refresh_firmware_data``. Each path announces a
change, and a re-read that changes nothing announces nothing.
"""

from __future__ import annotations

from typing import Any

from aiohomematic.async_support import Looper
from aiohomematic.central.events import DataPointStateChangedEvent, EventBus as AioEventBus

from openccu_loom_client.compat.aiohomematic.central.refresh import install_refresh_bridge
from openccu_loom_client.compat.aiohomematic.model.update import make_update_data_point
from openccu_loom_client.events import DeviceFirmwareChangedEvent, EventBus
from openccu_loom_client.events.types import event_from_envelope
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.rest import DeviceDetail, WsEnvelopeKind as Kind
from openccu_loom_client.wire.ws import DeviceFirmwareChangedPayload, WsEnvelope

_ADDRESS = "VCU9"
_UP_TO_DATE = {"Current": "1.2.3", "Available": "1.2.3", "Updatable": True, "UpdateState": "UP_TO_DATE"}
_OFFERED = {"Current": "1.2.3", "Available": "1.4.0", "Updatable": True, "UpdateState": "READY_FOR_UPDATE"}
_INSTALLED = {"Current": "1.4.0", "Available": "1.4.0", "Updatable": True, "UpdateState": "UP_TO_DATE"}


def _detail(*, firmware: dict[str, Any], update_status: str) -> DeviceDetail:
    return DeviceDetail.model_validate(
        {
            "address": _ADDRESS,
            "interface": "HmIP-RF",
            "interface_id": "HmIP-RF",
            "model": "HmIP-PSM",
            "name": "Steckdose",
            "available": True,
            "channels_count": 1,
            "updatable": True,
            "update_available": update_status == "update_available",
            "update_status": update_status,
            "master_pushes_config_pending": False,
            "has_sub_devices": False,
            "firmware": firmware,
            "availability": {},
            "channels": [],
        }
    )


class _FakeDevices:
    """Stand-in for the devices façade: answers ``get_device_detail`` with the next queued detail."""

    def __init__(self) -> None:
        self.next: DeviceDetail | None = None

    async def get_device_detail(self, *, address: str) -> DeviceDetail:
        assert address == _ADDRESS
        assert self.next is not None
        return self.next


def _store_with_daemon() -> tuple[LoomStore, _FakeDevices]:
    """Return a store holding the device up to date, wired to a fake daemon for re-reads."""
    store = LoomStore()
    store.set_serial(serial="3014F711A0001234")
    store.attach_device_detail(detail=_detail(firmware=_UP_TO_DATE, update_status="up_to_date"))
    fake = _FakeDevices()
    store._transport = object()  # type: ignore[assignment]  # refresh_device only checks it is bound
    store.__dict__["_ops_devices"] = fake  # the cached façade property
    return store, fake


def _ha_bus() -> tuple[Looper, AioEventBus, list[str]]:
    looper = Looper()
    ha_bus = AioEventBus(task_scheduler=looper)
    seen: list[str] = []
    group = ha_bus.create_subscription_group(name="entity")
    group.subscribe(
        event_type=DataPointStateChangedEvent,
        event_key=None,
        handler=lambda *, event: seen.append(event.unique_id),
    )
    return looper, ha_bus, seen


def _firmware_event() -> DeviceFirmwareChangedEvent:
    return DeviceFirmwareChangedEvent(
        seq=1,
        kind=Kind.change,
        ts="2026-12-10T08:00:00Z",
        payload=DeviceFirmwareChangedPayload.model_validate(
            {
                "central": "home",
                "interface_id": "HmIP-RF",
                "device_address": _ADDRESS,
                "previous": _UP_TO_DATE,
                "current": _OFFERED,
            }
        ),
    )


class TestStoreReportsFirmwareChange:
    """``attach_device_detail`` and ``refresh_device`` say whether the firmware record moved."""

    def test_same_record_is_no_change(self) -> None:
        store, _ = _store_with_daemon()
        assert store.attach_device_detail(detail=_detail(firmware=_UP_TO_DATE, update_status="up_to_date")) is False

    def test_offered_version_and_state_alone_are_a_change(self) -> None:
        store, _ = _store_with_daemon()
        assert store.attach_device_detail(detail=_detail(firmware=_OFFERED, update_status="update_available")) is True

    def test_update_status_alone_is_a_change(self) -> None:
        store, _ = _store_with_daemon()
        assert store.attach_device_detail(detail=_detail(firmware=_UP_TO_DATE, update_status="installing")) is True

    async def test_refresh_device_returns_the_change(self) -> None:
        store, fake = _store_with_daemon()
        fake.next = _detail(firmware=_INSTALLED, update_status="up_to_date")
        assert await store.refresh_device(address=_ADDRESS) is True
        assert store.get_device(address=_ADDRESS).firmware == "1.4.0"  # type: ignore[union-attr]
        assert await store.refresh_device(address=_ADDRESS) is False


class TestFirmwareEventReachesUpdateEntity:
    """The daemon's broadcast re-reads the device and announces its update data point."""

    def test_envelope_lands_typed(self) -> None:
        env = WsEnvelope.model_validate(
            {
                "seq": 1,
                "type": "device.firmware_changed",
                "topic": f"device.{_ADDRESS}.lifecycle",
                "kind": "change",
                "ts": "2026-12-10T08:00:00Z",
                "payload": _firmware_event().payload.model_dump(mode="json"),
            }
        )
        ev = event_from_envelope(envelope=env)
        assert isinstance(ev, DeviceFirmwareChangedEvent)
        assert ev.payload.current.Available == "1.4.0"
        assert ev.event_key == "home"

    async def test_changed_record_is_announced(self) -> None:
        store, fake = _store_with_daemon()
        fake.next = _detail(firmware=_OFFERED, update_status="update_available")
        bus = EventBus()
        looper, ha_bus, seen = _ha_bus()
        install_refresh_bridge(
            group=bus.create_subscription_group(name="t"), store=store, ha_bus=ha_bus, central_name="home"
        )
        await bus.publish(event=_firmware_event())
        await looper.block_till_done()
        assert seen == ["loom_vcu9_update"]
        device = store.get_device(address=_ADDRESS)
        assert device is not None
        assert device.update_status == "update_available"

    async def test_record_already_held_is_not_announced(self) -> None:
        store, fake = _store_with_daemon()
        fake.next = _detail(firmware=_UP_TO_DATE, update_status="up_to_date")
        bus = EventBus()
        looper, ha_bus, seen = _ha_bus()
        install_refresh_bridge(
            group=bus.create_subscription_group(name="t"), store=store, ha_bus=ha_bus, central_name="home"
        )
        await bus.publish(event=_firmware_event())
        await looper.block_till_done()
        assert seen == []


class TestRefreshFirmwareDataAnnouncesChange:
    """``DpUpdate.refresh_firmware_data`` announces a changed record, as aiohomematic's refresh does."""

    async def test_changed_record_is_announced(self) -> None:
        store, fake = _store_with_daemon()
        looper, ha_bus, seen = _ha_bus()
        dp = make_update_data_point(device=store.get_device(address=_ADDRESS), store=store, ha_bus=ha_bus)
        fake.next = _detail(firmware=_INSTALLED, update_status="up_to_date")
        await dp.refresh_firmware_data()
        await looper.block_till_done()
        assert seen == [dp.unique_id]
        assert dp.firmware == "1.4.0"

    async def test_unchanged_record_is_not_announced(self) -> None:
        store, fake = _store_with_daemon()
        looper, ha_bus, seen = _ha_bus()
        dp = make_update_data_point(device=store.get_device(address=_ADDRESS), store=store, ha_bus=ha_bus)
        fake.next = _detail(firmware=_UP_TO_DATE, update_status="up_to_date")
        await dp.refresh_firmware_data()
        await looper.block_till_done()
        assert seen == []
