# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
The store ends up in the daemon's state, whatever the event stream missed.

Driven against one in-process daemon that serves the REST catalogue and the
event stream. Its stream behaves like the real one: a subscribe is
acknowledged with ``{"op": "subscribed"}``, and nothing is replayed to a
subscribe without a cursor.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
import json
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from openccu_loom_client import BearerAuth, LoomClient, LoomConfig, client as client_module
from openccu_loom_client.events import AlarmPanelChangedEvent, DeviceCreatedEvent, DeviceRemovedEvent
from openccu_loom_client.events.types import event_from_envelope
from openccu_loom_client.exceptions import BaseLoomException, LoomAlarmZonesError, LoomNotFoundError
from openccu_loom_client.wire.rest import WsEnvelopeKind as Kind
from openccu_loom_client.wire.ws import AlarmPanelChangedPayload, DeviceCreatedPayload, WsEnvelope
from tests.unit.test_client_bootstrap import _DATA_POINTS, _DEVICE_DETAIL, _INFO, _SNAPSHOT
from tests.unit.test_compat_central_adapter import _LITE_ENTRY

_NOW = "2026-12-31T08:00:00Z"
_READY = {
    "phase": "ready",
    "ready": True,
    "interfaces_loaded": 1,
    "interfaces_total": 1,
}


def _device(address: str) -> dict[str, Any]:
    return {**_SNAPSHOT["devices"][0], "address": address}  # type: ignore[index]


def _panel(uid: str, state: str = "disarmed", modes: list[str] | None = None) -> dict[str, Any]:
    return {
        "unique_id": uid,
        "zone_id": uid,
        "name": f"Zone {uid}",
        "category": "alarm_control_panel",
        "state": state,
        "available": True,
        "supported_modes": ["full"] if modes is None else modes,
        "code_arm_required": False,
        "code_disarm_required": False,
    }


def _panel_push(uid: str, state: str) -> dict[str, Any]:
    keys = ("unique_id", "zone_id", "name", "state", "available", "code_arm_required", "code_disarm_required")
    entity = _panel(uid, state)
    return {key: entity[key] for key in keys} | {"removed": False}


class _Daemon:
    """The daemon's state, its REST answers and its event stream."""

    def __init__(self) -> None:
        self.devices = {"VCU0001": _device("VCU0001")}
        self.panels = {"p1": _panel("p1")}
        self.sysvars: list[dict[str, Any]] = []
        self.ready = True
        self.fail_snapshots = 0
        self.refuse_zones: set[str] = set()
        self.refuse_stream = False
        self.refuse_status = 503
        self.resume_answer: dict[str, Any] | None = None
        self.interfaces: list[dict[str, Any]] = list(_SNAPSHOT["interfaces"])  # type: ignore[call-overload]
        self.refuse_cdps: dict[str, int] = {}
        self.cdps_refusal: Callable[[], web.Response] = lambda: self._problem(500, "internal", "broken device")
        self.requests: Counter[str] = Counter()
        self.on_snapshot: Callable[[], None] = lambda: None
        self.sockets: list[web.WebSocketResponse] = []
        self.subscribes: list[dict[str, Any]] = []
        self.port = 0
        self._seq = 0
        self._sends: set[asyncio.Task[None]] = set()

    def raise_alarm(self) -> None:
        self.change_panel("p1", "triggered")

    def change_panel(self, uid: str, state: str) -> None:
        self.panels[uid] = {**self.panels.get(uid, _panel(uid)), "state": state}
        self._push("alarm.panel_changed", f"alarm.{uid}", _panel_push(uid, state))

    def _push(self, type_: str, topic: str, payload: dict[str, Any]) -> None:
        self._seq += 1
        frame = {"topic": topic, "type": type_, "ts": _NOW, "seq": self._seq, "kind": "change", "payload": payload}
        for ws in self.sockets:
            task = asyncio.ensure_future(ws.send_json(frame))
            self._sends.add(task)
            task.add_done_callback(self._sends.discard)

    async def rest(self, request: web.Request) -> web.StreamResponse:
        path = request.path.removeprefix("/api/v1")
        self.requests[path] += 1
        if path.endswith(("/arm", "/disarm")):
            zone = path.split("/")[3]
            if zone in self.refuse_zones:
                return self._problem(422, "validation_failed", "blocked by an open window")
            return web.json_response({"state": "armed", "bypassed": [], "exit_delay_s": 0})
        if path == "/snapshot":
            # What is in the answer is fixed before the test's change happens.
            devices, sysvars = list(self.devices.values()), list(self.sysvars)
            if self.fail_snapshots:
                self.fail_snapshots -= 1
                return self._problem(500, "internal", "restarting")
            self.on_snapshot()
            return web.json_response({**_SNAPSHOT, "devices": devices, "sysvars": sysvars})
        if path == "/alarm/panels":
            panels = list(self.panels.values())
            self.on_panels()
            return web.json_response(panels)
        if path.startswith("/devices/"):
            address = path.split("/")[2]
            if address not in self.devices:
                return self._problem(404, "not_found", "no such device")
            if path.endswith(("/cdps", "/calc-dps")):
                if self.refuse_cdps.get(address):
                    self.refuse_cdps[address] -= 1
                    return self.cdps_refusal()
                return web.json_response([])
            if path.endswith("/data-points"):
                return web.json_response(_DATA_POINTS)
            return web.json_response({**self.devices[address], "channels": _DEVICE_DETAIL["channels"]})
        answers: dict[str, Any] = {
            "/info": {**_INFO, "capabilities": [*_INFO["capabilities"], "errors.problem_details.v1", "alarm.v1"]},  # type: ignore[misc]
            "/system/ccu": [{**_LITE_ENTRY, "readiness": {**_READY, "ready": self.ready}}],
            "/alarm/state": [],
            "/interfaces": self.interfaces,
        }
        if path in answers:
            return web.json_response(answers[path])
        return self._problem(404, "not_found", path)

    on_panels: Callable[[], None] = staticmethod(lambda: None)

    @staticmethod
    def _problem(status: int, code: str, title: str) -> web.Response:
        return web.json_response(
            {"type": f"https://openccu-loom.dev/errors/{code}", "title": title, "status": status, "code": code},
            status=status,
            content_type="application/problem+json",
        )

    async def stream(self, request: web.Request) -> web.StreamResponse:
        if self.refuse_stream:
            return web.Response(status=self.refuse_status)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": "hello", "epoch": "e1"})
        async for msg in ws:
            if msg.type is aiohttp.WSMsgType.TEXT and (frame := json.loads(msg.data)).get("op") == "subscribe":
                self.subscribes.append(frame)
                self.sockets.append(ws)
                await ws.send_json({"op": "subscribed", "topics": frame["topics"]})
                if "since" in frame and self.resume_answer is not None:
                    await ws.send_json(self.resume_answer)
        if ws in self.sockets:
            self.sockets.remove(ws)
        return ws


@pytest.fixture
async def daemon(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Daemon]:
    monkeypatch.setattr(client_module, "_REBOOTSTRAP_RETRY_SECONDS", (0.01, 0.02))
    monkeypatch.setattr(client_module, "_REBOOTSTRAP_COOLDOWN_SECONDS", 0.05)
    state = _Daemon()
    app = web.Application()
    app.router.add_get("/api/v1/events", state.stream)
    app.router.add_route("*", "/{tail:.*}", state.rest)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    await web.TCPSite(runner, host="127.0.0.1", port=0).start()
    state.port = runner.addresses[0][1]
    yield state
    await runner.cleanup()


@pytest.fixture
async def client(daemon: _Daemon) -> AsyncIterator[LoomClient]:
    config = LoomConfig(host="127.0.0.1", port=daemon.port, tls=False, auth=BearerAuth(token="testtoken1234"))
    async with LoomClient(config=config) as result:
        yield result


async def _until(predicate: Callable[[], object], *, timeout: float = 4.0) -> None:  # noqa: ASYNC109
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110 — polls state that has no event
            await asyncio.sleep(0.01)


def _state(client: LoomClient, uid: str = "p1") -> str | None:
    panel = client.store.get_alarm_panel(unique_id=uid)
    return None if panel is None else panel.state


# ---- between the snapshot and the first subscribe ----


async def test_an_alarm_during_the_first_walk_is_applied(daemon: _Daemon, client: LoomClient) -> None:
    daemon.on_panels = daemon.raise_alarm  # type: ignore[method-assign]
    assert await client.subscribe_events()
    await client.bootstrap()
    daemon.on_panels = lambda: None  # type: ignore[method-assign]
    assert _state(client) == "disarmed"  # the answer was written before the alarm
    await client.start_events()
    await _until(lambda: _state(client) == "triggered")
    assert daemon.requests["/snapshot"] == 1


async def test_an_alarm_before_the_first_subscribe_is_read_again(daemon: _Daemon, client: LoomClient) -> None:
    await client.bootstrap()
    daemon.raise_alarm()  # nobody is subscribed yet
    await client.start_events()
    await _until(lambda: _state(client) == "triggered")


async def test_a_reconnect_without_a_cursor_reads_the_model_again(daemon: _Daemon, client: LoomClient) -> None:
    await client.subscribe_events()
    await client.bootstrap()
    await client.start_events()
    socket = daemon.sockets.pop()
    daemon.raise_alarm()  # sent to nobody
    await socket.close()
    await _until(lambda: _state(client) == "triggered")
    assert "since" not in daemon.subscribes[-1]


async def test_a_resumed_reconnect_does_not_walk(daemon: _Daemon, client: LoomClient) -> None:
    await client.subscribe_events()
    await client.bootstrap()
    await client.start_events()
    daemon.raise_alarm()
    await _until(lambda: _state(client) == "triggered")
    await daemon.sockets.pop().close()
    await _until(lambda: len(daemon.subscribes) == 2)
    await asyncio.sleep(0.05)
    assert daemon.subscribes[-1]["since"] == 1
    assert daemon.requests["/snapshot"] == 1


async def test_a_stream_that_does_not_open_does_not_stop_the_start(daemon: _Daemon, client: LoomClient) -> None:
    daemon.refuse_stream = True
    assert not await client.subscribe_events(timeout=0.05)
    await client.bootstrap()
    await client.start_events()
    assert not client.connected
    daemon.raise_alarm()
    daemon.refuse_stream = False
    await _until(lambda: _state(client) == "triggered")


async def test_a_loss_while_events_are_held_is_acted_on_later(daemon: _Daemon, client: LoomClient) -> None:
    await client.subscribe_events()
    await client.bootstrap()
    await client._on_replay_lost(-1)
    assert client._rebootstrap_task is None
    await client.start_events()
    await _until(lambda: daemon.requests["/snapshot"] == 2)


# ---- the repeated walk ----


async def test_a_failed_walk_is_repeated(daemon: _Daemon, client: LoomClient) -> None:
    await client.bootstrap()
    hooks: list[int] = []

    async def hook() -> None:
        hooks.append(1)

    client.set_rebootstrap_hook(hook)
    daemon.raise_alarm()
    failures = 3

    async def failing_bootstrap(**_kwargs: Any) -> None:
        nonlocal failures
        if failures:
            failures -= 1
            raise RuntimeError("restarting")
        await LoomClient.bootstrap(client)

    client.bootstrap = failing_bootstrap  # type: ignore[method-assign]
    await client._on_replay_lost(1)
    assert client._rebootstrap_task is not None
    await asyncio.wait_for(client._rebootstrap_task, timeout=3)
    assert (failures, _state(client), hooks) == (0, "triggered", [1])


async def test_the_waits_between_the_walks_grow_and_end_with_close(
    daemon: _Daemon, client: LoomClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def wait(delay: float) -> None:
        waits.append(delay)
        await real_sleep(0 if len(waits) < 5 else 60)

    async def failing_bootstrap(**_kwargs: Any) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(client_module, "_REBOOTSTRAP_RETRY_SECONDS", (5.0, 15.0, 300.0))
    client._wait_to_retry = wait  # type: ignore[method-assign]
    client.bootstrap = failing_bootstrap  # type: ignore[method-assign]
    await client._on_replay_lost(1)
    task = client._rebootstrap_task
    assert task is not None
    while len(waits) < 5:
        await real_sleep(0.005)
    assert waits == [5.0, 15.0, 300.0, 300.0, 300.0]
    await client.close()
    assert task.cancelled()


async def test_a_loss_after_the_snapshot_was_read_is_walked_for(daemon: _Daemon, client: LoomClient) -> None:
    lost = False

    async def hook() -> None:
        nonlocal lost
        if not lost:
            lost = True
            daemon.raise_alarm()
            await client._on_replay_lost(2)

    await client.bootstrap()
    client.set_rebootstrap_hook(hook)
    await client._on_replay_lost(1)
    await _until(lambda: _state(client) == "triggered")
    assert daemon.requests["/snapshot"] == 3


# ---- what vanished ----


async def _walk_again(client: LoomClient) -> None:
    await client._on_replay_lost(1)
    assert client._rebootstrap_task is not None
    await asyncio.wait_for(client._rebootstrap_task, timeout=3)


async def test_a_device_removed_meanwhile_leaves_the_store(daemon: _Daemon, client: LoomClient) -> None:
    daemon.devices["VCU0002"] = _device("VCU0002")
    await client.bootstrap()
    removed: list[str] = []

    async def on_removed(event: DeviceRemovedEvent) -> None:
        removed.append(event.payload.device_address)

    client.events.subscribe(event_type=DeviceRemovedEvent, handler=on_removed)
    del daemon.devices["VCU0002"]
    await _walk_again(client)
    assert [device.address for device in client.store.devices] == ["VCU0001"]
    assert removed == ["VCU0002"]


@pytest.mark.parametrize("why", ["not_ready", "still_there", "interface_absent"])
async def test_a_device_missing_for_another_reason_stays(daemon: _Daemon, client: LoomClient, why: str) -> None:
    daemon.devices["VCU0002"] = _device("VCU0002")
    if why == "interface_absent":
        daemon.devices["VCU0002"]["interface_id"] = "home:BidCos-RF"
    await client.bootstrap()
    gone = daemon.devices.pop("VCU0002")
    if why == "not_ready":
        # Already past the wait for readiness, whose timeout is not fatal.
        client.wait_until_ready = lambda **_: asyncio.sleep(0, True)  # type: ignore[method-assign]
        daemon.ready = False
    if why == "still_there":
        daemon.on_snapshot = lambda: daemon.devices.update({"VCU0002": gone})
    await _walk_again(client)
    assert client.store.get_device(address="VCU0002") is not None


async def test_a_system_variable_removed_meanwhile_leaves_the_store(daemon: _Daemon, client: LoomClient) -> None:
    def sysvar(name: str) -> dict[str, Any]:
        return {"name": name, "value_type": "LOGIC", "observed": True, "central": "home", "unique_id": name}

    daemon.sysvars = [sysvar("A"), sysvar("B")]
    await client.bootstrap()
    assert client.store.get_sysvar(name="B") is not None
    daemon.sysvars = [sysvar("A")]
    await _walk_again(client)
    assert [v.name for v in client.store.sysvars] == ["A"]


# ---- bounds ----


def _created(address: str, *, central: str = "home") -> DeviceCreatedEvent:
    payload = DeviceCreatedPayload.model_validate(
        {
            "central": central,
            "interface_id": "home:HmIP-RF",
            "device_address": address,
            "model": "HmIP-PSM",
            "firmware": "1.0.0",
            "rx_modes": [],
            "source": "NEW",
        }
    )
    return DeviceCreatedEvent(seq=1, kind=Kind.change, ts=_NOW, payload=payload)


async def test_an_announced_device_is_read_once(daemon: _Daemon, client: LoomClient) -> None:
    await client.bootstrap()
    daemon.devices["NEW"] = _device("NEW")
    for _ in range(50):
        await client._on_device_created(_created("NEW"))
    assert len(client._bg_tasks) == 1
    await _until(lambda: not client._bg_tasks)
    assert daemon.requests["/devices/NEW"] == 1


async def test_a_flood_of_new_devices_becomes_one_walk(
    daemon: _Daemon, client: LoomClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.bootstrap()
    monkeypatch.setattr(client_module, "_MAX_PENDING_RECONCILES", 10)
    for index in range(200):
        await client._on_device_created(_created(f"X{index}"))
    assert len(client._bg_tasks) == 10
    assert client._rebootstrap_task is not None
    await asyncio.wait_for(client._rebootstrap_task, timeout=3)
    assert daemon.requests["/snapshot"] == 2


async def test_a_device_of_another_central_is_not_read(daemon: _Daemon, client: LoomClient) -> None:
    await client.bootstrap()
    await client._on_device_created(_created("OTHER", central="second"))
    assert not client._bg_tasks


def test_the_log_of_an_unreadable_payload_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    envelope = WsEnvelope.model_validate(
        {
            "topic": "device.x.lifecycle",
            "type": "device.created",
            "ts": _NOW,
            "seq": 1,
            "kind": "change",
            "payload": {"central": 1, "rx_modes": [{"x": "y" * 40}] * 5000},
        }
    )
    event_from_envelope(envelope=envelope)
    assert 0 < len(caplog.text) < 1500


# ---- a zone created at runtime, and the master panel ----


async def _publish_panel(client: LoomClient, uid: str) -> None:
    event = AlarmPanelChangedEvent(
        seq=1,
        kind=Kind.change,
        ts=_NOW,
        payload=AlarmPanelChangedPayload.model_validate(_panel_push(uid, "disarmed")),
    )
    await client.events.publish(event=event)


async def _with_master(daemon: _Daemon, client: LoomClient) -> Any:
    daemon.panels["master"] = {**_panel("master"), "master": True}
    daemon.panels["p2"] = _panel("p2")
    await client.subscribe_events()
    await client.bootstrap()
    await client.start_events()
    master = client.store.get_alarm_panel(unique_id="master")
    assert master is not None
    assert master.is_master
    return master


async def test_a_new_zone_gets_its_modes(daemon: _Daemon, client: LoomClient) -> None:
    await _with_master(daemon, client)
    reads = daemon.requests["/alarm/panels"]
    daemon.panels["p3"] = _panel("p3", modes=["full", "night"])
    for _ in range(5):
        await _publish_panel(client, "p3")
    panel = client.store.get_alarm_panel(unique_id="p3")
    assert panel is not None
    await _until(lambda: panel.supported_modes == ("full", "night"))
    assert daemon.requests["/alarm/panels"] == reads + 1


async def test_a_new_zone_that_cannot_be_read_is_asked_for_once(daemon: _Daemon, client: LoomClient) -> None:
    await _with_master(daemon, client)
    reads = daemon.requests["/alarm/panels"]
    for _ in range(5):
        await _publish_panel(client, "ghost")
        await asyncio.sleep(0.02)
    assert daemon.requests["/alarm/panels"] == reads + 1


async def test_the_master_arms_every_zone_and_names_those_that_refused(daemon: _Daemon, client: LoomClient) -> None:
    master = await _with_master(daemon, client)
    daemon.refuse_zones = {"p1"}
    with pytest.raises(LoomAlarmZonesError, match="Zone p1.*open window") as raised:
        await master.arm(mode="full")
    assert list(raised.value.errors) == ["Zone p1"]
    assert daemon.requests["/alarm/zones/p2/arm"] == 1
    with pytest.raises(LoomAlarmZonesError, match="Zone p1"):
        await master.disarm()
    assert daemon.requests["/alarm/zones/p2/disarm"] == 1


async def test_the_master_reads_unknown_modes_before_it_arms(daemon: _Daemon, client: LoomClient) -> None:
    master = await _with_master(daemon, client)
    daemon.panels["p3"] = _panel("p3")
    client.store.apply_alarm_panel_changed(
        payload=AlarmPanelChangedPayload.model_validate(_panel_push("p3", "disarmed"))
    )
    await master.arm(mode="full")
    assert daemon.requests["/alarm/zones/p3/arm"] == 1


async def test_the_master_names_a_zone_whose_modes_stay_unknown(
    daemon: _Daemon, client: LoomClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    master = await _with_master(daemon, client)
    client.store.apply_alarm_panel_changed(
        payload=AlarmPanelChangedPayload.model_validate(_panel_push("p3", "disarmed"))
    )

    async def unreadable() -> None:
        raise BaseLoomException("unreachable")

    monkeypatch.setattr(client.store, "refresh_alarm_panels", unreadable)
    with pytest.raises(LoomAlarmZonesError, match="Zone p3"):
        await master.arm(mode="full")
    assert daemon.requests["/alarm/zones/p1/arm"] == 1
    assert daemon.requests["/alarm/zones/p2/arm"] == 1


async def test_a_mode_no_zone_offers_is_an_error(daemon: _Daemon, client: LoomClient) -> None:
    master = await _with_master(daemon, client)
    with pytest.raises(LoomAlarmZonesError, match="no alarm zone offers"):
        await master.arm(mode="custom")


async def test_a_mode_some_zones_do_not_offer_is_no_error(daemon: _Daemon, client: LoomClient) -> None:
    daemon.panels["p1"] = _panel("p1", modes=["night"])
    master = await _with_master(daemon, client)
    await master.arm(mode="full")
    assert daemon.requests["/alarm/zones/p1/arm"] == 0
    assert daemon.requests["/alarm/zones/p2/arm"] == 1


async def test_close_ends_everything(daemon: _Daemon, client: LoomClient) -> None:
    daemon.fail_snapshots = 1000
    await client.start_events()
    await client._on_replay_lost(1)
    await asyncio.sleep(0.05)
    await client.close()
    count = daemon.requests["/snapshot"]
    await asyncio.sleep(0.1)
    assert daemon.requests["/snapshot"] == count
    assert client._rebootstrap_task is None


async def test_panels_leave_with_the_alarm_subsystem(daemon: _Daemon, client: LoomClient) -> None:
    """A daemon that comes back without its alarm subsystem leaves no panel showing its last state."""
    await client.subscribe_events()
    await client.bootstrap()
    assert _state(client) is not None

    async def _no_surface() -> Any:
        raise LoomNotFoundError(status=404, problem=None, raw_body="", method="GET", url="/alarm/panels")

    client.alarm.list_panels = _no_surface  # type: ignore[method-assign]
    await client.bootstrap()
    assert not client.store.alarm_panels
