# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""A REST answer older than a live push does not undo it, and another central's events stay out."""

from __future__ import annotations

from typing import Any

import pytest

from openccu_loom_client import store as store_module
from openccu_loom_client.bridge import bind_ws_events_to_store
from openccu_loom_client.events import EventBus, SysvarChangedEvent
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.rest import (
    AlarmPanelEntity,
    AlarmZoneStatus,
    ChannelSummary,
    CustomDPSummary,
    DataPointSummary,
    DeviceDetail,
    ProgramSummary,
    Snapshot,
    SysvarSummary,
    WsEnvelopeKind as Kind,
)
from openccu_loom_client.wire.ws import (
    AlarmPanelChangedPayload,
    AlarmStateChangedPayload,
    CustomDataPointStateChangedPayload,
    DataPointValueChangedPayload,
    DeviceAvailabilityChangedPayload,
    DeviceRemovedPayload,
    ProgramChangedPayload,
    SysvarChangedPayload,
)

_NOW = "2026-12-31T08:00:00Z"
_ADDRESS = "VCU0001"


def _device(**overrides: Any) -> dict[str, Any]:
    return {
        "address": _ADDRESS,
        "interface": "HmIP-RF",
        "interface_id": "ccu1:HmIP-RF",
        "model": "HmIP-DLD",
        "name": "Door",
        "available": True,
        "channels_count": 1,
        "updatable": False,
        "update_available": False,
        "master_pushes_config_pending": False,
        "has_sub_devices": False,
        "firmware": {},
        "availability": {"IsReachable": True},
        **overrides,
    }


def _detail(**overrides: Any) -> DeviceDetail:
    channel = ChannelSummary.model_validate(
        {"address": f"{_ADDRESS}:1", "number": 1, "paramset_key": "VALUES", "data_points_count": 1}
    )
    return DeviceDetail.model_validate({**_device(**overrides), "channels": [channel.model_dump()]})


def _dp(value: Any) -> DataPointSummary:
    return DataPointSummary.model_validate(
        {
            "parameter": "LOCK_STATE",
            "unique_id": "loom_vcu0001_1_lock_state",
            "type": "ENUM",
            "value": value,
            "observed": True,
            "operations": {"read": True, "write": False, "event": True},
        }
    )


def _value_push(value: Any) -> DataPointValueChangedPayload:
    return DataPointValueChangedPayload.model_validate(
        {
            "central": "ccu1",
            "device_address": _ADDRESS,
            "channel": 1,
            "parameter": "LOCK_STATE",
            "paramset_key": "VALUES",
            "value": value,
            "modified_at": _NOW,
            "unique_id": "loom_vcu0001_1_lock_state",
            "available": True,
        }
    )


def _cdp(*, locked: bool) -> CustomDPSummary:
    return CustomDPSummary.model_validate(
        {
            "name": "LOCK_STATE",
            "category": "lock",
            "kind": "lock",
            "channel_no": 1,
            "supported_operations": ["lock"],
            "unique_id": "loom_vcu0001_1",
            "state": {"is_locked": locked},
        }
    )


def _cdp_push(*, locked: bool) -> CustomDataPointStateChangedPayload:
    return CustomDataPointStateChangedPayload.model_validate(
        {
            "central": "ccu1",
            "device_address": _ADDRESS,
            "name": "LOCK_STATE",
            "unique_id": "loom_vcu0001_1",
            "category": "lock",
            "channel": 1,
            "state": {"is_locked": locked},
        }
    )


def _panel(uid: str = "p1", state: str = "disarmed", modes: list[str] | None = None) -> AlarmPanelEntity:
    return AlarmPanelEntity.model_validate(
        {
            "unique_id": uid,
            "zone_id": f"zone-{uid}",
            "name": uid,
            "category": "alarm_control_panel",
            "state": state,
            "supported_modes": modes,
            "available": True,
            "code_arm_required": False,
            "code_disarm_required": False,
        }
    )


def _panel_push(uid: str = "p1", state: str = "triggered", *, removed: bool = False) -> AlarmPanelChangedPayload:
    return AlarmPanelChangedPayload.model_validate(
        {
            "unique_id": uid,
            "zone_id": f"zone-{uid}",
            "name": uid,
            "state": state,
            "available": True,
            "code_arm_required": False,
            "code_disarm_required": False,
            "removed": removed,
        }
    )


def _sysvar(value: Any, *, central: str = "ccu1") -> SysvarSummary:
    return SysvarSummary.model_validate(
        {
            "name": "Presence",
            "value": value,
            "value_type": "LOGIC",
            "observed": True,
            "central": central,
            "unique_id": f"loom_{central}_presence",
        }
    )


def _sysvar_push(value: Any, *, central: str = "ccu1") -> SysvarChangedPayload:
    return SysvarChangedPayload.model_validate(
        {"central": central, "name": "Presence", "value": value, "unique_id": f"loom_{central}_presence"}
    )


def _program(*, active: bool) -> ProgramSummary:
    return ProgramSummary.model_validate(
        {
            "id": "17",
            "name": "Night",
            "active": active,
            "execute_available": active,
            "central": "ccu1",
            "unique_id": "loom_ccu1_17",
            "internal": False,
            "visible": True,
        }
    )


def _snapshot(*devices: dict[str, Any], **overrides: Any) -> Snapshot:
    return Snapshot.model_validate({"generated_at": _NOW, "devices": list(devices), **overrides})


@pytest.fixture
def store() -> LoomStore:
    result = LoomStore()
    result.set_central_id(central_id="ccu1")
    result.load_snapshot(snapshot=_snapshot(_device()))
    result.attach_device_detail(detail=_detail())
    result.attach_channel_data_points(device_address=_ADDRESS, channel_number=1, data_points=[_dp("LOCKED")])
    result.attach_custom_data_points(device_address=_ADDRESS, cdps=[_cdp(locked=True)])
    result.attach_alarm_panels(panels=[_panel()])
    result.attach_hub_catalogue(sysvars=[_sysvar(False)], programs=[_program(active=True)])
    return result


def test_a_pushed_alarm_survives_an_older_panel_list(store: LoomStore) -> None:
    with store.guard_live_updates():
        store.apply_alarm_panel_changed(payload=_panel_push(state="triggered"))
        store.attach_alarm_panels(panels=[_panel(state="disarmed", modes=["full"])])
    panel = store.get_alarm_panel(unique_id="p1")
    assert panel is not None
    assert panel.state == "triggered"
    assert panel.supported_modes == ("full",)


def test_panels_created_and_removed_during_the_walk(store: LoomStore) -> None:
    with store.guard_live_updates():
        store.apply_alarm_panel_changed(payload=_panel_push("p1", removed=True))
        store.apply_alarm_panel_changed(payload=_panel_push("p2", "armed_away"))
        store.attach_alarm_panels(panels=[_panel("p1")])
    assert [p.unique_id for p in store.alarm_panels] == ["p2"]
    # The next walk, without a push about them, is taken as it is.
    store.attach_alarm_panels(panels=[_panel("p1")])
    assert [p.unique_id for p in store.alarm_panels] == ["p1"]


def test_pushed_zone_detail_survives_an_older_status(store: LoomStore) -> None:
    status = AlarmZoneStatus.model_validate(
        {
            "id": "zone-p1",
            "name": "p1",
            "state": "arming",
            "walktest_active": False,
            "mode": "full",
            "countdown": {"kind": "exit", "remaining_s": 20, "total_s": 30},
        }
    )
    push = AlarmStateChangedPayload.model_validate(
        {"zone_id": "zone-p1", "zone_name": "p1", "old_state": "arming", "new_state": "disarmed"}
    )
    with store.guard_live_updates():
        store.apply_alarm_state_changed(payload=push)
        store.attach_alarm_zone_statuses(statuses=[status])
    panel = store.get_alarm_panel(unique_id="p1")
    assert panel is not None
    assert (panel.mode, panel.countdown_kind) == (None, None)


def test_pushed_values_survive_older_answers(store: LoomStore) -> None:
    dp = store.get_data_point(address=_ADDRESS, channel=1, parameter="LOCK_STATE")
    cdp = store.get_custom_data_point(address=_ADDRESS, name="LOCK_STATE")
    assert dp is not None
    assert cdp is not None
    with store.guard_live_updates():
        store.apply_value_changed(payload=_value_push("UNLOCKED"))
        store.apply_custom_data_point_state_changed(payload=_cdp_push(locked=False))
        store.apply_sysvar_changed(payload=_sysvar_push(True))
        store.apply_program_changed(
            payload=ProgramChangedPayload.model_validate(
                {
                    "central": "ccu1",
                    "program_id": "17",
                    "name": "Night",
                    "active": False,
                    "execute_available": False,
                    "unique_id": "loom_ccu1_17",
                }
            )
        )
        store.attach_channel_data_points(device_address=_ADDRESS, channel_number=1, data_points=[_dp("LOCKED")])
        store.attach_custom_data_points(device_address=_ADDRESS, cdps=[_cdp(locked=True)])
        store.attach_hub_catalogue(sysvars=[_sysvar(False)], programs=[_program(active=True)])
    assert dp.value == "UNLOCKED"
    assert cdp.state == {"is_locked": False}
    sysvar, program = store.get_sysvar(name="Presence"), store.get_program(program_id="17")
    assert sysvar is not None
    assert program is not None
    assert sysvar.value is True
    assert program.summary.active is False
    # After the walk an answer counts again.
    store.attach_channel_data_points(device_address=_ADDRESS, channel_number=1, data_points=[_dp("LOCKED")])
    assert dp.value == "LOCKED"


def test_a_value_pushed_before_its_data_point_is_known(store: LoomStore) -> None:
    store.apply_device_removed(
        payload=DeviceRemovedPayload.model_validate(
            {"central": "ccu1", "interface_id": "ccu1:HmIP-RF", "device_address": _ADDRESS}
        )
    )
    with store.guard_live_updates():
        store.apply_value_changed(payload=_value_push("UNLOCKED"))
        store.apply_custom_data_point_state_changed(payload=_cdp_push(locked=False))
        store.attach_device_detail(detail=_detail())
        store.attach_channel_data_points(device_address=_ADDRESS, channel_number=1, data_points=[_dp("LOCKED")])
        store.attach_custom_data_points(device_address=_ADDRESS, cdps=[_cdp(locked=True)])
    dp = store.get_data_point(address=_ADDRESS, channel=1, parameter="LOCK_STATE")
    cdp = store.get_custom_data_point(address=_ADDRESS, name="LOCK_STATE")
    assert dp is not None
    assert cdp is not None
    assert (dp.value, cdp.state) == ("UNLOCKED", {"is_locked": False})


def test_device_pushes_survive_an_older_snapshot(store: LoomStore) -> None:
    unavailable = DeviceAvailabilityChangedPayload.model_validate(
        {"central": "ccu1", "interface_id": "ccu1:HmIP-RF", "device_address": _ADDRESS, "available": False}
    )
    with store.guard_live_updates():
        store.apply_device_availability_changed(payload=unavailable)
        store.load_snapshot(snapshot=_snapshot(_device()))
        device = store.get_device(address=_ADDRESS)
        assert device is not None
        assert device.available is False
        store.apply_device_removed(
            payload=DeviceRemovedPayload.model_validate(
                {"central": "ccu1", "interface_id": "ccu1:HmIP-RF", "device_address": _ADDRESS}
            )
        )
        store.load_snapshot(snapshot=_snapshot(_device()))
        store.attach_channel_data_points(device_address=_ADDRESS, channel_number=1, data_points=[_dp("LOCKED")])
        store.attach_custom_data_points(device_address=_ADDRESS, cdps=[_cdp(locked=True)])
    assert store.get_device(address=_ADDRESS) is None
    assert not list(store.data_points)
    assert not list(store.custom_data_points)


async def test_another_centrals_events_leave_the_store_alone(store: LoomStore) -> None:
    bus = EventBus()
    bind_ws_events_to_store(bus=bus, store=store, group=bus.create_subscription_group(name="t"))

    async def publish(central: str) -> None:
        await bus.publish(
            event=SysvarChangedEvent(seq=1, kind=Kind.change, ts=_NOW, payload=_sysvar_push(True, central=central))
        )

    sysvar = store.get_sysvar(name="Presence")
    assert sysvar is not None
    await publish("ccu2")
    assert sysvar.value is False
    await publish("ccu1")
    assert sysvar.value is True


def test_another_centrals_catalogue_entry_of_the_same_name(store: LoomStore) -> None:
    store.attach_hub_catalogue(sysvars=[_sysvar(True, central="ccu2")])
    sysvar = store.get_sysvar(name="Presence")
    assert sysvar is not None
    assert sysvar.value is False


def test_without_a_resolved_central_everything_is_accepted() -> None:
    store = LoomStore()
    assert store.accepts_central(central="ccu2")
    store.set_central_id(central_id="ccu1")
    assert not store.accepts_central(central="ccu2")
    assert store.accepts_central(central="")


def test_pushed_panels_are_bounded(store: LoomStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_MAX_ALARM_PANELS", 3)
    for index in range(10):
        store.apply_alarm_panel_changed(payload=_panel_push(f"x{index}"))
    assert len(list(store.alarm_panels)) == 3
    store.apply_alarm_panel_changed(payload=_panel_push("p1", "triggered"))
    panel = store.get_alarm_panel(unique_id="p1")
    assert panel is not None
    assert panel.state == "triggered"


def test_remembered_pushes_are_bounded_and_dropped(store: LoomStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "_MAX_REMEMBERED_UNKNOWN_PUSHES", 5)
    with store.guard_live_updates():
        for index in range(20):
            push = _value_push(1).model_copy(update={"device_address": f"X{index}"})
            store.apply_value_changed(payload=push)
        assert len(store._pushes_during_walk) == 5
        with store.guard_live_updates():
            pass
        assert len(store._pushes_during_walk) == 5
    assert store._pushes_during_walk == {}
