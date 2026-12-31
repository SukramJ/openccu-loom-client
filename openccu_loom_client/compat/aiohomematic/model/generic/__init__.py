# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.model.generic`` — categorised data-point classes.

Each generic CCU parameter maps to one HA platform entity. The class
a parameter resolves to (and the :class:`DataPointCategory` it carries)
is decided by :func:`make_generic_data_point`, mirroring aiohomematic's
``(type, operations, value_list)`` resolver:

* read-only ``BOOL`` → :class:`DpBinarySensor`, other read-only → :class:`DpSensor`
* writable ``BOOL`` → :class:`DpSwitch`, ``ENUM`` → :class:`DpSelect`,
  ``FLOAT/INTEGER`` → :class:`BaseDpNumber`, ``STRING`` → :class:`DpText`
* write-only ``ACTION`` → :class:`DpButton`; write-only with a value
  list → :class:`DpActionSelect`; write-only numeric →
  :class:`BaseDpActionNumber`; other write-only → :class:`DpAction`

The classes subclass the core :class:`DataPoint`, so the store can hold
the categorised instance (one live object per data point) while HA's
``isinstance`` dispatch still works. The entity-facing surface
(``unique_id``, ``category``, ``register``/``unregister``, ``name`` …)
is added by :class:`_GenericEntitySurface`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, ClassVar, Final

from openccu_loom_client.compat.aiohomematic.model._protocol_surface import _GenericProtocolSurface
from openccu_loom_client.events.types import data_point_event_key
from openccu_loom_client.model import DataPoint
from openccu_loom_client.wire.enums import DataPointCategory

if TYPE_CHECKING:
    from collections.abc import Callable

    from openccu_loom_client.store import LoomStore

_LOGGER: Final = logging.getLogger(__name__)

_UNSET: Final = object()


# The base ``DataPoint.value`` getter, read off the class dict: the mixin is not a
# ``DataPoint`` subclass, so ``super()`` cannot reach it statically, and mypy types a
# property accessed on its class as a plain callable (no ``fget``).
_DATA_POINT_VALUE_GETTER: Final[Callable[[Any], Any]] = vars(DataPoint)["value"].fget


class _GenericEntitySurface(_GenericProtocolSurface):
    """
    Entity-facing attributes HA reads off a generic data point.

    Mixed into every ``Dp*`` class. Relies on the host class also being
    a :class:`DataPoint` (so ``value``, ``parameter``, ``min`` … resolve).
    """

    _category: ClassVar[DataPointCategory] = DataPointCategory.Sensor

    # ---- identity ----

    @property
    def category(self) -> DataPointCategory:
        return self._category

    @property
    def unique_id(self) -> str:
        # J1: the daemon owns the canonical key and ships it (required) on every
        # summary — consume it instead of recomputing via canonical.py.
        return self.summary.unique_id

    @property
    def name(self) -> str:
        return self.parameter_label or self.parameter

    @property
    def translation_key(self) -> str:
        """
        Return the HA translation key derived from the parameter name.

        Mirrors aiohomematic's ``generate_translation_key`` — CCU
        parameter names are ASCII upper-snake, so lowercasing matches
        its slugify-based output ("STATE" → "state").
        """
        return str(self.parameter).lower()

    @property
    def full_name(self) -> str:
        device = self.device
        device_name = device.name if device is not None else self.device_address
        return f"{device_name} {self.name}"

    @property
    def central(self) -> Any:
        # The central reference is not threaded onto data points; the
        # compat layer scopes by unique_id instead. Provided for
        # signature parity.
        return None

    # ---- value / state ----

    def _resolve_enum(self, *, raw: Any) -> Any:
        """Map an ENUM index to its ``value_list`` option string (mirrors aiohomematic)."""
        value_list: tuple[str, ...] = self.value_list
        is_enum: bool = self.type == "ENUM"
        if is_enum and value_list and isinstance(raw, int) and 0 <= raw < len(value_list):
            return value_list[raw]
        return raw

    @property
    def value(self) -> Any:
        """
        Return the data point's value, ENUM-resolved.

        An ENUM index is mapped to its ``value_list`` option string so HA's
        sensor/select read a string. A value written by HA (optimistic /
        restored default) takes precedence until the daemon reports a fresh
        one (the store clears the override in ``apply_value_changed``).
        """
        override = getattr(self, "_value_override", _UNSET)
        if override is not _UNSET:
            return override
        return self._resolve_enum(raw=_DATA_POINT_VALUE_GETTER(self))

    @value.setter
    def value(self, new_value: Any) -> None:
        """Store an HA-written value (optimistic); the next daemon update clears it."""
        self._value_override = new_value

    @property
    def default(self) -> Any:
        """Return the parameter's default, ENUM-resolved (HA restores this when unset)."""
        return self._resolve_enum(raw=self.summary.default)

    @property
    def is_valid(self) -> bool:
        return self.value is not None

    @property
    def state_uncertain(self) -> bool:
        # The loom client has no per-value uncertainty signal yet.
        return False

    @property
    def _is_safety_relevant(self) -> bool:
        # The daemon's classification of the data point as a smoke, water or gas detector.
        return self._outage is not None and self.unique_id in self._outage.detector_unique_ids

    @property
    def available(self) -> bool:
        if self._is_cut_off:
            return False
        device = self.device
        return device is not None and bool(device.available)

    @property
    def enabled_default(self) -> bool:
        return True

    @property
    def additional_information(self) -> dict[str, Any]:
        return {}

    @property
    def hmtype(self) -> str | None:
        return self.type

    @property
    def values(self) -> tuple[str, ...]:
        return self.value_list

    @property
    def multiplier(self) -> float:
        """
        Factor converting the raw wire value into the unit it declares.

        Home Assistant scales min, max, step and the value itself by this
        (``number.py`` and ``sensor.py`` in the integration), so the
        hard-coded 1.0 this used to return rendered every data point whose
        CCU unit is ``100%`` at a hundredth of its real value: a level of
        42 % showed as 0.42 %, and a written number went back unscaled.

        The daemon reports the factor on the data-point summary and omits it
        when it is the trivial 1, so absent means 1 rather than unknown.
        """
        return self.summary.multiplier or 1.0

    @property
    def modified_at(self) -> Any:
        return self.summary.modified_at

    @property
    def refreshed_at(self) -> Any:
        return self.summary.last_seen_at

    # ---- registration bookkeeping ----

    @property
    def is_registered(self) -> bool:
        return getattr(self, "_registered", False)

    def register(self) -> None:
        self._registered = True

    def unregister(self) -> None:
        self._registered = False

    # ---- value load ----

    async def load_data_point_value(self, *, call_source: Any = None) -> None:
        """Re-read this data point's value from the daemon."""
        store: LoomStore = self._store
        await store.refresh_data_point(
            address=self.device_address,
            channel=self.channel_number,
            parameter=self.parameter,
        )


# ---- concrete categorised classes ----


class DpSwitch(_GenericEntitySurface, DataPoint):
    """
    BOOL parameter HA exposes as a switch.

    An on-time is staged like on aiohomematic's ``DpSwitch``:
    ``homematicip_local`` calls ``set_timer_on_time`` without ``await`` and
    then issues a separate ``turn_on``, which writes the sibling ``ON_TIME``
    parameter and then ``STATE`` (homematicip_local#1378).
    """

    _category: ClassVar[DataPointCategory] = DataPointCategory.Switch
    _pending_on_time: float | None = None

    @property
    def timer_on_time(self) -> float | None:
        """Return the on-time staged for the next switch-on."""
        return self._pending_on_time

    def reset_timer_on_time(self, *_args: Any, **_kwargs: Any) -> None:
        """Drop a staged on-time."""
        self._pending_on_time = None

    def set_timer_on_time(self, *, on_time: float) -> None:
        """Stage ``on_time`` (seconds) for the next switch-on; sends nothing."""
        self._pending_on_time = on_time

    async def turn_on(self, *, on_time: float | None = None, **_kwargs: Any) -> None:
        """
        Switch on, bounded by an explicit or staged on-time.

        An explicit ``on_time`` wins over a staged one. A positive on-time is
        written to the sibling ``ON_TIME`` parameter first (skipped with a
        debug log when the channel has none); ``STATE`` is written in any
        case, also when the switch is already on.
        """
        staged, self._pending_on_time = self._pending_on_time, None
        seconds = on_time if on_time is not None else staged
        if seconds is not None and seconds > 0:
            await self._write_on_time(seconds=float(seconds))
        await self.send_value(value=True)

    async def turn_off(self, **_kwargs: Any) -> None:
        """Drop a staged on-time and send ``False`` to switch the parameter off."""
        self._pending_on_time = None
        await self.send_value(value=False)

    async def _write_on_time(self, *, seconds: float) -> None:
        """Write ``seconds`` to the channel's ``ON_TIME`` parameter, if it has one."""
        store: LoomStore = self._store
        address: str = self.device_address
        channel: int = self.channel_number
        if store.get_data_point(address=address, channel=channel, parameter="ON_TIME") is None:
            _LOGGER.debug(
                "turn_on(on_time=%s): channel %s:%s exposes no ON_TIME parameter — skipping",
                seconds,
                address,
                channel,
            )
            return
        await store.set_value(address=address, channel=channel, parameter="ON_TIME", value=seconds)


# ENUM value lists that HA reads as a binary sensor, mapped to the option
# that means "on". Mirrors aiohomematic's
# ``_BINARY_SENSOR_TRUE_VALUE_DICT_FOR_VALUE_LIST`` (model/support.py) — a
# door ``STATE`` of ``CLOSED`` (index 0) MUST read as ``False``; resolving
# it to the option string would make every contact truthy ("CLOSED" is a
# non-empty string) and permanently "on" in HA.
_BINARY_SENSOR_TRUE_VALUE_BY_VALUE_LIST: Final[dict[tuple[str, ...], str]] = {
    ("CLOSED", "OPEN"): "OPEN",
    ("DRY", "RAIN"): "RAIN",
    ("STABLE", "NOT_STABLE"): "NOT_STABLE",
}


class DpBinarySensor(_GenericEntitySurface, DataPoint):
    """Read-only BOOL parameter (or an ENUM retyped to a binary sensor)."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.BinarySensor

    def _as_bool(self, *, raw: Any) -> bool | None:
        """Convert the raw wire value to the HA ``is_on`` bool (aiohomematic parity)."""
        if raw is None:
            return None
        if isinstance(raw, bool):
            return raw
        value_list: tuple[str, ...] = self.value_list
        if value_list and (true_value := _BINARY_SENSOR_TRUE_VALUE_BY_VALUE_LIST.get(tuple(value_list))):
            if isinstance(raw, int) and 0 <= raw < len(value_list):
                raw = value_list[raw]
            if isinstance(raw, str):
                return raw == true_value
        # Unknown lists / plain numerics: index 0 is the inactive option.
        return bool(raw)

    @property
    def value(self) -> bool | None:
        """Return the binary state as ``bool`` (never the ENUM option string)."""
        override = getattr(self, "_value_override", _UNSET)
        if override is not _UNSET:
            return self._as_bool(raw=override)
        return self._as_bool(raw=DataPoint.value.fget(self))  # type: ignore[attr-defined]

    @value.setter
    def value(self, new_value: Any) -> None:
        """Store an HA-written value (optimistic); the next daemon update clears it."""
        self._value_override = new_value

    @property
    def default(self) -> bool | None:
        """Return the parameter default as ``bool`` (HA restores this when unset)."""
        return self._as_bool(raw=self.summary.default)


class DpSensor(_GenericEntitySurface, DataPoint):
    """Read-only non-BOOL parameter."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Sensor


class DpSelect(_GenericEntitySurface, DataPoint):
    """ENUM-typed parameter (read+write)."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Select


class DpText(_GenericEntitySurface, DataPoint):
    """STRING parameter (read+write)."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Text


class BaseDpNumber(_GenericEntitySurface, DataPoint):
    """Numeric parameter (INTEGER / FLOAT), read+write."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Number


class DpAction(_GenericEntitySurface, DataPoint):
    """Write-only parameter with no value list."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Action

    async def send_value(self, *, value: Any, priority: str | None = None, retry: bool | None = False) -> None:
        """Send the value; at most once unless the caller asks for a repeat, as in aiohomematic."""
        await super().send_value(value=value, priority=priority, retry=retry)

    async def send_action(self, *, value: Any = True) -> None:
        """Send the given value to the write-only parameter."""
        await self.send_value(value=value)


class DpButton(DpAction):
    """Write-only ACTION parameter HA exposes as a momentary button."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Button

    async def press(self) -> None:
        """Send ``True`` to trigger the momentary button press."""
        await self.send_value(value=True)


class DpActionSelect(DpSelect):
    """ENUM-typed write-only parameter."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.ActionSelect


class BaseDpActionNumber(BaseDpNumber):
    """Numeric write-only parameter."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.ActionNumber


# ---- factory ----

_WRITABLE_BY_TYPE: dict[str, type[DataPoint]] = {
    "BOOL": DpSwitch,
    "ENUM": DpSelect,
    "FLOAT": BaseDpNumber,
    "INTEGER": BaseDpNumber,
    "STRING": DpText,
}


def resolve_generic_class(*, type_token: str | None, read: bool, write: bool, has_value_list: bool) -> type[DataPoint]:
    """
    Pick the ``Dp*`` class for a parameter from its type + operations.

    Mirrors aiohomematic's resolver tree (see module docstring).
    """
    token = (type_token or "").upper()
    if write:
        if token == "ACTION":  # noqa: S105 # nosec B105 — parameter type token, not a secret
            return DpSwitch if read else DpButton
        if not read:  # write-only, typed
            if has_value_list:
                return DpActionSelect
            if token in ("FLOAT", "INTEGER"):
                return BaseDpActionNumber
            return DpAction
        return _WRITABLE_BY_TYPE.get(token, DpText)
    # read-only
    return (
        DpBinarySensor if token == "BOOL" else DpSensor  # noqa: S105 # nosec B105 — type token, not a secret
    )


# The daemon derives the authoritative DataPointCategory from the full
# paramset + CONTROL context; clients spawn entities off ``category``
# rather than re-deriving from raw (type, operations) — see the
# DataPointSummary.category contract in the daemon's openapi.yaml. The
# heuristic resolver below is the fallback only when the daemon omits
# the category (e.g. a DP that does not implement the categorised
# surface).
_CLASS_BY_CATEGORY: dict[str, type[DataPoint]] = {
    cls._category.value: cls
    for cls in (
        DpSwitch,
        DpBinarySensor,
        DpSensor,
        DpSelect,
        DpText,
        BaseDpNumber,
        DpAction,
        DpButton,
        DpActionSelect,
        BaseDpActionNumber,
    )
}


def make_generic_data_point(
    *,
    summary: Any,
    device_address: str,
    channel_number: int,
    store: LoomStore,
) -> DataPoint:
    """Store data-point factory: build the categorised ``Dp*`` instance."""
    cls: type[DataPoint] | None = None
    if category := summary.category:
        cls = _CLASS_BY_CATEGORY.get(str(category))
    if cls is None:
        ops = summary.operations
        cls = resolve_generic_class(
            type_token=summary.type,
            read=bool(ops.read),
            write=bool(ops.write),
            has_value_list=bool(summary.value_list),
        )
    return cls(
        summary=summary,
        device_address=device_address,
        channel_number=channel_number,
        store=store,
    )


__all__ = [
    # General
    "BaseDpActionNumber",
    "BaseDpNumber",
    "DataPoint",
    "DataPointCategory",
    "DpAction",
    "DpActionSelect",
    "DpBinarySensor",
    "DpButton",
    "DpSelect",
    "DpSensor",
    "DpSwitch",
    "DpText",
    "data_point_event_key",
    "make_generic_data_point",
    "resolve_generic_class",
]
