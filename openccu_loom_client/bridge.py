# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Glue layer: WebSocket events → LoomStore + EventBus.

The transport raises typed :class:`LoomEvent` objects via the event
bus; the store has ``apply_*`` methods that mutate the in-memory
graph. This module is the small piece in between that subscribes to
the relevant event types and forwards them to the store.

Kept separate from both store and bus so:

- The store can be unit-tested without a bus.
- The bus can be unit-tested without a store.
- The high-level :class:`LoomClient` wires this glue at construction
  time and tears it down at close.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from openccu_loom_client.events import (
    AlarmCountdownEvent,
    AlarmHealthChangedEvent,
    AlarmPanelChangedEvent,
    AlarmReadinessChangedEvent,
    AlarmStateChangedEvent,
    AlarmTriggeredEvent,
    CustomDataPointStateChangedEvent,
    DataPointValueChangedEvent,
    DeviceAvailabilityChangedEvent,
    DeviceCreatedEvent,
    DeviceRefreshedEvent,
    DeviceRemovedEvent,
    ProgramChangedEvent,
    ProgramExecutedEvent,
    SysvarChangedEvent,
)

if TYPE_CHECKING:
    from openccu_loom_client.events import EventBus, SubscriptionGroup
    from openccu_loom_client.store import LoomStore


def _for_own_central(*, store: LoomStore, apply: Callable[..., None]) -> Callable[[Any], Awaitable[None]]:
    """Return a handler that applies an event's payload unless it names another central."""

    async def handler(event: Any) -> None:
        if store.accepts_central(central=event.payload.central):
            apply(payload=event.payload)

    return handler


def bind_ws_events_to_store(
    *,
    bus: EventBus,
    store: LoomStore,
    group: SubscriptionGroup,
) -> None:
    """
    Subscribe the standard wire→store handlers on ``group``.

    These subscriptions are installed:

    - ``DataPointValueChangedEvent`` → ``store.apply_value_changed``
    - ``CustomDataPointStateChangedEvent`` →
      ``store.apply_custom_data_point_state_changed``
    - ``DeviceCreatedEvent`` → ``store.apply_device_created``
    - ``DeviceRemovedEvent`` → ``store.apply_device_removed``
    - ``DeviceAvailabilityChangedEvent`` →
      ``store.apply_device_availability_changed``
    - ``DeviceRefreshedEvent`` → ``store.apply_device_refreshed``
    - ``SysvarChangedEvent`` → ``store.apply_sysvar_changed``
    - ``ProgramExecutedEvent`` → ``store.apply_program_executed``
    - ``ProgramChangedEvent`` → ``store.apply_program_changed``
    - the six ``alarm.*`` store mutations (panel/state/countdown/
      readiness/triggered/health) → ``store.apply_alarm_*``

    All of them are scoped to the supplied :class:`SubscriptionGroup`
    so the high-level client can tear them down with a single
    ``group.cancel()`` on close.

    An event of another central of the same daemon leaves the store as it is.
    The ``alarm.*`` payloads name no central: the alarm engine spans all of
    them.

    The group is the caller's choice — typically one per LoomClient
    instance. This bridge wires the store-mutating events only; events
    that translate into HA-facing signals (e.g. the daemon's
    OptimisticRollback broadcast) are bound in the compat refresh
    bridge, not here. The follow-up reconcile for ``device.created`` is
    owned by :class:`~openccu_loom_client.client.LoomClient` (it needs
    the bus), so it subscribes its own handler after this binding.
    """

    group.subscribe(
        event_type=DataPointValueChangedEvent, handler=_for_own_central(store=store, apply=store.apply_value_changed)
    )
    group.subscribe(
        event_type=CustomDataPointStateChangedEvent,
        handler=_for_own_central(store=store, apply=store.apply_custom_data_point_state_changed),
    )
    group.subscribe(
        event_type=DeviceCreatedEvent, handler=_for_own_central(store=store, apply=store.apply_device_created)
    )
    group.subscribe(
        event_type=DeviceRemovedEvent, handler=_for_own_central(store=store, apply=store.apply_device_removed)
    )
    group.subscribe(
        event_type=DeviceAvailabilityChangedEvent,
        handler=_for_own_central(store=store, apply=store.apply_device_availability_changed),
    )
    group.subscribe(
        event_type=DeviceRefreshedEvent, handler=_for_own_central(store=store, apply=store.apply_device_refreshed)
    )
    group.subscribe(
        event_type=SysvarChangedEvent, handler=_for_own_central(store=store, apply=store.apply_sysvar_changed)
    )
    group.subscribe(
        event_type=ProgramExecutedEvent, handler=_for_own_central(store=store, apply=store.apply_program_executed)
    )
    group.subscribe(
        event_type=ProgramChangedEvent, handler=_for_own_central(store=store, apply=store.apply_program_changed)
    )
    _bind_alarm_events(store=store, group=group)


def _bind_alarm_events(*, store: LoomStore, group: SubscriptionGroup) -> None:
    """Subscribe the six ``alarm.*`` store mutations (split out to keep the binder flat)."""

    async def on_alarm_panel(event: AlarmPanelChangedEvent) -> None:
        store.apply_alarm_panel_changed(payload=event.payload)

    async def on_alarm_state(event: AlarmStateChangedEvent) -> None:
        store.apply_alarm_state_changed(payload=event.payload)

    async def on_alarm_countdown(event: AlarmCountdownEvent) -> None:
        store.apply_alarm_countdown(payload=event.payload)

    async def on_alarm_readiness(event: AlarmReadinessChangedEvent) -> None:
        store.apply_alarm_readiness_changed(payload=event.payload)

    async def on_alarm_triggered(event: AlarmTriggeredEvent) -> None:
        store.apply_alarm_triggered(payload=event.payload)

    async def on_alarm_health(event: AlarmHealthChangedEvent) -> None:
        store.apply_alarm_health_changed(payload=event.payload)

    group.subscribe(event_type=AlarmPanelChangedEvent, handler=on_alarm_panel)
    group.subscribe(event_type=AlarmStateChangedEvent, handler=on_alarm_state)
    group.subscribe(event_type=AlarmCountdownEvent, handler=on_alarm_countdown)
    group.subscribe(event_type=AlarmReadinessChangedEvent, handler=on_alarm_readiness)
    group.subscribe(event_type=AlarmTriggeredEvent, handler=on_alarm_triggered)
    group.subscribe(event_type=AlarmHealthChangedEvent, handler=on_alarm_health)
