# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``central.device_firmware`` surface: the device firmware files of one CCU.

The requests are :class:`~openccu_loom_client.operations.DeviceFirmwareOperations`;
this binds them to the adapter's central and turns the reason the daemon names
for a refusal into :class:`LoomDeviceFirmwareError`, so a consumer needs neither
the daemon's name of the CCU nor its problem document.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from openccu_loom_client.exceptions import LoomDeviceFirmwareError, LoomHttpError, LoomUnsupportedOperationError
from openccu_loom_client.wire.enums import Feature

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from openccu_loom_client.client import LoomClient
    from openccu_loom_client.wire.rest import (
        DeviceFirmwareFileChange,
        DeviceFirmwareFileEntry,
        DeviceFirmwareOffer,
        SystemCCUEntry,
    )

__all__ = ["DeviceFirmware"]

_NEW_FIRMWARE_KEY: Final = "warnings.device_firmware"


@contextmanager
def _named_refusals() -> Iterator[None]:
    """Raise LoomDeviceFirmwareError for an answer that names a reason."""
    try:
        yield
    except LoomHttpError as err:
        errors = (err.problem.errors if err.problem is not None else None) or []
        if errors and errors[0].reason:
            minimum = errors[0].min
            raise LoomDeviceFirmwareError(
                message=(err.problem.detail or err.problem.title) if err.problem is not None else str(err),
                reason=errors[0].reason,
                min_system_version=None if minimum is None else str(minimum),
            ) from err
        raise


class DeviceFirmware:
    """List, upload, fetch and delete the device firmware files the CCU stores (admin token)."""

    def __init__(self, *, client: LoomClient, get_ccu_entry: Callable[[], SystemCCUEntry | None]) -> None:
        """Bind the operations to the central ``get_ccu_entry`` describes."""
        self._client: Final = client
        self._get_ccu_entry: Final = get_ccu_entry

    @property
    def is_supported(self) -> bool:
        """Return whether the daemon offers the files for this CCU; False for an older daemon."""
        entry = self._get_ccu_entry()
        state = entry.features.get(Feature.DeviceFirmwareFiles) if entry is not None else None
        return state is not None and state.available

    async def get_files(self) -> tuple[DeviceFirmwareFileEntry, ...]:
        """Return the stored files."""
        with _named_refusals():
            return tuple(await self._client.device_firmware.list_files(central=self._central()))

    async def get_changelog(self, *, file_id: str) -> str:
        """Return a stored file's changelog as plain text, empty when it has none."""
        with _named_refusals():
            return await self._client.device_firmware.get_changelog(central=self._central(), file_id=file_id)

    async def upload_file(self, *, filename: str, content: bytes) -> DeviceFirmwareFileChange:
        """Store a ``.tgz`` as eQ-3 publishes it."""
        with _named_refusals():
            return await self._client.device_firmware.upload_file(
                central=self._central(), content=content, filename=filename
            )

    async def delete_file(self, *, file_id: str) -> DeviceFirmwareFileChange:
        """Remove a stored file."""
        with _named_refusals():
            return await self._client.device_firmware.delete_file(central=self._central(), file_id=file_id)

    async def get_offers(self) -> tuple[DeviceFirmwareOffer, ...]:
        """
        Return the firmware eQ-3 publishes that is newer than what devices run.

        The daemon contacts eQ-3's server for every call, so call it only when
        the user asks.
        """
        with _named_refusals():
            return tuple(await self._client.device_firmware.list_offers(central=self._central()))

    async def download_offer(self, *, name: str) -> DeviceFirmwareFileChange:
        """Have the daemon fetch the offer ``name`` from eQ-3 and store it."""
        with _named_refusals():
            return await self._client.device_firmware.download_offer(central=self._central(), name=name)

    async def get_new_firmware(self) -> tuple[str, ...]:
        """
        Return the newer firmware the daemon's daily search found, as ``<type> <version>``.

        Unlike :meth:`get_offers` this contacts nobody and needs no admin token:
        it reads the daemon's warning. It is empty while the operator has the
        search switched off (the default), after they silenced the warning, and
        with a daemon that has no such search.
        """
        if not self.is_supported:
            return ()
        central = self._central()
        for warning in await self._client.warnings.list_warnings():
            if warning.message_key == _NEW_FIRMWARE_KEY and warning.central == central and not warning.silenced:
                return tuple(filter(None, (warning.args or {}).get("firmware", "").split(", ")))
        return ()

    def _central(self) -> str:
        """Return the daemon's name of the CCU."""
        entry = self._get_ccu_entry()
        if entry is None or not self.is_supported:
            msg = "the daemon does not manage device firmware files for this CCU"
            raise LoomUnsupportedOperationError(msg)
        return entry.name
