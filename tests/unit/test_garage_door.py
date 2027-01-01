# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Garage door: position, position commands and the combined door mode select."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from aiohomematic.async_support import Looper
from aiohomematic.central.events import DataPointStateChangedEvent, EventBus as AioEventBus
import pytest

from openccu_loom_client.compat.aiohomematic.central.refresh import install_refresh_bridge
from openccu_loom_client.compat.aiohomematic.model import combined as combined_module
from openccu_loom_client.compat.aiohomematic.model.combined import CombinedGarageDoorModeDp
from openccu_loom_client.compat.aiohomematic.model.custom import CustomDpGarage
from openccu_loom_client.events import DataPointValueChangedEvent, DeviceAvailabilityChangedEvent, EventBus
from openccu_loom_client.exceptions import LoomSupersededError
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.enums import DataPointCategory
from openccu_loom_client.wire.rest import CalculatedDPSummary, WsEnvelopeKind as Kind
from openccu_loom_client.wire.ws import DataPointValueChangedPayload, DeviceAvailabilityChangedPayload
from tests.unit.test_parity_round5 import _adapter_for, _cdp_summary, _channel, _dp_summary, _store_with_device

_DOOR_STATES = ["CLOSED", "OPEN", "VENTILATION_POSITION", "POSITION_UNKNOWN"]
_UNIQUE_ID = "loom_combined_vcu1_1_door_mode"


def _garage_store(*, door_state: int | None = 0, state: dict[str, Any] | None = None) -> LoomStore:
    store = _store_with_device(
        address="VCU1",
        model="HmIP-MOD-HO",
        name="Garage",
        channels=[_channel(address="VCU1", number=1, name="Garage:1")],
    )
    _set_door_state(store, door_state=door_state)
    store.attach_custom_data_points(
        device_address="VCU1",
        cdps=[_cdp_summary(name="DOOR_STATE@1", category="cover", kind="cover_garage", channel_no=1, state=state)],
    )
    return store


def _set_door_state(store: LoomStore, *, door_state: int | None) -> None:
    store.attach_channel_data_points(
        device_address="VCU1",
        channel_number=1,
        data_points=[
            _dp_summary(
                parameter="DOOR_STATE",
                type="ENUM",
                value=door_state,
                value_list=_DOOR_STATES,
                observed=door_state is not None,
            )
        ],
    )


def _door_state_push(*, value: int) -> DataPointValueChangedEvent:
    return DataPointValueChangedEvent(
        seq=1,
        kind=Kind.change,
        ts="2026-12-30T08:00:00Z",
        payload=DataPointValueChangedPayload.model_validate(
            {
                "central": "home",
                "device_address": "VCU1",
                "channel": 1,
                "parameter": "DOOR_STATE",
                "paramset_key": "VALUES",
                "value": value,
                "modified_at": "2026-12-30T08:00:00Z",
                "unique_id": "loom_vcu1_1_door_state",
                "available": True,
            }
        ),
    )


def _garage(store: LoomStore) -> CustomDpGarage:
    cdp = store.get_custom_data_point(address="VCU1", name="DOOR_STATE@1")
    assert isinstance(cdp, CustomDpGarage)
    return cdp


def _record_operations(store: LoomStore, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []

    async def invoke(*, operation: str, params: Any = None, **_kwargs: Any) -> None:
        calls.append((operation, params))

    monkeypatch.setattr(store, "invoke_custom_data_point", invoke)
    return calls


async def _door_mode(store: LoomStore) -> tuple[Any, CombinedGarageDoorModeDp]:
    adapter = _adapter_for(store)
    await adapter._bootstrap_combined_data_points()
    (door_mode,) = list(adapter._extra_data_points)
    assert isinstance(door_mode, CombinedGarageDoorModeDp)
    return adapter, door_mode


class TestGaragePosition:
    """A garage reports and takes the positions aiohomematic's CustomDpGarage does."""

    @pytest.mark.parametrize(
        ("door_state", "wire", "expected"),
        [("CLOSED", 0, 0), ("VENTILATION_POSITION", 50, 10), ("OPEN", 100, 100)],
    )
    def test_position(self, door_state: str, wire: int, expected: int) -> None:
        store = _garage_store(state={"state": "open", "current_position": wire, "door_state": door_state})
        assert _garage(store).current_position == expected
        assert _garage(store).current_channel_position == expected

    @pytest.mark.parametrize(
        ("position", "operation"),
        [
            (0, "close"),
            (10, "close"),
            (11, "ventilate"),
            (50, "ventilate"),
            (51, "open"),
            (100, "open"),
        ],
    )
    async def test_set_position_uses_the_operations_of_the_daemon(
        self, position: int, operation: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The daemon offers a garage no ``set_position``; it answers one with "Unknown operation"."""
        store = _garage_store()
        calls = _record_operations(store, monkeypatch)
        await _garage(store).set_position(position=position)
        assert calls == [(operation, None)]

    async def test_set_position_without_a_position_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _garage_store()
        calls = _record_operations(store, monkeypatch)
        await _garage(store).set_position(tilt_position=30)
        assert calls == []


class TestGarageDoorMode:
    """The door mode is the select aiohomematic builds as CombinedDpGarageDoorMode."""

    async def test_identity_and_options(self) -> None:
        _adapter, door_mode = await _door_mode(_garage_store())
        assert door_mode.unique_id == _UNIQUE_ID
        assert door_mode.category == DataPointCategory.Select
        assert door_mode.translation_key == "door_mode"
        assert door_mode.values == ("CLOSED", "OPEN", "VENTILATION_POSITION")

    @pytest.mark.parametrize(
        ("door_state", "expected", "valid"),
        [
            (0, "CLOSED", True),
            (1, "OPEN", True),
            (2, "VENTILATION_POSITION", True),
            (3, None, True),
            (None, None, False),
        ],
    )
    async def test_value(self, door_state: int | None, expected: str | None, valid: bool) -> None:
        _adapter, door_mode = await _door_mode(_garage_store(door_state=door_state))
        assert door_mode.value == expected
        assert door_mode.is_valid is valid

    @pytest.mark.parametrize(
        ("mode", "operation"), [("CLOSED", "close"), ("OPEN", "open"), ("VENTILATION_POSITION", "ventilate")]
    )
    async def test_select_moves_the_door_and_is_kept_while_it_travels(
        self, mode: str, operation: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _garage_store()
        calls = _record_operations(store, monkeypatch)
        _adapter, door_mode = await _door_mode(store)
        await door_mode.send_value(value=mode)
        assert calls == [(operation, None)]
        _set_door_state(store, door_state=3)
        assert door_mode.value == mode

    async def test_the_commanded_mode_ends_when_the_door_arrives(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Moved by a remote afterwards and stopped half-way, the door is in no known mode."""
        store = _garage_store(door_state=1)
        _record_operations(store, monkeypatch)
        _adapter, door_mode = await _door_mode(store)
        bus, _looper, _seen = await TestGarageDoorModeRefresh()._bridge(store)
        await door_mode.send_value(value="CLOSED")
        for door_state, expected in ((3, "CLOSED"), (0, "CLOSED"), (1, "OPEN"), (3, None)):
            _set_door_state(store, door_state=door_state)
            await bus.publish(event=_door_state_push(value=door_state))
            assert door_mode.value == expected

    async def test_a_door_stopped_on_its_way_is_in_no_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An obstacle or the wall button stops it; it then reports POSITION_UNKNOWN for good."""
        monkeypatch.setattr(combined_module, "_TRAVEL_LIMIT_SECONDS", 0.05)
        store = _garage_store(door_state=3)
        _record_operations(store, monkeypatch)
        adapter, door_mode = await _door_mode(store)
        seen: list[Any] = []
        adapter.event_bus.create_subscription_group(name="entity").subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=_UNIQUE_ID,
            handler=lambda *, event: seen.append(event.new_value),
        )
        await door_mode.send_value(value="CLOSED")
        assert door_mode.value == "CLOSED"
        await asyncio.sleep(0.1)
        await adapter._looper.block_till_done()
        assert door_mode.value is None
        assert seen == ["CLOSED", None]

    async def test_a_stop_of_the_central_ends_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _garage_store(door_state=3)
        _record_operations(store, monkeypatch)
        _adapter, door_mode = await _door_mode(store)
        await door_mode.send_value(value="CLOSED")
        assert door_mode._travel_timer is not None
        door_mode.stop_waiting()
        assert door_mode._travel_timer is None

    async def test_unknown_mode_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _garage_store()
        calls = _record_operations(store, monkeypatch)
        _adapter, door_mode = await _door_mode(store)
        with pytest.raises(ValueError, match="POSITION_UNKNOWN"):
            await door_mode.send_value(value="POSITION_UNKNOWN")
        assert calls == []

    async def test_cover_commands_set_and_stop_clears_the_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _garage_store(door_state=3)
        _record_operations(store, monkeypatch)
        adapter, door_mode = await _door_mode(store)
        seen: list[str] = []
        group = adapter.event_bus.create_subscription_group(name="entity")
        group.subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=_UNIQUE_ID,
            handler=lambda *, event: seen.append(event.unique_id),
        )
        await _garage(store).set_position(position=100)
        assert door_mode.value == "OPEN"
        await _garage(store).stop()
        assert door_mode.value is None
        await adapter._looper.block_till_done()
        assert seen == [_UNIQUE_ID, _UNIQUE_ID]

    async def test_an_overtaken_command_does_not_change_the_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The daemon answered 409 because a newer command went out: the caller learns it, that one's mode stands."""
        store = _garage_store(door_state=None)
        _record_operations(store, monkeypatch)
        _adapter, door_mode = await _door_mode(store)
        await _garage(store).close()
        assert door_mode.value == "CLOSED"

        async def overtaken(**_kwargs: Any) -> None:
            raise LoomSupersededError(status=409)

        monkeypatch.setattr(store, "invoke_custom_data_point", overtaken)
        with pytest.raises(LoomSupersededError):
            await _garage(store).open()
        assert door_mode.value == "CLOSED"

    async def test_second_pass_keeps_the_instance(self) -> None:
        store = _garage_store()
        adapter, door_mode = await _door_mode(store)
        await adapter._bootstrap_combined_data_points()
        assert list(adapter._extra_data_points) == [door_mode]
        assert _garage(store).door_mode is door_mode

    async def test_without_a_door_state_nothing_is_built(self) -> None:
        store = _store_with_device(address="VCU1", channels=[_channel(address="VCU1", number=1, name="Garage:1")])
        store.attach_custom_data_points(
            device_address="VCU1",
            cdps=[_cdp_summary(name="DOOR_STATE@1", category="cover", kind="cover_garage", channel_no=1)],
        )
        adapter = _adapter_for(store)
        await adapter._bootstrap_combined_data_points()
        assert list(adapter._extra_data_points) == []

    async def test_replaces_the_calculated_sensor_and_takes_its_label(self) -> None:
        """The daemon lists DOOR_MODE without a value; the select replaces that record."""
        store = _garage_store()
        adapter = _adapter_for(store)
        calculated = CalculatedDPSummary.model_validate(
            {
                "name": "DOOR_MODE",
                "category": "select",
                "value": None,
                "observed": False,
                "available": True,
                "translated_name": "Tormodus",
                "unique_id": "loom_calculated_vcu1_1_door_mode",
            }
        )

        async def list_for_device(*, address: str) -> list[Any]:
            del address
            return []

        async def list_calculated_data_points(*, address: str, channel: int) -> list[CalculatedDPSummary]:
            del address, channel
            return [calculated]

        adapter._client.custom_data_points = SimpleNamespace(list_for_device=list_for_device)
        adapter._client.devices = SimpleNamespace(list_calculated_data_points=list_calculated_data_points)
        await adapter._bootstrap_custom_data_points()
        await adapter._bootstrap_combined_data_points()
        assert store.get_data_point(address="VCU1", channel=1, parameter="DOOR_MODE") is None
        (door_mode,) = list(adapter._extra_data_points)
        assert door_mode.summary.translated_name == "Tormodus"


class TestGarageDoorModeRefresh:
    """The select has no push of its own, so the bridge pings it for its source."""

    async def _bridge(self, store: LoomStore) -> tuple[EventBus, Looper, list[str]]:
        looper = Looper()
        ha_bus = AioEventBus(task_scheduler=looper)
        seen: list[str] = []
        ha_bus.create_subscription_group(name="entity").subscribe(
            event_type=DataPointStateChangedEvent,
            event_key=None,
            handler=lambda *, event: seen.append(event.unique_id),
        )
        bus = EventBus()
        install_refresh_bridge(
            group=bus.create_subscription_group(name="t"),
            store=store,
            ha_bus=ha_bus,
            central_name="home",
            layered_data_points=lambda address: [
                cdp.door_mode
                for cdp in store.custom_data_points_of(address=address)
                if isinstance(cdp, CustomDpGarage) and cdp.door_mode is not None
            ],
        )
        return bus, looper, seen

    async def test_door_state_push(self) -> None:
        store = _garage_store()
        await _door_mode(store)
        bus, looper, seen = await self._bridge(store)
        await bus.publish(
            event=DataPointValueChangedEvent(
                seq=1,
                kind=Kind.change,
                ts="2026-12-30T08:00:00Z",
                payload=DataPointValueChangedPayload.model_validate(
                    {
                        "central": "home",
                        "device_address": "VCU1",
                        "channel": 1,
                        "parameter": "DOOR_STATE",
                        "paramset_key": "VALUES",
                        "value": 2,
                        "modified_at": "2026-12-30T08:00:00Z",
                        "unique_id": "loom_vcu1_1_door_state",
                        "available": True,
                    }
                ),
            )
        )
        await looper.block_till_done()
        assert _UNIQUE_ID in seen

    async def test_availability_push(self) -> None:
        store = _garage_store()
        await _door_mode(store)
        bus, looper, seen = await self._bridge(store)
        await bus.publish(
            event=DeviceAvailabilityChangedEvent(
                seq=1,
                kind=Kind.change,
                ts="2026-12-30T08:00:00Z",
                payload=DeviceAvailabilityChangedPayload.model_validate(
                    {
                        "central": "home",
                        "interface_id": "home:HmIP-RF",
                        "device_address": "VCU1",
                        "available": False,
                    }
                ),
            )
        )
        await looper.block_till_done()
        assert _UNIQUE_ID in seen
