# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
The daemon's open diagnoses, as the backend-neutral diagnosis object.

openccu-loom ADR 0098: homematicip_local reads one diagnosis object whichever
backend produced it. That type is :class:`openccu_data.diagnosis.DiagnosisObject`
— openccu-data carries it next to the catalogue that gives its codes meaning —
and the open set a consumer reconciles against is a
:class:`openccu_data.diagnosis.DiagnosisSet`.

:class:`DiagnosisTracker` keeps that set for one central. It loads the
daemon's snapshot (``GET /diagnoses``) at start, after every reconnect of the
event stream and after every re-bootstrap of the store, and applies the
``diagnosis.changed`` broadcasts on top. A snapshot is authoritative: a key
missing from it counts as cleared, so a broadcast lost while disconnected
heals on the next snapshot. Every change of the open set is published on
aiohomematic's bus as one :class:`DiagnosesChangedEvent` carrying the changes
and the whole open set after them.

The tracker carries no text; texts come from openccu-data's catalogue.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING, Final

from openccu_data.diagnosis import DiagnosisObject, DiagnosisSet

from openccu_loom_client.compat.aiohomematic.central.events import DiagnosesChangedEvent
from openccu_loom_client.exceptions import LoomNotFoundError

if TYPE_CHECKING:
    from openccu_loom_client.client import LoomClient
    from openccu_loom_client.compat.aiohomematic._upstream import EventBus as AioEventBus
    from openccu_loom_client.events import ConnectionStateChangedEvent, DiagnosisChangedEvent
    from openccu_loom_client.wire.rest import Diagnosis

_LOGGER: Final = logging.getLogger(__name__)


def to_diagnosis_object(*, wire: Diagnosis) -> DiagnosisObject:
    """Convert the generated wire model into the backend-neutral object."""
    return DiagnosisObject.from_wire(wire.model_dump(mode="json", by_alias=True, exclude_none=True))


class DiagnosisTracker:
    """The open diagnoses of one central, reconciled from snapshots and broadcasts."""

    def __init__(self, *, client: LoomClient, ha_bus: AioEventBus, central_name: str) -> None:
        """Bind the client whose daemon is read and the aiohomematic bus the changes go to."""
        self._client = client
        self._ha_bus = ha_bus
        self._central_name = central_name
        self._set = DiagnosisSet()
        # A snapshot and the broadcasts are applied in order: a broadcast that
        # arrives while a snapshot is being read waits, and is then applied on
        # top of it (idempotent if the snapshot already holds it).
        self._lock = asyncio.Lock()

    @property
    def open(self) -> Mapping[str, DiagnosisObject]:
        """Return this central's open diagnoses keyed by ``key``; a read-only view."""
        return self._set.open

    def matches_central(self, *, central: str | None) -> bool:
        """Return whether a diagnosis scope's central is this central (the hub coordinator's rule)."""
        store = self._client.store
        return bool(central) and central in (store.central_name, store.central_id)

    async def sync(self) -> None:
        """
        Load the daemon's open set and publish what changed against the held one.

        Best-effort: a failed read is logged and leaves the held set as it was
        (the next reconnect or re-bootstrap reads again), and an entry
        openccu-data does not accept is skipped. A daemon that
        predates the endpoint has no diagnoses to offer, so its 404 leaves the
        set empty without a warning.
        """
        async with self._lock:
            try:
                wire = await self._client.diagnostics.list_diagnoses()
            except LoomNotFoundError:
                _LOGGER.debug("central %s: the daemon offers no diagnoses (GET /diagnoses 404)", self._central_name)
                return
            except Exception:
                _LOGGER.warning("central %s: reading the open diagnoses failed", self._central_name, exc_info=True)
                return
            snapshot: list[DiagnosisObject] = []
            for item in wire:
                if not self.matches_central(central=item.scope.central):
                    continue
                try:
                    snapshot.append(to_diagnosis_object(wire=item))
                except ValueError:
                    _LOGGER.warning(
                        "central %s: ignoring a malformed diagnosis in the snapshot", self._central_name, exc_info=True
                    )
            await self._publish(changes=self._set.replace(snapshot))

    async def on_changed(self, event: DiagnosisChangedEvent, /) -> None:
        """Apply one ``diagnosis.changed`` broadcast."""
        if not self.matches_central(central=event.payload.scope.central):
            return
        try:
            change = to_diagnosis_object(wire=event.payload)
        except ValueError:
            _LOGGER.warning("central %s: ignoring a malformed diagnosis broadcast", self._central_name, exc_info=True)
            return
        async with self._lock:
            if self._set.apply(change):
                await self._publish(changes=(change,))

    async def on_connection_state_changed(self, event: ConnectionStateChangedEvent, /) -> None:
        """Re-read the open set once the event stream is back: broadcasts may have been missed."""
        if event.connected:
            await self.sync()

    async def _publish(self, *, changes: tuple[DiagnosisObject, ...]) -> None:
        if not changes:
            return
        await self._ha_bus.publish(
            event=DiagnosesChangedEvent(
                timestamp=datetime.now(tz=UTC),
                central_name=self._central_name,
                changes=changes,
                open=dict(self._set.open),
            )
        )
