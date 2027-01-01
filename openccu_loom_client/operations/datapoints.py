# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Data-point and paramset REST operations."""

from __future__ import annotations

from typing import Any

from openccu_loom_client.operations._base import _OperationsBase, ccu_write, once_headers, path_segment
from openccu_loom_client.wire.rest import Query, ValuesBatchRequest


class DataPointsOperations(_OperationsBase):
    """Wraps the daemon's data-point + paramset REST surface."""

    # ---- single-value read / write ----

    async def set_value(
        self,
        *,
        address: str,
        channel: int,
        parameter: str,
        value: Any,
        priority: str | None = None,
        retry: bool = True,
    ) -> None:
        """
        Write one data-point value back to the CCU.

        Wire: ``PUT /devices/{addr}/channels/{n}/data-points/{param}/value``
        with a :class:`SetValueRequest`. Writing the same value twice
        leaves the same value, so a write is repeated when its answer is
        lost.

        That does not hold for an ACTION parameter: each write of a button
        press is a press. ``retry=False`` sends the write at most once; the
        store and the device client pass it for every ACTION parameter.
        """
        body: dict[str, Any] = {"value": value}
        if priority is not None:
            body["priority"] = priority
        with ccu_write(once=not retry):
            await self._transport.request(
                method="PUT",
                path=f"/devices/{path_segment(address)}/channels/{path_segment(channel)}/data-points/{path_segment(parameter)}/value",
                json_body=body,
                headers=None if retry else once_headers(),
                allow_retry=retry,
            )

    # ---- bulk read ----

    async def batch_read(
        self,
        *,
        queries: list[tuple[str, int, str]],
    ) -> dict[tuple[str, int, str], Any]:
        """
        Read many data-points in one round-trip.

        Wire: ``POST /devices/values:batch`` with a
        :class:`ValuesBatchRequest`. Returns a dict keyed on the
        (address, channel, parameter) triple. Failures per item are
        carried in the per-result ``error`` field but raised as a
        single ``LoomHttpError`` only when the request as a whole
        rejected (e.g. auth).
        """
        body = ValuesBatchRequest.model_validate(
            {"queries": [Query(address=a, channel=c, parameter=p).model_dump() for (a, c, p) in queries]}
        )
        payload = await self._transport.request(
            method="POST",
            path="/devices/values:batch",
            json_body=body.model_dump(),
            # Reads are idempotent — let the transport retry on transient upstream errors.
            allow_retry=True,
        )
        # The daemon may wrap the items in a ``{"results": [...]}`` envelope
        # or return a bare list. Distinguish explicitly: a dict without
        # ``results`` must yield no items, not iterate its string keys.
        if isinstance(payload, dict):
            results = payload.get("results", [])
        elif isinstance(payload, list):
            results = payload
        else:
            results = []
        out: dict[tuple[str, int, str], Any] = {}
        for item in results:
            # One malformed entry must not discard the whole batch: skip
            # non-dict items and any missing the (address, channel, parameter)
            # identifier triple, matching the documented per-item error contract.
            if not isinstance(item, dict):
                continue
            address = item.get("address")
            channel = item.get("channel")
            parameter = item.get("parameter")
            if address is None or channel is None or parameter is None:
                continue
            key = (address, channel, parameter)
            # Surface a successful result's summary.value; failures
            # surface as the raw error string so the caller can decide.
            if item.get("error"):
                out[key] = {"error": item["error"]}
            elif isinstance(summary := item.get("summary"), dict):
                out[key] = summary.get("value")
        return out

    # ---- paramset ----

    async def get_paramset(
        self,
        *,
        address: str,
        paramset_key: str,
    ) -> dict[str, Any]:
        """
        Read a whole paramset (VALUES / MASTER / LINK) for a channel.

        Wire: ``GET /devices/{addr}/paramsets/{key}``. The wire shape
        is a free-form dict keyed by parameter name; the daemon
        controls the typing per-parameter.
        """
        payload = await self._transport.request(
            method="GET",
            path=f"/devices/{path_segment(address)}/paramsets/{path_segment(paramset_key)}",
        )
        return dict(payload or {})

    async def put_paramset(
        self,
        *,
        address: str,
        paramset_key: str,
        values: dict[str, Any],
        retry: bool | None = None,
    ) -> None:
        """
        Write a paramset transactionally to the CCU.

        Wire: ``PUT /devices/{addr}/paramsets/{key}``. The daemon
        forwards the whole map as a single CCU call where the
        interface supports it — this is the bulk equivalent of
        :meth:`set_value` and the right path for multi-parameter
        atomic writes (cover position + tilt, light brightness +
        colour, …).

        ``retry`` says whether the write may be repeated when its answer is
        lost. By default a ``VALUES`` paramset is sent at most once, because it
        can hold an ACTION parameter and this layer does not know the types;
        every other paramset is repeated.
        """
        repeat = paramset_key.upper() != "VALUES" if retry is None else retry
        with ccu_write(once=not repeat):
            await self._transport.request(
                method="PUT",
                path=f"/devices/{path_segment(address)}/paramsets/{path_segment(paramset_key)}",
                json_body=values,
                headers=None if repeat else once_headers(),
                allow_retry=repeat,
            )
