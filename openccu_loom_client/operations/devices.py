# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Device-scoped REST operations.

Maps to the ``/devices`` and ``/devices/{addr}``-rooted endpoints in
the daemon's OpenAPI surface. Returns parsed Pydantic models from
``openccu_loom_client.wire.rest`` so callers get end-to-end typing.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from openccu_loom_client.exceptions import LoomHttpError
from openccu_loom_client.operations._base import _OperationsBase, path_segment
from openccu_loom_client.wire.rest import (
    AcceptInboxDeviceRequest,
    CalculatedDPDetail,
    CalculatedDPSummary,
    ChannelSummary,
    DataPointSummary,
    DeviceDetail,
    DeviceList,
    DeviceSummary,
    ExportedConfiguration,
)


class DevicesOperations(_OperationsBase):
    """Wraps the daemon's device REST surface."""

    # ---- read ----

    async def list_devices(self, *, page: int = 1, per_page: int = 50, central: str | None = None) -> DeviceList:
        """
        Paginated catalogue of registered devices.

        Wire: ``GET /devices?page=&per_page=``. Returns the full
        envelope (items + page + per_page + total) so callers can
        page through without parsing.

        ``central`` scopes the listing to one CCU on a daemon mediating
        several; an older daemon ignores it and returns the whole fleet.
        """
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if central:
            params["central"] = central
        payload = await self._transport.request(
            method="GET",
            path="/devices",
            params=params,
        )
        return DeviceList.model_validate(payload)

    async def iter_all_devices(self, *, per_page: int = 200, central: str | None = None) -> list[DeviceSummary]:
        """
        Walk all pages and return one flat device list.

        Use for bootstrap workflows where the caller wants the
        complete catalogue in one go. For large CCUs prefer
        :meth:`SystemOperations.get_snapshot` which returns the
        device list in a single request.

        ``central`` is forwarded to every page, so a daemon mediating
        several CCUs walks only this one's.
        """
        out: list[DeviceSummary] = []
        page = 1
        while True:
            chunk = await self.list_devices(page=page, per_page=per_page, central=central)
            out.extend(chunk.items)
            if len(out) >= chunk.total or not chunk.items:
                return out
            page += 1

    async def get_device_detail(self, *, address: str) -> DeviceDetail:
        """
        One device's full record incl. firmware, availability and channels.

        Wire: ``GET /devices/{addr}``.
        """
        payload = await self._transport.request(method="GET", path=f"/devices/{path_segment(address)}")
        return DeviceDetail.model_validate(payload)

    async def list_channels(self, *, address: str) -> list[ChannelSummary]:
        """
        All channels of a device (without their data-points).

        Wire: ``GET /devices/{addr}/channels``.
        """
        return await self._request_list(
            method="GET", path=f"/devices/{path_segment(address)}/channels", model=ChannelSummary
        )

    async def list_data_points(
        self,
        *,
        address: str,
        channel: int,
    ) -> list[DataPointSummary]:
        """
        All data-points of one (device, channel) pair.

        Wire: ``GET /devices/{addr}/channels/{n}/data-points``.
        """
        return await self._request_list(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/data-points",
            model=DataPointSummary,
        )

    async def get_data_point(
        self,
        *,
        address: str,
        channel: int,
        parameter: str,
    ) -> DataPointSummary:
        """
        One data-point record (incl. current value, range, type).

        Wire: ``GET /devices/{addr}/channels/{n}/data-points/{param}``.
        """
        payload = await self._transport.request(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/data-points/{path_segment(parameter)}",
        )
        return DataPointSummary.model_validate(payload)

    # ---- calculated data points ----

    async def list_calculated_data_points(self, *, address: str, channel: int) -> list[CalculatedDPSummary]:
        """
        All calculated (derived) data-points on a channel.

        Wire: ``GET /devices/{addr}/channels/{n}/calc-dps``.
        """
        return await self._request_list(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/calc-dps",
            model=CalculatedDPSummary,
            skip_unusable=True,
        )

    async def get_calculated_data_point(self, *, address: str, channel: int, name: str) -> CalculatedDPDetail:
        """
        One calculated data-point by name (incl. ``depends_on``).

        Wire: ``GET /devices/{addr}/channels/{n}/calc-dps/{name}``.
        """
        payload = await self._transport.request(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/calc-dps/{path_segment(name)}",
        )
        return CalculatedDPDetail.model_validate(payload)

    # ---- write / lifecycle ----

    async def refresh_all(self) -> None:
        """
        Force a CCU re-pull on every interface.

        Wire: ``POST /devices/refresh``. Async on the daemon side;
        the call returns 202.
        """
        await self._transport.request(method="POST", path="/devices/refresh")

    async def reload_device_config(self, *, address: str) -> None:
        """
        Re-pull a single device's config from its CCU.

        The surgical counterpart to :meth:`refresh_all` (re-pulls descriptions
        and master values for one device). Wire: ``POST /devices/{address}/reload``.
        """
        await self._transport.request(method="POST", path=f"/devices/{path_segment(address)}/reload")

    async def reload_channel_config(self, *, address: str, channel: int) -> None:
        """
        Re-pull a single channel's config from its CCU.

        Wire: ``POST /devices/{address}/channels/{channel}/reload``.
        """
        await self._transport.request(
            method="POST", path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/reload"
        )

    async def export_device_definition(self, *, address: str) -> bytes:
        """
        Export a device definition as an aiohomematic-compatible zip archive.

        Wire: ``GET /devices/{address}/export-definition``. Returns the raw
        archive bytes (the daemon assembles the same layout aiohomematic's
        ``export_device_definition`` writes).
        """
        return await self._transport.request_bytes(
            method="GET", path=f"/devices/{path_segment(address)}/export-definition"
        )

    async def get_device_icon(self, *, address: str) -> bytes | None:
        """
        Fetch the device's model artwork, or ``None`` when there is none.

        Wire: ``GET /devices/{address}/icon`` — the PNG the daemon proxies
        from the owning CCU's web server. Authenticated since daemon api
        7.6.0: the artwork itself is not sensitive, but the route answers
        differently for a known and an unknown address, which made it an
        existence oracle for the whole device inventory. A consumer that
        handed the bare URL to a browser therefore has to fetch the image
        itself unless that browser carries a same-origin session cookie.

        ``None`` is the ordinary answer for a model without artwork (the
        daemon replies 404), not an error — a consumer falls back to a
        generic glyph. The status is what decides here, not the exception
        class: this route answers with a bare ``http.NotFound`` rather
        than a problem document, and the typed subclasses are dispatched
        on the problem's type URI.
        """
        try:
            return await self._transport.request_bytes(method="GET", path=f"/devices/{path_segment(address)}/icon")
        except LoomHttpError as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                return None
            raise

    async def patch_device(self, *, address: str, name: str) -> None:
        """
        Update a device's mutable metadata (currently just name).

        Wire: ``PATCH /devices/{addr}``.
        """
        await self._transport.request(
            method="PATCH",
            path=f"/devices/{path_segment(address)}",
            json_body={"name": name},
            allow_retry=False,
        )

    async def delete_device(self, *, address: str) -> None:
        """
        Remove a device from the registry (admin operation).

        Wire: ``DELETE /devices/{addr}``.
        """
        await self._transport.request(method="DELETE", path=f"/devices/{path_segment(address)}")

    async def update_firmware(self, *, address: str) -> None:
        """
        Trigger an OTA firmware update for the device.

        Wire: ``POST /devices/{addr}/firmware/update``. Never retried —
        the CCU does not handle duplicate update requests gracefully, so
        a retry mid-flight can leave the radio in an undefined state.
        Callers that need at-most-once delivery across their own retries
        should pass an ``Idempotency-Key`` header via the transport.
        """
        await self._transport.request(
            method="POST",
            path=f"/devices/{path_segment(address)}/firmware/update",
            allow_retry=False,
        )

    async def refresh_firmware_data(self) -> None:
        """
        Force a daemon-wide firmware sweep (daemon ≥ 0.42.8).

        Wire: ``POST /devices/firmware/refresh`` — re-reads every
        device's firmware record (installed/available version, update
        lifecycle state) from the CCU and propagates it onto the live
        device models. Not retried — a duplicate sweep is wasted CCU
        work; the periodic ``central.firmware_check`` job covers missed
        calls.
        """
        await self._transport.request(method="POST", path="/devices/firmware/refresh", allow_retry=False)

    async def accept_device(
        self,
        *,
        address: str,
        name: str | None = None,
        include_channels: bool | None = None,
        rooms: list[str] | None = None,
        functions: list[str] | None = None,
    ) -> None:
        """
        Promote a pending pairing candidate into the registry.

        Wire: ``POST /devices/{addr}/accept`` with an optional
        :class:`AcceptInboxDeviceRequest` — the device's first-time
        configuration (name, channel names, rooms, functions), applied as part
        of the accept. With every argument left unset no body is sent, which is
        the request older daemons expect.

        Accepting materialises the device — it gains its ise_id, channels and
        data points, so it can be named and placed — but does not publish it to
        the ecosystems. That is :meth:`release_device`, and the separation is
        the point: a consumer that adopts a device keeps the identity it first
        saw, so the naming has to be settled first.
        """
        body = AcceptInboxDeviceRequest(name=name, include_channels=include_channels, rooms=rooms, functions=functions)
        json_body = self._to_json_body(body) or None
        await self._transport.request(
            method="POST", path=f"/devices/{path_segment(address)}/accept", json_body=json_body, allow_retry=False
        )

    async def release_device(self, *, address: str) -> None:
        """
        Finish onboarding a device so the ecosystems may adopt it.

        Wire: ``POST /devices/{addr}/release`` (daemon ≥ 0.66.0). Ends the hold
        an accepted-but-unreleased device is under, after which the daemon
        broadcasts ``device.released`` and publishes it to MQTT, the Matter
        bridge and this API's ``released_only`` subscribers alike.

        Raises :class:`LoomNotFoundError` when nothing withholds the address —
        it was released already, or it never went through the wizard. The
        daemon answers 404 there deliberately, so a stale view refreshes
        instead of retrying.

        Not retried: it is a POST with an effect, and the 404 above makes a
        blind repeat indistinguishable from a genuine miss.
        """
        await self._transport.request(
            method="POST", path=f"/devices/{path_segment(address)}/release", allow_retry=False
        )

    # ---- UI schema / config snapshots ----

    async def get_ui_schema(
        self,
        *,
        address: str,
        channel: int,
        paramset: str = "VALUES",
        peer: str | None = None,
        locale: str = "en",
        expert: bool | None = None,
    ) -> dict[str, Any]:
        """
        Return the renderable form descriptor for a channel paramset.

        Wire: ``GET /devices/{addr}/channels/{n}/ui-schema``.
        """
        params: dict[str, Any] = {"paramset": paramset, "locale": locale}
        if peer is not None:
            params["peer"] = peer
        if expert is not None:
            params["expert"] = expert
        payload = await self._transport.request(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/ui-schema",
            params=params,
        )
        return dict(payload or {})

    async def export_channel_config(
        self, *, address: str, channel: int, paramset: str = "MASTER"
    ) -> ExportedConfiguration:
        """
        Export a channel paramset as a portable snapshot.

        Wire: ``GET /devices/{addr}/channels/{n}/config/export``.
        """
        payload = await self._transport.request(
            method="GET",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/config/export",
            params={"paramset": paramset},
        )
        return ExportedConfiguration.model_validate(payload)

    async def import_channel_config(self, *, address: str, channel: int, configuration: ExportedConfiguration) -> None:
        """
        Import a previously-exported paramset snapshot.

        Wire: ``POST /devices/{addr}/channels/{n}/config/import``.
        """
        await self._transport.request(
            method="POST",
            path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/config/import",
            json_body=self._to_json_body(configuration),
            allow_retry=False,
        )
