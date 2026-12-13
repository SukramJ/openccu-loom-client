# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
The per-device "last seen" data point and its announcement.

The value is the device's ``availability.LastRefreshed``; a ``device.refreshed``
push advances it in the store and the refresh bridge announces the data point,
so an entity re-reading on the announcement sees the new time.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from aiohomematic.async_support import Looper
from aiohomematic.central.events import DataPointStateChangedEvent, EventBus as AioEventBus

from openccu_loom_client.bridge import bind_ws_events_to_store
from openccu_loom_client.compat.aiohomematic.central.refresh import install_refresh_bridge
from openccu_loom_client.compat.aiohomematic.model.last_seen import LAST_SEEN_NAME_KEY, LoomDpLastSeen
from openccu_loom_client.events import DeviceRefreshedEvent, EventBus
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.enums import DataPointCategory
from openccu_loom_client.wire.rest import DeviceDetail, WsEnvelopeKind as Kind
from openccu_loom_client.wire.ws import DeviceRefreshedPayload

_ADDRESS = "VCU9"
_SEEN = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
_LATER = datetime(2026, 12, 13, 8, 5, tzinfo=UTC)


def _store(*, availability: dict[str, Any], available: bool = True) -> LoomStore:
    store = LoomStore()
    store.set_serial(serial="3014F711A0001234")
    store.attach_device_detail(
        detail=DeviceDetail.model_validate(
            {
                "address": _ADDRESS,
                "interface": "HmIP-RF",
                "interface_id": "HmIP-RF",
                "model": "HmIP-PSM",
                "name": "Steckdose",
                "available": available,
                "channels_count": 1,
                "updatable": False,
                "update_available": False,
                "master_pushes_config_pending": False,
                "has_sub_devices": False,
                "firmware": {"Current": "1.2.3"},
                "availability": availability,
                "channels": [],
            }
        )
    )
    return store


def _data_point(store: LoomStore) -> LoomDpLastSeen:
    device = store.get_device(address=_ADDRESS)
    assert device is not None
    return LoomDpLastSeen(device=device, store=store)


def _refreshed(*, address: str = _ADDRESS, at: datetime = _LATER) -> DeviceRefreshedEvent:
    return DeviceRefreshedEvent(
        seq=1,
        kind=Kind.change,
        ts="2026-12-13T08:05:00Z",
        payload=DeviceRefreshedPayload(central="home", interface_id="HmIP-RF", device_address=address, refreshed_at=at),
    )


class TestLastSeenDataPoint:
    """The data point reads the device's observation time and the daemon's name."""

    def test_identity_and_value(self) -> None:
        store = _store(availability={"LastRefreshed": _SEEN.isoformat()})
        dp = _data_point(store)
        assert dp.unique_id == "loom_vcu9_last_seen"
        assert dp.category == DataPointCategory.Sensor
        assert dp.value == _SEEN
        assert dp.available is True

    def test_zero_time_is_no_value(self) -> None:
        store = _store(availability={"LastRefreshed": "0001-01-01T00:00:00Z"})
        assert _data_point(store).value is None

    def test_unreachable_device_makes_it_unavailable(self) -> None:
        store = _store(availability={"LastRefreshed": _SEEN.isoformat()}, available=False)
        assert _data_point(store).available is False

    def test_name_comes_from_the_daemon_catalogue(self) -> None:
        store = _store(availability={})
        dp = _data_point(store)
        assert dp.name is None
        store.set_entity_names(entries={LAST_SEEN_NAME_KEY: "Zuletzt gesehen"})
        assert dp.name == "Zuletzt gesehen"

    def test_registration(self) -> None:
        dp = _data_point(_store(availability={}))
        assert dp.is_registered is False
        dp.register()
        assert dp.is_registered is True
        dp.unregister()
        assert dp.is_registered is False


class TestRefreshedPushReachesTheEntity:
    """A ``device.refreshed`` push is announced after the store holds the new time."""

    async def _run(self, *, store: LoomStore, event: DeviceRefreshedEvent) -> list[tuple[str, datetime | None]]:
        dp = _data_point(store)
        bus = EventBus()
        # Production order: the client's wire group is registered before the
        # adapter's refresh group, and the bus fans out in registration order.
        bind_ws_events_to_store(bus=bus, store=store, group=bus.create_subscription_group(name="wire"))
        looper = Looper()
        ha_bus = AioEventBus(task_scheduler=looper)
        install_refresh_bridge(
            group=bus.create_subscription_group(name="refresh"), store=store, ha_bus=ha_bus, central_name="home"
        )
        seen: list[tuple[str, datetime | None]] = []
        ha_bus.create_subscription_group(name="entity").subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=None,
            handler=lambda *, event: seen.append((event.unique_id, dp.value)),
        )
        await bus.publish(event=event)
        await looper.block_till_done()
        return seen

    async def test_entity_reads_the_new_time(self) -> None:
        store = _store(availability={"LastRefreshed": _SEEN.isoformat()})
        assert await self._run(store=store, event=_refreshed()) == [("loom_vcu9_last_seen", _LATER)]

    async def test_unknown_device_is_not_announced(self) -> None:
        store = _store(availability={"LastRefreshed": _SEEN.isoformat()})
        assert await self._run(store=store, event=_refreshed(address="OTHER")) == []
