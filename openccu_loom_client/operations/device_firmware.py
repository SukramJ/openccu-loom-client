# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Device firmware files a CCU stores (``/device-firmware/{central}``).

Admin surface, daemon api ≥ 21.21.0 (listing, upload and deletion ≥
21.20.0). A central that does not offer it, such as openccu-lite, answers
422 ``feature_unavailable``.
"""

from __future__ import annotations

from typing import Final

from openccu_loom_client.operations._base import _OperationsBase, path_segment
from openccu_loom_client.wire.rest import (
    DeviceFirmwareChangelog,
    DeviceFirmwareFileChange,
    DeviceFirmwareFileEntry,
    DeviceFirmwareFileList,
    DeviceFirmwareOffer,
    DeviceFirmwareOfferList,
)

# A change answers once the CCU stored or removed the file and its interfaces
# read the files again. The daemon bounds that at five minutes plus one.
_CHANGE_TIMEOUT_SECONDS: Final = 390.0

# Fetching an offer first has five minutes of its own for eQ-3's server.
_DOWNLOAD_TIMEOUT_SECONDS: Final = 690.0

# A search waits for eQ-3's server, which the daemon gives 20 seconds.
_SEARCH_TIMEOUT_SECONDS: Final = 45.0


def _path(*, central: str, suffix: str = "") -> str:
    return f"/device-firmware/{path_segment(central)}{suffix}"


class DeviceFirmwareOperations(_OperationsBase):
    """List / upload / fetch / delete the device firmware files of a CCU (admin)."""

    async def list_files(self, *, central: str) -> list[DeviceFirmwareFileEntry]:
        """List the stored files. Wire: ``GET /device-firmware/{central}``."""
        payload = await self._transport.request(method="GET", path=_path(central=central))
        return DeviceFirmwareFileList.model_validate(payload).items

    async def get_changelog(self, *, central: str, file_id: str) -> str:
        """
        Return a stored file's changelog as plain text, empty when it has none.

        Wire: ``GET /device-firmware/{central}/{id}/changelog``.
        """
        payload = await self._transport.request(
            method="GET", path=_path(central=central, suffix=f"/{path_segment(file_id)}/changelog")
        )
        return DeviceFirmwareChangelog.model_validate(payload).text

    async def upload_file(self, *, central: str, content: bytes, filename: str) -> DeviceFirmwareFileChange:
        """
        Store a ``.tgz`` as eQ-3 publishes it. Wire: ``POST /device-firmware/{central}``.

        A rejected file raises the typed 413 / 422 error; the reason is in
        ``errors[0].reason`` of its problem body.
        """
        payload = await self._transport.request_upload(
            method="POST",
            path=_path(central=central),
            field_name="file",
            filename=filename,
            content=content,
            answer_timeout_seconds=_CHANGE_TIMEOUT_SECONDS,
        )
        return DeviceFirmwareFileChange.model_validate(payload)

    async def delete_file(self, *, central: str, file_id: str) -> DeviceFirmwareFileChange:
        """
        Remove a stored file. Wire: ``DELETE /device-firmware/{central}/{id}``.

        Not retried: a repeated call answers 404 for a file the first one
        removed.
        """
        payload = await self._transport.request(
            method="DELETE",
            path=_path(central=central, suffix=f"/{path_segment(file_id)}"),
            allow_retry=False,
            total_timeout_seconds=_CHANGE_TIMEOUT_SECONDS,
        )
        return DeviceFirmwareFileChange.model_validate(payload)

    async def list_offers(self, *, central: str) -> list[DeviceFirmwareOffer]:
        """
        List the firmware eQ-3 publishes that is newer than what devices run.

        Wire: ``GET /device-firmware/{central}/downloads``. The daemon
        contacts eQ-3's server for every call, so call it only when the user
        asks. 502 with reason ``source_unavailable`` when the server does not
        answer.
        """
        payload = await self._transport.request(
            method="GET",
            path=_path(central=central, suffix="/downloads"),
            allow_retry=False,
            total_timeout_seconds=_SEARCH_TIMEOUT_SECONDS,
        )
        return DeviceFirmwareOfferList.model_validate(payload).items

    async def download_offer(self, *, central: str, name: str) -> DeviceFirmwareFileChange:
        """
        Have the daemon fetch an offer from eQ-3 and store it on the CCU.

        ``name`` is the one of an entry of :meth:`list_offers`. Wire:
        ``POST /device-firmware/{central}/downloads``.
        """
        payload = await self._transport.request(
            method="POST",
            path=_path(central=central, suffix="/downloads"),
            json_body={"name": name},
            allow_retry=False,
            total_timeout_seconds=_DOWNLOAD_TIMEOUT_SECONDS,
        )
        return DeviceFirmwareFileChange.model_validate(payload)
