# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
An unreachable daemon: what stops being available, when, and how it comes back.

Every entity reports not available once the event stream has been down for the
limit, except the sensors that show the connection itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

from aiohomematic.central.events import CentralStateChangedEvent, DataPointStateChangedEvent, SystemStatusChangedEvent
from aiohomematic.const import CentralState as AioCentralState, FailureReason, ForcedDeviceAvailability
import pytest

from openccu_loom_client import LoomClient
import openccu_loom_client.compat.aiohomematic.central.adapter as adapter_module
from openccu_loom_client.compat.aiohomematic.central.diagnoses import DiagnosisTracker
from openccu_loom_client.compat.aiohomematic.model.hub.singletons import (
    AlarmMessagesSensor,
    DaemonConnectionDp,
    DaemonLatencySensor,
    InterfaceConnectivityDp,
    SecurityClassDp,
    SystemHealthSensor,
)
from openccu_loom_client.events.synthetic import new_auth_failed_event
from openccu_loom_client.wire.enums import CentralState
from openccu_loom_client.wire.rest import AlarmPanelEntity, CalculatedDPSummary
from tests.helpers import MockDaemon
from tests.unit.test_compat_central_adapter import _conn_event
from tests.unit.test_compat_diagnoses import _started
from tests.unit.test_parity_round5 import _adapter_for, _cdp_summary, _channel, _dp_summary, _store_with_device

_LIMIT = 0.05

_ALARM_CALC = "loom_calculated_vcu1_1_alarm"
_OTHER_CALC = "loom_calculated_vcu1_1_other"
_PANEL = "openccu-loom_alarm_eg"

_ALL = {
    "loom_lock",
    "loom_garage",
    "loom_combined_vcu1_3_door_mode",
    "loom_smoke_siren",
    "loom_smoke_status",
    "loom_leak",
    _ALARM_CALC,
    _PANEL,
    "loom_button_lock",
    "loom_cover",
    "loom_switch",
    "loom_siren",
    "loom_door_state",
    "loom_low_bat",
    "loom_foreign",
    _OTHER_CALC,
}


@pytest.fixture
async def central(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """Return a running adapter with one data point of every kind that matters here."""
    monkeypatch.setattr(adapter_module, "_OUTAGE_SECONDS", _LIMIT)
    store = _store_with_device(channels=[_channel(address="VCU1", number=n, name=f"D:{n}") for n in range(1, 9)])
    adapter = _adapter_for(store)
    adapter._client.is_current = True
    store.attach_channel_data_points(
        device_address="VCU1",
        channel_number=1,
        data_points=[
            _dp_summary(parameter="P_SMOKE", type="ENUM", value=0, unique_id="loom_smoke_status"),
            _dp_summary(parameter="P_LEAK", type="BOOL", category="binary_sensor", value=False, unique_id="loom_leak"),
            _dp_summary(
                parameter="P_BATTERY", type="BOOL", category="binary_sensor", value=False, unique_id="loom_low_bat"
            ),
            _dp_summary(
                parameter="P_FOREIGN", type="BOOL", category="binary_sensor", value=False, unique_id="loom_foreign"
            ),
        ],
    )
    store.attach_channel_data_points(
        device_address="VCU1",
        channel_number=3,
        data_points=[_dp_summary(parameter="DOOR_STATE", type="ENUM", value=0, unique_id="loom_door_state")],
    )
    store.attach_channel_calculated_data_points(
        device_address="VCU1",
        channel_number=1,
        calculated=[
            CalculatedDPSummary.model_validate(
                {
                    "name": name,
                    "category": "binary_sensor",
                    "value": False,
                    "observed": True,
                    "available": True,
                    "unique_id": unique_id,
                }
            )
            for name, unique_id in (("ALARM", _ALARM_CALC), ("OTHER", _OTHER_CALC))
        ],
    )
    store.attach_custom_data_points(
        device_address="VCU1",
        cdps=[
            _cdp_summary(name=name, unique_id=f"loom_{name}", channel_no=n, category=category, kind=kind, **extra)
            for n, (name, category, kind, extra) in enumerate(
                (
                    ("lock", "lock", "lock", {}),
                    ("button_lock", "lock", "lock", {"capabilities": {"button": True}}),
                    ("garage", "cover", "cover_garage", {}),
                    ("cover", "cover", "cover", {}),
                    ("switch", "switch", "switch", {}),
                    ("siren", "siren", "siren", {}),
                    ("smoke_siren", "siren", "siren_smoke", {}),
                ),
                start=1,
            )
        ],
    )
    store.attach_alarm_panels(
        panels=[
            AlarmPanelEntity.model_validate(
                {
                    "unique_id": _PANEL,
                    "zone_id": "eg",
                    "name": "EG",
                    "category": "alarm_control_panel",
                    "state": "disarmed",
                    "available": True,
                    "master": False,
                    "supported_modes": ["full"],
                    "code_arm_required": False,
                    "code_disarm_required": False,
                }
            )
        ]
    )
    await adapter._bootstrap_combined_data_points()
    adapter._state = CentralState.Running
    yield adapter
    for task in (adapter._outage_task, adapter._degraded_task):
        if task is not None:
            task.cancel()


def _availability(adapter: Any) -> dict[str, bool]:
    return {dp.unique_id: dp.available for dp in adapter._stateful_data_points() if dp.unique_id in _ALL}


def _record(adapter: Any, *, event_type: Any) -> list[Any]:
    seen: list[Any] = []
    adapter.event_bus.create_subscription_group(name="test").subscribe(
        event_type=event_type, event_key=None, handler=lambda *, event: seen.append(event)
    )
    return seen


class TestLongOutage:
    """The limit, what it concerns, and the way back."""

    async def test_everything_becomes_unavailable(self, central: Any) -> None:
        assert _availability(central) == dict.fromkeys(_ALL, True)
        seen = _record(central, event_type=DataPointStateChangedEvent)
        states = _record(central, event_type=CentralStateChangedEvent)

        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(_LIMIT * 3)

        assert _availability(central) == dict.fromkeys(_ALL, False)
        # The update, schedule and event entities read it off the device.
        assert central._client.store.get_device(address="VCU1").available is False
        assert central.available is False
        await central._looper.block_till_done()
        assert {event.unique_id for event in seen} >= _ALL, "every entity is told"
        # Entities without a state of their own follow the central's.
        assert len(states) == 1

    async def test_it_beats_a_forced_availability(self, central: Any) -> None:
        device = central._client.store.get_device(address="VCU1")
        device.set_forced_availability(forced_availability=ForcedDeviceAvailability.FORCE_TRUE)
        await central._set_outage(active=True)
        assert device.available is False

    async def test_a_shorter_outage_changes_nothing(self, central: Any) -> None:
        seen = _record(central, event_type=DataPointStateChangedEvent)
        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(0)
        await central._on_connection_state_changed(_conn_event(connected=True))
        await asyncio.sleep(_LIMIT * 3)

        assert all(_availability(central).values())
        await central._looper.block_till_done()
        assert not seen

    async def test_a_return_brings_them_back(self, central: Any) -> None:
        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(_LIMIT * 3)
        seen = _record(central, event_type=DataPointStateChangedEvent)

        await central._on_connection_state_changed(_conn_event(connected=True))

        assert all(_availability(central).values())
        await central._looper.block_till_done()
        assert {event.unique_id for event in seen} >= _ALL

    async def test_connections_that_do_not_last_do_not_restart_the_clock(self, central: Any) -> None:
        """A daemon that accepts the stream and dies again never makes the store current."""
        central._client.is_current = False
        central._client.wait_until_current = asyncio.Event().wait
        for _ in range(8):
            await central._on_connection_state_changed(_conn_event(connected=False))
            await asyncio.sleep(_LIMIT / 4)
            await central._on_connection_state_changed(_conn_event(connected=True))
        assert central._client.store.daemon_lost is True

    async def test_the_outage_ends_when_the_store_is_current(self, central: Any) -> None:
        current = asyncio.Event()
        central._client.is_current = False
        central._client.wait_until_current = current.wait
        await central._set_outage(active=True)
        await central._on_connection_state_changed(_conn_event(connected=True))
        await asyncio.sleep(0.01)
        assert central._client.store.daemon_lost is True, "the states are still those from before the outage"
        current.set()
        await asyncio.sleep(0.01)
        assert central._client.store.daemon_lost is False

    async def test_a_model_that_cannot_be_read_does_not_hold_the_outage_for_ever(
        self, central: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(adapter_module, "_CATCH_UP_LIMIT_SECONDS", 0.01)
        central._client.is_current = False
        central._client.wait_until_current = asyncio.Event().wait
        await central._set_outage(active=True)
        await central._on_connection_state_changed(_conn_event(connected=True))
        await asyncio.sleep(0.05)
        assert central._client.store.daemon_lost is False

    async def test_the_limit_is_five_minutes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.undo()
        assert adapter_module._OUTAGE_SECONDS == 300


class TestHubEntities:
    """What of the hub stays available, by what is lost."""

    @pytest.mark.parametrize(
        ("build", "without_daemon", "without_ccu"),
        [
            (lambda store: SecurityClassDp(store=store, security_class="smoke"), False, False),
            (lambda store: AlarmMessagesSensor(store=store), False, False),
            (lambda store: SystemHealthSensor(store=store), False, True),
            (lambda store: DaemonLatencySensor(store=store), False, True),
            (lambda store: DaemonConnectionDp(store=store), True, True),
            (lambda store: InterfaceConnectivityDp(store=store, interface_id="home-HmIP-RF"), True, True),
        ],
    )
    async def test_availability(self, central: Any, build: Any, without_daemon: bool, without_ccu: bool) -> None:
        store = central._client.store
        dp = build(store)
        assert dp.available is True
        store.ccu_lost = True
        assert dp.available is without_ccu
        store.ccu_lost, store.daemon_lost = False, True
        assert dp.available is without_daemon


class TestRejectedCredential:
    """A rejected credential is a disconnect that does not end by itself."""

    @pytest.mark.parametrize("dropped_before", [True, False])
    async def test_is_reported_at_once_and_with_its_cause(self, central: Any, dropped_before: bool) -> None:
        sensor = DaemonConnectionDp(store=central._client.store)
        sensor.update_value(value=True)
        central.hub_coordinator._daemon_connection_dp = sensor
        central.client_coordinator._states = (SimpleNamespace(id="home-HmIP-RF"),)
        states = _record(central, event_type=CentralStateChangedEvent)
        statuses = _record(central, event_type=SystemStatusChangedEvent)

        if dropped_before:
            await central._on_connection_state_changed(_conn_event(connected=False))
        await central._on_auth_failed(new_auth_failed_event(reason="credential_rejected"))

        assert central.state is CentralState.Degraded
        assert sensor.value is False
        assert central._degraded_task is None
        await central._looper.block_till_done()
        assert [event.new_state for event in states] == [AioCentralState.DEGRADED]
        (status,) = statuses
        # What homematicip_local's control_unit starts the re-authentication from.
        assert status.central_state == AioCentralState.DEGRADED
        assert status.degraded_interfaces == {"home-HmIP-RF": FailureReason.AUTH}

        await asyncio.sleep(_LIMIT * 3)
        assert not any(_availability(central)[uid] for uid in _ALL)

    async def test_names_its_cause_without_a_known_interface(self, central: Any) -> None:
        statuses = _record(central, event_type=SystemStatusChangedEvent)
        await central._on_auth_failed(new_auth_failed_event(reason="credential_rejected"))
        await central._looper.block_till_done()
        assert [event.degraded_interfaces for event in statuses] == [{"home": FailureReason.AUTH}]

    async def test_says_nothing_after_the_stop(self, central: Any) -> None:
        statuses = _record(central, event_type=SystemStatusChangedEvent)
        central._state = CentralState.Stopped
        await central._on_auth_failed(new_auth_failed_event(reason="credential_rejected"))
        await central._looper.block_till_done()
        assert not statuses
        assert central._outage_task is None


class TestStart:
    """What the start leaves behind."""

    async def test_a_stream_that_is_up_starts_no_clock(self, mock_daemon: MockDaemon, monkeypatch: Any) -> None:
        monkeypatch.setattr(LoomClient, "connected", True)
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[]])
        try:
            assert central.state is CentralState.Running
            assert central._outage_task is None
        finally:
            await central.stop()

    async def test_a_stream_that_never_came_up_counts_as_an_outage(
        self, mock_daemon: MockDaemon, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(adapter_module, "_OUTAGE_SECONDS", _LIMIT)
        # The helper leaves the stream out, so it stays down.
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[]])
        try:
            await asyncio.sleep(_LIMIT * 3)
            assert central._client.store.daemon_lost is True
        finally:
            await central.stop()
        assert central._outage_task is None

    async def test_a_credential_rejected_meanwhile_keeps_the_central_degraded(
        self, mock_daemon: MockDaemon, monkeypatch: Any
    ) -> None:
        sync = DiagnosisTracker.sync

        async def rejected_during_sync(self: DiagnosisTracker) -> None:
            central = centrals[0]
            await central._on_auth_failed(new_auth_failed_event(reason="credential_rejected"))
            await sync(self)

        centrals: list[Any] = []
        initialise = adapter_module.LoomCentralAdapter.__init__

        def remember(self: Any, **kwargs: Any) -> None:
            initialise(self, **kwargs)
            centrals.append(self)

        monkeypatch.setattr(adapter_module.LoomCentralAdapter, "__init__", remember)
        monkeypatch.setattr(DiagnosisTracker, "sync", rejected_during_sync)
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[]])
        try:
            assert central.state is CentralState.Degraded
        finally:
            await central.stop()
