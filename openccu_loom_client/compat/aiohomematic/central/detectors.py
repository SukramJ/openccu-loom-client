# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Find the data points that belong to a smoke, water or gas detector.

The daemon's Security & Safety domain classifies every data point of a detector
(``GET /security/sources``) and applies the operator's own corrections to it.
That verdict is read here; no parameter name is interpreted. Two consequences:

* A daemon without that domain (no persistence, or api < 5.0.0) names no
  detector, and none is recognised.
* A gas detector is recognised once the operator has given its data point the
  class ``gas`` in the daemon: the daemon has no rule of its own for one.

The inventory lists the device's own parameters only. A calculated binary
sensor (the smoke alarm of an HmIP-SWSD) belongs to the detector when the
daemon says it is derived from one of these parameters (``depends_on``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from openccu_loom_client.compat.aiohomematic.model.calculated import CalculatedDpBinarySensor
from openccu_loom_client.compat.aiohomematic.model.outage import DETECTOR_CLASSES

if TYPE_CHECKING:
    from openccu_loom_client.client import LoomClient
    from openccu_loom_client.compat.aiohomematic.model.outage import OutageState

_LOGGER: Final = logging.getLogger(__name__)


class DetectorFinder:
    """Keeps ``OutageState.detector_unique_ids`` in step with the daemon's classification."""

    def __init__(self, *, client: LoomClient, outage: OutageState) -> None:
        """Bind the client that is read and the state the result goes to."""
        self._client = client
        self._outage = outage
        # What a calculated data point derives from is fixed by the daemon's
        # own rules, so one successful read per unique_id is enough.
        self._sources_by_uid: dict[str, frozenset[str]] = {}

    async def refresh(self) -> None:
        """Read the classification again; a failed read keeps what is known."""
        store = self._client.store
        try:
            views = [
                view
                for security_class in DETECTOR_CLASSES
                for view in await self._client.security.list_sources(security_class=security_class)
            ]
        except Exception:
            _LOGGER.debug("detector classification unavailable", exc_info=True)
            return
        own = (store.central_name, store.central_id)
        parameters: dict[str, set[str]] = {}
        for view in views:
            if view.central in own:
                parameters.setdefault(view.channel_address, set()).add(view.parameter)
        unique_ids: set[str] = set()
        # A snapshot of the data points: the reads below give way to other tasks.
        for data_point in tuple(store.data_points):
            names = parameters.get(f"{data_point.device_address}:{data_point.channel_number}")
            if names is None:
                continue
            if isinstance(data_point, CalculatedDpBinarySensor):
                if names & await self._sources_of(data_point=data_point):
                    unique_ids.add(data_point.unique_id)
            elif data_point.parameter in names:
                unique_ids.add(data_point.summary.unique_id)
        self._outage.detector_unique_ids = frozenset(unique_ids)

    async def _sources_of(self, *, data_point: CalculatedDpBinarySensor) -> frozenset[str]:
        """Return the parameters the daemon derives ``data_point`` from; empty when it does not say."""
        if (known := self._sources_by_uid.get(data_point.unique_id)) is not None:
            return known
        try:
            detail = await self._client.devices.get_calculated_data_point(
                address=data_point.device_address, channel=data_point.channel_number, name=data_point.parameter
            )
        except Exception:
            _LOGGER.debug("sources of %s unavailable", data_point.unique_id, exc_info=True)
            return frozenset()
        # The daemon omits the list until the data point is wired up, so an
        # empty answer is asked for again.
        if sources := frozenset(detail.depends_on or ()):
            self._sources_by_uid[data_point.unique_id] = sources
        return sources


__all__ = ["DetectorFinder"]
