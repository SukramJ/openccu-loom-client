# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Diagnostics + observability REST operations.

Covers the admin diagnostics surface: per-subsystem log-level
overrides, log backfill, RAM-buffered capture, the RPC-session
recorder, incidents, diagnoses and the CCU diagnostic reports,
Prometheus metrics, the persistent VALUES-cache admin, the MQTT-stack
reload, and the audit ledger.

Most of these endpoints carry free-form JSON bodies in the daemon's
OpenAPI (``additionalProperties: true``), so they are typed as
``dict``. The ones that have a published schema (``ValuesCacheStats``,
``MQTTReloadResponse``, ``AuditEntry``) return their model.

The live SSE log tail (``GET /diagnostics/logs/stream``) is a
long-lived ``text/event-stream`` and is intentionally not wrapped by
this request/response transport; use the ``logs`` backfill instead.
Binary archive downloads use :meth:`HttpTransport.request_bytes`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from openccu_loom_client.operations._base import _OperationsBase, path_segment
from openccu_loom_client.wire.rest import (
    AuditEntry,
    CCUReport,
    CCUReportCutRequest,
    CCUReportFormat,
    CCUReportHead,
    CCUReportKind,
    CCUReportList,
    CCUReportVariant,
    Diagnosis,
    DiagnosisList,
    MQTTReloadResponse,
    ValuesCacheStats,
)

if TYPE_CHECKING:
    from datetime import datetime


class DiagnosticsOperations(_OperationsBase):
    """Diagnostics, log control, capture/recording, cache + audit."""

    # ---- composite dump ----

    async def get_diagnostics(self) -> dict[str, Any]:
        """Composite diagnostics dump. Wire: ``GET /diagnostics``."""
        payload = await self._transport.request(method="GET", path="/diagnostics")
        return dict(payload or {})

    async def get_wiring(self) -> list[dict[str, Any]]:
        """
        Return the seams the running daemon declared as it wired them.

        Wire: ``GET /diagnostics/wiring`` (admin, daemon api 7.7.0+).

        Each entry names the seam, the collaborator, whether it is a
        per-central observer or a once-only ordered attachment, the boot
        marks it must precede or follow, and what stops working when it
        is absent. ``violations`` lists the ordering constraints that
        were already broken when the seam attached — normally empty; a
        non-empty list is a wiring defect the daemon reports about
        itself, and nothing else about it looks wrong.

        An empty list is a valid answer and means the daemon wired none
        of them. It is not an error, which is why this endpoint never
        reports "unavailable" instead: a caller has to be able to tell
        "wired nothing" from "cannot say".

        A daemon older than api 7.7.0 has no such route and answers 404.
        """
        payload = await self._transport.request(method="GET", path="/diagnostics/wiring")
        if not isinstance(payload, list):
            return []
        return [dict(entry) for entry in payload if isinstance(entry, dict)]

    # ---- log levels ----

    async def get_log_level(self) -> dict[str, Any]:
        """Return the current global default log level. Wire: ``GET /diagnostics/log-level``."""
        payload = await self._transport.request(method="GET", path="/diagnostics/log-level")
        return dict(payload or {})

    async def set_log_level(self, *, level: str) -> dict[str, Any]:
        """
        Change the global default log level (admin).

        Wire: ``PUT /diagnostics/log-level``.
        """
        payload = await self._transport.request(
            method="PUT",
            path="/diagnostics/log-level",
            json_body={"level": level},
            allow_retry=True,
        )
        return dict(payload or {})

    async def get_log_levels(self) -> dict[str, Any]:
        """Active per-subsystem overrides. Wire: ``GET /diagnostics/log-levels``."""
        payload = await self._transport.request(method="GET", path="/diagnostics/log-levels")
        return dict(payload or {})

    async def set_log_level_override(self, *, path: str, level: str) -> None:
        """
        Install a per-subsystem override (admin).

        Wire: ``PUT /diagnostics/log-levels/{path}``.
        """
        await self._transport.request(
            method="PUT",
            path=f"/diagnostics/log-levels/{path_segment(path)}",
            json_body={"level": level},
            allow_retry=True,
        )

    async def remove_log_level_override(self, *, path: str) -> None:
        """
        Remove a per-subsystem override (admin).

        Wire: ``DELETE /diagnostics/log-levels/{path}``.
        """
        await self._transport.request(method="DELETE", path=f"/diagnostics/log-levels/{path_segment(path)}")

    # ---- log records ----

    async def get_logs(self, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Backfill recent log records (admin). Wire: ``GET /diagnostics/logs``."""
        payload = await self._transport.request(method="GET", path="/diagnostics/logs", params=params)
        return dict(payload or {})

    # ---- RAM-buffered capture ----

    async def start_capture(self, *, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Start a RAM-buffered log capture (admin). Wire: ``POST /diagnostics/capture``."""
        payload = await self._transport.request(
            method="POST", path="/diagnostics/capture", json_body=options or None, allow_retry=False
        )
        return dict(payload or {})

    async def list_captures(self) -> dict[str, Any]:
        """List active + archived captures (admin). Wire: ``GET /diagnostics/capture``."""
        payload = await self._transport.request(method="GET", path="/diagnostics/capture")
        return dict(payload or {})

    async def get_capture(self, *, capture_id: str) -> dict[str, Any]:
        """Capture metadata (admin). Wire: ``GET /diagnostics/capture/{id}``."""
        payload = await self._transport.request(method="GET", path=f"/diagnostics/capture/{path_segment(capture_id)}")
        return dict(payload or {})

    async def stop_capture(self, *, capture_id: str) -> dict[str, Any]:
        """Stop a running capture (admin). Wire: ``POST /diagnostics/capture/{id}/stop``."""
        payload = await self._transport.request(
            method="POST",
            path=f"/diagnostics/capture/{path_segment(capture_id)}/stop",
            allow_retry=False,
        )
        return dict(payload or {})

    async def download_capture(self, *, capture_id: str) -> bytes:
        """
        Download a capture archive (tar.gz, admin).

        Wire: ``GET /diagnostics/capture/{id}/download``.
        """
        return await self._transport.request_bytes(
            method="GET", path=f"/diagnostics/capture/{path_segment(capture_id)}/download"
        )

    # ---- RPC session recorder ----

    async def start_rpc_recording(self, *, options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """
        Start the XML/JSON/BIN-RPC session recorder (admin).

        Wire: ``POST /diagnostics/rpc-recording``.
        """
        payload = await self._transport.request(
            method="POST",
            path="/diagnostics/rpc-recording",
            json_body=options or None,
            allow_retry=False,
        )
        return list(payload or [])

    async def list_rpc_recordings(self) -> list[dict[str, Any]]:
        """RPC-recorder status per central (admin). Wire: ``GET /diagnostics/rpc-recording``."""
        payload = await self._transport.request(method="GET", path="/diagnostics/rpc-recording")
        return list(payload or [])

    async def stop_rpc_recording(self, *, options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """
        Stop the RPC session recorder (admin).

        Wire: ``POST /diagnostics/rpc-recording/stop``.
        """
        payload = await self._transport.request(
            method="POST",
            path="/diagnostics/rpc-recording/stop",
            json_body=options or None,
            allow_retry=False,
        )
        return list(payload or [])

    async def download_rpc_recording(self, *, central: str) -> bytes:
        """
        Download a recorded RPC trace (admin).

        Wire: ``GET /diagnostics/rpc-recording/{central}/download``.
        """
        return await self._transport.request_bytes(
            method="GET", path=f"/diagnostics/rpc-recording/{path_segment(central)}/download"
        )

    # ---- incidents / metrics ----

    async def clear_cache(self, *, kind: str = "global") -> None:
        """
        Clear the CCU-derivable caches and let the daemon re-pull them fresh.

        Wire: ``POST /admin/cache/clear`` with a ``CacheClearRequest``. This is
        the daemon analogue of aiohomematic's ``clear_all`` (device + paramset
        descriptions, device details, data cache) — a values-cache reset alone
        only covers a fraction of it.
        """
        await self._transport.request(
            method="POST",
            path="/admin/cache/clear",
            json_body={"kind": kind},
            allow_retry=False,
        )

    async def clear_incidents(self) -> None:
        """
        Drop the daemon's recorded incidents.

        Wire: ``DELETE /incidents``. The daemon owns the incident store, so the
        integration panel's "clear incidents" action has to reach it — a
        client-side no-op left the list unchanged and the button dead.
        """
        await self._transport.request(method="DELETE", path="/incidents", allow_retry=True)

    async def list_incidents(self) -> list[dict[str, Any]]:
        """
        Diagnostic incidents, newest first. Wire: ``GET /incidents``.

        The daemon answers with a JSON array of ``Incident`` (at most its
        default limit of 500); any other body reads as no incidents.
        """
        payload = await self._transport.request(method="GET", path="/incidents")
        return payload if isinstance(payload, list) else []

    async def list_diagnoses(self, *, central: str | None = None) -> list[Diagnosis]:
        """
        Return the open diagnoses, optionally of one central only.

        Wire: ``GET /diagnoses`` (daemon api 21.7.0, ADR 0098). This is the
        open set a consumer reconciles against; the ``diagnosis.changed``
        broadcast signals each change. A daemon that predates the endpoint
        answers 404, which surfaces as :class:`LoomNotFoundError`.
        """
        payload = await self._transport.request(
            method="GET", path="/diagnoses", params={"central": central} if central else None
        )
        return DiagnosisList.model_validate(payload or {"items": []}).items

    # ---- CCU diagnostic reports (daemon api 21.8.0, ADR 0098) ----

    async def list_ccu_reports(
        self, *, central: str | None = None, kind: str | None = None, code: str | None = None
    ) -> list[CCUReportHead]:
        """
        Return the heads of the CCU diagnostic reports the daemon keeps, newest first.

        Wire: ``GET /diagnostic-reports``. Each filter narrows the list when
        set: ``central``, ``kind`` (``ccu-reachability``, ``command``) and
        ``code``, the catalogue code of the report's diagnosis. The report
        behind an open diagnosis is ``pinned``. Matter reports are a separate
        list on the daemon (``GET /node/diagnostic-reports``).
        """
        params = {key: value for key, value in (("central", central), ("kind", kind), ("code", code)) if value}
        payload = await self._transport.request(method="GET", path="/diagnostic-reports", params=params or None)
        return CCUReportList.model_validate(payload or {"items": []}).items

    async def cut_ccu_report(
        self,
        *,
        central: str,
        kind: CCUReportKind | None = None,
        interface_id: str | None = None,
        address: str | None = None,
        window_seconds: int | None = None,
    ) -> CCUReport:
        """
        Cut a CCU diagnostic report now and return it, full variant.

        Wire: ``POST /diagnostic-reports``. ``kind`` ``ccu-reachability``
        (the daemon's default) reports the central's rolling record, of one
        interface when ``interface_id`` is set. ``command`` (daemon api
        21.10.0) needs ``address`` and reports every write to that device or
        channel within ``window_seconds`` (600 when absent). The daemon keeps
        the report but pins nothing; it answers 400 for a command cut without
        an address, 404 for a central or interface it does not run. Not
        retried: every call cuts a new report.
        """
        request = CCUReportCutRequest(
            central=central, kind=kind, interface_id=interface_id, address=address, window_seconds=window_seconds
        )
        payload = await self._transport.request(
            method="POST",
            path="/diagnostic-reports",
            json_body=request.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
        return CCUReport.model_validate(payload)

    async def get_ccu_report(self, *, report_id: str, variant: CCUReportVariant = CCUReportVariant.public) -> CCUReport:
        """
        Return one kept CCU diagnostic report as JSON.

        Wire: ``GET /diagnostic-reports/{report}?variant=…&format=json``.
        ``public`` (the default here, as on the daemon) replaces every
        identifier by a salted token and omits the salt, fit for a public
        issue; ``full`` is the report as recorded, with every identifier. A
        report id the daemon does not keep raises :class:`LoomNotFoundError`.
        """
        payload = await self._transport.request(
            method="GET",
            path=f"/diagnostic-reports/{path_segment(report_id)}",
            params={"variant": variant.value, "format": CCUReportFormat.json.value},
        )
        return CCUReport.model_validate(payload)

    async def get_ccu_report_markdown(
        self, *, report_id: str, variant: CCUReportVariant = CCUReportVariant.public
    ) -> str:
        """
        Return one kept CCU diagnostic report as the daemon's Markdown issue text.

        Wire: ``GET /diagnostic-reports/{report}?variant=…&format=markdown``.
        The daemon renders the diagnosis, its steps and evidence first, then
        the probes, context and timeline, with the calls and the log folded.
        ``variant`` as in :meth:`get_ccu_report`.
        """
        body = await self._transport.request_bytes(
            method="GET",
            path=f"/diagnostic-reports/{path_segment(report_id)}",
            params={"variant": variant.value, "format": CCUReportFormat.markdown.value},
        )
        return body.decode("utf-8")

    async def get_metrics(self) -> bytes:
        """Prometheus metrics (text exposition). Wire: ``GET /metrics``."""
        return await self._transport.request_bytes(method="GET", path="/metrics")

    # ---- persistent VALUES cache ----

    async def get_values_cache_stats(self) -> ValuesCacheStats:
        """
        Return persistent VALUES-cache statistics (admin).

        Wire: ``GET /admin/values-cache/stats``.
        """
        payload = await self._transport.request(method="GET", path="/admin/values-cache/stats")
        return ValuesCacheStats.model_validate(payload)

    async def reset_values_cache(self) -> None:
        """
        Drop every row from the persistent cache (admin).

        Wire: ``POST /admin/values-cache/reset``.
        """
        await self._transport.request(method="POST", path="/admin/values-cache/reset", allow_retry=False)

    async def reset_device_values_cache(self, *, address: str) -> None:
        """
        Drop cache rows for one device (admin).

        Wire: ``POST /devices/{addr}/values-cache/reset``.
        """
        await self._transport.request(
            method="POST", path=f"/devices/{path_segment(address)}/values-cache/reset", allow_retry=False
        )

    # ---- MQTT ----

    async def reload_mqtt(self) -> MQTTReloadResponse:
        """
        Tear down + rebuild the MQTT stack (admin).

        Wire: ``POST /admin/mqtt/reload``.
        """
        payload = await self._transport.request(method="POST", path="/admin/mqtt/reload", allow_retry=False)
        return MQTTReloadResponse.model_validate(payload)

    # ---- audit ----

    async def list_audit(self) -> list[AuditEntry]:
        """Recent change history (FIFO buffer). Wire: ``GET /audit``."""
        return await self._request_list(method="GET", path="/audit", model=AuditEntry)

    async def list_device_audit(
        self,
        *,
        address: str,
        op: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[AuditEntry]:
        """
        Change history of one device and its channels, newest first.

        Wire: ``GET /devices/{address}/audit``. Open to the operator role,
        where :meth:`list_audit` is admin-only. The address matches exactly
        (the device address, or one of its channels). ``op`` filters by
        action substring; ``since`` is inclusive and ``until`` exclusive;
        ``limit`` (daemon default 1000, cap 10000) and ``offset`` page the
        durable history. ``since`` / ``until`` must be timezone-aware: the
        daemon reads RFC 3339 and refuses a time without an offset. Bound to this client's central like every
        device-addressed call, so rows another CCU recorded for a repeated
        address are left out.
        """
        params: dict[str, Any] = {}
        if op is not None:
            params["op"] = op
        if since is not None:
            params["since"] = _rfc3339(value=since, name="since")
        if until is not None:
            params["until"] = _rfc3339(value=until, name="until")
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        return await self._request_list(
            method="GET", path=f"/devices/{path_segment(address)}/audit", model=AuditEntry, params=params or None
        )


def _rfc3339(*, value: datetime, name: str) -> str:
    """Render an aware ``datetime`` as RFC 3339; refuse a naive one before it reaches the wire."""
    if value.tzinfo is None or value.utcoffset() is None:
        msg = f"{name} must be timezone-aware (the daemon reads RFC 3339)"
        raise ValueError(msg)
    return value.isoformat()
