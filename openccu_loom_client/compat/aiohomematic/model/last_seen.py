# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.model.last_seen`` — per-device "last seen" data point (openccu-loom only).

The daemon defines one "last seen" time per device: when any of the device's
VALUES data was last observed from the CCU, whether or not a value changed.
On REST it is the device summary's ``availability.LastRefreshed``, persisted by
the daemon, so it survives a daemon restart; ``device.refreshed`` pushes
advance it. This data point carries that time to a consumer as one sensor per
device, keyed ``loom_<address>_last_seen``. aiohomematic has no counterpart —
the class exists only on the openccu-loom backend.

The value is read off the device on every access; the refresh bridge announces
a moved time with a ``DataPointStateChangedEvent`` keyed by this data point's
``unique_id``, at the daemon's ``device.refreshed`` cadence.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar, Final

from openccu_loom_client.canonical import canonical_unique_id
from openccu_loom_client.compat.aiohomematic._upstream import DataPointStateChangedEvent
from openccu_loom_client.wire.enums import DataPointCategory

if TYPE_CHECKING:
    from openccu_loom_client.compat.aiohomematic._upstream import EventBus as AioEventBus
    from openccu_loom_client.model import Device
    from openccu_loom_client.store import LoomStore

# The daemon's entity-name catalogue key for this entity (``GET /i18n/entities``),
# the same label the daemon's own Home Assistant discovery publishes.
LAST_SEEN_NAME_KEY: Final = "discovery.last_seen"
_PARAMETER: Final = "LAST_SEEN"


def last_seen_unique_id(*, store: LoomStore, address: str) -> str:
    """Return the canonical unique id of a device's "last seen" data point, ``loom_<address>_last_seen``."""
    return canonical_unique_id(serial_suffix=store.serial_suffix, address=address, parameter=_PARAMETER)


async def publish_last_seen_changed(*, ha_bus: AioEventBus, store: LoomStore, address: str) -> None:
    """Tell the device's "last seen" entity to re-read its value."""
    await ha_bus.publish(
        event=DataPointStateChangedEvent(
            timestamp=datetime.now(tz=UTC),
            unique_id=last_seen_unique_id(store=store, address=address),
            new_value=None,
        )
    )


class LoomDpLastSeen:
    """The "last seen" time of one device, as a timestamp sensor data point."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Sensor

    __slots__ = ("_device", "_registered", "_store")

    def __init__(self, *, device: Device, store: LoomStore) -> None:
        """Bind the data point to its device and the store that holds the device."""
        self._device: Final = device
        self._store: Final = store
        self._registered = False

    @property
    def category(self) -> DataPointCategory:
        """Return the data-point category (``sensor``)."""
        return self._category

    @property
    def unique_id(self) -> str:
        """Return the canonical key ``loom_<address>_last_seen``."""
        return last_seen_unique_id(store=self._store, address=self._device.address)

    @property
    def device(self) -> Device:
        """Return the owning device."""
        return self._device

    @property
    def name(self) -> str | None:
        """
        Return the daemon's name for this entity, or ``None``.

        ``None`` when the catalogue has not been read or the daemon does not
        carry the key; the consumer then uses its own wording.
        """
        return self._store.entity_names.get(LAST_SEEN_NAME_KEY) or None

    @property
    def full_name(self) -> str:
        """Return the display name ``<device> <name>``, for logs."""
        return f"{self._device.name} {self.name or 'Last seen'}"

    @property
    def available(self) -> bool:
        """Return the owning device's availability, as the daemon's own discovery entity does."""
        return bool(self._device.available)

    @property
    def value(self) -> datetime | None:
        """Return when the daemon last observed the device's VALUES data, or ``None``."""
        return self._device.last_refreshed

    @property
    def is_registered(self) -> bool:
        """Return whether the entity has been registered with the consumer."""
        return self._registered

    def register(self) -> None:
        """Mark the entity as registered."""
        self._registered = True

    def unregister(self) -> None:
        """Mark the entity as no longer registered."""
        self._registered = False


__all__ = ["LAST_SEEN_NAME_KEY", "LoomDpLastSeen", "last_seen_unique_id", "publish_last_seen_changed"]
