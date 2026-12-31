# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
An unreachable daemon: what stops being available, when, and how it comes back.

Locks, garage doors, alarm panels and smoke, water and gas detectors report not
available once the event stream has been down for the limit; every other data
point keeps its availability.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

from aiohomematic.central.events import CentralStateChangedEvent, DataPointStateChangedEvent, SystemStatusChangedEvent
from aiohomematic.const import CentralState as AioCentralState, FailureReason
import pytest

from openccu_loom_client import LoomClient
import openccu_loom_client.compat.aiohomematic.central.adapter as adapter_module
from openccu_loom_client.compat.aiohomematic.central.diagnoses import DiagnosisTracker
from openccu_loom_client.compat.aiohomematic.model.hub.singletons import DaemonConnectionDp, SecurityClassDp
from openccu_loom_client.events.synthetic import new_auth_failed_event
from openccu_loom_client.wire.enums import CentralState
from openccu_loom_client.wire.rest import AlarmPanelEntity, CalculatedDPDetail, CalculatedDPSummary, SecuritySourceView
from tests.helpers import MockDaemon
from tests.unit.test_compat_central_adapter import _conn_event
from tests.unit.test_compat_diagnoses import _started
from tests.unit.test_parity_round5 import _adapter_for, _cdp_summary, _channel, _dp_summary, _store_with_device

_LIMIT = 0.05

_ALARM_CALC = "loom_calculated_vcu1_1_alarm"
_OTHER_CALC = "loom_calculated_vcu1_1_other"
_PANEL = "openccu-loom_alarm_eg"

_SAFETY = {
    "loom_lock",
    "loom_garage",
    "loom_combined_vcu1_3_door_mode",
    "loom_smoke_siren",
    "loom_smoke_status",
    "loom_leak",
    _ALARM_CALC,
    _PANEL,
}
_OTHERS = {
    "loom_button_lock",
    "loom_cover",
    "loom_switch",
    "loom_siren",
    "loom_door_state",
    "loom_low_bat",
    "loom_foreign",
    _OTHER_CALC,
}


def _source(*, parameter: str, security_class: str, channel: int = 1, central: str = "home") -> SecuritySourceView:
    return SecuritySourceView.model_validate(
        {
            "ref": f"{central}|{central}:HmIP-RF|VCU1:{channel}|{parameter}",
            "central": central,
            "interface_id": f"{central}:HmIP-RF",
            "channel_address": f"VCU1:{channel}",
            "device_address": "VCU1",
            "parameter": parameter,
            "class": security_class,
            "active": False,
            "relevant": True,
        }
    )


class _Security:
    """The classified inventory, filtered by class like the daemon's endpoint."""

    def __init__(self) -> None:
        self.failing = False
        self.sources = [
            _source(parameter="P_SMOKE", security_class="smoke"),
            _source(parameter="P_LEAK", security_class="water"),
            _source(parameter="P_BATTERY", security_class="battery"),
            _source(parameter="P_FOREIGN", security_class="smoke", central="other"),
        ]

    async def list_sources(self, *, security_class: str) -> list[SecuritySourceView]:
        if self.failing:
            raise RuntimeError("503")
        return [source for source in self.sources if source.class_ == security_class]


async def _calculated(*, address: str, channel: int, name: str) -> CalculatedDPDetail:
    del address, channel
    return CalculatedDPDetail.model_validate(
        {
            "name": name,
            "unique_id": f"loom_calculated_vcu1_1_{name.lower()}",
            "value": False,
            "observed": True,
            "available": True,
            "depends_on": ["P_SMOKE"] if name == "ALARM" else ["P_BATTERY"],
        }
    )


@pytest.fixture
async def central(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """Return a running adapter with one data point of every kind that matters here."""
    monkeypatch.setattr(adapter_module, "_OUTAGE_SECONDS", _LIMIT)
    store = _store_with_device(channels=[_channel(address="VCU1", number=n, name=f"D:{n}") for n in range(1, 9)])
    adapter = _adapter_for(store)
    adapter._client.security = _Security()
    adapter._client.devices = SimpleNamespace(get_calculated_data_point=_calculated)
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
    await adapter._detectors.refresh()
    adapter._state = CentralState.Running
    yield adapter
    for task in (adapter._outage_task, adapter._degraded_task):
        if task is not None:
            task.cancel()


def _availability(adapter: Any) -> dict[str, bool]:
    return {dp.unique_id: dp.available for dp in adapter._stateful_data_points() if dp.unique_id in _SAFETY | _OTHERS}


def _record(adapter: Any, *, event_type: Any) -> list[Any]:
    seen: list[Any] = []
    adapter.event_bus.create_subscription_group(name="test").subscribe(
        event_type=event_type, event_key=None, handler=lambda *, event: seen.append(event)
    )
    return seen


class TestLongOutage:
    """The limit, what it concerns, and the way back."""

    async def test_only_what_protects_a_home_becomes_unavailable(self, central: Any) -> None:
        assert _availability(central) == dict.fromkeys(_SAFETY | _OTHERS, True)
        seen = _record(central, event_type=DataPointStateChangedEvent)

        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(_LIMIT * 3)

        assert _availability(central) == dict.fromkeys(_SAFETY, False) | dict.fromkeys(_OTHERS, True)
        await central._looper.block_till_done()
        assert {event.unique_id for event in seen} == _SAFETY, "every entity concerned is told, and no other"

    async def test_a_shorter_outage_changes_nothing(self, central: Any) -> None:
        seen = _record(central, event_type=DataPointStateChangedEvent)
        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(0)
        await central._on_connection_state_changed(_conn_event(connected=True))
        await asyncio.sleep(_LIMIT * 3)

        assert all(_availability(central).values())
        await central._looper.block_till_done()
        assert not seen

    async def test_a_reconnect_brings_them_back_at_once(self, central: Any) -> None:
        await central._on_connection_state_changed(_conn_event(connected=False))
        await asyncio.sleep(_LIMIT * 3)
        seen = _record(central, event_type=DataPointStateChangedEvent)

        await central._on_connection_state_changed(_conn_event(connected=True))

        assert all(_availability(central).values())
        await central._looper.block_till_done()
        assert {event.unique_id for event in seen} == _SAFETY

    async def test_the_limit_is_five_minutes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.undo()
        assert adapter_module._OUTAGE_SECONDS == 300

    @pytest.mark.parametrize(
        ("security_class", "available"),
        [("smoke", False), ("water", False), ("gas", False), ("co", False), ("battery", True), ("intrusion", True)],
    )
    async def test_the_sensors_of_the_hazard_classes(self, central: Any, security_class: str, available: bool) -> None:
        coordinator = central.hub_coordinator
        coordinator._security_severity_dp = SimpleNamespace()
        dp = coordinator._security_class_dp(security_class=security_class)
        assert isinstance(dp, SecurityClassDp)
        assert dp.available is True
        central._outage.active = True
        assert dp.available is available


class TestDetectors:
    """Detectors are known from the daemon's classification alone."""

    async def test_a_failed_read_keeps_what_is_known(self, central: Any) -> None:
        known = central._outage.detector_unique_ids
        assert known == {"loom_smoke_status", "loom_leak", _ALARM_CALC}
        central._client.security.failing = True
        await central._detectors.refresh()
        assert central._outage.detector_unique_ids == known

    async def test_a_corrected_classification_is_followed(self, central: Any) -> None:
        central._client.security.sources = [_source(parameter="P_BATTERY", security_class="gas")]
        await central._detectors.refresh()
        assert central._outage.detector_unique_ids == {"loom_low_bat", _OTHER_CALC}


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
        assert not any(_availability(central)[uid] for uid in _SAFETY)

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
            assert central._outage.active is True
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
