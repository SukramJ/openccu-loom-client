# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.model.combined`` — multi-parameter data points.

:class:`CombinedDurationDp` folds a channel's ``DURATION_VALUE`` +
``DURATION_UNIT`` pair into one seconds-typed number entity (category
``number``), mirroring aiohomematic's combined timer: reads convert the
raw value through the unit factor (0 = s, 1 = min, 2 = h), writes pin
``DURATION_UNIT`` to seconds and send the integer value. The unique_id
carries the ``combined`` prefix
(``loom_combined_<address>_<channel>_duration``).

:class:`CombinedGarageDoorModeDp` shows a garage door's ``DOOR_STATE`` as a
select and commands the door through its cover, mirroring aiohomematic's
``CombinedDpGarageDoorMode``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from openccu_loom_client.canonical import canonical_unique_id
from openccu_loom_client.compat.aiohomematic._upstream import DataPointStateChangedEvent
from openccu_loom_client.compat.aiohomematic.model.generic import BaseDpNumber, DpSelect
from openccu_loom_client.wire.rest import DataPointSummary

if TYPE_CHECKING:
    from openccu_loom_client.compat.aiohomematic._upstream import EventBus as AioEventBus
    from openccu_loom_client.compat.aiohomematic.model.custom import CustomDpGarage
    from openccu_loom_client.model import DataPoint, Device
    from openccu_loom_client.store import LoomStore

PARAMETER_DURATION_VALUE: Final = "DURATION_VALUE"
PARAMETER_DURATION_UNIT: Final = "DURATION_UNIT"
PARAMETER_DOOR_MODE: Final = "DOOR_MODE"
PARAMETER_DOOR_STATE: Final = "DOOR_STATE"

# The selectable door modes in aiohomematic's order, each with the garage
# operation that reaches it. An operation missing here (``stop``) leads to no
# mode.
_OPERATION_BY_DOOR_MODE: Final[dict[str, str]] = {
    "CLOSED": "close",
    "OPEN": "open",
    "VENTILATION_POSITION": "ventilate",
}
_DOOR_MODE_BY_OPERATION: Final[dict[str, str]] = {
    operation: mode for mode, operation in _OPERATION_BY_DOOR_MODE.items()
}

# How long a commanded mode stands without the door reporting an end position.
# A door needs well under a minute; the drive reports no end of its travel here.
_TRAVEL_LIMIT_SECONDS: Final = 120.0

# DURATION_UNIT → seconds factor. The wire value is the raw ENUM index
# (0 = seconds, 1 = minutes, 2 = hours); the option strings cover
# daemons that resolve the index before shipping.
_FACTOR_BY_UNIT: Final[dict[Any, int]] = {
    0: 1,
    1: 60,
    2: 3600,
    "S": 1,
    "M": 60,
    "H": 3600,
    "SECONDS": 1,
    "MINUTES": 60,
    "HOURS": 3600,
}


def _synthesize_summary(*, value_dp: DataPoint, translated_name: str | None = None) -> DataPointSummary:
    """Project the DURATION pair onto one seconds-typed summary."""
    return DataPointSummary.model_validate(
        {
            "parameter": "DURATION",
            # Internal scaffolding only — CombinedDurationDp.unique_id computes
            # the real `loom_combined_…` key (no daemon key for this synthetic
            # entity). A valid non-empty key satisfies the required field.
            "unique_id": value_dp.summary.unique_id,
            "type": "FLOAT",
            "unit": "s",
            "min": value_dp.min,
            "max": value_dp.max,
            "observed": True,
            "operations": {"read": True, "write": True, "event": False},
            # the daemon's calc-dps surface carries the locale-aware
            # label for the suppressed DURATION entry; reusing it here
            # names the combined number like the reference ("Zeitdauer").
            "translated_name": translated_name,
        }
    )


class CombinedDurationDp(BaseDpNumber):
    """Seconds-typed number combining ``DURATION_VALUE`` + ``DURATION_UNIT``."""

    def __init__(
        self,
        *,
        store: LoomStore,
        device: Device,
        channel_no: int,
        translated_name: str | None = None,
    ) -> None:
        """Bind the combined data point to its channel's DURATION pair."""
        value_dp = store.get_data_point(address=device.address, channel=channel_no, parameter=PARAMETER_DURATION_VALUE)
        if value_dp is None:
            msg = f"{device.address}:{channel_no} has no {PARAMETER_DURATION_VALUE} data point"
            raise ValueError(msg)
        super().__init__(
            summary=_synthesize_summary(value_dp=value_dp, translated_name=translated_name),
            device_address=device.address,
            channel_number=channel_no,
            store=store,
        )

    # ---- identity ----

    @property
    def unique_id(self) -> str:
        """Return ``loom_combined_<address>_<channel>_duration``."""
        return canonical_unique_id(
            serial_suffix=self._store.serial_suffix,
            address=f"{self.device_address}:{self.channel_number}",
            parameter="duration",
            prefix="combined",
        )

    # ---- underlying data points ----

    def _source_dp(self, *, parameter: str) -> DataPoint | None:
        """Return one of the underlying DURATION data points from the store."""
        return self._store.get_data_point(address=self.device_address, channel=self.channel_number, parameter=parameter)

    # ---- value ----

    @property
    def value(self) -> float | None:
        """Return the duration in seconds, derived from value × unit factor."""
        value_dp = self._source_dp(parameter=PARAMETER_DURATION_VALUE)
        if value_dp is None or (raw := value_dp.value) is None:
            return None
        factor = 1
        if (unit_dp := self._source_dp(parameter=PARAMETER_DURATION_UNIT)) is not None:
            factor = _FACTOR_BY_UNIT.get(unit_dp.summary.value, 1)
        return float(raw) * factor

    @value.setter
    def value(self, new_value: Any) -> None:
        """Ignore optimistic writes — the value always derives from the live pair."""
        del new_value

    @property
    def is_valid(self) -> bool:
        """Return whether the underlying duration value has been observed."""
        return self.value is not None

    async def send_value(self, *, value: Any, **_kwargs: Any) -> None:
        """Write the duration in seconds: pin the unit to seconds, then the value."""
        await self._store.set_value(
            address=self.device_address,
            channel=self.channel_number,
            parameter=PARAMETER_DURATION_UNIT,
            value=0,
        )
        await self._store.set_value(
            address=self.device_address,
            channel=self.channel_number,
            parameter=PARAMETER_DURATION_VALUE,
            value=int(value),
        )

    async def load_data_point_value(self, *, call_source: Any = None) -> None:
        """Re-read both underlying DURATION data points from the daemon."""
        del call_source
        for parameter in (PARAMETER_DURATION_VALUE, PARAMETER_DURATION_UNIT):
            await self._store.refresh_data_point(
                address=self.device_address,
                channel=self.channel_number,
                parameter=parameter,
            )


class CombinedGarageDoorModeDp(DpSelect):
    """A garage door's mode (closed, open, ventilation) as a select."""

    def __init__(
        self,
        *,
        store: LoomStore,
        garage: CustomDpGarage,
        ha_bus: AioEventBus,
        translated_name: str | None = None,
    ) -> None:
        """Bind the door mode to the garage it reads and commands."""
        address, channel_no = garage.device_address, garage.summary.channel_no
        unique_id = canonical_unique_id(
            serial_suffix=store.serial_suffix,
            address=f"{address}:{channel_no}",
            parameter=PARAMETER_DOOR_MODE,
            prefix="combined",
        )
        super().__init__(
            summary=DataPointSummary.model_validate(
                {
                    "parameter": PARAMETER_DOOR_MODE,
                    "unique_id": unique_id,
                    "type": "ENUM",
                    "value_list": list(_OPERATION_BY_DOOR_MODE),
                    "observed": True,
                    "operations": {"read": True, "write": True, "event": True},
                    "translated_name": translated_name,
                }
            ),
            device_address=address,
            channel_number=channel_no,
            store=store,
        )
        self._garage = garage
        self._ha_bus = ha_bus
        self._commanded_mode: str | None = None
        self._travel_timer: asyncio.TimerHandle | None = None

    def rebind(self, *, other: CombinedGarageDoorModeDp) -> None:
        """Take over the garage and the label of a newer build of the same door mode."""
        self._garage = other._garage
        self._replace_summary(summary=other.summary)
        self.note_door_state()

    def _door_state(self) -> Any:
        """Return the door's reported state, or ``None`` before the first report."""
        dp = self._store.get_data_point(
            address=self.device_address, channel=self.channel_number, parameter=PARAMETER_DOOR_STATE
        )
        return dp.value if dp is not None else None

    @property
    def value(self) -> str | None:
        """
        Return the door's mode, or the commanded one while the door reports none.

        A travelling door reports POSITION_UNKNOWN; showing the mode it is
        heading for keeps the select from dropping to unknown on every move.
        The commanded mode ends with the travel, see :meth:`note_door_state`,
        and after :data:`_TRAVEL_LIMIT_SECONDS` in any case: a door an obstacle
        or its wall button stopped half-way is in no known mode.
        """
        state = self._door_state()
        return state if state in _OPERATION_BY_DOOR_MODE else self._commanded_mode

    @value.setter
    def value(self, new_value: Any) -> None:
        """Ignore optimistic writes — the mode always derives from the door."""
        del new_value

    @property
    def available(self) -> bool:
        """Return the availability of the garage door."""
        return self._garage.available

    @property
    def is_valid(self) -> bool:
        """Return whether the door has reported a state."""
        return self._door_state() is not None

    async def send_value(self, *, value: Any, **_kwargs: Any) -> None:
        """Move the door to the given mode."""
        if (operation := _OPERATION_BY_DOOR_MODE.get(value)) is None:
            msg = f"{self.unique_id}: {value!r} is not a door mode"
            raise ValueError(msg)
        await self._garage.invoke(operation=operation)

    async def note_operation(self, *, operation: str) -> None:
        """Keep the mode a garage operation leads to (none after a stop) and have the entity re-read it."""
        mode = _DOOR_MODE_BY_OPERATION.get(operation)
        self.stop_waiting()
        if mode is not None:
            self._travel_timer = asyncio.get_running_loop().call_later(_TRAVEL_LIMIT_SECONDS, self._end_travel)
        if mode == self._commanded_mode:
            return
        self._commanded_mode = mode
        await self._publish_state()

    def stop_waiting(self) -> None:
        """Cancel the limit of a running travel."""
        if self._travel_timer is not None:
            self._travel_timer.cancel()
            self._travel_timer = None

    def _end_travel(self) -> None:
        """Forget the commanded mode of a travel that took too long."""
        self._travel_timer = None
        self._commanded_mode = None
        self._ha_bus.publish_sync(
            event=DataPointStateChangedEvent(
                timestamp=datetime.now(tz=UTC), unique_id=self.unique_id, new_value=self.value
            )
        )

    async def _publish_state(self) -> None:
        await self._ha_bus.publish(
            event=DataPointStateChangedEvent(
                timestamp=datetime.now(tz=UTC), unique_id=self.unique_id, new_value=self.value
            )
        )

    def note_door_state(self) -> None:
        """
        Forget the commanded mode once the door reports a clear position.

        The command is over then. Moved by a remote afterwards and stopped
        half-way, the door reports POSITION_UNKNOWN again, and the old command
        says nothing about that.
        """
        if self._door_state() in _OPERATION_BY_DOOR_MODE:
            self.stop_waiting()
            self._commanded_mode = None

    async def load_data_point_value(self, *, call_source: Any = None) -> None:
        """Re-read the door state from the daemon."""
        del call_source
        await self._store.refresh_data_point(
            address=self.device_address, channel=self.channel_number, parameter=PARAMETER_DOOR_STATE
        )
        self.note_door_state()


def channel_has_duration_pair(*, store: LoomStore, address: str, channel_no: int) -> bool:
    """Return whether a channel carries both DURATION_VALUE and DURATION_UNIT."""
    return all(
        store.get_data_point(address=address, channel=channel_no, parameter=parameter) is not None
        for parameter in (PARAMETER_DURATION_VALUE, PARAMETER_DURATION_UNIT)
    )


__all__ = [
    "PARAMETER_DOOR_MODE",
    "PARAMETER_DOOR_STATE",
    "PARAMETER_DURATION_UNIT",
    "PARAMETER_DURATION_VALUE",
    "CombinedDurationDp",
    "CombinedGarageDoorModeDp",
    "channel_has_duration_pair",
]
