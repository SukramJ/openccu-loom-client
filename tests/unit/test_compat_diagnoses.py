# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Diagnoses — the daemon's open set as openccu-data's backend-neutral object (openccu-loom ADR 0098).

The compat central loads ``GET /diagnoses`` at start and after every
reconnect, applies ``diagnosis.changed`` on top, and publishes each change of
the open set as a ``DiagnosesChangedEvent``. Driven through ``start()`` so the
subscriptions under test are the ones production installs; only the
network-heavy bring-up is stubbed.
"""

from __future__ import annotations

import copy
from typing import Any

from openccu_data.diagnosis import DiagnosisObject
import pytest

from openccu_loom_client.compat.aiohomematic.central.events import DiagnosesChangedEvent
from openccu_loom_client.events import ConnectionStateChangedEvent, DiagnosisChangedEvent
from openccu_loom_client.exceptions import LoomHttpError
from openccu_loom_client.wire.rest import Diagnosis, WsEnvelopeKind as Kind
from tests.helpers import MockDaemon
from tests.unit.test_compat_central_adapter import _BASE, _INFO, _LITE_ENTRY, _make_config, _wait_for

_DIAGNOSES = f"{_BASE}/diagnoses"


def _wire(key: str, *, code: str = "ccu-unreachable", state: str = "open", central: str = "home") -> dict[str, Any]:
    return {
        "key": f"{central}/ccu-reachability/{key}",
        "code": code,
        "parent": [],
        "kind": "ccu-reachability",
        "severity": "error",
        "responsibility": "environment",
        "shared": [],
        "likely": False,
        "scope": {"central": central},
        "placeholders": {"central": central, "host": "192.0.2.10"},
        "state": state,
        "since": "2026-12-16T20:30:33.123456789Z",
    }


def _push(raw: dict[str, Any]) -> DiagnosisChangedEvent:
    return DiagnosisChangedEvent(
        seq=1, kind=Kind.change, ts="2026-12-16T20:30:34Z", payload=Diagnosis.model_validate(raw)
    )


def _codes(central: Any) -> dict[str, str]:
    return {key.rsplit("/", 1)[-1]: d.code for key, d in central.diagnoses.items()}


async def _started(
    *, mock_daemon: MockDaemon, monkeypatch: pytest.MonkeyPatch, snapshots: list[list[dict[str, Any]]]
) -> tuple[Any, list[DiagnosesChangedEvent]]:
    """Start an adapter whose successive ``GET /diagnoses`` reads answer ``snapshots`` in order."""
    mock_daemon.get(f"{_BASE}/info", payload=_INFO)
    mock_daemon.get(f"{_BASE}/system/ccu", payload=[_LITE_ENTRY])
    mock_daemon.get(f"{_BASE}/interfaces", payload=[])
    for snapshot in snapshots:
        mock_daemon.get(_DIAGNOSES, payload={"items": snapshot})
    central = await _make_config(mock_daemon=mock_daemon).create_central()
    seen: list[DiagnosesChangedEvent] = []

    async def _record(*, event: DiagnosesChangedEvent) -> None:
        seen.append(event)

    # Subscribed before start(), the way the integration does it.
    central.event_bus.subscribe(event_type=DiagnosesChangedEvent, event_key=None, handler=_record)

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    for target, attr in (
        (central.client_coordinator, "refresh"),
        (central._client, "wait_until_ready"),
        (central._client, "subscribe_events"),
        (central._client, "start_events"),
        (central, "_bootstrap_model"),
        (central.query_facade, "prefetch_un_ignore_candidates"),
        (central, "_emit_data_points_created"),
        (central, "_hub_reconcile_loop"),
        (central._held_devices, "sync"),
    ):
        monkeypatch.setattr(target, attr, _noop)
    await central.start()
    await central._looper.block_till_done()
    return central, seen


def _reads(mock_daemon: MockDaemon) -> int:
    return sum(1 for r in mock_daemon.requests if r.method == "GET" and r.path == _DIAGNOSES)


class TestSnapshot:
    """The open set is loaded at start."""

    async def test_snapshot_load_on_connect(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        central, seen = await _started(
            mock_daemon=mock_daemon,
            monkeypatch=monkeypatch,
            snapshots=[[_wire("a"), _wire("b", code="ccu-auth-refused"), _wire("x", central="other")]],
        )
        try:
            assert _codes(central) == {"a": "ccu-unreachable", "b": "ccu-auth-refused"}, "other centrals filtered"
            assert len(seen) == 1
            assert seen[0].key == "home" or seen[0].central_name == central.name
            assert dict(seen[0].open) == dict(central.diagnoses)
        finally:
            await central.stop()

    async def test_an_entry_openccu_data_does_not_accept_is_skipped(
        self, mock_daemon: MockDaemon, monkeypatch, caplog
    ) -> None:
        malformed = _wire("b") | {"kind": ""}
        central, seen = await _started(
            mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[malformed, _wire("a")]]
        )
        try:
            assert _codes(central) == {"a": "ccu-unreachable"}
            assert len(seen) == 1
            assert "malformed diagnosis" in caplog.text
        finally:
            await central.stop()

    async def test_the_object_equals_openccu_data_parse_of_the_same_wire(
        self, mock_daemon: MockDaemon, monkeypatch
    ) -> None:
        """The handed-over object is openccu-data's type and compares equal to its own parse of the input."""
        raw = _wire("a")
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[raw]])
        try:
            (obj,) = central.diagnoses.values()
            assert type(obj) is DiagnosisObject
            assert obj == DiagnosisObject.from_wire(copy.deepcopy(raw))
        finally:
            await central.stop()

    async def test_daemon_without_the_endpoint_leaves_the_set_empty(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        mock_daemon.get(_DIAGNOSES, status=404, payload={"title": "not found"})
        central, seen = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[])
        try:
            assert not central.diagnoses
            assert not seen
        finally:
            await central.stop()


class TestBroadcast:
    """``diagnosis.changed`` is applied on top of the snapshot."""

    async def test_open_then_cleared(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        central, seen = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[]])
        try:
            await central._client.events.publish(event=_push(_wire("a")))
            assert await _wait_for(lambda: _codes(central) == {"a": "ccu-unreachable"})
            await central._client.events.publish(event=_push(_wire("a", state="cleared")))
            assert await _wait_for(lambda: not central.diagnoses)
            assert [[c.state for c in e.changes] for e in seen] == [["open"], ["cleared"]]
            assert dict(seen[-1].open) == {}
        finally:
            await central.stop()

    async def test_code_change_on_the_same_key(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[_wire("a")]])
        try:
            await central._client.events.publish(event=_push(_wire("a", code="ccu-not-answering")))
            assert await _wait_for(lambda: _codes(central) == {"a": "ccu-not-answering"})
        finally:
            await central.stop()

    async def test_other_central_is_ignored(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        central, seen = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[]])
        try:
            await central._client.events.publish(event=_push(_wire("x", central="other")))
            await central._client.events.publish(event=_push(_wire("a")))
            assert await _wait_for(lambda: bool(central.diagnoses))
            assert _codes(central) == {"a": "ccu-unreachable"}
            assert len(seen) == 1
        finally:
            await central.stop()


class TestReconnect:
    """A reconnect re-reads the snapshot, which heals a missed broadcast."""

    async def test_missed_broadcast_is_healed_by_the_reconnect_snapshot(
        self, mock_daemon: MockDaemon, monkeypatch
    ) -> None:
        central, seen = await _started(
            mock_daemon=mock_daemon,
            monkeypatch=monkeypatch,
            # While disconnected: a cleared, b opened — neither broadcast arrived.
            snapshots=[[_wire("a")], [_wire("b", code="ccu-auth-refused")]],
        )
        try:
            reads = _reads(mock_daemon)
            await central._client.events.publish(
                event=ConnectionStateChangedEvent(seq=0, kind=Kind.change, ts="2026-12-16T20:31:00Z", connected=True)
            )
            assert await _wait_for(lambda: _reads(mock_daemon) > reads), "the reconnect must re-read the snapshot"
            assert await _wait_for(lambda: _codes(central) == {"b": "ccu-auth-refused"})
            assert [(c.key.rsplit("/", 1)[-1], c.state) for c in seen[-1].changes] == [("a", "cleared"), ("b", "open")]
        finally:
            await central.stop()

    async def test_disconnect_does_not_re_read(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[_wire("a")]])
        try:
            reads = _reads(mock_daemon)
            await central._client.events.publish(
                event=ConnectionStateChangedEvent(seq=0, kind=Kind.change, ts="2026-12-16T20:31:00Z", connected=False)
            )
            await central._looper.block_till_done()
            assert _reads(mock_daemon) == reads
            assert _codes(central) == {"a": "ccu-unreachable"}
        finally:
            await central.stop()


class TestPublicReport:
    """The report an open diagnosis names is readable from the central, in its public variant only."""

    _REPORT_ID = "r-20261219-2"
    _PUBLIC = {
        "schema": "openccu-loom.report/v1",
        "id": _REPORT_ID,
        "kind": "ccu-reachability",
        "variant": "public",
        "scope": {"central": "home"},
        "trigger": "diagnosis",
        "start": "2026-12-19T08:00:00Z",
        "end": "2026-12-19T08:10:00Z",
        "outcome": "failed",
        "module": {"version": "0.121.0", "go_version": "go1.27.4", "os": "linux", "arch": "arm64"},
        "backend": {
            "system_type": "ccu",
            "host": "host-1a2b",
            "interfaces": [{"id": "home-HmIP-RF", "type": "HmIP-RF", "transport": "xmlrpc", "tls": False}],
        },
        "topology": {
            "listeners": [{"protocol": "xmlrpc", "bound": True}],
            "advertised_host_source": "override",
            "allow_list": True,
            "deployment": "docker",
        },
        "steps": [],
        "calls": [],
        "log": [],
        "findings": [],
    }

    async def test_asks_for_the_public_json(self, mock_daemon: MockDaemon, monkeypatch) -> None:
        mock_daemon.get(f"{_BASE}/diagnostic-reports/{self._REPORT_ID}", payload=self._PUBLIC)
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[_wire("a")]])
        try:
            report = await central.get_public_diagnostic_report(report_id=self._REPORT_ID)
        finally:
            await central.stop()

        [sent] = [r for r in mock_daemon.requests if r.path == f"{_BASE}/diagnostic-reports/{self._REPORT_ID}"]
        assert sent.query == {"variant": "public", "format": "json"}
        assert (report.id, report.variant.value, report.salt) == (self._REPORT_ID, "public", None)

    async def test_a_report_the_daemon_no_longer_holds_raises_its_404(
        self, mock_daemon: MockDaemon, monkeypatch
    ) -> None:
        mock_daemon.get(f"{_BASE}/diagnostic-reports/{self._REPORT_ID}", status=404, payload={"title": "not found"})
        central, _ = await _started(mock_daemon=mock_daemon, monkeypatch=monkeypatch, snapshots=[[_wire("a")]])
        try:
            with pytest.raises(LoomHttpError) as raised:
                await central.get_public_diagnostic_report(report_id=self._REPORT_ID)
        finally:
            await central.stop()
        assert raised.value.status == 404
