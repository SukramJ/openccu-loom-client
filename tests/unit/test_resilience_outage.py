# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""The daemon or its CCU goes and returns under a started central, over a real connection."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohomematic.central.events import CentralStateChangedEvent, DataPointStateChangedEvent
from aiohomematic.const import CentralState as AioCentralState
import pytest

from openccu_loom_client import BearerAuth, LoomClient, LoomConfig, client as client_module
from openccu_loom_client.compat.aiohomematic.central import adapter as adapter_module
from openccu_loom_client.transport import ws as ws_module
from openccu_loom_client.transport.ws import WsTransport
from openccu_loom_client.wire.enums import CentralState
from tests.unit import test_client_resync as resync
from tests.unit.test_client_resync import _Daemon, _until, client, daemon  # noqa: F401 — fixtures
from tests.unit.test_resilience_long_run import _Central, started  # noqa: F401 — a fixture

# ruff: noqa: F811 — fixtures are imported and named again as parameters

_SYSVAR = {
    "id": "1",
    "name": "Anwesenheit",
    "unique_id": "loom_sysvar_1",
    "central": "home",
    "value_type": "LOGIC",
    "value": True,
    "observed": True,
}


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch, daemon: _Daemon) -> None:
    monkeypatch.setattr(ws_module, "_RECONNECT_BACKOFF", (0.01,))
    daemon.sysvars = [_SYSVAR]


def _record(central: _Central, event_type: Any) -> list[Any]:
    seen: list[Any] = []
    central.central.event_bus.subscribe(
        event_type=event_type, event_key=None, handler=lambda *, event: seen.append(event)
    )
    return seen


async def _drop(daemon: _Daemon) -> None:
    for socket in list(daemon.sockets):
        await socket.close()


def _central_state(daemon: _Daemon, new: str, old: str = "running") -> None:
    daemon._push("central.state_changed", "central.home", {"central": "home", "old_state": old, "new_state": new})


def _hub(central: _Central) -> dict[str, bool]:
    return {dp.unique_id: dp.available for dp in central.central.hub_coordinator.get_hub_data_points()}


# ---- the daemon's CCU ----


async def test_without_its_ccu_the_hub_entities_are_unavailable_at_once(daemon: _Daemon, started: _Central) -> None:
    hub = _hub(started)
    assert all(hub.values())
    (sysvar,) = started.store.sysvars
    pings, states = _record(started, DataPointStateChangedEvent), _record(started, CentralStateChangedEvent)

    _central_state(daemon, "degraded")
    _central_state(daemon, "failed", "degraded")
    await _until(lambda: started.store.ccu_lost)
    await _until(lambda: len(states) == 2)
    assert sysvar.available is False
    after = _hub(started)
    stays = {uid for uid, available in after.items() if available}
    assert stays == {
        uid
        for uid in hub
        if uid.endswith(
            ("daemon-connection", "daemon-latency", "connection-latency", "system-health", "last-event-age")
        )
        or "connectivity-" in uid
    }
    assert {event.unique_id for event in pings} >= set(hub)
    # The devices follow the daemon's word on each of them; the central itself runs.
    assert started.store.get_device(address="VCU0001").available is True
    assert started.central.state is CentralState.Running

    _central_state(daemon, "degraded", "failed")
    await _until(lambda: not started.store.ccu_lost)
    assert all(_hub(started).values())
    # Each state was passed on once.
    await _until(lambda: len(states) == 3)
    assert [event.new_state for event in states] == [
        AioCentralState.DEGRADED,
        AioCentralState.FAILED,
        AioCentralState.DEGRADED,
    ]


async def test_another_centrals_state_changes_nothing(daemon: _Daemon, started: _Central) -> None:
    daemon._push(
        "central.state_changed", "central.x", {"central": "other", "old_state": "running", "new_state": "failed"}
    )
    _central_state(daemon, "degraded")
    states = _record(started, CentralStateChangedEvent)
    await _until(lambda: states)
    assert started.store.ccu_lost is False


async def test_a_ccu_lost_while_the_stream_was_down_is_noticed(daemon: _Daemon, started: _Central) -> None:
    """After the return the daemon is there, its CCU is not, and no push says so."""
    states = _record(started, CentralStateChangedEvent)
    daemon.resume_answer = {"op": "replay_done", "seq": 1}
    daemon._push("noop", "noop", {})
    await asyncio.sleep(0.05)
    daemon.interfaces = [{**entry, "connected": False} for entry in daemon.interfaces]
    await started.central._apply_connection_state(connected=False)
    await _drop(daemon)
    await _until(lambda: started.store.ccu_lost)
    assert [event.new_state for event in states] == [
        AioCentralState.DEGRADED,
        AioCentralState.RUNNING,
        AioCentralState.FAILED,
    ]
    daemon.interfaces = [{**entry, "connected": True} for entry in daemon.interfaces]
    await started.central._read_ccu_state()
    assert started.store.ccu_lost is False


async def test_the_health_view_follows_an_interface(daemon: _Daemon, started: _Central) -> None:
    coordinator = started.central.client_coordinator
    assert [state.connected for state in coordinator.states] == [True]
    daemon._push(
        "connectivity.changed",
        "connectivity.home",
        {"central": "home", "interface_id": coordinator.states[0].id, "reachable": False},
    )
    await _until(lambda: not coordinator.states[0].connected)


async def test_availability_reaches_the_entities_built_on_top_of_the_store(daemon: _Daemon, started: _Central) -> None:
    pings = _record(started, DataPointStateChangedEvent)
    last_seen = started.central._last_seen_data_points["VCU0001"]
    daemon._push(
        "device.availability_changed",
        "device.VCU0001",
        {"central": "home", "interface_id": "home:HmIP-RF", "device_address": "VCU0001", "available": False},
    )
    await _until(lambda: last_seen.unique_id in {event.unique_id for event in pings})
    assert last_seen.available is False


# ---- the daemon ----


@pytest.mark.parametrize("answer", [{"op": "replay_done", "seq": 1}, {"op": "replay_lost", "oldest_seq": 0}])
async def test_a_return_counts_once_the_gap_is_closed(
    daemon: _Daemon, started: _Central, answer: dict[str, Any]
) -> None:
    loom: LoomClient = started.central._client
    await _until(lambda: loom.is_current)
    daemon._push("noop", "noop", {})
    await asyncio.sleep(0.05)
    await started.central._set_outage(active=True)
    daemon.resume_answer = None
    connections = len(daemon.subscribes)
    await _drop(daemon)
    await _until(lambda: len(daemon.subscribes) > connections and loom.connected)
    await asyncio.sleep(0.05)
    assert loom.is_current is False
    assert started.store.daemon_lost is True

    walks = daemon.requests["/snapshot"]
    await daemon.sockets[-1].send_json(answer)
    await _until(lambda: not started.store.daemon_lost)
    assert daemon.requests["/snapshot"] - walks == (answer["op"] == "replay_lost")
    assert started.central.available is True


async def test_a_refused_credential_is_tried_again(
    daemon: _Daemon, started: _Central, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy may refuse while the daemon behind it starts."""
    monkeypatch.setattr(adapter_module, "_REFUSED_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(client_module, "_REBOOTSTRAP_COOLDOWN_SECONDS", 0.01)
    daemon.resume_answer = {"op": "replay_done", "seq": 1}
    attempts = 0
    daemon.refuse_stream, daemon.refuse_status = True, 401
    await _drop(daemon)
    await _until(lambda: started.central._refused_task is not None)
    await asyncio.sleep(0.15)
    attempts = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(attempts) == 3, "transport, client and central each say it once, not per attempt"
    assert started.central.state is CentralState.Degraded

    daemon.refuse_stream = False
    await _until(lambda: started.central.state is CentralState.Running)
    assert started.central._refused_task is None
    # Applied once, and before the entities are told.
    point = started.store.get_data_point(address="VCU0001", channel=1, parameter="STATE")
    values: list[Any] = []
    started.central.event_bus.subscribe(
        event_type=DataPointStateChangedEvent,
        event_key=point.unique_id,
        handler=lambda *, event: values.append(point.value),
    )
    daemon._push(
        "datapoint.value_changed",
        "device.VCU0001",
        {
            "central": "home",
            "device_address": "VCU0001",
            "channel": 1,
            "parameter": "STATE",
            "paramset_key": "VALUES",
            "value": True,
            "modified_at": resync._NOW,
            "unique_id": point.unique_id,
            "available": True,
        },
    )
    await _until(lambda: values)
    assert values == [True]


# ---- the client alone ----


async def test_a_failed_walk_is_repeated_as_soon_as_the_daemon_is_back(
    daemon: _Daemon, client: LoomClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.start_events()
    await client.bootstrap()
    monkeypatch.setattr(client_module, "_REBOOTSTRAP_RETRY_SECONDS", (300.0,))
    daemon.fail_snapshots = 1
    walks = daemon.requests["/snapshot"]
    await client._on_replay_lost(1)
    await _until(lambda: daemon.requests["/snapshot"] == walks + 1)
    await asyncio.sleep(0.05)
    await client._on_replay_lost(2)
    await _until(lambda: daemon.requests["/snapshot"] >= walks + 2)


async def test_a_day_without_the_daemon_does_not_fill_the_log(caplog: pytest.LogCaptureFixture) -> None:
    transport = WsTransport(config=LoomConfig(host="127.0.0.1", port=1, tls=False, auth=BearerAuth(token="tok-123456")))
    for attempt in range(50):
        transport._note_connection_failure(attempt=attempt, error=OSError("refused"))
    warned = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warned) == 3
    transport._failure_warned_at -= ws_module._FAILURE_LOG_INTERVAL_SECONDS  # type: ignore[operator]
    transport._note_connection_failure(attempt=50, error=OSError("refused"))
    assert "47 more since" in caplog.text
