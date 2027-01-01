# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
In-memory mirror of the daemon's device / channel / data-point model.

The store is the single source of truth for the client's view of the
CCU state. It's populated by one of two paths:

1. *Bootstrap* — :meth:`load_snapshot` consumes a ``GET /snapshot``
   response and registers every device (summary only). Channels and
   data-points attach later via :meth:`attach_device_detail` /
   :meth:`attach_channel_data_points`, typically issued per device by
   the bootstrap workflow.
2. *Live updates* — :meth:`apply_value_changed`,
   :meth:`apply_device_created`, :meth:`apply_device_removed` feed
   wire-side events (received by the WS transport, dispatched by the
   event bus) back into the in-memory graph.

Write-back uses the same transport reference:
:meth:`set_value` translates one :class:`DataPoint.send_value` call
into a daemon ``PUT …/data-points/{param}/value`` request.

The store does **not** depend on the event bus. A higher-level
component (the future ``LoomClient``) wires WS events → store
+ bus together; the store itself stays directly unit-testable.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
import logging
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from openccu_loom_client.canonical import serial_suffix as canonical_serial_suffix
from openccu_loom_client.exceptions import LoomSupersededError
from openccu_loom_client.model import (
    MASTER_ZONE_ID,
    AlarmPanel,
    Channel,
    CustomDataPoint,
    DataPoint,
    Device,
    Program,
    Sysvar,
)
from openccu_loom_client.operations.alarm import AlarmOperations
from openccu_loom_client.operations.custom_data_points import CustomDataPointsOperations
from openccu_loom_client.operations.datapoints import DataPointsOperations
from openccu_loom_client.operations.devices import DevicesOperations
from openccu_loom_client.operations.hub import HubOperations
from openccu_loom_client.wire.enums import ForcedDeviceAvailability
from openccu_loom_client.wire.rest import (
    AlarmArmAccepted,
    AlarmMotionResetResult,
    AlarmPanelEntity,
    AlarmTriggeredMotionSensor,
    CalculatedDPSummary,
    ChannelSummary,
    CustomDPSummary,
    DataPointSummary,
    DeviceAvailability,
    DeviceDetail,
    DeviceFirmware,
    DeviceSummary,
    ProgramSummary,
    Snapshot,
    SysvarSummary,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from openccu_loom_client.transport.http import HttpTransport
    from openccu_loom_client.wire.rest import AlarmZoneStatus
    from openccu_loom_client.wire.ws import (
        AlarmCountdownPayload,
        AlarmHealthChangedPayload,
        AlarmPanelChangedPayload,
        AlarmReadinessChangedPayload,
        AlarmStateChangedPayload,
        AlarmTriggeredPayload,
        CustomDataPointStateChangedPayload,
        DataPointValueChangedPayload,
        DeviceAvailabilityChangedPayload,
        DeviceCreatedPayload,
        DeviceRefreshedPayload,
        DeviceRemovedPayload,
        ProgramChangedPayload,
        ProgramExecutedPayload,
        SysvarChangedPayload,
    )

_LOGGER: Final = logging.getLogger(__name__)

# Upper bound on the number of distinct devices the store will hold. Every
# store map is fed by daemon-supplied data — ``load_snapshot`` and the live
# ``device.created`` push both add net-new entries with no intrinsic ceiling —
# so a hostile or compromised daemon could stream unique addresses without
# limit and grow the process toward OOM. A real CCU tops out in the low
# thousands of devices, so this ceiling never bites legitimately; on exceed we
# refuse the new address (existing devices keep updating) and warn once.
_DEFAULT_MAX_DEVICES: Final = 20000

# Upper bound on distinct alarm panels held at once, for the same reason: a
# pushed panel this store does not know creates an entry. A panel is one alarm
# zone an operator configured by hand.
_MAX_ALARM_PANELS: Final = 1000

# Upper bound on pushes remembered for objects the store does not hold while a
# walk is running (see ``LoomStore.guard_live_updates``). Pushes for objects it
# holds are bounded by the model itself.
_MAX_REMEMBERED_UNKNOWN_PUSHES: Final = 20000

# What a remembered push is about, the first element of its key.
_PUSH_VALUE: Final = "value"
_PUSH_CDP: Final = "custom_data_point"
_PUSH_DEVICE_REMOVED: Final = "device_removed"
_PUSH_DEVICE_CREATED: Final = "device_created"
_PUSH_AVAILABILITY: Final = "availability"
_PUSH_REFRESHED: Final = "refreshed"
_PUSH_SYSVAR: Final = "sysvar"
_PUSH_PROGRAM: Final = "program"
_PUSH_PANEL: Final = "alarm_panel"
_PUSH_ZONE_STATE: Final = "alarm_state"
_PUSH_ZONE_COUNTDOWN: Final = "alarm_countdown"
_PUSH_ZONE_READINESS: Final = "alarm_readiness"
_ZONE_DETAIL_PUSHES: Final = frozenset({_PUSH_ZONE_STATE, _PUSH_ZONE_COUNTDOWN, _PUSH_ZONE_READINESS})

_PushKey = tuple[str, ...]


@runtime_checkable
class _CalculatedAvailabilityAware(Protocol):
    """
    Data point that carries the daemon's verdict on a derived value.

    Calculated data points are the only ones today: their ``available`` flag
    rides the calc-dps record, not the generic summary, because a derived value
    is only as good as the readings it was computed from. Declared structurally
    so the store keeps its independence from the compat layer that installs the
    calculated-DP factory.
    """

    def apply_calculated_availability(self, *, available: bool) -> None:
        """Record the daemon's verdict on the derived value."""


@dataclass(slots=True)
class _RetiredDevice:
    """The objects of a device that was removed; each is taken out again when the device returns."""

    device: Device | None = None
    channels: dict[int, Channel] = field(default_factory=dict)
    data_points: dict[tuple[str, int, str], DataPoint] = field(default_factory=dict)
    calculated: dict[tuple[str, int, str], DataPoint] = field(default_factory=dict)
    custom_data_points: dict[str, CustomDataPoint] = field(default_factory=dict)


class LoomStore:
    """Process-local mirror of one daemon's CCU model."""

    def __init__(self, *, transport: HttpTransport | None = None, max_devices: int = _DEFAULT_MAX_DEVICES) -> None:
        """Initialise an empty store, optionally bound to a transport."""
        self._transport = transport
        self._max_devices: Final = max_devices
        # One-shot latch so a sustained flood of net-new addresses past the cap
        # emits a single warning rather than one per rejected device.
        self._device_cap_warned = False
        self._panel_cap_warned = False
        # The newest push per object since the oldest walk still running began,
        # in arrival order, and how many walks run. See guard_live_updates().
        self._pushes_during_walk: dict[_PushKey, Any] = {}
        self._running_walks = 0
        # Panels first seen by push, whose armable modes no catalogue read has
        # named yet. An empty list on the catalogue means "none"; here it would
        # only mean "not known".
        self._panels_without_modes: set[str] = set()
        # The daemon central *name* (``snapshot.interfaces[].central_id``,
        # == ``payload.central``). Used to scope/annotate events, NOT as a
        # routing-key prefix.
        self._central_id: str = ""
        # How many centrals the daemon reported when this client resolved its
        # own. Zero until `LoomClient._pin_central_id` has looked. Kept because
        # "does anyone run a multi-CCU daemon?" was an open question nobody
        # could answer from the repositories, and this is the one place that
        # already knows — a consumer can surface it in a diagnostics dump
        # without the client reporting anything anywhere.
        self._daemon_central_count: int = 0
        # The HA-facing central *name* (the integration's instance name, ==
        # the LoomCentralAdapter ``name``). HA links every device to this
        # central via ``Device.central_info.name``, so it must match the
        # adapter name — which may differ from the daemon ``central_id``.
        self._central_name: str = ""
        # The HA-facing locale; read back by Device.config_provider for
        # locale-aware schedule names. Defaults to English.
        self._locale: str = "en"
        # The daemon's entity-name catalogue (``GET /i18n/entities``), kept
        # here rather than pushed onto each object because the objects that
        # read it come and go: an alarm panel is rebuilt by a catalogue
        # reconcile and seeded from a bare push, and either path would have
        # to re-deliver the names. Empty until the compat layer fills it,
        # and empty forever against a daemon too old to serve the route —
        # a reader falls back to its own wording either way.
        self._entity_names: dict[str, str] = {}
        self._calculated_factory: Callable[..., DataPoint] | None = None
        # The CCU serial suffix (last 10 chars, lower-cased). This is the
        # central-id slot of every canonical HA routing key for hub /
        # internal / virtual-remote addresses (see
        # ``openccu_loom_client.canonical.canonical_unique_id``); the categorised
        # data-point layer reads it back off the store to build
        # ``unique_id``s bit-identical to the daemon's.
        self._serial_suffix: str = ""
        self._devices: dict[str, Device] = {}
        self._channels: dict[tuple[str, int], Channel] = {}
        self._data_points: dict[tuple[str, int, str], DataPoint] = {}
        # Secondary indexes of the two maps above: the channels of a device and
        # the data points of a channel. Written only by the _put_* / _pop_*
        # helpers, so every reader of one device costs what that device holds.
        self._channels_by_device: dict[str, dict[int, Channel]] = {}
        self._data_points_by_channel: dict[tuple[str, int], dict[str, DataPoint]] = {}
        # Set by the layer that watches the connection: the daemon has been out
        # of reach for too long, or runs without any interface of its CCU. What
        # the store holds is then not current, and says so as not available.
        self.daemon_lost: bool = False
        self.ccu_lost: bool = False
        # What removed devices consisted of, by address (see _RetiredDevice).
        self._retired: dict[str, _RetiredDevice] = {}
        # Calculated DPs live in ``_data_points`` alongside the generic ones
        # (so ``apply_value_changed`` routes to them uniformly), but they are
        # attached by a different path (the compat adapter's start-time
        # ``attach_channel_calculated_data_points``) than the generic
        # per-channel fetch. Tracking their keys lets
        # ``attach_channel_data_points`` — which re-runs on every (re)bootstrap,
        # including the replay-lost recovery — replace only the generic DPs it
        # owns without collaterally dropping calculated DPs it never re-adds.
        self._calculated_dp_keys: set[tuple[str, int, str]] = set()
        self._cdps: dict[tuple[str, str], CustomDataPoint] = {}
        # Secondary index (address, primary-channel-no) → CDP, kept in lock-step
        # with ``_cdps`` so the refresh bridge's per-value-event channel lookup
        # (``get_custom_data_point_by_channel``) is O(1) instead of a scan.
        self._cdp_by_channel: dict[tuple[str, int], CustomDataPoint] = {}
        self._programs: dict[str, Program] = {}
        self._sysvars: dict[str, Sysvar] = {}
        # Categorised hub twins, built by factories the compat layer installs.
        # A sysvar has exactly one twin, so it simply *is* the entry in
        # ``_sysvars``; a program has two (execute button + activity switch),
        # which do not fit one slot and live here keyed by program id.
        #
        # The store owning them is what keeps them fresh: an ``_upsert_*`` has
        # to reach the object a consumer already holds. Building the twins
        # elsewhere and caching them there froze every hub entity at its
        # bootstrap value — the summary was replaced on the store's copy while
        # Home Assistant kept reading the cached one.
        self._program_factory: Callable[..., Sequence[Program]] | None = None
        self._sysvar_factory: Callable[..., Sysvar] | None = None
        self._program_dps: dict[str, tuple[Program, ...]] = {}
        # Alarm panels keyed by the daemon-computed ``unique_id`` (one per
        # alarm zone + the aggregate master; daemon ≥ 0.42.0). Empty when the
        # daemon's alarm subsystem is disabled — the /alarm routes are then
        # unmounted and bootstrap skips the section.
        self._alarm_panels: dict[str, AlarmPanel] = {}
        # Secondary index zone_id → panel (the ``alarm.*`` pushes are
        # zone-scoped; only ``alarm.panel_changed`` carries the unique_id).
        self._alarm_panel_by_zone: dict[str, AlarmPanel] = {}
        # Engine-global health verdict from ``alarm.health_changed``.
        self._alarm_healthy: bool = True
        # Factory hook (compat layer) that builds categorised AlarmPanel
        # subclasses — same pattern as ``set_data_point_factory``.
        self._alarm_panel_factory: Callable[..., AlarmPanel] | None = None
        # Optional hook: a callable that builds a DataPoint (or a
        # categorised subclass of it) from the same arguments
        # DataPoint takes. The aiohomematic-compat layer injects a
        # factory that returns the right ``Dp*`` subclass so HA-side
        # ``isinstance`` dispatch works while the store still owns the
        # single, live-updated instance per data point. ``None`` =
        # build a plain :class:`DataPoint`.
        self._data_point_factory: Callable[..., DataPoint] | None = None
        # Same hook for Custom Data Points — the compat layer injects a
        # factory that returns the right categorised ``CustomDp*`` class.
        self._cdp_factory: Callable[..., CustomDataPoint] | None = None
        # Same hook for the device's trigger sources: the compat layer injects a
        # factory that wraps an event data point in aiohomematic's event twin
        # (``Device.generic_events``). ``None`` = the bare client has no events.
        self._generic_event_factory: Callable[..., Any] | None = None
        # Called when a device's availability override changes; the refresh
        # bridge installs it. ``None`` = nobody renders entities.
        self._availability_forced_listener: Callable[[Device, bool], None] | None = None
        # Per-device week-profile data points (the compat layer's
        # ``WeekProfileDp`` / ``ClimateWeekProfileDp``), registered by the
        # adapter at bootstrap so the base :class:`Device` can expose them.
        # Keyed by address, then by kind (``True`` = climate schedule): a
        # device carries at most one schedule of each kind, as in
        # aiohomematic's ``Device`` (HmIP-WGT/WGTC carry both).
        self._week_profile_dps: dict[str, dict[bool, Any]] = {}

    # ---- central identity ----

    @property
    def central_id(self) -> str:
        """The daemon central *name* (for event scoping, not key prefixing)."""
        return self._central_id

    @property
    def daemon_central_count(self) -> int:
        """How many centrals the daemon reported, or 0 if never looked."""
        return self._daemon_central_count

    def set_daemon_central_count(self, *, count: int) -> None:
        """Record how many centrals the daemon mediates."""
        self._daemon_central_count = count

    def accepts_central(self, *, central: str | None) -> bool:
        """
        Return whether something tagged with ``central`` belongs to this store.

        One daemon can mediate several CCUs and broadcasts for all of them;
        system variables share names across CCUs and devices can share
        addresses. True without a tag, and while this store's own central is
        not resolved — there is nothing to compare with then.
        """
        return not central or not self._central_id or central == self._central_id

    def set_central_id(self, *, central_id: str | None) -> None:
        """Record the daemon central name (from the bootstrap snapshot)."""
        self._central_id = central_id or ""

    @property
    def central_name(self) -> str:
        """The HA-facing central name (adapter name), falling back to the daemon id."""
        return self._central_name or self._central_id

    def set_central_name(self, *, central_name: str | None) -> None:
        """Record the HA-facing central name (the integration's instance name)."""
        self._central_name = central_name or ""

    @property
    def locale(self) -> str:
        """The HA-facing locale (drives translated schedule names)."""
        return self._locale

    def set_locale(self, *, locale: str | None) -> None:
        """Record the HA-facing locale (the integration's UI language)."""
        self._locale = locale or "en"

    @property
    def entity_names(self) -> Mapping[str, str]:
        """
        The daemon's entity-name catalogue, keyed as authored.

        Values are templates as the daemon authored them — a placeholder
        such as ``{iface}`` is the reader's to fill, because only the
        reader knows which interface it is naming.
        """
        return self._entity_names

    def set_entity_names(self, *, entries: Mapping[str, str]) -> None:
        """Record the daemon's entity-name catalogue for the active locale."""
        self._entity_names = dict(entries)

    @property
    def serial_suffix(self) -> str:
        """CCU serial suffix — the central-id slot of canonical HA keys."""
        return self._serial_suffix

    def set_serial(self, *, serial: str | None) -> None:
        """
        Record the CCU serial; stored as its canonical suffix.

        The serial comes from ``GET /system/ccu`` (``SystemCCUEntry.serial``)
        or is injected by the integration (HA's ``entry.unique_id``).
        """
        self._serial_suffix = canonical_serial_suffix(serial=serial) if serial else ""

    # ---- transport wiring ----

    def set_transport(self, *, transport: HttpTransport) -> None:
        """
        Attach a transport to the store.

        Used when the store is built before the client opens its session
        (e.g. integration tests).
        """
        self._transport = transport

    @property
    def transport(self) -> HttpTransport | None:
        """Return the bound transport, or ``None`` if none is attached yet."""
        return self._transport

    def has_capability(self, *, capability: str) -> bool:
        """
        Report whether the daemon behind the bound transport advertises ``capability``.

        The store-side twin of :meth:`LoomClient.has_capability`, for the model
        objects that reach the daemon through the store and pick an operation
        by what the daemon understands. ``False`` without a transport or
        before its handshake: no evidence the feature is there.
        """
        info = self._transport.info if self._transport is not None else None
        return info is not None and capability in (info.capabilities or [])

    # ---- operation façades ----
    #
    # The store used to build its own requests. Seventeen of its eighteen path
    # literals existed byte-identically in ``operations/`` already, retry flag
    # included, so the same URL was maintained in two places — and a path
    # literal maintained twice drifts. These delegate instead.
    #
    # They are built lazily rather than in ``__init__`` because the transport
    # is late-bound: a store can be constructed before the client opens its
    # session (``set_transport``), and ``_require_transport`` is what turns
    # "no transport yet" into a readable error at the point of use.

    @cached_property
    def _ops_alarm(self) -> AlarmOperations:
        """Return the alarm façade, built on the bound transport."""
        return AlarmOperations(transport=self._require_transport())

    @cached_property
    def _ops_hub(self) -> HubOperations:
        """Return the hub façade, built on the bound transport."""
        return HubOperations(transport=self._require_transport())

    @cached_property
    def _ops_datapoints(self) -> DataPointsOperations:
        """Return the data-point façade, built on the bound transport."""
        return DataPointsOperations(transport=self._require_transport())

    @cached_property
    def _ops_devices(self) -> DevicesOperations:
        """Return the devices façade, built on the bound transport."""
        return DevicesOperations(transport=self._require_transport())

    @cached_property
    def _ops_cdps(self) -> CustomDataPointsOperations:
        """Return the custom-data-point façade, built on the bound transport."""
        return CustomDataPointsOperations(transport=self._require_transport())

    def _require_transport(self) -> HttpTransport:
        """Return the bound transport, raising if none is set (write-back path)."""
        if self._transport is None:
            msg = (
                "LoomStore has no transport bound — set one via set_transport() or construct the store with transport=…"
            )
            raise RuntimeError(msg)
        return self._transport

    def set_data_point_factory(self, *, factory: Callable[..., DataPoint] | None) -> None:
        """
        Install a factory that builds (subclasses of) :class:`DataPoint`.

        Must be set before :meth:`attach_channel_data_points` runs (i.e.
        before bootstrap). The aiohomematic-compat layer uses this to
        have the store hold categorised ``Dp*`` instances so HA-side
        ``isinstance`` dispatch works on the very objects the store
        keeps live.
        """
        self._data_point_factory = factory

    def _build_data_point(self, *, summary: DataPointSummary, device_address: str, channel_number: int) -> DataPoint:
        if self._data_point_factory is not None:
            return self._data_point_factory(
                summary=summary,
                device_address=device_address,
                channel_number=channel_number,
                store=self,
            )
        return DataPoint(
            summary=summary,
            device_address=device_address,
            channel_number=channel_number,
            store=self,
        )

    def set_custom_data_point_factory(self, *, factory: Callable[..., CustomDataPoint] | None) -> None:
        """Install a factory that builds (subclasses of) :class:`CustomDataPoint`."""
        self._cdp_factory = factory

    def set_generic_event_factory(self, *, factory: Callable[..., Any] | None) -> None:
        """
        Install the factory that wraps a device's event data points as events.

        Called as ``factory(data_point=…, kind=…)`` with the daemon-declared
        event-group flavour (``keypress`` / ``impulse`` / ``device_error``);
        it returns the event, or ``None`` for a source that is no event.
        """
        self._generic_event_factory = factory

    @property
    def generic_event_factory(self) -> Callable[..., Any] | None:
        """Return the installed generic-event factory, or ``None``."""
        return self._generic_event_factory

    def is_calculated_data_point(self, *, address: str, channel: int, parameter: str) -> bool:
        """Return whether a data point was registered as a daemon-calculated one."""
        return (address, channel, parameter) in self._calculated_dp_keys

    def _build_custom_data_point(
        self,
        *,
        summary: CustomDPSummary,
        device_address: str,
        initial_state: dict[str, Any] | None = None,
    ) -> CustomDataPoint:
        if self._cdp_factory is not None:
            return self._cdp_factory(
                summary=summary,
                device_address=device_address,
                store=self,
                initial_state=initial_state,
            )
        return CustomDataPoint(
            summary=summary,
            device_address=device_address,
            store=self,
            initial_state=initial_state,
        )

    @staticmethod
    def _clear_value_override(*, dp: DataPoint) -> None:
        """
        Drop any optimistic HA-written value so a fresh daemon value shows through.

        The compat data-point layer overlays ``_value_override`` when HA
        writes a value optimistically; a genuine daemon value (whether from
        a ``value_changed`` push or an explicit REST re-sync) supersedes it.
        Shared by the push and refresh paths so they cannot drift.
        """
        if hasattr(dp, "_value_override"):
            del dp._value_override

    @staticmethod
    def _refresh_is_stale(*, current_modified_at: Any, incoming_modified_at: Any) -> bool:
        """
        Report whether a REST refresh is older than the in-store value.

        Closes a lost-update race: a live ``value_changed`` push can land
        between a ``refresh_*`` GET and its write-back, on a different task
        than the dispatch loop. Both timestamps must be present to compare;
        otherwise we let the refresh through (best effort).
        """
        return (
            current_modified_at is not None
            and incoming_modified_at is not None
            and incoming_modified_at < current_modified_at
        )

    async def refresh_custom_data_point(self, *, address: str, name: str) -> None:
        """
        Re-read one CDP's detail from the daemon and apply its state.

        Backs the compat ``load_data_point_value`` for custom entities.
        No-op without a transport or if the CDP is unknown.
        """
        if self._transport is None:
            return
        cdp = self._cdps.get((address, name))
        if cdp is None:
            return
        # Snapshot the apply-generation before the round-trip; if a live
        # ``state_changed`` push lands during the GET it bumps the counter,
        # and we drop this now-stale REST snapshot rather than overwrite the
        # newer pushed state (CDP state carries no wire timestamp to compare).
        generation = cdp._apply_generation
        detail = await self._ops_cdps.get(address=address, name=name)
        cdp = self._cdps.get((address, name))
        if cdp is None or cdp._apply_generation != generation:
            return
        if detail.state is not None:
            cdp._replace_state(state=detail.state)

    async def refresh_data_point(self, *, address: str, channel: int, parameter: str) -> None:
        """
        Re-read one data-point's value from the daemon and apply it.

        Backs the compat ``load_data_point_value`` call HA makes when an
        entity is added or manually refreshed. No-op if no transport is
        bound or its session is closed — HA adds entities while an entry is
        being torn down, and the value the store already holds stands in.
        Unknown data points are ignored (same as a missed push).
        """
        if self._transport is None or not self._transport.is_connected:
            return
        summary = await self._ops_devices.get_data_point(address=address, channel=channel, parameter=parameter)
        dp = self._data_points.get((address, channel, parameter))
        if dp is None:
            return
        if self._refresh_is_stale(
            current_modified_at=dp.summary.modified_at,
            incoming_modified_at=summary.modified_at,
        ):
            return
        dp._replace_summary(summary=summary)
        self._clear_value_override(dp=dp)

    # ---- walks beside live pushes ----

    @contextmanager
    def guard_live_updates(self) -> Iterator[None]:
        """
        Keep live pushes ahead of answers that may be older than them.

        A walk reads the model over REST while the event stream goes on. An
        answer can have been written before a push that has already been
        applied; taking it as it comes would turn a triggered alarm back to
        disarmed. Within this context the newest push of every object is
        remembered, and the ``attach_*`` / ``load_snapshot`` methods apply it
        again on top of the answer. The push always wins, with no clock
        involved: where the answer is the newer one, the push it already
        contains is still on its way through the stream.
        """
        self._running_walks += 1
        try:
            yield
        finally:
            self._running_walks -= 1
            if not self._running_walks:
                self._pushes_during_walk.clear()

    def _remember_push(self, *, key: _PushKey, payload: Any, known: bool) -> None:
        """Note a push for the walk that is running, if one is."""
        if not self._running_walks:
            return
        # Taken out first, so the order stays the order of the latest pushes.
        self._pushes_during_walk.pop(key, None)
        if known or len(self._pushes_during_walk) < _MAX_REMEMBERED_UNKNOWN_PUSHES:
            self._pushes_during_walk[key] = payload

    def _removed_during_walk(self, *, address: str) -> bool:
        """Return whether the device was removed while a walk was running, so its answer is outdated."""
        return (_PUSH_DEVICE_REMOVED, address) in self._pushes_during_walk

    def created_during_walk(self, *, address: str) -> bool:
        """Return whether the device was announced as new while the current walk was running."""
        return (_PUSH_DEVICE_CREATED, address) in self._pushes_during_walk

    # ---- read access ----

    @property
    def devices(self) -> Iterable[Device]:
        """All currently-known devices, in insertion order."""
        return self._devices.values()

    def get_device(self, *, address: str) -> Device | None:
        """Return the device for the given address, or ``None``."""
        return self._devices.get(address)

    def get_channel(self, *, address: str, number: int) -> Channel | None:
        """Return the channel for the given address and number, or ``None``."""
        return self._channels.get((address, number))

    def get_channel_by_address(self, *, channel_address: str) -> Channel | None:
        """
        Return the channel for a canonical ``"ADDR:idx"`` address, or ``None``.

        The daemon serialises channel references (e.g. the sysvar/program
        device link) as one canonical string; this resolves it against the
        channel graph. Malformed or unknown addresses yield ``None``.
        """
        device_address, sep, raw_number = channel_address.partition(":")
        if not sep:
            return None
        try:
            number = int(raw_number)
        except ValueError:
            return None
        return self._channels.get((device_address, number))

    def get_data_point(self, *, address: str, channel: int, parameter: str) -> DataPoint | None:
        """Return the data point for the given address, channel and parameter."""
        return self._data_points.get((address, channel, parameter))

    def channels_of(self, *, address: str) -> list[Channel]:
        """All channels of one device, sorted by channel number."""
        return [channel for _, channel in sorted(self._channels_by_device.get(address, {}).items())]

    @property
    def data_points(self) -> Iterable[DataPoint]:
        """Every data point currently known, across all devices/channels."""
        return self._data_points.values()

    def data_points_of(self, *, address: str, channel: int) -> list[DataPoint]:
        """All data-points of one (device, channel) pair, sorted by parameter."""
        return [dp for _, dp in sorted(self._data_points_by_channel.get((address, channel), {}).items())]

    def is_retired(self, *, address: str) -> bool:
        """
        Return whether the objects of a removed device are kept for its return.

        Stays ``True`` after the address came back for as long as a part of it
        has not been read again.
        """
        return address in self._retired

    # ---- writing the channel and data point maps ----

    def _put_channel(self, *, key: tuple[str, int], channel: Channel) -> None:
        self._channels[key] = channel
        self._channels_by_device.setdefault(key[0], {})[key[1]] = channel

    def _pop_channel(self, *, key: tuple[str, int]) -> Channel | None:
        channel = self._channels.pop(key, None)
        if (siblings := self._channels_by_device.get(key[0])) is not None:
            siblings.pop(key[1], None)
            if not siblings:
                del self._channels_by_device[key[0]]
        return channel

    def _put_data_point(self, *, key: tuple[str, int, str], data_point: DataPoint) -> None:
        self._data_points[key] = data_point
        self._data_points_by_channel.setdefault(key[:2], {})[key[2]] = data_point

    def _pop_data_point(self, *, key: tuple[str, int, str]) -> DataPoint | None:
        data_point = self._data_points.pop(key, None)
        if (siblings := self._data_points_by_channel.get(key[:2])) is not None:
            siblings.pop(key[2], None)
            if not siblings:
                del self._data_points_by_channel[key[:2]]
        return data_point

    # ---- devices that left and may return ----

    def _retire(self, *, device: Device) -> None:
        """Keep what a device consists of before it is dropped, forgetting the longest gone at the cap."""
        address = device.address
        # A part an earlier return did not bring back stays kept.
        retired = self._retired.pop(address, None) or _RetiredDevice()
        retired.device = device
        for channel in self.channels_of(address=address):
            retired.channels[channel.number] = channel
            for data_point in self.data_points_of(address=address, channel=channel.number):
                key = (address, channel.number, data_point.parameter)
                kept = retired.calculated if key in self._calculated_dp_keys else retired.data_points
                kept[key] = data_point
        for cdp in self.custom_data_points_of(address=address):
            retired.custom_data_points[cdp.name] = cdp
        while len(self._retired) >= self._max_devices:
            del self._retired[next(iter(self._retired))]
        self._retired[address] = retired

    def _returning(self, *, address: str) -> _RetiredDevice:
        """Return what is kept of a device that left, or an empty record."""
        return self._retired.get(address) or _RetiredDevice()

    def _settle_return(self, *, address: str) -> None:
        """Forget the record of a returned device once every part of it is in use again."""
        retired = self._retired.get(address)
        if (
            retired is not None
            and retired.device is None
            and not (retired.channels or retired.data_points or retired.calculated or retired.custom_data_points)
        ):
            del self._retired[address]

    # ---- custom data points (CDPs) ----

    def get_custom_data_point(self, *, address: str, name: str) -> CustomDataPoint | None:
        """Return the custom data point for the given address and name."""
        return self._cdps.get((address, name))

    @property
    def custom_data_points(self) -> Iterable[CustomDataPoint]:
        """Every custom data point currently known, across all devices."""
        return self._cdps.values()

    def custom_data_points_of(self, *, address: str) -> list[CustomDataPoint]:
        """All CDPs registered for a device, sorted by name."""
        return sorted(
            (cdp for k, cdp in self._cdps.items() if k[0] == address),
            key=lambda c: c.name,
        )

    def get_custom_data_point_by_channel(self, *, address: str, channel_no: int) -> CustomDataPoint | None:
        """Return the CDP whose primary channel is ``channel_no``, or ``None`` (O(1))."""
        return self._cdp_by_channel.get((address, channel_no))

    def _register_cdp(self, *, key: tuple[str, str], cdp: CustomDataPoint) -> None:
        """Add a CDP to both the name-keyed map and the channel-keyed index."""
        self._cdps[key] = cdp
        self._cdp_by_channel[(key[0], cdp.summary.channel_no)] = cdp

    def _drop_cdp(self, *, key: tuple[str, str]) -> None:
        """Remove a CDP from both maps, keeping the channel index in lock-step."""
        cdp = self._cdps.pop(key, None)
        if cdp is not None:
            self._cdp_by_channel.pop((key[0], cdp.summary.channel_no), None)

    # ---- week-profile data points ----

    def set_week_profile_data_point(self, *, address: str, data_point: Any, climate: bool) -> None:
        """Register a device's climate or default week-profile data point (built by the compat adapter)."""
        self._week_profile_dps.setdefault(address, {})[climate] = data_point

    def get_week_profile_data_point(self, *, address: str, climate: bool) -> Any:
        """Return a device's climate or default week-profile data point, or ``None`` if it has none."""
        return self._week_profile_dps.get(address, {}).get(climate)

    def get_week_profile_data_points(self, *, address: str) -> tuple[Any, ...]:
        """Return a device's week-profile data points, the default schedule ahead of the climate one."""
        by_kind = self._week_profile_dps.get(address, {})
        return tuple(dp for dp in (by_kind.get(False), by_kind.get(True)) if dp is not None)

    # ---- programs ----

    @property
    def programs(self) -> Iterable[Program]:
        """Every program currently known."""
        return self._programs.values()

    def get_program(self, *, program_id: str) -> Program | None:
        """Return the program for the given id, or ``None``."""
        return self._programs.get(program_id)

    # ---- sysvars ----

    @property
    def sysvars(self) -> Iterable[Sysvar]:
        """Every system variable currently known."""
        return self._sysvars.values()

    def get_sysvar(self, *, name: str) -> Sysvar | None:
        """Return the system variable for the given name, or ``None``."""
        return self._sysvars.get(name)

    # ---- alarm panels ----

    @property
    def alarm_panels(self) -> Iterable[AlarmPanel]:
        """Every alarm panel currently known (empty when alarm is disabled)."""
        return self._alarm_panels.values()

    @property
    def alarm_healthy(self) -> bool:
        """The engine-global alarm health verdict (``alarm.health_changed``)."""
        return self._alarm_healthy

    def get_alarm_panel(self, *, unique_id: str) -> AlarmPanel | None:
        """Return the panel for the daemon-computed unique id, or ``None``."""
        return self._alarm_panels.get(unique_id)

    def get_alarm_panel_by_zone(self, *, zone_id: str) -> AlarmPanel | None:
        """Return the panel of one alarm zone (or the master), or ``None``."""
        return self._alarm_panel_by_zone.get(zone_id)

    def set_alarm_panel_factory(self, *, factory: Callable[..., AlarmPanel] | None) -> None:
        """
        Install a factory that builds (subclasses of) :class:`AlarmPanel`.

        Must be set before :meth:`attach_alarm_panels` runs. The
        aiohomematic-compat layer uses this to have the store hold the
        categorised alarm-control-panel class so HA-side ``isinstance``
        dispatch works on the live store objects.
        """
        self._alarm_panel_factory = factory

    def _build_alarm_panel(self, *, summary: AlarmPanelEntity) -> AlarmPanel:
        if self._alarm_panel_factory is not None:
            return self._alarm_panel_factory(summary=summary, store=self)
        return AlarmPanel(summary=summary, store=self)

    def _register_alarm_panel(self, *, panel: AlarmPanel) -> None:
        self._alarm_panels[panel.unique_id] = panel
        self._alarm_panel_by_zone[panel.zone_id] = panel

    def _drop_alarm_panel(self, *, unique_id: str) -> None:
        self._panels_without_modes.discard(unique_id)
        panel = self._alarm_panels.pop(unique_id, None)
        if panel is not None:
            self._alarm_panel_by_zone.pop(panel.zone_id, None)

    def attach_alarm_panels(self, *, panels: list[AlarmPanelEntity]) -> None:
        """
        Replace the alarm-panel catalogue (``GET /alarm/panels``).

        Reconciles in place: an existing panel keeps its live instance
        (summary replaced), new panels are built, vanished panels are
        dropped — same never-rebuild-on-update discipline as
        :meth:`attach_custom_data_points`.

        A panel pushed while a guarded read was running keeps what the push
        said (:meth:`guard_live_updates`), also that it is new or removed.
        """
        incoming = {entity.unique_id for entity in panels}
        self._panels_without_modes -= incoming
        stale = [
            uid
            for uid in self._alarm_panels
            if uid not in incoming and (_PUSH_PANEL, uid) not in self._pushes_during_walk
        ]
        for uid in stale:
            self._drop_alarm_panel(unique_id=uid)
        for entity in panels:
            existing = self._alarm_panels.get(entity.unique_id)
            if existing is not None:
                existing._replace_summary(summary=entity)
                # Keep the zone index in lock-step (the zone id of an
                # existing unique_id cannot really change, but cheap).
                self._alarm_panel_by_zone[entity.zone_id] = existing
            elif self._can_admit_alarm_panel(unique_id=entity.unique_id):
                self._register_alarm_panel(panel=self._build_alarm_panel(summary=entity))
            if (push := self._pushes_during_walk.get((_PUSH_PANEL, entity.unique_id))) is not None:
                self._apply_alarm_panel(payload=push)

    def _can_admit_alarm_panel(self, *, unique_id: str) -> bool:
        """Report whether a net-new panel may be admitted (see :data:`_MAX_ALARM_PANELS`)."""
        if len(self._alarm_panels) < _MAX_ALARM_PANELS:
            return True
        if not self._panel_cap_warned:
            self._panel_cap_warned = True
            _LOGGER.warning(
                "alarm panel cap reached (%d) — refusing net-new panel %s and further new panels",
                _MAX_ALARM_PANELS,
                unique_id,
            )
        return False

    def alarm_panel_modes_known(self, *, unique_id: str) -> bool:
        """Return whether a catalogue read has named the panel's armable modes."""
        return unique_id not in self._panels_without_modes

    async def refresh_alarm_panels(self) -> None:
        """
        Read the alarm-panel catalogue again and reconcile the panels with it.

        Wire: ``GET /alarm/panels``. The only source of the armable modes: a
        push does not carry them.
        """
        with self.guard_live_updates():
            self.attach_alarm_panels(panels=await self._ops_alarm.list_panels())

    def apply_triggered_motion(self, *, sensors: list[AlarmTriggeredMotionSensor]) -> None:
        """
        Seed the per-panel latched-detector counts (``GET /alarm/triggered-motion``).

        Pure mutation, no I/O: the caller does the read. Every panel is
        written, so a zone that dropped to zero is cleared rather than
        keeping a stale count, and the master panel receives the total
        — which is the same scope the daemon's aggregate reset covers.

        There is no ``alarm.*`` broadcast for a latch, so this is the
        only way the counts move. :meth:`LoomClient.refresh_triggered_motion`
        owns the read and the cadence.
        """
        per_zone: dict[str, int] = {}
        for sensor in sensors:
            per_zone[sensor.zone_id] = per_zone.get(sensor.zone_id, 0) + 1
        for panel in self._alarm_panels.values():
            count = len(sensors) if panel.is_master else per_zone.get(panel.zone_id, 0)
            panel._set_triggered_motion_count(count=count)

    def attach_alarm_zone_statuses(self, *, statuses: list[AlarmZoneStatus]) -> None:
        """
        Seed the live zone detail (``GET /alarm/state``) onto the panels.

        Unknown zones are ignored — :meth:`attach_alarm_panels` owns
        catalogue parity.
        """
        for status in statuses:
            panel = self._alarm_panel_by_zone.get(status.id)
            if panel is not None:
                panel._replace_status(status=status)
        zones = {status.id for status in statuses}
        for (kind, *rest), push in tuple(self._pushes_during_walk.items()):
            if kind not in _ZONE_DETAIL_PUSHES or rest[0] not in zones:
                continue
            if kind == _PUSH_ZONE_STATE:
                self._apply_alarm_state(payload=push)
            elif kind == _PUSH_ZONE_COUNTDOWN:
                self._apply_alarm_countdown(payload=push)
            else:
                self._apply_alarm_readiness(payload=push)

    def apply_alarm_panel_changed(self, *, payload: AlarmPanelChangedPayload) -> None:
        """
        Apply an ``alarm.panel_changed`` push (state/availability/lifecycle).

        ``removed`` drops the panel. A push for an unknown panel seeds a
        stub entry (mirroring :meth:`apply_device_created`) — the payload
        carries everything but ``supported_modes``, which the next
        catalogue reconcile (``GET /alarm/panels``) fills in. The
        effective code policy (``code_arm_required`` /
        ``code_disarm_required``, daemon ≥ 0.43.x) rides every push, so
        live policy edits propagate without a reconcile.
        """
        self._remember_push(
            key=(_PUSH_PANEL, payload.unique_id), payload=payload, known=payload.unique_id in self._alarm_panels
        )
        self._apply_alarm_panel(payload=payload)

    def _apply_alarm_panel(self, *, payload: AlarmPanelChangedPayload) -> None:
        """Apply a panel push, live or again on top of an older catalogue."""
        if payload.removed:
            self._drop_alarm_panel(unique_id=payload.unique_id)
            return
        panel = self._alarm_panels.get(payload.unique_id)
        if panel is None:
            if not self._can_admit_alarm_panel(unique_id=payload.unique_id):
                return
            stub = AlarmPanelEntity.model_validate(
                {
                    "unique_id": payload.unique_id,
                    "zone_id": payload.zone_id,
                    "name": payload.name,
                    "category": "alarm_control_panel",
                    "state": payload.state,
                    "available": payload.available,
                    "master": payload.zone_id == MASTER_ZONE_ID,
                    "code_arm_required": payload.code_arm_required,
                    "code_disarm_required": payload.code_disarm_required,
                }
            )
            self._register_alarm_panel(panel=self._build_alarm_panel(summary=stub))
            self._panels_without_modes.add(payload.unique_id)
            return
        panel._replace_summary(
            summary=panel.summary.model_copy(
                update={
                    "name": payload.name,
                    "state": payload.state,
                    "available": payload.available,
                    "code_arm_required": payload.code_arm_required,
                    "code_disarm_required": payload.code_disarm_required,
                }
            )
        )

    def apply_alarm_state_changed(self, *, payload: AlarmStateChangedPayload) -> None:
        """
        Fold an ``alarm.state_changed`` push into the zone's live detail.

        Only the zone-level detail (mode, countdown lifetime) updates
        here — the HA state token travels on the parallel
        ``alarm.panel_changed`` push, so it is never re-derived
        client-side.
        """
        self._remember_zone_detail(kind=_PUSH_ZONE_STATE, zone_id=payload.zone_id, payload=payload)
        self._apply_alarm_state(payload=payload)

    def _remember_zone_detail(self, *, kind: str, zone_id: str, payload: Any) -> None:
        """Note a zone-detail push for a running walk."""
        self._remember_push(key=(kind, zone_id), payload=payload, known=zone_id in self._alarm_panel_by_zone)

    def _apply_alarm_state(self, *, payload: AlarmStateChangedPayload) -> None:
        panel = self._alarm_panel_by_zone.get(payload.zone_id)
        if panel is None:
            return
        panel._set_mode(mode=payload.mode.value if payload.mode is not None else None)
        # A countdown only survives the arming/pending phases; any other
        # transition ends it (the daemon stops ticking without a
        # terminating push).
        if payload.new_state.value not in ("arming", "pending"):
            panel._clear_countdown()

    def apply_alarm_countdown(self, *, payload: AlarmCountdownPayload) -> None:
        """Fold an ``alarm.countdown`` tick into the zone's live detail."""
        self._remember_zone_detail(kind=_PUSH_ZONE_COUNTDOWN, zone_id=payload.zone_id, payload=payload)
        self._apply_alarm_countdown(payload=payload)

    def _apply_alarm_countdown(self, *, payload: AlarmCountdownPayload) -> None:
        panel = self._alarm_panel_by_zone.get(payload.zone_id)
        if panel is None:
            return
        panel._set_countdown(
            kind=payload.kind.value,
            remaining_s=payload.remaining_s,
            total_s=payload.total_s,
        )

    def apply_alarm_readiness_changed(self, *, payload: AlarmReadinessChangedPayload) -> None:
        """Replace the zone's per-mode readiness from an ``alarm.readiness_changed`` push."""
        self._remember_zone_detail(kind=_PUSH_ZONE_READINESS, zone_id=payload.zone_id, payload=payload)
        self._apply_alarm_readiness(payload=payload)

    def _apply_alarm_readiness(self, *, payload: AlarmReadinessChangedPayload) -> None:
        panel = self._alarm_panel_by_zone.get(payload.zone_id)
        if panel is None:
            return
        panel._set_readiness(readiness=payload.readiness)

    def apply_alarm_triggered(self, *, payload: AlarmTriggeredPayload) -> None:
        """Record the trigger detail (incident id, cause, sensor) on the panel."""
        panel = self._alarm_panel_by_zone.get(payload.zone_id)
        if panel is None:
            return
        panel._record_incident(
            incident_id=payload.incident_id,
            cause=payload.cause,
            sensor_name=payload.sensor_name,
        )

    def apply_alarm_health_changed(self, *, payload: AlarmHealthChangedPayload) -> None:
        """Latch the engine-global health flag (panel availability rides ``panel_changed``)."""
        self._alarm_healthy = payload.healthy

    async def arm_alarm_zone(
        self,
        *,
        zone_id: str,
        mode: str,
        code: str | None = None,
        force: bool | None = None,
        skip_delay: bool | None = None,
        bypass: list[str] | None = None,
    ) -> AlarmArmAccepted:
        """
        Arm one alarm zone.

        Wire: ``POST /alarm/zones/{id}/arm``. Not retried — arming has
        side effects (exit delay, chirps) and readiness may change
        between attempts. The resulting state travels back via the
        ``alarm.panel_changed`` push.

        Returns the daemon's acceptance record. This used to discard it, and
        discarding it was the reason the delegation below could not simply
        happen: the façade validates the response, so a caller that threw it
        away turned an empty body into a parse error. The record says what the
        daemon accepted — which zones, with what delay — and only the caller
        can decide whether that matches what the user asked for.
        """
        return await self._ops_alarm.arm_zone(
            zone_id=zone_id, mode=mode, force=force, skip_delay=skip_delay, bypass=bypass, code=code
        )

    async def disarm_alarm_zone(self, *, zone_id: str, code: str | None = None) -> None:
        """Disarm one alarm zone. Wire: ``POST /alarm/zones/{id}/disarm``. Not retried."""
        await self._ops_alarm.disarm_zone(zone_id=zone_id, code=code)

    async def silence_alarm_zone(self, *, zone_id: str, code: str | None = None) -> None:
        """Silence one zone's sounding outputs. Wire: ``POST /alarm/zones/{id}/silence``."""
        await self._ops_alarm.silence_zone(zone_id=zone_id, code=code)

    async def acknowledge_alarm_zone(self, *, zone_id: str, code: str | None = None) -> None:
        """Acknowledge an ended incident. Wire: ``POST /alarm/zones/{id}/acknowledge``."""
        await self._ops_alarm.acknowledge_zone(zone_id=zone_id, code=code)

    async def silence_all_alarm_zones(self) -> None:
        """Silence every sounding output (break-glass). Wire: ``POST /alarm/silence-all``."""
        await self._ops_alarm.silence_all()

    async def reset_alarm_zone_motion(self, *, zone_id: str) -> AlarmMotionResetResult:
        """
        Clear one zone's latched motion/presence detectors.

        Wire: ``POST /alarm/zones/{id}/reset-motion`` (daemon ≥ 0.58.1).
        Not retried — the reset writes to devices, so a blind replay is
        real radio traffic.

        Unlike the other alarm verbs this returns the daemon's result
        instead of ``None``: the counters distinguish "nothing was
        latched" (``reset == 0 and failed == 0``) from "detectors did
        not answer" (``failed > 0``), and only the caller can decide
        what that means for the user. There is no ``alarm.*`` broadcast
        for a reset pass, so the return value is the only report.
        """
        return await self._ops_alarm.reset_zone_motion(zone_id=zone_id)

    async def reset_all_alarm_motion(self) -> AlarmMotionResetResult:
        """
        Clear every latched motion/presence detector across all zones.

        Wire: ``POST /alarm/reset-motion`` (daemon ≥ 0.58.1). Not
        retried. Same counter semantics as :meth:`reset_alarm_zone_motion`.
        """
        return await self._ops_alarm.reset_all_motion()

    # ---- CDP attach ----

    def attach_custom_data_points(
        self,
        *,
        device_address: str,
        cdps: list[CustomDPSummary],
    ) -> None:
        """
        Replace the CDP catalogue for one device.

        Used after :meth:`CustomDataPointsOperations.list_for_device`
        during bootstrap. Subsequent state changes attach via
        :meth:`apply_custom_data_point_state_changed`.

        A state pushed while a guarded walk was running stays
        (:meth:`guard_live_updates`).
        """
        if self._removed_during_walk(address=device_address):
            return
        incoming = {(device_address, summary.name) for summary in cdps}
        stale = [k for k in self._cdps if k[0] == device_address and k not in incoming]
        for k in stale:
            self._drop_cdp(key=k)
        returning = self._returning(address=device_address).custom_data_points
        for summary in cdps:
            key = (device_address, summary.name)
            existing = self._cdps.get(key)
            if existing is None and (existing := returning.pop(summary.name, None)) is not None:
                self._register_cdp(key=key, cdp=existing)
            if existing is not None:
                # Update in place — rebuilding would orphan the live twin HA
                # holds. Re-seed the live state from the fresh snapshot too.
                existing._replace_summary(summary=summary)
                if summary.state is not None:
                    existing._replace_state(state=summary.state)
                # Keep the channel index in lock-step in case the primary
                # channel moved between catalogue reads.
                self._cdp_by_channel[(device_address, summary.channel_no)] = existing
                self._reapply_cdp_state(key=key)
                continue
            # Seed the live state from the summary's snapshot (daemon
            # >= 0.x includes it in GET .../cdps) so entities start on
            # the real state instead of defaults until the first WS
            # ``custom_data_point.state_changed`` push arrives.
            self._register_cdp(
                key=key,
                cdp=self._build_custom_data_point(
                    summary=summary,
                    device_address=device_address,
                    initial_state=summary.state,
                ),
            )
            self._reapply_cdp_state(key=key)

    def _reapply_cdp_state(self, *, key: tuple[str, str]) -> None:
        """Put a state pushed during the running walk back on top of the summary's."""
        push = self._pushes_during_walk.get((_PUSH_CDP, *key))
        if push is not None:
            self._cdps[key]._replace_state(state=push.state or {})

    # ---- bulk load (bootstrap) ----

    def load_snapshot(self, *, snapshot: Snapshot) -> None:
        """
        Populate the device-level graph from a fresh ``/snapshot``.

        Channels and data-points are not part of the snapshot
        envelope (see DeviceSummary in openapi.yaml) — fetch them
        per device via :meth:`attach_device_detail` and
        :meth:`attach_channel_data_points`. Programs and sysvars
        come along in the same response so they load here in one
        pass.

        The ``central_id`` is taken from the snapshot's interface list
        (it is a component of every hub / internal / virtual-remote
        routing key), unless one was already pinned via
        :meth:`set_central_id`.
        """
        if not self._central_id:
            self.set_central_id(central_id=self._infer_central_id(snapshot=snapshot))
        for summary in snapshot.devices:
            self._upsert_device_summary(summary=summary)
        self.attach_hub_catalogue(sysvars=snapshot.sysvars, programs=snapshot.programs)

    def _infer_central_id(self, *, snapshot: Snapshot) -> str | None:
        """
        Derive this central's id from the snapshot's interface list.

        The daemon mediates *every* configured central, so the interface
        list may carry several distinct ``central_id`` values (the
        daemon-side central *names*). Adopting a foreign central's id
        would make ``_matches_central``-style filters accept that
        central's sysvars/programs/interfaces and leak its entities into
        this HA entry. Resolution order:

        1. the candidate equal to the configured :attr:`central_name`
           (the integration's instance name) — the only safe pick in a
           multi-central deployment;
        2. the single unique candidate when all interfaces agree
           (single-central deployment whose daemon name may differ from
           the HA instance name);
        3. ``None`` when the list is ambiguous — central-scoped filters
           then match the configured name only.
        """
        candidates = [iface.central_id for iface in snapshot.interfaces or () if iface.central_id]
        if self._central_name and self._central_name in candidates:
            return self._central_name
        unique = list(dict.fromkeys(candidates))
        if len(unique) == 1:
            return unique[0]
        if unique:
            _LOGGER.warning(
                "Snapshot reports multiple centrals %s and none matches the "
                "configured central name %r — leaving central_id unset so "
                "only payloads tagged %r are accepted",
                unique,
                self._central_name,
                self._central_name,
            )
        return None

    def attach_device_detail(self, *, detail: DeviceDetail) -> bool:
        """
        Apply a full ``GET /devices/{addr}`` detail record.

        Idempotent: re-applying overwrites firmware / availability and
        re-registers every channel in the detail. Channels that are no
        longer present in the new detail are removed; their
        data-points go with them.

        Returns whether the device's firmware record changed: the installed
        or available version, the CCU's update state, or the daemon's derived
        update status. A device the store did not hold before counts as
        changed; a device refused by the device cap does not.
        """
        before = self._firmware_signature(address=detail.address)
        # DeviceDetail extends DeviceSummary, so we can pass it through
        # the upsert path that handles the common case.
        device = self._upsert_device_summary(summary=detail)
        if device is None:
            return False  # device cap reached — a net-new address was refused
        device._attach_detail(
            firmware=detail.firmware,
            availability=detail.availability,
        )
        if (push := self._pushes_during_walk.get((_PUSH_REFRESHED, detail.address))) is not None:
            self._apply_device_refreshed(payload=push)

        new_numbers: set[int] = set()
        for channel_summary in detail.channels or ():
            self._upsert_channel(summary=channel_summary)
            new_numbers.add(channel_summary.number)

        # Garbage-collect channels (and their DPs) that vanished.
        for number in set(self._channels_by_device.get(detail.address, ())) - new_numbers:
            self._drop_channel(key=(detail.address, number))
        return before != self._firmware_signature(address=detail.address)

    def _firmware_signature(self, *, address: str) -> tuple[str | None, ...] | None:
        """Return what an update entity shows of a device's firmware, or ``None`` when unknown."""
        device = self._devices.get(address)
        if device is None:
            return None
        return (device.firmware, device.available_firmware, device.firmware_update_state, device.update_status)

    def attach_channel_data_points(
        self,
        *,
        device_address: str,
        channel_number: int,
        data_points: list[DataPointSummary],
    ) -> None:
        """
        Register the data-points of one channel.

        Reconciles the channel's generic DPs against the daemon's
        authoritative catalogue *in place*: an existing DP keeps its live
        instance (its summary is replaced), genuinely new parameters are
        built, and parameters the daemon dropped are removed. Rebuilding a
        surviving DP would orphan the reference HA already holds — after a
        replay-lost re-bootstrap that would silently freeze every entity —
        so this follows the same never-rebuild-on-update discipline as
        :meth:`_upsert_program` / :meth:`_upsert_sysvar`.

        Calculated DPs share the ``_data_points`` map but are attached by a
        separate start-time path that this method never re-runs, so they are
        excluded from the stale sweep (see :attr:`_calculated_dp_keys`).
        """
        if self._removed_during_walk(address=device_address):
            return
        held = set(self._data_points_by_channel.get((device_address, channel_number), ()))
        for parameter in held - {dp.parameter for dp in data_points}:
            if (key := (device_address, channel_number, parameter)) not in self._calculated_dp_keys:
                self._pop_data_point(key=key)

        returning = self._returning(address=device_address).data_points
        for dp_summary in data_points:
            key = (device_address, channel_number, dp_summary.parameter)
            existing = self._data_points.get(key)
            if existing is None and (existing := returning.pop(key, None)) is not None:
                self._put_data_point(key=key, data_point=existing)
            if existing is None:
                data_point = self._build_data_point(
                    summary=dp_summary,
                    device_address=device_address,
                    channel_number=channel_number,
                )
                self._put_data_point(key=key, data_point=data_point)
            else:
                existing._replace_summary(summary=dp_summary)
            self._reapply_value(key=key)
        self._settle_return(address=device_address)

    def _reapply_value(self, *, key: tuple[str, int, str]) -> None:
        """Put a value pushed during the running walk back on top of the summary's."""
        address, channel, parameter = key
        push = self._pushes_during_walk.get((_PUSH_VALUE, address, str(channel), parameter))
        if push is not None:
            self._apply_value(dp=self._data_points[key], payload=push)

    # ---- live updates ----

    def apply_value_changed(self, *, payload: DataPointValueChangedPayload) -> None:
        """
        Update one data-point's value from a ``datapoint.value_changed`` push.

        Missing data-points are logged but not auto-created — the
        bootstrap workflow is responsible for catalogue parity. A
        spurious event for an unknown DP is almost always a sign that
        the catalogue is stale; logging it surfaces that without
        silently inventing entries that the daemon doesn't believe in.
        """
        key = (payload.device_address, payload.channel, payload.parameter)
        dp = self._data_points.get(key)
        self._remember_push(
            key=(_PUSH_VALUE, payload.device_address, str(payload.channel), payload.parameter),
            payload=payload,
            known=dp is not None,
        )
        if dp is None:
            _LOGGER.debug(
                "value_changed for unknown data-point %s — ignoring (catalogue out of sync; resync via /devices/%s)",
                ".".join(map(str, key)),
                payload.device_address,
            )
            return
        self._apply_value(dp=dp, payload=payload)
        self._clear_value_override(dp=dp)

    @staticmethod
    def _apply_value(*, dp: DataPoint, payload: DataPointValueChangedPayload) -> None:
        """Write a pushed value onto the data point's summary."""
        new_summary = dp.summary.model_copy(
            update={
                "value": payload.value,
                # The daemon owns this projection and puts it on the push
                # (api ≥ 7.7.0), so it is copied, never recomputed: an
                # absent value means `value` already is the displayable
                # number — a trivial multiplier, or a value no projection
                # applies to — and rebuilding it here from the summary's
                # multiplier would be a second opinion about the daemon's
                # own arithmetic. `value` stays the raw CCU wire value
                # because the write path sends it back unchanged.
                "display_value": payload.display_value,
                "observed": True,
                "modified_at": payload.modified_at,
                "last_changed_at": payload.modified_at,
                "last_seen_at": payload.modified_at,
            }
        )
        dp._replace_summary(summary=new_summary)

    def apply_device_created(self, *, payload: DeviceCreatedPayload) -> None:
        """
        Register a freshly-paired device as a stub entry.

        The push payload carries only address / model / interface_id
        — channels and data-points still need to be fetched via
        ``GET /devices/{addr}``. We seed a minimal :class:`Device` so
        callers can immediately reference it; the next
        ``attach_device_detail`` call completes the graph.
        """
        self._pushes_during_walk.pop((_PUSH_DEVICE_REMOVED, payload.device_address), None)
        self._remember_push(
            key=(_PUSH_DEVICE_CREATED, payload.device_address),
            payload=payload,
            known=payload.device_address in self._devices,
        )
        if payload.device_address in self._devices:
            return
        if not self._can_admit_device(address=payload.device_address):
            return
        stub = DeviceSummary(
            address=payload.device_address,
            central=payload.central,
            interface=payload.interface_id or "",
            interface_id=payload.interface_id,
            model=payload.model,
            name=payload.device_address,
            available=True,
            channels_count=0,
            # Stub defaults — corrected by the next ``attach_device_detail``,
            # which carries the daemon's authoritative flags.
            updatable=False,
            update_available=False,
            master_pushes_config_pending=False,
            has_sub_devices=False,
            # Required on the summary since daemon api 7.23.0, and unknown
            # until the device is read: the push carries neither. An empty
            # firmware record and a reachability that mirrors ``available``
            # are the only honest stand-ins — both are replaced wholesale by
            # the next ``attach_device_detail``.
            firmware=DeviceFirmware(),
            availability=DeviceAvailability(IsReachable=True),
        )
        returning = self._returning(address=payload.device_address)
        device, returning.device = returning.device, None
        if device is None:
            device = Device(summary=stub, store=self)
        else:
            # What is known of it says more than the push; the read corrects it.
            device._update_summary(summary=device.summary.model_copy(update={"available": True}))
        self._devices[payload.device_address] = device

    def apply_device_availability_changed(self, *, payload: DeviceAvailabilityChangedPayload) -> None:
        """
        Flip a device's ``available`` flag from a ``device.availability_changed`` push.

        The payload's ``available`` matches the ``available`` field of the
        device's REST summary, so the summary is the single place it lands;
        every reader (:attr:`Device.available`, the compat twins' per-entity
        ``available``) resolves it live from there. A push for an unknown
        device is logged + ignored (same rationale as
        :meth:`apply_value_changed` — the bootstrap owns catalogue parity).
        """
        self._remember_push(
            key=(_PUSH_AVAILABILITY, payload.device_address),
            payload=payload,
            known=payload.device_address in self._devices,
        )
        device = self._devices.get(payload.device_address)
        if device is None:
            _LOGGER.debug(
                "availability_changed for unknown device %s — ignoring (catalogue out of sync)",
                payload.device_address,
            )
            return
        if device.summary.available == payload.available:
            return
        device._update_summary(summary=device.summary.model_copy(update={"available": payload.available}))

    def set_availability_forced_listener(self, *, listener: Callable[[Device, bool], None] | None) -> None:
        """
        Install the callback told that a device's availability override changed.

        Called as ``listener(device, changed)``; ``changed`` says whether
        :attr:`Device.available` moved with it.
        """
        self._availability_forced_listener = listener

    def notify_availability_forced(self, *, device: Device, changed: bool) -> None:
        """Report a changed availability override to the installed listener."""
        if self._availability_forced_listener is not None:
            self._availability_forced_listener(device, changed)

    def clear_forced_availability(self, *, interface_id: str | None = None) -> None:
        """Drop the availability overrides of one interface's devices, or of all devices."""
        for device in tuple(self._devices.values()):
            if interface_id is None or device.interface_id == interface_id:
                device.set_forced_availability(forced_availability=ForcedDeviceAvailability.NotSet)

    def apply_device_refreshed(self, *, payload: DeviceRefreshedPayload) -> None:
        """
        Advance a device's ``LastRefreshed`` from a ``device.refreshed`` push.

        The daemon throttles the broadcast to one frame per device per
        two-second window, so ``refreshed_at`` may trail the exact value the
        REST summary carries. The timestamp therefore only moves forward: a
        push older than what a snapshot or detail read already attached is
        dropped rather than allowed to rewind it.

        Ignored for an unknown device (the bootstrap owns catalogue parity,
        as in :meth:`apply_value_changed`) and for a device with no
        availability record yet — a ``device.created`` stub before its
        reconcile, which then attaches the exact value. No record is
        invented to hold the timestamp.
        """
        self._remember_push(
            key=(_PUSH_REFRESHED, payload.device_address),
            payload=payload,
            known=payload.device_address in self._devices,
        )
        self._apply_device_refreshed(payload=payload)

    def _apply_device_refreshed(self, *, payload: DeviceRefreshedPayload) -> None:
        device = self._devices.get(payload.device_address)
        if device is None:
            _LOGGER.debug(
                "device.refreshed for unknown device %s — ignoring (catalogue out of sync)",
                payload.device_address,
            )
            return
        availability = device.availability_detail
        if availability is None:
            return
        current = availability.LastRefreshed
        if current is not None and current >= payload.refreshed_at:
            return
        device._replace_availability(
            availability=availability.model_copy(update={"LastRefreshed": payload.refreshed_at})
        )

    def apply_device_removed(self, *, payload: DeviceRemovedPayload) -> None:
        """
        Drop a device and everything that hung off it, but keep its objects for a return.

        A removal need not be final: a daemon that reads a central's devices
        afresh announces every one of them as removed first. Home Assistant
        keeps its entities, and with them the objects they were built on, so a
        device that comes back gets the same ones.
        """
        addr = payload.device_address
        self._pushes_during_walk.pop((_PUSH_DEVICE_CREATED, addr), None)
        self._remember_push(key=(_PUSH_DEVICE_REMOVED, addr), payload=payload, known=addr in self._devices)
        if (device := self._devices.get(addr)) is not None:
            self._retire(device=device)
        self._devices.pop(addr, None)
        for number in tuple(self._channels_by_device.get(addr, ())):
            self._drop_channel(key=(addr, number))
        # CDPs are device-scoped, not channel-scoped — drop them too.
        stale_cdps = [cdp_key for cdp_key in self._cdps if cdp_key[0] == addr]
        for cdp_key in stale_cdps:
            self._drop_cdp(key=cdp_key)
        # The per-device week-profile DPs are registered outside the channel
        # graph, so channel GC never reaches them — drop them explicitly, else
        # they accrue across unpair events (a slow leak).
        self._week_profile_dps.pop(addr, None)

    def apply_sysvar_changed(self, *, payload: SysvarChangedPayload) -> None:
        """
        Replace one sysvar's value from a ``hub.sysvar_changed`` push.

        Unknown sysvars are logged + ignored (same rationale as
        :meth:`apply_value_changed`).

        The push's ``last_changed_at`` replaces the cached change time, so
        the summary does not keep the time of the last catalogue read. An
        absent one keeps the cached time: it means a daemon older than
        api 21.3.0 or a variable that has left the hub, never "unchanged
        since forever". ``last_seen_at`` is not on the push; a change is an
        observation, so it is raised to at least the change time.
        """
        self._remember_push(key=(_PUSH_SYSVAR, payload.name), payload=payload, known=payload.name in self._sysvars)
        self._apply_sysvar(payload=payload)

    def _apply_sysvar(self, *, payload: SysvarChangedPayload) -> None:
        sysvar = self._sysvars.get(payload.name)
        if sysvar is None:
            _LOGGER.debug("sysvar_changed for unknown sysvar %r — ignoring", payload.name)
            return
        times: dict[str, Any] = {}
        if (changed_at := payload.last_changed_at) is not None:
            times["last_changed_at"] = changed_at
            seen_at = sysvar.summary.last_seen_at
            if seen_at is None or seen_at < changed_at:
                times["last_seen_at"] = changed_at
        new_summary = sysvar.summary.model_copy(
            update={
                **times,
                "value": payload.value,
                "observed": True,
                # The push carries the device link (the same value the REST
                # summary holds — absent means unlinked), so a re-resolved
                # link (renamed variable, changed CCU channel assignment)
                # propagates live without a catalogue refresh.
                "channel": payload.channel,
                "device_address": payload.device_address,
            }
        )
        sysvar._replace_summary(summary=new_summary)

    def apply_program_executed(self, *, payload: ProgramExecutedPayload) -> None:
        """
        Acknowledge a program execution event.

        The catalogue itself doesn't change, but a subscriber may want to
        react to the event itself (logged / used by HA-side automations).
        A device link carried by the push is folded into the program's
        summary so consumers see the current attachment; an *absent* link
        is ambiguous on this event (unlinked vs. hub model not yet loaded
        on the daemon) and therefore never clears an existing one — the
        next catalogue refresh is authoritative for unlinking.
        """
        _LOGGER.debug(
            "program_executed: %s (trigger=%s, success=%s)",
            payload.program_id,
            payload.trigger,
            payload.success,
        )
        program = self._programs.get(payload.program_id)
        if program is None or not payload.channel:
            return
        summary = program.summary
        if payload.channel != summary.channel or payload.device_address != summary.device_address:
            self._upsert_program(
                summary=summary.model_copy(
                    update={"channel": payload.channel, "device_address": payload.device_address}
                )
            )

    def apply_program_changed(self, *, payload: ProgramChangedPayload) -> None:
        """
        Apply a program's activity flip from a ``hub.program_changed`` push.

        A CCU program is two controls: the activity flag decides whether it
        reacts at all, and the execution runs it once. The CCU refuses the
        execution while the flag is off, so the two travel together on this
        push and land on one summary — the button reads ``execute_available``,
        the switch reads ``active``, and both are views of the same record.

        Unknown programs are logged and ignored (same rationale as
        :meth:`apply_value_changed`). A device link carried by the push is
        folded in; an absent one never clears an existing link, matching
        :meth:`apply_program_executed`.
        """
        self._remember_push(
            key=(_PUSH_PROGRAM, payload.program_id), payload=payload, known=payload.program_id in self._programs
        )
        self._apply_program(payload=payload)

    def _apply_program(self, *, payload: ProgramChangedPayload) -> None:
        program = self._programs.get(payload.program_id)
        if program is None:
            _LOGGER.debug(
                "program_changed for unknown program %r — ignoring (catalogue out of sync)",
                payload.program_id,
            )
            return
        update: dict[str, Any] = {
            "active": payload.active,
            "execute_available": payload.execute_available,
        }
        if payload.channel:
            update["channel"] = payload.channel
            update["device_address"] = payload.device_address
        self._upsert_program(summary=program.summary.model_copy(update=update))

    def apply_custom_data_point_state_changed(self, *, payload: CustomDataPointStateChangedPayload) -> None:
        """
        Replace one CDP's state dict from a ``custom_data_point.state_changed`` push.

        Unknown CDPs are logged at debug + ignored — same rationale as
        :meth:`apply_value_changed`: the bootstrap workflow is
        responsible for catalogue parity. A spurious event hints at a
        stale catalogue, not a missing entry.
        """
        key = (payload.device_address, payload.name)
        cdp = self._cdps.get(key)
        self._remember_push(key=(_PUSH_CDP, *key), payload=payload, known=cdp is not None)
        if cdp is None:
            _LOGGER.debug(
                "custom_data_point.state_changed for unknown CDP %s.%s — ignoring",
                payload.device_address,
                payload.name,
            )
            return
        cdp._replace_state(state=payload.state or {})

    # ---- write-back ----

    async def set_value(
        self,
        *,
        address: str,
        channel: int,
        parameter: str,
        value: Any,
        priority: str | None = None,
        retry: bool | None = None,
    ) -> None:
        """
        Translate a domain ``send_value`` into a daemon REST call.

        A write the daemon did not send because a newer one to the same
        parameter was is no failure: the newer value stands. On a channel
        that drives a lock or a garage door it is one and raises
        :class:`LoomSupersededError`.

        ``retry=False`` sends the write at most once, as every ACTION
        parameter is (:meth:`is_repeatable_write`).
        """
        repeat = retry is not False and self.is_repeatable_write(address=address, channel=channel, parameter=parameter)
        try:
            await self._ops_datapoints.set_value(
                address=address, channel=channel, parameter=parameter, value=value, priority=priority, retry=repeat
            )
        except LoomSupersededError:
            if self.is_entrance_channel(address=address, channel=channel):
                raise
            _LOGGER.debug("Write to %s:%s/%s superseded by a newer one", address, channel, parameter)

    def is_repeatable_write(self, *, address: str, channel: int, parameter: str) -> bool:
        """
        Return whether writing a parameter twice does what writing it once does.

        Not for an ACTION parameter (a button press acts on every write), and
        not for one the store does not know, whose type is then unknown too.
        """
        dp = self._data_points.get((address, channel, parameter))
        return dp is not None and dp.type is not None and dp.type.upper() != "ACTION"

    def is_entrance_channel(self, *, address: str, channel: int) -> bool:
        """Return whether a lock or a garage door is materialised on the channel."""
        cdp = self._cdp_by_channel.get((address, channel))
        return cdp is not None and cdp.is_entrance

    async def set_sysvar(self, *, name: str, value: Any) -> None:
        """
        Write a sysvar's runtime value back to the CCU.

        Wire: ``PUT /sysvars/{name}``.
        """
        await self._ops_hub.set_sysvar(name=name, value=value)

    async def execute_program(self, *, program_id: str) -> None:
        """
        Trigger a CCU program.

        Wire: ``POST /programs/{id}/execute``. Not retried — programs
        can have side effects (cover open, notification send) where
        a double-invocation is the wrong default.
        """
        await self._ops_hub.execute_program(program_id=program_id)

    async def set_program_enabled(self, *, program_id: str, active: bool) -> None:
        """
        Activate or deactivate a CCU program, then re-read it.

        Wire: ``PATCH /programs/{id}`` with ``{"active": …}``. Idempotent —
        writing the state a program already has is a no-op on the CCU — so the
        call is retried.

        The daemon accepts the write as scheduled (202) and pushes
        ``hub.program_changed`` once the CCU confirms the flip. The re-read
        here is the belt to that braces: it settles the local view for a
        consumer that reads the program straight after the call, without
        waiting for the push.
        """
        await self._ops_hub.set_program_enabled(program_id=program_id, active=active)
        await self.refresh_program(program_id=program_id)

    async def refresh_program(self, *, program_id: str) -> None:
        """
        Re-read one program from the daemon and apply it.

        Wire: ``GET /programs/{id}``. No-op without a transport or when the
        daemon does not know the program (it may have been deleted between the
        catalogue read and this call).
        """
        if self._transport is None:
            return
        self._upsert_program(summary=await self._ops_hub.get_program(program_id=program_id))

    async def invoke_custom_data_point(
        self,
        *,
        address: str,
        name: str,
        operation: str,
        params: dict[str, Any] | None = None,
        priority: str | None = None,
    ) -> None:
        """Translate a domain ``CustomDataPoint.invoke`` into a CDP-invoke REST call."""
        await self._ops_cdps.invoke(address=address, name=name, operation=operation, params=params, priority=priority)

    # ---- internals ----

    def _upsert_device_summary(self, *, summary: DeviceSummary) -> Device | None:
        if self._removed_during_walk(address=summary.address):
            return None  # removed after the answer was written
        if (push := self._pushes_during_walk.get((_PUSH_AVAILABILITY, summary.address))) is not None:
            summary = summary.model_copy(update={"available": push.available})
        device = self._devices.get(summary.address)
        if device is None:
            if not self._can_admit_device(address=summary.address):
                return None
            returning = self._returning(address=summary.address)
            device, returning.device = returning.device, None
            if device is None:
                device = Device(summary=summary, store=self)
            else:
                device._update_summary(summary=summary)
            self._devices[summary.address] = device
        else:
            device._update_summary(summary=summary)
        return device

    def _can_admit_device(self, *, address: str) -> bool:
        """
        Report whether a *net-new* device address may be admitted.

        Guards every growth path (``load_snapshot`` and the live
        ``device.created`` push) against unbounded map growth from a hostile
        daemon streaming unique addresses. Updates to an already-known address
        never reach here, so existing devices keep refreshing even at the cap.
        """
        if address in self._devices or len(self._devices) < self._max_devices:
            return True
        if not self._device_cap_warned:
            self._device_cap_warned = True
            _LOGGER.warning(
                "device cap reached (%d) — refusing net-new device %s and further new devices; "
                "existing devices continue to update",
                self._max_devices,
                address,
            )
        return False

    def attach_channel_calculated_data_points(
        self,
        *,
        device_address: str,
        channel_number: int,
        calculated: list[CalculatedDPSummary],
    ) -> None:
        """
        Register daemon-calculated DPs for one channel.

        They live in the same ``(address, channel, parameter)`` map as the
        generic data points, so ``apply_value_changed`` routes the daemon's
        ``datapoint.value_changed`` pushes to them without special-casing.

        A re-bootstrap keeps the live instance, as the generic path does: an
        existing calculated DP takes the new record in place
        (``_replace_calculated_summary``, which answers ``False`` when the
        record no longer fits the instance's class), and only a new or
        re-classed one is built. Rebuilding would orphan the instance HA holds
        and announce a twin it rejects as a duplicate unique ID.
        """
        if self._calculated_factory is None or self._removed_during_walk(address=device_address):
            return
        returning = self._returning(address=device_address).calculated
        for calc in calculated:
            key = (device_address, channel_number, calc.name)
            existing = self._data_points.get(key) if key in self._calculated_dp_keys else returning.pop(key, None)
            replace = getattr(existing, "_replace_calculated_summary", None)
            if existing is None or replace is None or not replace(calc=calc):
                existing = self._calculated_factory(
                    summary=calc,
                    device_address=device_address,
                    channel_number=channel_number,
                    store=self,
                )
            self._put_data_point(key=key, data_point=existing)
            self._calculated_dp_keys.add(key)
            self._reapply_value(key=key)
        self._settle_return(address=device_address)

    def set_calculated_data_point_factory(self, *, factory: Callable[..., DataPoint] | None) -> None:
        """Install the categorised calculated-DP factory (compat layer)."""
        self._calculated_factory = factory

    def set_hub_data_point_factories(
        self,
        *,
        program_factory: Callable[..., Sequence[Program]] | None = None,
        sysvar_factory: Callable[..., Sysvar] | None = None,
    ) -> None:
        """
        Install the categorised hub-DP factories (compat layer).

        Mirrors :meth:`set_calculated_data_point_factory`: the store builds the
        categorised instance so there is exactly one live object per hub entity
        and an ``_upsert_*`` reaches the object a consumer already holds.
        Install before the first catalogue merge; entries already present are
        rebuilt so a late install is not silently half-applied.
        """
        self._program_factory = program_factory
        self._sysvar_factory = sysvar_factory
        for program in list(self._programs.values()):
            if program_factory is not None and program.id not in self._program_dps:
                self._program_dps[program.id] = tuple(
                    program_factory(
                        summary=program.summary,
                        store=self,
                        enabled_default=bool(program.summary.enabled_default),
                    )
                )
        if sysvar_factory is not None:
            for name, sysvar in list(self._sysvars.items()):
                if type(sysvar) is Sysvar:  # not yet categorised
                    self._sysvars[name] = sysvar_factory(
                        summary=sysvar.summary,
                        store=self,
                        enabled_default=bool(sysvar.summary.enabled_default),
                    )

    def program_data_points(self, *, program_id: str) -> tuple[Program, ...]:
        """
        Return the categorised twins of one program (button + switch).

        Empty when no factory is installed or the program is unknown.
        """
        return self._program_dps.get(program_id, ())

    async def refresh_calculated_data_point(self, *, address: str, channel: int, name: str) -> None:
        """Re-read one calculated DP from the daemon and apply its value."""
        if self._transport is None:
            return
        calc = await self._ops_devices.get_calculated_data_point(address=address, channel=channel, name=name)
        dp = self._data_points.get((address, channel, name))
        if dp is not None:
            if self._refresh_is_stale(
                current_modified_at=dp.summary.modified_at,
                incoming_modified_at=calc.modified_at,
            ):
                return
            new_summary = dp.summary.model_copy(
                update={
                    "value": calc.value,
                    "observed": calc.observed,
                    "modified_at": calc.modified_at,
                }
            )
            dp._replace_summary(summary=new_summary)
            # `available` has no slot on the generic summary shape, so it is
            # applied to the data point itself. A source the daemon flagged
            # leaves value and `observed` untouched — this flag is the only
            # thing that changes, and the re-read is where the client learns it.
            if isinstance(dp, _CalculatedAvailabilityAware):
                dp.apply_calculated_availability(available=calc.available)
            self._clear_value_override(dp=dp)

    async def refresh_device(self, *, address: str) -> bool:
        """
        Re-fetch one device's detail (incl. firmware record) into the store.

        Backs the compat ``DpUpdate.refresh_firmware_data``. Returns whether
        the firmware record changed (:meth:`attach_device_detail`). No-op
        without a transport, which returns ``False``.
        """
        if self._transport is None:
            return False
        return self.attach_device_detail(detail=await self._ops_devices.get_device_detail(address=address))

    async def update_device_firmware(self, *, address: str) -> None:
        """
        Trigger the device's OTA firmware update on the daemon.

        Wire: ``POST /devices/{addr}/firmware/update``. Never retried —
        a duplicated trigger could double-flash the device.
        """
        await self._ops_devices.update_firmware(address=address)

    def attach_hub_catalogue(
        self,
        *,
        sysvars: list[SysvarSummary] | None = None,
        programs: list[ProgramSummary] | None = None,
    ) -> None:
        """
        Merge the full hub catalogue into the store.

        The bootstrap snapshot only carries the hub data the daemon's
        snapshot index holds (in multi-central deployments that is the
        first central's set); ``GET /sysvars`` / ``GET /programs``
        return the complete daemon-wide catalogue — callers fetch those
        and merge them here. Entries of another central are left out: the
        store keys system variables by name, and two CCUs can hold the same
        one.
        """
        for sysvar in sysvars or ():
            if not self.accepts_central(central=sysvar.central):
                continue
            self._upsert_sysvar(summary=sysvar)
            if (push := self._pushes_during_walk.get((_PUSH_SYSVAR, sysvar.name))) is not None:
                self._apply_sysvar(payload=push)
        for program in programs or ():
            if not self.accepts_central(central=program.central):
                continue
            self._upsert_program(summary=program)
            if (changed := self._pushes_during_walk.get((_PUSH_PROGRAM, program.id))) is not None:
                self._apply_program(payload=changed)

    def drop_sysvar(self, *, name: str) -> None:
        """Forget a system variable the CCU no longer has; one pushed during the running walk stays."""
        if (_PUSH_SYSVAR, name) not in self._pushes_during_walk:
            self._sysvars.pop(name, None)

    def drop_program(self, *, program_id: str) -> None:
        """Forget a program the CCU no longer has; one pushed during the running walk stays."""
        if (_PUSH_PROGRAM, program_id) not in self._pushes_during_walk:
            self._programs.pop(program_id, None)
            self._program_dps.pop(program_id, None)

    def _upsert_program(self, *, summary: ProgramSummary) -> None:
        existing = self._programs.get(summary.id)
        if existing is None:
            self._programs[summary.id] = Program(summary=summary, store=self)
            if self._program_factory is not None:
                self._program_dps[summary.id] = tuple(
                    self._program_factory(
                        summary=summary,
                        store=self,
                        enabled_default=bool(summary.enabled_default),
                    )
                )
            return
        existing._replace_summary(summary=summary)
        # The categorised twins carry their own summary reference; a consumer
        # holds one of *those*, so the update has to reach them too. Both read
        # the same record — the button's availability and the switch's state
        # are two views of one program.
        for twin in self._program_dps.get(summary.id, ()):
            twin._replace_summary(summary=summary)

    def _upsert_sysvar(self, *, summary: SysvarSummary) -> None:
        existing = self._sysvars.get(summary.name)
        if existing is None:
            self._sysvars[summary.name] = (
                self._sysvar_factory(summary=summary, store=self, enabled_default=bool(summary.enabled_default))
                if self._sysvar_factory is not None
                else Sysvar(summary=summary, store=self)
            )
            return
        existing._replace_summary(summary=summary)

    def _upsert_channel(self, *, summary: ChannelSummary) -> None:
        device_address = summary.address.split(":", 1)[0]
        key = (device_address, summary.number)
        existing = self._channels.get(key)
        if existing is None and (existing := self._returning(address=device_address).channels.pop(key[1], None)):
            self._put_channel(key=key, channel=existing)
        if existing is None:
            self._put_channel(key=key, channel=Channel(summary=summary, store=self))
        else:
            # Update in place — rebuilding would orphan the live reference a
            # consumer already holds (freezing it after a re-bootstrap).
            existing._replace_summary(summary=summary)

    def _drop_channel(self, *, key: tuple[str, int]) -> None:
        self._pop_channel(key=key)
        # Drop any DPs hanging off this channel (generic and calculated).
        for parameter in tuple(self._data_points_by_channel.get(key, ())):
            self._pop_data_point(key=(*key, parameter))
            self._calculated_dp_keys.discard((*key, parameter))
