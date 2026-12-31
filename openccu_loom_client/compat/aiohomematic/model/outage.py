# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Which data points stop being available when the daemon stays unreachable.

While the event stream is down every data point keeps its last value, and most
of them keep ``available`` too: a light shown as it was five minutes ago is
useful. For what protects a home it is not. A lock, a garage door, an alarm
panel or a smoke, water or gas detector whose state nobody can confirm reports
not available once the outage has lasted, and is back with the connection.

:class:`OutageState` is the one flag the adapter moves and the data points
read. The factories hand it to each data point as it is built
(:meth:`OutageState.bound`), so the store needs to know nothing about it.

What a data point is, is decided by its class, its daemon-supplied ``kind`` or
capability, or — for a detector's plain data points — by the class the daemon's
Security & Safety domain gave it (:attr:`OutageState.detector_unique_ids`).
Nothing is derived from a name.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

# The hazard classes of the daemon's Security & Safety domain that stand for a
# detector. Carbon monoxide is a class of its own there and a gas all the same.
# The other classes (tamper, battery, technical, intrusion, panic) are no
# detectors of a hazard and keep their availability.
DETECTOR_CLASSES: Final[tuple[str, ...]] = ("smoke", "water", "gas", "co")


class OutageState:
    """Whether the daemon has been unreachable for too long, and which data points are detectors."""

    __slots__ = ("active", "detector_unique_ids")

    def __init__(self) -> None:
        """Start without an outage and without a known detector."""
        self.active: bool = False
        self.detector_unique_ids: frozenset[str] = frozenset()

    def bound[T](self, *, factory: Callable[..., T]) -> Callable[..., T]:
        """Return ``factory`` with this state handed to every data point it builds."""

        def build(**kwargs: Any) -> T:
            data_point = factory(**kwargs)
            data_point._outage = self  # type: ignore[attr-defined]  # noqa: SLF001
            return data_point

        return build


class _OutageAware:
    """The part of a data point that reads the outage state; mixed into every protocol surface."""

    _outage: OutageState | None = None

    @property
    def _is_safety_relevant(self) -> bool:
        """Return whether the data point stops being available in a long outage."""
        return False

    @property
    def _is_cut_off(self) -> bool:
        """Return whether a long outage makes this data point unavailable right now."""
        return self._outage is not None and self._outage.active and self._is_safety_relevant


__all__ = ["DETECTOR_CLASSES", "OutageState"]
