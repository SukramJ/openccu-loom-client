# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""What a changed daemon, or one that was not ready at the start, costs the user."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from openccu_loom_client import BearerAuth, LoomClient, LoomConfig
from openccu_loom_client.exceptions import LoomIncompatibleVersionError, LoomNotFoundError, LoomTransportError
from tests.helpers.mock_daemon import MockDaemon
from tests.unit import test_compat_central_adapter as adapter_tests, test_compat_model as model_tests
from tests.unit.test_client_bootstrap import _INFO, _SNAPSHOT_NESTED
from tests.unit.test_compat_model import _addon_status, _FakeSecurityOps, _iface

_BASE = "/api/v1"


def _client(mock_daemon: MockDaemon) -> LoomClient:
    return LoomClient(
        config=LoomConfig(host=mock_daemon.host, port=mock_daemon.port, tls=False, auth=BearerAuth(token="tok-123456"))
    )


# ---- central.features_changed ----


async def test_features_are_read_again_when_the_daemon_names_the_central_differently(
    mock_daemon: MockDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name of the Home Assistant entry need not be the daemon's name of the central."""
    central, refreshes = await adapter_tests.TestFeaturesChangedSubscriber._started(
        mock_daemon=mock_daemon, monkeypatch=monkeypatch
    )
    try:
        central._client.store._central_id = "ccu-cellar"
        await central._client.events.publish(event=adapter_tests._features_event(central="ccu-cellar", backup=True))
        assert await adapter_tests._wait_for(lambda: central.system_information.has_backup is True)
        assert len(refreshes) == 2
    finally:
        await central.stop()


# ---- unreadable items ----


async def _bootstrapped(mock_daemon: MockDaemon, *, snapshot: dict[str, Any]) -> LoomClient:
    mock_daemon.get(f"{_BASE}/info", payload=_INFO)
    mock_daemon.get(f"{_BASE}/snapshot", payload=snapshot)
    mock_daemon.get(f"{_BASE}/system/ccu", payload=[])
    client = _client(mock_daemon)
    await client.connect()
    await client.bootstrap()
    return client


async def test_one_unreadable_device_does_not_cost_the_others(
    mock_daemon: MockDaemon, caplog: pytest.LogCaptureFixture
) -> None:
    snapshot = deepcopy(_SNAPSHOT_NESTED)
    good = snapshot["devices"][0]
    snapshot["devices"].append({**good, "address": None})
    client = await _bootstrapped(mock_daemon, snapshot=snapshot)
    try:
        assert client.store.get_device(address=good["address"]) is not None
        assert "1 item(s) of the snapshot" in caplog.text
    finally:
        await client.close()


async def test_one_unreadable_data_point_does_not_cost_its_channel(mock_daemon: MockDaemon) -> None:
    snapshot = deepcopy(_SNAPSHOT_NESTED)
    points = next(
        channel["data_points"]
        for entry in snapshot["device_channels"]
        for channel in entry["channels"]
        if channel.get("data_points")
    )
    count = sum(
        len(channel.get("data_points") or ()) for entry in snapshot["device_channels"] for channel in entry["channels"]
    )
    points.append({**points[0], "parameter": None})
    client = await _bootstrapped(mock_daemon, snapshot=snapshot)
    try:
        assert len(client.store.data_points) == count
    finally:
        await client.close()


async def test_a_daemon_none_of_whose_devices_can_be_read_is_incompatible(mock_daemon: MockDaemon) -> None:
    """Daemons before 0.68.0 send no ``availability`` and no ``firmware``."""
    snapshot = deepcopy(_SNAPSHOT_NESTED)
    for device in snapshot["devices"]:
        device.pop("availability", None)
        device.pop("firmware", None)
    with pytest.raises(LoomIncompatibleVersionError, match="snapshot"):
        await _bootstrapped(mock_daemon, snapshot=snapshot)


# ---- hub entities ----


async def test_hub_entities_a_read_missed_are_built_by_a_later_one() -> None:
    security = _FakeSecurityOps()
    coordinator, *_ = model_tests.TestHubPushRouting()._coordinator(security=security)
    await coordinator.fetch_hub_singleton_data()
    assert coordinator._security_severity_dp is None
    assert coordinator.connectivity_dps == {}
    assert coordinator.take_new_singletons() is False

    security._snapshot = SimpleNamespace(
        severity="ok", index_healthy=True, faults=[], last_alarm=None, last_fault=None, classes=[]
    )
    coordinator._client.system._interfaces = [_iface()]
    coordinator._client.system._addon = _addon_status()
    await coordinator.fetch_hub_singleton_data()

    assert coordinator._security_severity_dp is not None
    assert coordinator.addon_update_dp is not None
    assert list(coordinator.connectivity_dps) == ["home-HmIP-RF"]
    assert coordinator.take_new_singletons() is True

    # Nothing is built twice, and nothing is announced twice.
    held = coordinator.connectivity_dps["home-HmIP-RF"]
    await coordinator.fetch_hub_singleton_data()
    assert coordinator.connectivity_dps["home-HmIP-RF"] is held
    assert coordinator.take_new_singletons() is False


async def test_a_daemon_without_the_security_domain_is_asked_once() -> None:
    class _Absent(_FakeSecurityOps):
        async def get_snapshot(self) -> Any:
            self.snapshot_calls += 1
            raise LoomNotFoundError(status=404, problem=None, raw_body="", method="GET", url="/security")

    security = _Absent()
    coordinator, *_ = model_tests.TestHubPushRouting()._coordinator(security=security)
    await coordinator.fetch_hub_singleton_data()
    await coordinator.fetch_hub_singleton_data()
    assert security.snapshot_calls == 1


async def test_a_failed_read_of_the_interfaces_is_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, *_ = model_tests.TestHubPushRouting()._coordinator(interfaces=[_iface()])
    system = coordinator._client.system
    real = system.list_interfaces

    async def _fail() -> Any:
        raise LoomTransportError("restarting")

    monkeypatch.setattr(system, "list_interfaces", _fail)
    await coordinator.fetch_hub_singleton_data()
    monkeypatch.setattr(system, "list_interfaces", real)
    await coordinator.fetch_hub_singleton_data()
    assert list(coordinator.connectivity_dps) == ["home-HmIP-RF"]


async def test_home_assistant_drops_the_panels_that_left_with_the_alarm_subsystem() -> None:
    from aiohomematic.central.events import DeviceRemovedEvent

    from tests.unit.test_parity_round5 import _adapter_for, _store_with_device

    adapter = _adapter_for(_store_with_device(address="VCU1", model="X", name="X", channels=[]))
    removed: list[str | None] = []
    adapter.event_bus.subscribe(
        event_type=DeviceRemovedEvent,
        event_key="loom_alarm_p1",
        handler=lambda *, event: removed.append(event.unique_id),
    )
    adapter._announced_alarm_panel_ids.add("loom_alarm_p1")
    await adapter._announce_removed_hub_data_points()
    await adapter._announce_removed_hub_data_points()
    assert removed == ["loom_alarm_p1"]
