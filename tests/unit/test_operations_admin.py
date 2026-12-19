# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Coverage for the admin / ops operation modules.

One representative round-trip per module (auth, users, centrals,
config, diagnostics, backup, sessions, matter, visibility) plus the
system + devices admin extensions, exercised against an in-process
mock daemon so the paths and request shapes are pinned to the daemon
contract.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from openccu_loom_client.exceptions import LoomValidationError
from openccu_loom_client.operations import (
    BackupOperations,
    DiagnosticsOperations,
    SessionsOperations,
    SystemOperations,
    VisibilityOperations,
)
from openccu_loom_client.operations.devices import DevicesOperations
from openccu_loom_client.transport import HttpTransport
from openccu_loom_client.wire import DAEMON_API_VERSION
from openccu_loom_client.wire.rest import CCUReportKind, CCUReportVariant, StartupCaptureConfigWrite
from tests.helpers import MockDaemon

_INFO = {
    "version": "1.2.3",
    "api_version": DAEMON_API_VERSION,
    "commit": "deadbeef",
    "build_date": "2026-05-24T10:00:00Z",
    "addon_build": False,
    "started_at": "2026-05-24T10:01:00Z",
    "uptime": "PT60S",
    "capabilities": ["rest.v1"],
    "schema_digest": "sha256:test",
    "config_ui_url": "",
}

# The minimal ``SystemCCUEntry`` the daemon always fills in — everything a
# CCU only reports after a successful connect is added per test.
_CCU_ENTRY = {
    "name": "ccu-e2e",
    "host": "127.0.0.1",
    "available": True,
    "model": "CCU3",
    "version": "3.0",
    "hostname": "ccu",
    "serial": "ABC1234567",
    "url": "http://127.0.0.1",
    "is_ha_app": False,
    "configured_interfaces": [],
    # Required since types 0.1.55 / daemon api 2.19.0.
    "readiness": {
        "phase": "ready",
        "ready": True,
        "interfaces_loaded": 1,
        "interfaces_total": 1,
    },
}


@pytest.fixture
async def http(mock_daemon: MockDaemon) -> AsyncIterator[tuple[HttpTransport, MockDaemon]]:
    t = HttpTransport(config=mock_daemon.config, backoff_sequence=(0.0,))
    mock_daemon.get("/api/v1/info", payload=_INFO)
    await t.connect()
    yield t, mock_daemon
    await t.close()


class TestDiagnosticsOperations:
    async def test_values_cache_stats(self, http) -> None:
        t, mock = http
        mock.get(
            "/api/v1/admin/values-cache/stats",
            payload={
                "rows": 10,
                "value_json_bytes": 2048,
                "restored_rows": 10,
                "cast_failures": 0,
                "gc_rows_deleted": 0,
                "flush_batches": 1,
                "flushed_entries": 10,
            },
        )
        stats = await DiagnosticsOperations(transport=t).get_values_cache_stats()
        assert stats.rows == 10

    async def test_list_device_audit(self, http) -> None:
        t, mock = http
        mock.get(
            "/api/v1/devices/0001D3C99C3C93/audit",
            payload=[
                {
                    "id": 7,
                    "central": "ccu-a",
                    "timestamp": "2026-11-27T10:00:00Z",
                    "user": "token:ha",
                    "on_behalf_of": "Alex (ha:1f2e)",
                    "action": "paramset_write",
                    "device_address": "0001D3C99C3C93:1",
                }
            ],
        )
        since = datetime(2026, 11, 1, tzinfo=UTC)
        until = datetime(2026, 11, 28, tzinfo=UTC)
        rows = await DiagnosticsOperations(transport=t).list_device_audit(
            address="0001D3C99C3C93", op="paramset", since=since, until=until, limit=50, offset=10
        )
        assert [(r.id, r.on_behalf_of, r.central) for r in rows] == [(7, "Alex (ha:1f2e)", "ccu-a")]
        assert mock.requests[-1].query == {
            "op": "paramset",
            "since": "2026-11-01T00:00:00+00:00",
            "until": "2026-11-28T00:00:00+00:00",
            "limit": "50",
            "offset": "10",
        }

    async def test_list_device_audit_sends_no_filters_by_default(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/devices/A1/audit", payload=[])
        assert await DiagnosticsOperations(transport=t).list_device_audit(address="A1") == []
        assert mock.requests[-1].query == {}

    async def test_list_device_audit_refuses_a_naive_time(self, http) -> None:
        t, _ = http
        with pytest.raises(ValueError, match="since must be timezone-aware"):
            await DiagnosticsOperations(transport=t).list_device_audit(address="A1", since=datetime(2026, 11, 1))

    async def test_set_log_level(self, http) -> None:
        t, mock = http
        mock.put("/api/v1/diagnostics/log-level", payload={"level": "debug"})
        result = await DiagnosticsOperations(transport=t).set_log_level(level="debug")
        assert result["level"] == "debug"

    async def test_metrics_returns_bytes(self, http) -> None:
        t, mock = http
        mock.get(
            "/api/v1/metrics",
            body=b"# HELP up\nup 1\n",
            content_type="text/plain",
        )
        raw = await DiagnosticsOperations(transport=t).get_metrics()
        assert raw == b"# HELP up\nup 1\n"

    async def test_list_incidents_returns_the_array(self, http) -> None:
        """
        GET /incidents is a JSON array of Incident, newest first.

        ``dict(payload)`` over that array raised "dictionary update sequence
        element #0 has length 6" as soon as the daemon held one incident,
        which broke Home Assistant's config-entry diagnostics.
        """
        t, mock = http
        incidents = [
            {
                "id": "2",
                "when": "2026-11-12T07:00:00Z",
                "component": "home/home-HmIP-RF",
                "severity": "warning",
                "summary": "ping/pong: pending TTL exceeded",
                "detail": "x",
            },
            {
                "id": "1",
                "when": "2026-11-12T06:00:00Z",
                "component": "home",
                "severity": "error",
                "summary": "circuit_breaker_tripped",
                "detail": "",
            },
        ]
        mock.get("/api/v1/incidents", payload=incidents)
        assert await DiagnosticsOperations(transport=t).list_incidents() == incidents

    async def test_list_incidents_tolerates_a_non_array(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/incidents", payload={})
        assert await DiagnosticsOperations(transport=t).list_incidents() == []

    # A CCU report's head and its full body as the daemon's contract
    # (CCUReportHead, CCUReport) requires them; optional sections left out.
    _REPORT_HEAD = {
        "id": "r-20261219-1",
        "kind": "ccu-reachability",
        "scope": {"central": "home", "interface_id": "home-HmIP-RF"},
        "trigger": "offline",
        "start": "2026-12-19T08:00:00Z",
        "end": "2026-12-19T08:05:00Z",
        "outcome": "failed",
        "code": "callback-unreachable-from-ccu",
        "pinned": True,
    }
    _REPORT = {
        "schema": "openccu-loom.report/v1",
        "id": "r-20261219-2",
        "kind": "command",
        "variant": "full",
        "scope": {"central": "home"},
        "trigger": "on-demand",
        "start": "2026-12-19T08:00:00Z",
        "end": "2026-12-19T08:10:00Z",
        "outcome": "succeeded",
        "module": {"version": "0.121.0", "go_version": "go1.27.4", "os": "linux", "arch": "arm64"},
        "backend": {
            "system_type": "ccu",
            "host": "ccu.local",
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
        "salt": "c0ffee",
    }

    async def test_list_ccu_reports_sends_only_the_set_filters(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/diagnostic-reports", payload={"items": [self._REPORT_HEAD]})
        heads = await DiagnosticsOperations(transport=t).list_ccu_reports(
            central="home", code="callback-unreachable-from-ccu"
        )
        assert mock.requests[-1].query == {"central": "home", "code": "callback-unreachable-from-ccu"}
        assert [(h.id, h.code, h.pinned) for h in heads] == [("r-20261219-1", "callback-unreachable-from-ccu", True)]

    async def test_list_ccu_reports_unfiltered(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/diagnostic-reports", payload={"items": []})
        assert await DiagnosticsOperations(transport=t).list_ccu_reports() == []
        assert mock.requests[-1].query == {}

    async def test_cut_ccu_report_posts_only_the_set_fields(self, http) -> None:
        """A field left out stays out of the body, so the daemon applies its own default (600 s window)."""
        t, mock = http
        mock.post("/api/v1/diagnostic-reports", payload=self._REPORT)
        report = await DiagnosticsOperations(transport=t).cut_ccu_report(
            central="home", kind=CCUReportKind.command, address="00021BE9957782:4"
        )
        sent = mock.requests[-1]
        assert sent.method == "POST"
        assert sent.json() == {"central": "home", "kind": "command", "address": "00021BE9957782:4"}
        assert (report.id, report.kind, report.salt) == ("r-20261219-2", "command", "c0ffee")

    async def test_get_ccu_report_asks_for_json_in_the_public_variant_by_default(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/diagnostic-reports/r-20261219-2", payload=self._REPORT)
        report = await DiagnosticsOperations(transport=t).get_ccu_report(report_id="r-20261219-2")
        assert mock.requests[-1].query == {"variant": "public", "format": "json"}
        assert report.schema_.value == "openccu-loom.report/v1"

    async def test_get_ccu_report_markdown_returns_the_text(self, http) -> None:
        t, mock = http
        text = "# Diagnose: Rückruf nicht erreichbar\n"
        mock.get(
            "/api/v1/diagnostic-reports/r-20261219-2",
            body=text.encode("utf-8"),
            content_type="text/markdown",
        )
        got = await DiagnosticsOperations(transport=t).get_ccu_report_markdown(
            report_id="r-20261219-2", variant=CCUReportVariant.full
        )
        assert mock.requests[-1].query == {"variant": "full", "format": "markdown"}
        assert got == text


class TestBackupOperations:
    async def test_list_backups_returns_entries(self, http) -> None:
        # GET /backups is a JSON array of BackupEntry — the body is a list, not
        # an object, so it must parse into a list of models.
        t, mock = http
        mock.get(
            "/api/v1/backups",
            payload=[
                {"id": "bk-1", "central": "home", "bytes": 2048, "created_at": "2026-08-17T00:00:00Z"},
                {"id": "bk-2", "central": "home", "bytes": 4096, "created_at": "2026-08-17T01:00:00Z"},
            ],
        )
        entries = await BackupOperations(transport=t).list_backups()
        assert [e.id for e in entries] == ["bk-1", "bk-2"]
        assert entries[0].bytes == 2048

    async def test_download_backup_returns_bytes(self, http) -> None:
        t, mock = http
        mock.get(
            "/api/v1/backups/b1/download",
            body=b"SBK-ARCHIVE",
            content_type="application/octet-stream",
        )
        raw = await BackupOperations(transport=t).download_backup(backup_id="b1")
        assert raw == b"SBK-ARCHIVE"

    async def test_restore_backup(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/backups/b1/restore", status=202)
        await BackupOperations(transport=t).restore_backup(backup_id="b1")

    async def test_storage_info_reports_the_archive_directory(self, http) -> None:
        # api 7.3.0: the path is not derivable client-side — backup.dir is
        # empty in the common case and a CCU add-on resolves it per start.
        t, mock = http
        mock.get(
            "/api/v1/backups/storage",
            payload={"dir": "/data/backups", "available": True, "count": 2, "bytes": 6144},
        )
        info = await BackupOperations(transport=t).get_storage_info()
        assert info.dir == "/data/backups"
        assert info.available is True
        assert info.count == 2
        assert info.bytes == 6144

    async def test_storage_info_reports_an_unavailable_backend(self, http) -> None:
        # No storage wired at all: the empty backup list then says nothing
        # about the CCU, and the consumer must be able to tell the two apart.
        t, mock = http
        mock.get("/api/v1/backups/storage", payload={"available": False, "count": 0, "bytes": 0})
        info = await BackupOperations(transport=t).get_storage_info()
        assert info.available is False
        assert info.dir is None

    async def test_delete_backup(self, http) -> None:
        t, mock = http
        mock.delete("/api/v1/backups/b1", status=204)
        await BackupOperations(transport=t).delete_backup(backup_id="b1")
        assert (mock.requests[-1].method, mock.requests[-1].path) == ("DELETE", "/api/v1/backups/b1")

    async def test_upload_backup_sends_multipart_and_returns_archive_facts(self, http) -> None:
        # api 3.10.0: an externally produced .sbk is imported through a
        # multipart file part, and the daemon answers with the stored
        # BackupEntry plus what it read out of the archive.
        t, mock = http
        mock.post(
            "/api/v1/backups/upload",
            status=201,
            payload={
                "id": "imported-1",
                "central": "home",
                "bytes": 11,
                "created_at": "2026-07-30T10:00:00Z",
                "firmware_version": "3.89.8",
                "product": "OpenCCU",
            },
        )
        entry = await BackupOperations(transport=t).upload_backup(content=b"SBK-ARCHIVE", filename="ccu.sbk")
        assert entry["id"] == "imported-1"
        assert entry["firmware_version"] == "3.89.8"
        sent = mock.requests[-1]
        assert sent.headers["Content-Type"].startswith("multipart/form-data")
        # The part carries the caller's filename under the daemon's "file" field.
        assert b'name="file"' in sent.body
        assert b'filename="ccu.sbk"' in sent.body
        assert b"SBK-ARCHIVE" in sent.body

    async def test_upload_backup_maps_a_rejected_archive_to_a_typed_error(self, http) -> None:
        # 422 = not a CCU system backup. The daemon problem+json path must
        # work on the upload route too — otherwise "wrong file picked"
        # surfaces as an untyped transport failure.
        t, mock = http
        mock.post(
            "/api/v1/backups/upload",
            status=422,
            payload={
                "type": "https://openccu-loom.dev/errors/validation",
                "title": "Not a CCU system backup",
                "status": 422,
            },
        )
        with pytest.raises(LoomValidationError) as err:
            await BackupOperations(transport=t).upload_backup(content=b"nonsense")
        assert err.value.status == 422


class TestSessionsOperations:
    async def test_acquire_sends_key(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/sessions/edit", payload={"key": "cfg:north", "held": True})
        result = await SessionsOperations(transport=t).acquire(key="cfg:north")
        assert result["held"] is True

    async def test_release_names_the_lock_and_proves_ownership(self, http) -> None:
        # DELETE /sessions/edit has always demanded key + token; api 6.0.0
        # finally declares it — pin that the client sends both.
        t, mock = http
        mock.delete("/api/v1/sessions/edit", status=204)
        await SessionsOperations(transport=t).release(key="cfg:north", token="tok-abc")
        assert mock.requests[-1].json() == {"key": "cfg:north", "token": "tok-abc"}

    async def test_heartbeat_carries_the_same_body(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/sessions/edit/heartbeat", payload={"key": "cfg:north", "token": "tok-abc"})
        result = await SessionsOperations(transport=t).heartbeat(key="cfg:north", token="tok-abc")
        assert result["key"] == "cfg:north"
        assert mock.requests[-1].json() == {"key": "cfg:north", "token": "tok-abc"}


class TestVisibilityOperations:
    async def test_get_unignore(self, http) -> None:
        t, mock = http
        mock.get("/api/v1/visibility/unignore", payload={"centrals": []})
        result = await VisibilityOperations(transport=t).get_unignore()
        assert result.centrals == []


class TestSystemAdminExtensions:
    async def test_restart(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/system/restart", payload={"status": "restarting"})
        result = await SystemOperations(transport=t).restart()
        assert result["status"] == "restarting"

    async def test_set_startup_capture_uses_the_write_shape(self, http) -> None:
        # api 6.0.0 splits read and write: an omitted ``anonymise`` on the
        # write means *true* (the privacy-preserving default), while the
        # response always carries the effective value.
        t, mock = http
        mock.put(
            "/api/v1/system/startup-capture",
            payload={"enabled": True, "duration_seconds": 300, "anonymise": True},
        )
        result = await SystemOperations(transport=t).set_startup_capture(
            config=StartupCaptureConfigWrite(enabled=True, duration_seconds=300)
        )
        # The client serialises the write shape's default explicitly
        # (``anonymise: true`` — the same meaning as omitting it), and the
        # read shape reports the effective value back.
        assert mock.requests[-1].json() == {"enabled": True, "duration_seconds": 300, "anonymise": True}
        assert result.anonymise is True

    async def test_list_system_ccus_unwraps_entries_envelope(self, http) -> None:
        # The daemon returns {"entries": [...]}, not a bare list.
        t, mock = http
        mock.get("/api/v1/system/ccu", payload={"entries": [_CCU_ENTRY]})
        ccus = await SystemOperations(transport=t).list_system_ccus()
        assert [c.name for c in ccus] == ["ccu-e2e"]

    async def test_list_system_ccus_tolerates_bare_list(self, http) -> None:
        # Forward-compatibility: a bare list must still parse.
        t, mock = http
        mock.get("/api/v1/system/ccu", payload=[])
        assert await SystemOperations(transport=t).list_system_ccus() == []

    async def test_list_system_ccus_tolerates_a_daemon_without_features(self, http) -> None:
        # A daemon older than api 11.3 reports no per-central ``features``.
        # The entry must still parse, and the empty map it gets means "not
        # reported" — not "this central offers nothing".
        t, mock = http
        assert "features" not in _CCU_ENTRY
        mock.get("/api/v1/system/ccu", payload={"entries": [_CCU_ENTRY]})
        (ccu,) = await SystemOperations(transport=t).list_system_ccus()
        assert ccu.features == {}

    async def test_list_system_ccus_carries_the_features(self, http) -> None:
        # api 11.3.0: each central reports what it offers and why not.
        t, mock = http
        mock.get(
            "/api/v1/system/ccu",
            payload={
                "entries": [
                    {
                        **_CCU_ENTRY,
                        "system_type": "openccu-lite",
                        "features": {
                            "hub.sysvars": {"available": False, "reason": "not_supported_by_system"},
                            "system.reboot": {"available": False, "reason": "missing_scope", "scope": "power"},
                            "device.control": {"available": True},
                        },
                    }
                ]
            },
        )
        (ccu,) = await SystemOperations(transport=t).list_system_ccus()
        assert ccu.features["device.control"].available is True
        assert ccu.features["system.reboot"].scope == "power"
        assert ccu.features["hub.sysvars"].available is False

    async def test_list_system_ccus_carries_the_ccu_reported_facts(self, http) -> None:
        # api 3.5.0 / 3.8.0: security posture, astro position, time zone,
        # recovery availability and the CCU's own interface list ride along
        # on the same entry — the repair flow reads them from there.
        t, mock = http
        mock.get(
            "/api/v1/system/ccu",
            payload={
                "entries": [
                    {
                        **_CCU_ENTRY,
                        "auth_enabled": True,
                        "https_redirect_enabled": False,
                        "longitude": 8.6821,
                        "latitude": 50.1109,
                        "timezone": "Europe/Berlin",
                        "recovery_mode_supported": True,
                        "ccu_interfaces": [
                            {
                                "type": "HmIP-RF",
                                "address": "hmip",
                                "port": 2010,
                                "url": "http://127.0.0.1:2010",
                            }
                        ],
                    }
                ]
            },
        )
        (ccu,) = await SystemOperations(transport=t).list_system_ccus()
        assert ccu.auth_enabled is True
        assert ccu.https_redirect_enabled is False
        assert (ccu.longitude, ccu.latitude) == (8.6821, 50.1109)
        assert ccu.timezone == "Europe/Berlin"
        assert ccu.recovery_mode_supported is True
        assert ccu.ccu_interfaces is not None
        assert ccu.ccu_interfaces[0].port == 2010

    async def test_install_system_update_omits_the_body_by_default(self, http) -> None:
        # A pre-3.11.0 daemon must keep seeing the exact request shape it
        # validated before — the backup option is opt-in, never implied.
        t, mock = http
        mock.post("/api/v1/system/update/install", status=202)
        await SystemOperations(transport=t).install_system_update(central="home")
        sent = mock.requests[-1]
        assert sent.query == {"central": "home"}
        assert sent.body == b""

    async def test_install_system_update_can_request_a_backup_first(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/system/update/install", status=202)
        await SystemOperations(transport=t).install_system_update(central="home", backup_first=True)
        assert mock.requests[-1].json() == {"backup_first": True}


class TestSystemCCUMaintenance:
    """The CCU-hardware verbs (api 3.8.0 / 3.9.0) — not the daemon's own restart."""

    @pytest.mark.parametrize(
        ("verb", "path"),
        [
            ("reboot_ccu", "reboot"),
            ("poweroff_ccu", "poweroff"),
            ("restart_ccu_safe_mode", "safe-mode"),
            ("restart_ccu_recovery_mode", "recovery-mode"),
        ],
    )
    async def test_maintenance_verb_hits_its_route(self, http, verb: str, path: str) -> None:
        t, mock = http
        mock.post(f"/api/v1/system/ccu/home/{path}", status=202)
        await getattr(SystemOperations(transport=t), verb)(central="home")
        sent = mock.requests[-1]
        assert (sent.method, sent.path) == ("POST", f"/api/v1/system/ccu/home/{path}")

    async def test_central_name_is_path_encoded(self, http) -> None:
        # A central name is operator-chosen free text. Unencoded, the ``?``
        # would cut the path short and turn the rest into a query string —
        # the request would hit a different route entirely. The server
        # decodes it back, so the stub is registered on the decoded path.
        t, mock = http
        mock.post("/api/v1/system/ccu/haus?nord/reboot", status=202)
        await SystemOperations(transport=t).reboot_ccu(central="haus?nord")
        sent = mock.requests[-1]
        assert sent.path == "/api/v1/system/ccu/haus?nord/reboot"
        assert sent.query == {}

    async def test_set_ccu_position_sends_both_coordinates(self, http) -> None:
        t, mock = http
        mock.put("/api/v1/system/ccu/home/position", status=204)
        await SystemOperations(transport=t).set_ccu_position(central="home", longitude=8.6821, latitude=50.1109)
        sent = mock.requests[-1]
        assert sent.method == "PUT"
        assert sent.json() == {"longitude": 8.6821, "latitude": 50.1109}

    async def test_recovery_mode_on_an_unsupported_backend_raises(self, http) -> None:
        # 422 is the daemon saying the central's backend cannot host the
        # action (stock CCU3, CUxD, Homegear) — a caller must be able to
        # tell that apart from a transport failure.
        t, mock = http
        mock.post(
            "/api/v1/system/ccu/home/recovery-mode",
            status=422,
            payload={
                "type": "https://openccu-loom.dev/errors/validation",
                "title": "The central's backend cannot host this action",
                "status": 422,
            },
        )
        with pytest.raises(LoomValidationError):
            await SystemOperations(transport=t).restart_ccu_recovery_mode(central="home")


class TestDevicesAdminExtensions:
    async def test_accept_device(self, http) -> None:
        t, mock = http
        mock.post("/api/v1/devices/VCU9/accept", status=202)
        await DevicesOperations(transport=t).accept_device(address="VCU9")

    async def test_get_ui_schema(self, http) -> None:
        t, mock = http
        mock.get(
            "/api/v1/devices/VCU9/channels/1/ui-schema",
            payload={"fields": []},
        )
        schema = await DevicesOperations(transport=t).get_ui_schema(address="VCU9", channel=1)
        assert schema == {"fields": []}
