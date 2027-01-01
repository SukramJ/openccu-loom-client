# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.CentralUnit`` adapter backed by :class:`LoomClient`.

``homematicip_local`` does not just hold a ``CentralUnit`` reference —
it reaches into a coordinator surface (``central.device_coordinator``,
``central.hub_coordinator``, ``central.query_facade``,
``central.client_coordinator``, ``central.cache_coordinator``,
``central.json_rpc_client``, ``central.link``, …). This module presents
that surface on top of the daemon-mediated :class:`LoomClient`, so the
component can run against an openccu-loom daemon with the same call
sites it uses for the direct-CCU aiohomematic backend.

Scope of this adapter:

* lifecycle (``start``/``stop``), identity
  (``name``/``model``/``version``/``url``/``state``/``available``/
  ``system_information``/``health``), the event bus, and the *action*
  coordinators (device lookup/removal, sysvar/program fetch + write,
  links, service/alarm messages + ack, inbox accept, rename, paramset
  read, backup, values-cache clear, un-ignore candidates).

* the entity-spawn surface on aiohomematic's categorized data-point
  model: ``query_facade.get_data_points`` (generic + custom + the
  adapter-built week-profile / schedule-switch / combined-duration
  data points), ``hub_coordinator.get_hub_data_points`` (sysvars,
  programs and the hub singletons: alarm/service messages, inbox,
  metrics, connectivity, system update, install mode),
  ``get_event_groups`` and ``get_state_paths``. The hub singletons are
  seeded at bootstrap via ``fetch_hub_singleton_data`` (one aggregate
  ``GET /hub/data-points`` call) and kept live by the daemon's ``hub.*``
  push broadcasts (see ``_HubCoordinator.install_push_routing`` —
  ``system_update`` included since daemon api 1.19.0); a slow reconcile
  loop backstops missed pushes.
"""

from __future__ import annotations

import asyncio
from collections import Counter
import contextlib
import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
import logging
import re
from typing import TYPE_CHECKING, Any, Final, cast

from pydantic import ValidationError

from openccu_loom_client.capabilities import Capability
from openccu_loom_client.compat.aiohomematic._upstream import (
    AlarmMessageData,
    BackupData,
    CentralHealth,
    CentralState as AioCentralState,
    CentralStateChangedEvent as AioCentralStateChangedEvent,
    ClientState as AioClientState,
    DataPointCategory as AioDataPointCategory,
    DataPointsCreatedEvent as AioDataPointsCreatedEvent,
    DataPointStateChangedEvent as AioDataPointStateChangedEvent,
    DeviceLink,
    DeviceRemovedEvent as AioDeviceRemovedEvent,
    EventBus as AioEventBus,
    FailureReason,
    InboxDeviceData,
    Interface as AioInterface,
    LinkableChannel,
    Looper,
    ServiceMessageData,
    SystemStatusChangedEvent as AioSystemStatusChangedEvent,
    validate_paramset,
)
from openccu_loom_client.compat.aiohomematic.central.configurable_devices import (
    ConfigurableDevice,
    build_configurable_devices,
)
from openccu_loom_client.compat.aiohomematic.central.device_firmware import DeviceFirmware
from openccu_loom_client.compat.aiohomematic.central.diagnoses import DiagnosisTracker
from openccu_loom_client.compat.aiohomematic.central.events import SystemInformationChangedEvent
from openccu_loom_client.compat.aiohomematic.central.feature_overview import FeatureOverview, build_feature_overview
from openccu_loom_client.compat.aiohomematic.central.held_devices import HeldDeviceAnnouncer
from openccu_loom_client.compat.aiohomematic.central.hub_coordinator import _HubCoordinator
from openccu_loom_client.compat.aiohomematic.central.refresh import install_refresh_bridge
from openccu_loom_client.compat.aiohomematic.central.state_paths import device_state_path, parse_device_state_path
from openccu_loom_client.compat.aiohomematic.const import (
    SystemInformation,
    ccu_type_for_central,
    make_system_information,
)
from openccu_loom_client.compat.aiohomematic.model.alarm_panel import make_alarm_panel_data_point
from openccu_loom_client.compat.aiohomematic.model.calculated import make_calculated_data_point
from openccu_loom_client.compat.aiohomematic.model.combined import (
    PARAMETER_DOOR_MODE,
    PARAMETER_DOOR_STATE,
    CombinedDurationDp,
    CombinedGarageDoorModeDp,
    channel_has_duration_pair,
)
from openccu_loom_client.compat.aiohomematic.model.custom import (
    BaseCustomDpSiren,
    CustomDpGarage,
    CustomDpSoundPlayer,
    make_custom_data_point,
)
from openccu_loom_client.compat.aiohomematic.model.event import make_generic_event
from openccu_loom_client.compat.aiohomematic.model.event_group import build_event_groups
from openccu_loom_client.compat.aiohomematic.model.generic import make_generic_data_point
from openccu_loom_client.compat.aiohomematic.model.hub import make_program_data_points, make_sysvar_data_point
from openccu_loom_client.compat.aiohomematic.model.last_seen import LoomDpLastSeen
from openccu_loom_client.compat.aiohomematic.model.update import DpUpdate, make_update_data_point
from openccu_loom_client.compat.aiohomematic.model.week_profile import (
    ClimateWeekProfileDp,
    ScheduleChannelSwitch,
    WeekProfileDp,
)
from openccu_loom_client.events import (
    AlarmPanelChangedEvent as LoomAlarmPanelChangedEvent,
    AlarmReadinessChangedEvent as LoomAlarmReadinessChangedEvent,
    AlarmTriggeredEvent as LoomAlarmTriggeredEvent,
    AuthFailedEvent as LoomAuthFailedEvent,
    CentralFeaturesChangedEvent as LoomCentralFeaturesChangedEvent,
    CentralStateChangedEvent as LoomCentralStateChangedEvent,
    ConnectionStateChangedEvent as LoomConnectionStateChangedEvent,
    DeviceCreatedEvent as LoomDeviceCreatedEvent,
    DeviceRemovedEvent as LoomDeviceRemovedEvent,
    DiagnosisChangedEvent as LoomDiagnosisChangedEvent,
    HubConnectivityChangedEvent as LoomHubConnectivityChangedEvent,
    HubInboxChangedEvent as LoomHubInboxChangedEvent,
    new_connection_state_changed_event,
)
from openccu_loom_client.exceptions import (
    BaseLoomException,
    LoomAuthError,
    LoomForbiddenError,
    LoomHttpError,
    LoomIncompatibleVersionError,
    LoomNotFoundError,
    LoomRateLimitedError,
    LoomServiceUnreadyError,
    LoomTransportError,
    LoomUnusableAnswerError,
    LoomUpstreamUnavailableError,
)
from openccu_loom_client.model import Program, Sysvar
from openccu_loom_client.operations._base import first_error
from openccu_loom_client.wire.enums import CentralState, DataPointCategory
from openccu_loom_client.wire.rest import (
    BackupEntry,
    BackupRunState,
    CCUReport,
    CCUReportVariant,
    FeatureCatalog,
    SystemCCUEntry,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    from openccu_data.diagnosis import DiagnosisObject

    from openccu_loom_client.client import LoomClient
    from openccu_loom_client.events import EventBus
    from openccu_loom_client.model import Device
    from openccu_loom_client.operations import EditorOperations

_LOGGER: Final = logging.getLogger(__name__)

# The capabilities this compat layer genuinely cannot work without — the hard
# gate that replaced the api_version refusal (a major bump kept removing
# surface no generated client referenced, and HACS routinely puts this package
# ahead of the daemon's minor).
#
# Deliberately short. Over-declaring re-creates the very lockout the version
# check caused: every token listed here is a daemon a user cannot connect to.
#
# - REST is the only channel this layer speaks; without it nothing works.
# - PROBLEM_DETAILS is not decoration. `http_error_from_problem` dispatches the
#   exception class from the problem *type URI*, not the status code, so a
#   daemon without it collapses every failure into a bare LoomHttpError — and
#   the config flow's invalid_auth answer is `LoomAuthError`, which would then
#   never be raised.
#
# NOT declared, on purpose, because this layer degrades cleanly without them:
# alarm.v1 (the alarm panels stay an empty list and no panel entity spawns),
# measurements.v1, admin.persistence.v1, mqtt.*, matter.bridge.v1,
# webhook.inbound.v1, mcp.*, auth.oidc.v1 / auth.ccu.v1 (this layer sends its
# own bearer or basic credential), system.restart.supervised.v1 and
# addon_self_update (read as optional features, never as preconditions).
_PREFLIGHT_CAPABILITIES: Final = (Capability.REST, Capability.PROBLEM_DETAILS)

# The full lifecycle additionally rides the WS broadcast plane: start() calls
# start_events(), and every value update, hub-singleton push and alarm event
# arrives over it. A daemon without it would leave HA with a model that is
# correct once at boot and then frozen — worth refusing at connect rather than
# discovering as silently stale entities.
_LIFECYCLE_CAPABILITIES: Final = (*_PREFLIGHT_CAPABILITIES, Capability.WS_BROADCASTS)

# create_backup_and_download: POST /backups answers with an id at once, and
# GET /backups/{id} tells how the run goes. Before daemon api 21.31.0 only the
# archive's appearance in GET /backups did. The daemon gives
# a run six minutes (``backupRunTimeout``, internal/central/adapter/stubs.go);
# the limit here lies past that, and holds whatever the single polls take.
_CREATE_BACKUP_POLL_INTERVAL_S: Final = 2.0
_CREATE_BACKUP_LIMIT_S: Final = 390.0

# Slow reconcile cadence. Every hub singleton is now push-driven (see
# _HubCoordinator.install_push_routing — system_update included since daemon
# api 1.19.0); this loop is a general missed-push backstop only. Deliberately
# coarse — ~70x slower than the retired 30 s poll.
_HUB_RECONCILE_INTERVAL: Final = 300

# How long a dropped WS connection must stay down before the central is
# reported Degraded. The transport's first reconnect attempt is 0.5 s away and
# most drops are over well inside this window, so reporting immediately would
# announce a pair of state transitions for an outage nothing could act on.
# Coming back counts once the store is current again — see _on_connection_state_changed.
_DEGRADED_GRACE_SECONDS: Final = 15.0

# How long the event stream must stay down before every entity reports not
# available, except the sensors that show the connection itself. Counted from
# the drop, across connections that did not last.
_OUTAGE_SECONDS: Final = 300.0

# How long a connection may stay up without the store becoming current before it
# ends the outage all the same: pushes arrive then, only the gap stays open.
_CATCH_UP_LIMIT_SECONDS: Final = 600.0

# How often the event stream is tried again after the credential was refused.
_REFUSED_RETRY_SECONDS: Final = 300.0

# Channel types owning a device's weekly program end in this suffix.
_WEEK_PROFILE_CHANNEL_SUFFIX: Final = "WEEK_PROFILE"

# The daemon ships a calculated DURATION sensor; the ccu twin covers the
# DURATION_VALUE/DURATION_UNIT pair with a combined number instead, so
# the calculated flavour is suppressed to avoid a surplus entity. Likewise
# DOOR_MODE: the daemon lists a garage's mode select there without a value or
# its options, and the combined select takes its place.
_SUPPRESSED_CALCULATED_NAMES: Final = frozenset({"DURATION", PARAMETER_DOOR_MODE})

# Feature keys of a central's ``features`` map on ``GET /system/ccu`` that
# decide SystemInformation.has_backup / has_system_update.
_FEATURE_BACKUP_CREATE: Final = "system.backup.create"
_FEATURE_SYSTEM_UPDATE_INSTALL: Final = "hub.system_update.install"


def _feature_available(*, features: Mapping[str, Any], key: str) -> bool | None:
    """
    Return the ``available`` flag of one feature, or ``None`` when the daemon reports no such key.

    An empty map is an older daemon that does not report features, never a
    central that offers nothing — so absence stays ``None`` rather than False.
    """
    state = features.get(key)
    if state is None:
        return None
    return bool(getattr(state, "available", False))


# What may not stand in a backup file name: consumers join it to a directory.
# aiohomematic's own rule (``client/backends/ccu.py``), and the character set
# the daemon builds its names from.
_FILE_NAME_UNSAFE_PATTERN: Final = re.compile(r"[^A-Za-z0-9._-]")


def _plain_file_name(*, name: str) -> str:
    """Return ``name`` without separators and other unsafe characters, and without a leading dot."""
    return _FILE_NAME_UNSAFE_PATTERN.sub("_", name).lstrip(".")


_CATEGORY_BY_VALUE: Final[dict[str, DataPointCategory]] = {member.value: member for member in DataPointCategory}


def _category_for_type(*, data_point_type: Any) -> DataPointCategory | None:
    """
    Map a coarse ``DataPointType`` (platform) to its custom-DP category.

    Custom platforms (light/cover/climate/lock/siren/valve, and the
    loom-only alarm panel) request data points by ``data_point_type``
    only. Matching happens on the enum *value* (``"siren"``), which is
    identical between the loom enums (PascalCase members) and the
    aiohomematic enums (SCREAMING_CASE members) — a member-*name* lookup
    would miss the aiohomematic spelling ``homematicip_local`` passes.
    Returns ``None`` for an unset type or one with no category twin.
    """
    if data_point_type is None:
        return None
    token = getattr(data_point_type, "value", data_point_type)
    return _CATEGORY_BY_VALUE.get(str(token))


# Usage verdicts that never spawn an HA entity. The daemon pipeline
# computes the full aiohomematic visibility model (forced sensors,
# un-ignore, HIDDEN_PARAMETERS, custom-DP absorption, click events) and
# ships the verdict on DataPointSummary.usage — the same gate the MQTT
# discovery plane applies. "event" covers physical devices' PRESS_*
# parameters: they surface through keypress event groups, never as
# generic button entities (virtual remotes report data_point and keep
# their buttons).
_NON_CREATABLE_USAGES: Final = frozenset({"no_create", "ignored", "event"})


def _belongs_to(*, data_point: Any, address: str | None) -> bool:
    """Return whether ``data_point`` is one of the device ``address``; every one is without an address."""
    if address is None:
        return True
    if (own := getattr(data_point, "device_address", None)) is not None:
        return bool(own == address)
    return getattr(getattr(data_point, "device", None), "address", None) == address


def _is_creatable(*, dp: Any) -> bool:
    """Return whether the DP's usage verdict allows an HA entity."""
    usage = getattr(getattr(dp, "summary", None), "usage", None)
    return usage not in _NON_CREATABLE_USAGES


# Refusals that say nothing about the one device that was asked for.
_DAEMON_WIDE_ERRORS: Final = (
    LoomAuthError,
    LoomForbiddenError,
    LoomRateLimitedError,
    LoomServiceUnreadyError,
    LoomUpstreamUnavailableError,
)


class _ExtraDataPoints:
    """
    The adapter-built data points without a store summary, keyed by ``unique_id``.

    Week profiles, schedule switches and combined numbers. Every bootstrap pass
    (the start and each re-bootstrap) rebuilds this layer, and HA holds the
    instances the first pass announced: a pass that built new objects would
    announce them as new entities, which HA rejects with "does not generate
    unique IDs" while the old instance keeps the entity. So a pass looks its
    data point up here first and updates the existing instance in place; only a
    ``unique_id`` not held yet adds an object. One container shared by
    reference between the adapter (writer) and the query facade (reader).
    """

    __slots__ = ("_by_uid", "_resting")

    def __init__(self) -> None:
        self._by_uid: dict[str, tuple[str, Any]] = {}
        # Those of removed devices that may return; see LoomStore.is_retired.
        self._resting: dict[str, tuple[str, Any]] = {}

    def __iter__(self) -> Iterator[Any]:
        return iter(self.values())

    def __len__(self) -> int:
        return len(self._by_uid)

    def values(self) -> tuple[Any, ...]:
        """Return the data points, in insertion order."""
        return tuple(dp for _, dp in self._by_uid.values())

    def get(self, *, unique_id: str) -> Any:
        """Return the data point keyed ``unique_id``, or ``None``; one of a returned device is in use again."""
        if (entry := self._resting.pop(unique_id, None)) is not None:
            self._by_uid.setdefault(unique_id, entry)
        entry = self._by_uid.get(unique_id)
        return entry[1] if entry is not None else None

    def put(self, *, address: str, data_point: Any) -> None:
        """Hold ``data_point`` under its ``unique_id`` for the device ``address``."""
        self._resting.pop(data_point.unique_id, None)
        self._by_uid[data_point.unique_id] = (address, data_point)

    def retain(self, *, addresses: set[str], may_return: Callable[[str], bool]) -> None:
        """Take the data points of every device not in ``addresses`` out of use; keep those that may return."""
        for uid in [uid for uid, (address, _) in self._by_uid.items() if address not in addresses]:
            entry = self._by_uid.pop(uid)
            if may_return(entry[0]):
                self._resting[uid] = entry
        for uid in [uid for uid, (address, _) in self._resting.items() if not may_return(address)]:
            del self._resting[uid]


@dataclass(slots=True)
class _SpawnedSchedules:
    """The schedules one bootstrap pass spawned for one device: their kinds (``True`` = climate) and keys."""

    kinds: set[bool] = dataclasses.field(default_factory=set)
    unique_ids: set[str] = dataclasses.field(default_factory=set)


class _DeviceCoordinator:
    """``central.device_coordinator`` surface."""

    def __init__(self, *, client: LoomClient, held_devices: HeldDeviceAnnouncer) -> None:
        self._client = client
        self._held_devices = held_devices

    def get_device(self, *, address: str) -> Device | None:
        return self._client.store.get_device(address=address)

    @property
    def devices(self) -> Iterable[Device]:
        return self._client.store.devices

    async def delete_device(self, *, interface_id: str, device_address: str) -> None:
        """
        Delete a device, in aiohomematic's call shape.

        aiohomematic routes by (interface_id, device_address); the daemon
        routes by address alone, so interface_id is accepted for call-shape
        parity and unused. HA's device-removal hook calls exactly this
        shape (homematicip_local __init__.py).

        A device the daemon does not know is gone, which is what was asked
        for: the answer to a first request may have been lost.
        """
        del interface_id
        with contextlib.suppress(LoomNotFoundError):
            await self._client.devices.delete_device(address=device_address)

    async def refresh_firmware_data(self) -> None:
        # The daemon owns the firmware cache; its firmware sweep re-reads the
        # device descriptions and applies them to the device models. The
        # general re-pull (POST /devices/refresh) only lists the devices and
        # leaves the firmware records as they are.
        await self._client.devices.refresh_firmware_data()

    async def create_central_links(self, *, address: str) -> None:
        await self._client.links.enable_central_links(address=address)

    async def remove_central_links(self, *, address: str) -> None:
        await self._client.links.disable_central_links(address=address)

    def get_virtual_remotes(self) -> tuple[Any, ...]:
        # aiohomematic synthesises virtual-remote devices; the daemon
        # exposes them as ordinary devices, so there is no separate list.
        return ()

    async def add_new_devices_manually(
        self,
        *,
        interface_id: str | None = None,
        address_names: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> None:
        """
        Confirm devices the consumer was told about, naming them on the way.

        Two kinds of address arrive here. A device the daemon holds back
        unbuilt (``pending_creation`` on the inbox, announced as ``DELAYED``)
        is accepted — with the name in the accept body, so it is built under
        that name — and then released, which publishes it to the ecosystems and
        makes the daemon broadcast ``device.released``. Without a name it is
        neither accepted nor released: it stays held and is announced again
        after a delay (see :class:`HeldDeviceAnnouncer`). Any other address is
        already built and in the store; for it a non-empty name is applied via
        ``PATCH /devices/{addr}`` and nothing else happens.

        A failed release after a successful accept raises: the device is then
        built but still withheld on the daemon, and a consumer that reported
        success would leave it there with nothing pointing at it. A failure
        before that raises too, and the devices still held are announced again
        after a delay: the consumer has dropped its question by then.
        ``interface_id`` is accepted for call-shape parity; the daemon routes
        by address alone.
        """
        del interface_id
        names = address_names or {}
        if not names:
            return
        try:
            held = await self._held_devices.held_addresses()
        except BaseLoomException:
            self._held_devices.offer_again(addresses=names)
            raise
        waiting = [address for address in names if address in held]
        for address, name in names.items():
            if address not in held:
                if name:
                    await self._client.devices.patch_device(address=address, name=name)
                continue
            if not name or not name.strip():
                # A held device is never accepted without a name — the hold
                # exists so the device is named before anything adopts it.
                # The consumer's nameless auto-confirm is declined; the
                # announcer offers the device again after a delay.
                _LOGGER.debug("held device %s confirmed without a name; left held, announced again later", address)
                self._held_devices.decline(address=address)
                continue
            try:
                await self._accept(address=address, name=name)
            except BaseLoomException:
                self._held_devices.offer_again(addresses=waiting[waiting.index(address) :])
                raise
            try:
                await self._client.devices.release_device(address=address)
            except BaseLoomException as err:
                msg = (
                    f"device {address} was accepted but releasing it failed; it stays awaiting release "
                    f"on the daemon until it is released there: {err}"
                )
                raise BaseLoomException(msg) from err

    async def _accept(self, *, address: str, name: str) -> None:
        """Accept a held device; an accept whose answer was lost, but which the inbox shows done, counts."""
        try:
            await self._client.devices.accept_device(address=address, name=name)
        except LoomTransportError:
            if not await self._held_devices.is_accepted(address=address):
                raise


class _QueryFacade:
    """``central.query_facade`` surface."""

    def __init__(self, *, client: LoomClient, extra_data_points: _ExtraDataPoints) -> None:
        self._client = client
        # Adapter-built data points without a store summary (week
        # profiles, schedule switches, combined numbers). The adapter
        # owns and fills the registry during bootstrap; the facade only
        # reads it, so sharing the reference keeps both in sync.
        self._extra_data_points = extra_data_points
        # Event groups carry per-instance state (registered flag, last
        # trigger); cache them by unique_id so repeated scans and the
        # refresh bridge's trigger recording hit the same instances.
        self._event_groups: dict[str, Any] = {}
        # un-ignore candidates, prefetched once during start(). HA's
        # options flow calls get_un_ignore_candidates *synchronously*
        # (aiohomematic computes the list from local caches), so the
        # loom facade must serve it without a round-trip.
        self._un_ignore_candidates: list[str] = []

    def get_un_ignore_candidates(self, *, include_master: bool = False) -> list[str]:
        """
        Return the cached un-ignore candidates (aiohomematic-shaped, sync).

        aiohomematic's signature is synchronous with an
        ``include_master`` switch; the loom daemon's candidate endpoint
        already includes MASTER parameters, so the flag only exists for
        signature parity. The cache is filled by
        :meth:`prefetch_un_ignore_candidates` during central start and
        degrades to an empty list before that (HA then hides the
        un-ignore selector).
        """
        del include_master  # daemon candidates already span both paramsets
        return list(self._un_ignore_candidates)

    async def prefetch_un_ignore_candidates(self) -> None:
        """Fetch and cache the un-ignore candidate list (best-effort)."""
        try:
            result = await self._client.visibility.get_unignore_candidates()
        except Exception:
            _LOGGER.debug("un-ignore candidate prefetch failed", exc_info=True)
            return
        self._un_ignore_candidates = list(getattr(result, "candidates", None) or [])

    def get_data_points(
        self,
        *,
        data_point_type: Any = None,
        category: Any = None,
        exclude_no_create: bool = True,
        registered: bool | None = None,
        **_kwargs: Any,
    ) -> tuple[Any, ...]:
        """
        Device data points (generic + custom), filtered like aiohomematic.

        The store holds categorised ``Dp*`` and ``CustomDp*`` instances
        (built by the injected factories). Generic platforms pass an
        explicit ``category``; custom platforms (light/cover/climate/…)
        pass only ``data_point_type``, whose name matches the custom
        ``category`` — so an unset ``category`` is derived from
        ``data_point_type``.
        """
        target = category if category is not None else _category_for_type(data_point_type=data_point_type)
        out: list[Any] = []
        for dp in (
            *self._client.store.data_points,
            *self._client.store.custom_data_points,
            *self._client.store.alarm_panels,
            *self._extra_data_points.values(),
        ):
            dp_category = getattr(dp, "category", None)
            if target is not None and dp_category != target:
                continue
            if registered is not None and getattr(dp, "is_registered", False) != registered:
                continue
            if exclude_no_create and not _is_creatable(dp=dp):
                continue
            out.append(dp)
        return tuple(out)

    def get_generic_data_point(self, *, state_path: str) -> Any:
        """Resolve a generic data point from its MQTT state path."""
        parsed = parse_device_state_path(state_path=state_path)
        if parsed is None:
            return None
        address, channel, parameter = parsed
        return self._client.store.get_data_point(address=address, channel=channel, parameter=parameter)

    def get_event_groups(
        self,
        *,
        event_type: Any = None,
        registered: bool | None = None,
        **_kwargs: Any,
    ) -> tuple[Any, ...]:
        """Return device-trigger event groups built from the store's trigger DPs."""
        out = []
        for built in build_event_groups(
            store=self._client.store,
            central_id=self._client.store.serial_suffix,
            event_type=event_type,
            registered=None,
        ):
            group = self._event_groups.setdefault(built.unique_id, built)
            if registered is None or group.is_registered == registered:
                out.append(group)
        return tuple(out)

    def find_event_group(self, *, device_address: str, channel_no: int | None, event_type: Any) -> Any:
        """Return the cached event group for one channel + trigger type, or ``None``."""
        for group in self._event_groups.values():
            channel = group.channel
            if (
                channel.device_address == device_address
                and channel.number == channel_no
                and group.device_trigger_event_type == event_type
            ):
                return group
        return None

    def get_state_paths(self, *, rpc_callback_supported: bool | None = None, **_kwargs: Any) -> tuple[str, ...]:
        """
        Synthesise the MQTT state path of every generic data point.

        The daemon mediates all interfaces, so the ``rpc_callback_supported``
        filter aiohomematic uses to pick MQTT-only devices does not apply —
        every generic DP gets a path. Sysvars are handled by the bridge's
        ``sysvar/status/+`` wildcard, not enumerated here.
        """
        return tuple(
            device_state_path(
                address=dp.device_address,
                channel=dp.channel_number,
                parameter=dp.parameter,
            )
            for dp in self._client.store.data_points
        )


class _ClientCoordinator:
    """``central.client_coordinator`` surface (interface connectivity)."""

    def __init__(self, *, client: LoomClient) -> None:
        self._client = client
        self._interface_ids: frozenset[str] = frozenset()
        self._states: tuple[Any, ...] = ()

    async def refresh(self) -> None:
        states = await self._client.system.list_interfaces()
        self._states = tuple(states)
        self._interface_ids = frozenset(i.id for i in states)

    @property
    def states(self) -> tuple[Any, ...]:
        """Return the daemon's per-interface state records (id / interface / connected)."""
        return self._states

    @property
    def all_disconnected(self) -> bool:
        """Return whether interfaces are known and none of them is connected; the daemon calls that ``failed``."""
        return bool(self._states) and not any(state.connected for state in self._states)

    def apply(self, *, interface_id: str, connected: bool) -> None:
        """Take over the connection state the daemon pushed for one interface."""
        self._states = tuple(
            state.model_copy(update={"connected": connected}) if state.id == interface_id else state
            for state in self._states
        )

    def has_client(self, *, interface_id: str) -> bool:
        return interface_id in self._interface_ids

    @property
    def has_clients(self) -> bool:
        return bool(self._interface_ids)

    @property
    def clients(self) -> tuple[_InterfaceClient, ...]:
        """
        Return one record per wired interface.

        The integration dashboard's throttle view iterates these and reads
        ``client.interface_id`` plus ``client.command_throttle.*`` — a bare
        interface-id string raised ``AttributeError`` and, because the panel
        fetches the four integration sections in one ``Promise.all``, took the
        whole tab down with it.
        """
        return tuple(_InterfaceClient(interface_id=interface_id) for interface_id in sorted(self._interface_ids))

    @property
    def interface_ids(self) -> frozenset[str]:
        """Return the bare interface ids (loom-internal callers)."""
        return self._interface_ids


@dataclass(frozen=True, slots=True)
class _CommandThrottle:
    """
    Per-interface command-throttle stats.

    The daemon serialises CCU commands itself, so there is no client-side
    throttle: the panel is told, honestly, that throttling is off and the
    counters are empty — rather than being handed an ``AttributeError``.
    """

    interval: float = 0.0
    is_enabled: bool = False
    queue_size: int = 0
    throttled_count: int = 0
    critical_count: int = 0
    burst_count: int = 0
    burst_threshold: int = 0
    burst_window: float = 0.0


@dataclass(frozen=True, slots=True)
class _InterfaceClient:
    """One wired interface, shaped like the aiohomematic client the throttle view iterates."""

    interface_id: str
    command_throttle: _CommandThrottle = dataclasses.field(default_factory=_CommandThrottle)


def _to_aio_central_state(*, state: Any) -> AioCentralState:
    """Map the loom lifecycle state onto aiohomematic's ``CentralState`` (same value vocabulary)."""
    token = str(getattr(state, "value", state))
    try:
        return AioCentralState(token)
    except ValueError:
        return AioCentralState.STARTING


def _to_aio_interface(*, value: Any) -> AioInterface | None:
    """Map a daemon interface token (``HmIP-RF``) onto aiohomematic's ``Interface``, or ``None``."""
    if value is None:
        return None
    try:
        return AioInterface(str(getattr(value, "value", value)))
    except ValueError:
        return None


def _to_aio_incident(*, payload: dict[str, Any]) -> dict[str, Any]:
    """
    Map one daemon ``Incident`` onto the keys of aiohomematic's ``Incident.to_dict``.

    The integration panel and the system-health card read ``type``,
    ``message``, ``timestamp`` and ``severity``. ``type`` and ``interface_id``
    come from daemon API 16.4.0 on and stay ``None`` before it. The daemon
    folds its details and journal excerpt into one ``detail`` text, so it goes
    into ``context`` next to ``component`` rather than into ``journal_excerpt``.
    From daemon API 21.14.0 on the journal records the opening and clearing
    of diagnoses: ``code`` (the openccu-data catalogue code) and
    ``report_id`` (the CCU diagnostic report that proves it) go into
    ``context`` too, since aiohomematic's record has no key for either.
    """
    return {
        "incident_id": payload.get("id"),
        "timestamp": payload.get("when"),
        "type": payload.get("type"),
        "severity": payload.get("severity"),
        "interface_id": payload.get("interface_id"),
        "message": payload.get("summary"),
        "context": {key: payload[key] for key in ("component", "detail", "code", "report_id") if payload.get(key)},
        "journal_excerpt": [],
    }


@dataclass(frozen=True, slots=True)
class _Incident:
    """One recorded incident. The HA handler calls ``to_dict()`` on each."""

    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return the incident as a plain dict."""
        return dict(self.payload)


class _IncidentStore:
    """``cache_coordinator.incident_store`` surface over ``client.diagnostics``."""

    def __init__(self, *, client: LoomClient, looper: Looper) -> None:
        self._client = client
        self._looper = looper

    async def get_diagnostics(self) -> dict[str, Any]:
        """
        Return the incident summary in the keys aiohomematic's store uses.

        The counts cover what ``GET /incidents`` returns, which the daemon
        caps at its default limit; ``incidents_by_type`` counts only incidents
        that carry a type (daemon API 16.4.0 on).
        """
        incidents = await self._oldest_first()
        return {
            "total_incidents": len(incidents),
            "incidents_by_type": dict(Counter(str(i["type"]) for i in incidents if i["type"])),
            "incidents_by_severity": dict(Counter(str(i["severity"] or "") for i in incidents)),
            "recent_incidents": incidents[-10:],
        }

    async def get_incidents_by_interface(self, *, interface_id: str) -> list[_Incident]:
        """
        Return one interface's incidents as records — the handler calls ``to_dict()`` on each.

        The daemon names the interface in ``interface_id`` from API 16.4.0 on —
        the id ``GET /interfaces`` reports, which is the one this adapter hands
        out. Before it, an interface-scoped incident's ``component`` ends in
        ``/<interface id>``.
        """
        suffix = f"/{interface_id}"
        return [
            _Incident(payload=i)
            for i in await self._oldest_first()
            if i["interface_id"] == interface_id or str(i["context"].get("component", "")).endswith(suffix)
        ]

    async def get_recent_incidents(self, *, limit: int) -> list[dict[str, Any]]:
        """Return the newest ``limit`` incidents oldest first, as aiohomematic does (forwarded verbatim)."""
        incidents = await self._oldest_first()
        return incidents[-limit:] if limit > 0 else incidents

    async def _oldest_first(self) -> list[dict[str, Any]]:
        """Return the daemon's incidents in aiohomematic's keys and order (the daemon sends newest first)."""
        incidents = await self._client.diagnostics.list_incidents()
        return [_to_aio_incident(payload=i) for i in reversed(incidents)]

    def clear_incidents(self) -> None:
        """
        Drop the daemon's incident store.

        The HA handler calls this synchronously, but the daemon owns the store
        and only a ``DELETE /incidents`` actually clears it — so the request is
        scheduled on the adapter's looper. A client-side no-op left the list
        unchanged and the panel's "clear" button dead.
        """

        async def _clear() -> None:
            try:
                await self._client.diagnostics.clear_incidents()
            except LoomForbiddenError:
                _LOGGER.warning("clear_incidents refused: the daemon token lacks admin rights (operator role)")
            except BaseLoomException as exc:
                _LOGGER.warning("clear_incidents failed: %s", exc)

        self._looper.create_task(
            target=_clear(),
            name="loom-clear-incidents",
        )


class _Recorder:
    """``cache_coordinator.recorder`` surface over the daemon's RPC recording."""

    def __init__(self, *, client: LoomClient) -> None:
        self._client = client

    async def activate(self, **options: Any) -> Any:
        return await self._client.diagnostics.start_rpc_recording(options=options)

    async def deactivate(self, **options: Any) -> Any:
        return await self._client.diagnostics.stop_rpc_recording(options=options)


class _CacheCoordinator:
    """``central.cache_coordinator`` surface."""

    def __init__(self, *, client: LoomClient, looper: Looper) -> None:
        self._client = client
        self._incident_store = _IncidentStore(client=client, looper=looper)
        self._recorder = _Recorder(client=client)

    async def clear_all(self) -> None:
        """
        Clear the CCU-derivable caches.

        Mirrors aiohomematic's ``clear_all`` scope (device + paramset
        descriptions, device details, data cache) via the daemon's
        ``POST /admin/cache/clear``. The narrower values-cache reset stays
        available on ``client.diagnostics.reset_values_cache``.
        """
        await self._client.diagnostics.clear_cache()

    @property
    def incident_store(self) -> _IncidentStore:
        return self._incident_store

    @property
    def recorder(self) -> _Recorder:
        return self._recorder


def _iso(*, value: Any) -> str:
    """Render a wire timestamp as an ISO string (the aiohomematic records type it as ``str``)."""
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _to_service_message(*, message: Any) -> ServiceMessageData:
    """
    Convert a wire ``ServiceMessage`` into aiohomematic's ``ServiceMessageData``.

    ``rooms`` / ``functions`` / ``last_timestamp`` have been on the
    aiohomematic record since it was written but stayed empty here until
    daemon api 5.0.0 started populating them: the CCU script emitted them
    all along, the loader never read them. ``description`` and
    ``priority`` went the other way — the script never emitted either, so
    both are gone from the wire and the record carries no slot for them.

    ``value`` and ``value_text`` arrived with daemon api 15.7.0: the CCU
    names the alarm of an enum parameter after parameter and value
    (``AL-NEQ0632439:1.ERROR-7``), and the daemon reports the value and
    the value-list entry it resolves to (``SABOTAGE``) beside the
    ``display_name`` it already translated from them. An older daemon
    omits both, and the record keeps aiohomematic's empty defaults.
    ``message_code`` stays empty: aiohomematic derives it from the name
    itself, and the daemon's ``display_name`` is what every consumer
    renders.
    """
    return ServiceMessageData(
        msg_id=message.id,
        name=message.name,
        timestamp=_iso(value=message.timestamp),
        last_timestamp=_iso(value=message.last_timestamp),
        # The CCU's numeric message type has no daemon equivalent; the textual
        # `type` carries the same information and is what the card renders.
        msg_type=0,
        msg_type_name=message.type or "",
        display_name=message.display_name or "",
        value=message.value or "",
        value_text=message.value_text or "",
        address=message.address or "",
        device_name=message.device_name or "",
        counter=message.counter or 0,
        rooms=tuple(message.rooms or ()),
        functions=tuple(message.functions or ()),
        quittable=bool(message.quittable),
    )


def _to_alarm_message(*, message: Any) -> AlarmMessageData:
    """
    Convert a wire ``AlarmMessage`` into aiohomematic's ``AlarmMessageData``.

    An alarm entry is backed by an alarm system variable a program raises,
    not by a device — the CCU reports its trigger data point as the 65535
    "unknown" sentinel. ``device_name``, ``last_trigger`` and ``rooms``
    therefore never carried real data and left the wire in daemon api
    4.0.0; the record's defaults stand in for them rather than a value
    invented here. In their place ``last_timestamp`` carries the CCU's
    actual occurrence data.
    """
    return AlarmMessageData(
        alarm_id=message.id,
        name=message.name,
        display_name=message.display_name or "",
        description=message.description or "",
        timestamp=_iso(value=message.timestamp),
        last_timestamp=_iso(value=message.last_timestamp),
        counter=message.counter or 0,
    )


@dataclass(frozen=True, kw_only=True, slots=True)
class LoomInboxDeviceData(InboxDeviceData):
    """
    aiohomematic's inbox record plus the daemon's ``pending_creation`` flag.

    Upstream's record has no field for a device held back *before* it is
    built — a CCU reached directly has no such state. A subclass keeps every
    ``isinstance`` check and every existing field intact and adds the one
    flag, which ``dataclasses.asdict`` then carries to the consumer.
    """

    pending_creation: bool = False


def _to_inbox_device(*, entry: Any) -> InboxDeviceData:
    """
    Convert a daemon inbox entry into aiohomematic's ``InboxDeviceData``.

    ``awaiting_release`` is carried through because the two states share one
    listing: an entry flagged here is already accepted and needs a *release*,
    while the rest are waiting for an *accept*. Dropping the flag left a
    consumer with one action for both, and for half of them it was the wrong
    one. Absent on a daemon older than 0.66.0, where the state does not exist
    and ``False`` is the truth rather than a placeholder. ``pending_creation``
    — the device is announced but not built yet — is carried the same way and
    is absent on a daemon older than API 13.7.0.
    """
    data = _as_dict(entry=entry)
    address = data.get("address") or ""
    return LoomInboxDeviceData(
        awaiting_release=bool(data.get("awaiting_release")),
        pending_creation=bool(data.get("pending_creation")),
        # The daemon's inbox DTO carries no ise_id; the serial is the stable
        # identity it does ship (the address is the fallback).
        device_id=data.get("serial") or address,
        address=address,
        name=address,
        device_type=data.get("model") or "",
        interface="",
    )


class _JsonRpcClient:
    """
    ``central.json_rpc_client`` surface (CCU-side message/inbox ops).

    Returns aiohomematic's record *dataclasses* — the HA handlers call
    ``dataclasses.asdict()`` on the lists — and ``bool`` from the mutations,
    which the handlers test (``if not success: send_error(…, "…_failed")``); a
    ``None`` return made every acknowledge/accept report failure even when the
    CCU-side write had succeeded.
    """

    def __init__(self, *, client: LoomClient) -> None:
        self._client = client

    async def get_service_messages(self, *, message_type: Any = None) -> tuple[ServiceMessageData, ...]:
        """Return the pending service messages as aiohomematic records."""
        messages = await self._client.hub.list_service_messages()
        return tuple(_to_service_message(message=message) for message in messages)

    async def get_alarm_messages(self) -> tuple[AlarmMessageData, ...]:
        """Return the pending alarm messages as aiohomematic records."""
        messages = await self._client.hub.list_alarm_messages()
        return tuple(_to_alarm_message(message=message) for message in messages)

    async def get_inbox_devices(self) -> tuple[InboxDeviceData, ...]:
        """Return the devices waiting in the CCU inbox as aiohomematic records."""
        entries = await self._client.hub.list_inbox()
        return tuple(_to_inbox_device(entry=entry) for entry in entries)

    async def accept_device_in_inbox(self, *, device_address: str, device_name: str | None = None) -> bool:
        """
        Accept a device out of the inbox, optionally naming it in the same step.

        A non-empty ``device_name`` travels in the accept body, so the daemon
        builds the device under that name; without one the request is the
        bodiless accept it always was. The transport raises on refusal, so
        reaching the return means success.
        """
        await self._client.devices.accept_device(address=device_address, name=device_name or None)
        return True

    async def release_device_in_inbox(self, *, device_address: str) -> bool:
        """
        Finish onboarding an accepted device so it may be adopted.

        The second half of the wizard, and the action an entry with
        ``awaiting_release`` needs — offering *accept* for one of those asks an
        operator to accept a device that is already accepted.

        The transport raises on refusal, so reaching the return means success.
        A 404 means nothing withholds the address any more (released already,
        or it never went through the wizard) and surfaces as
        :class:`LoomNotFoundError`, which is inside the aiohomematic exception
        hierarchy and therefore renders as a typed error rather than a generic
        failure.
        """
        await self._client.devices.release_device(address=device_address)
        return True

    async def acknowledge_message(self, *, message_id: str) -> bool:
        """
        Acknowledge a service *or* alarm message.

        aiohomematic exposes a single ack primitive and both HA handlers
        (``ws_acknowledge_service_message`` / ``ws_acknowledge_alarm_message``)
        route through it, but the daemon splits the two endpoints. Ids share the
        CCU id space, so try the service store first (the common case) and fall
        back to the alarm store; a failure of *both* propagates.
        """
        try:
            await self._client.hub.ack_service_message(message_id=message_id)
        except LoomHttpError:
            await self._client.hub.ack_alarm_message(message_id=message_id)
        return True

    async def rename_device(self, *, ise_id: int, new_name: str) -> bool:
        """Rename a device by its CCU ise_id (mapped to the address)."""
        address = next(
            (d.address for d in self._client.store.devices if d.ise_id == ise_id),
            None,
        )
        if address is None:
            # Must stay inside the aiohomematic hierarchy — the handler catches
            # BaseHomematicException and would otherwise leak an unknown_error.
            raise LoomNotFoundError(
                status=404, problem=None, raw_body=None, method="PATCH", url=f"/devices?ise_id={ise_id}"
            )
        await self._client.devices.patch_device(address=address, name=new_name)
        return True


# The daemon's wire `Link` / `LinkableChannel` models are field-for-field
# identical to aiohomematic's `DeviceLink` / `LinkableChannel` dataclasses, so
# the conversion is a straight copy. It has to happen, though:
# `homematicip_local`'s link handlers call `dataclasses.asdict()` on whatever
# the coordinator returns, which throws on a pydantic model.
_DEVICE_LINK_INT_FIELDS: Final = frozenset({"flags"})


def _as_dict(*, entry: Any) -> dict[str, Any]:
    """Return a wire model (or plain mapping) as a dict."""
    return dict(entry.model_dump(mode="json")) if hasattr(entry, "model_dump") else dict(entry)


def _to_device_link(*, link: Any) -> DeviceLink:
    """Convert a wire ``Link`` into aiohomematic's ``DeviceLink`` dataclass."""
    data = _as_dict(entry=link)
    values: dict[str, Any] = {}
    for field in dataclasses.fields(DeviceLink):
        value = data.get(field.name)
        if value is None:
            # The dataclass types the optional wire fields as plain str / int.
            value = 0 if field.name in _DEVICE_LINK_INT_FIELDS else ""
        values[field.name] = value
    return DeviceLink(**values)


def _to_linkable_channel(*, entry: Any) -> LinkableChannel:
    """Convert a wire ``LinkableChannel`` into aiohomematic's dataclass."""
    data = _as_dict(entry=entry)
    return LinkableChannel(
        **{field.name: (data.get(field.name) or "") for field in dataclasses.fields(LinkableChannel)}
    )


class _LinkCoordinator:
    """
    ``central.link`` surface (direct links).

    Signatures mirror aiohomematic's ``LinkCoordinator`` exactly — the HA
    handlers address channels by full ``"<device>:<channel>"`` address, expect a
    ``bool`` back from the mutations (they render ``add_link_failed`` /
    ``remove_link_failed`` on a falsy result) and call ``dataclasses.asdict()``
    on the read results.
    """

    def __init__(self, *, client: LoomClient) -> None:
        self._client = client

    async def add_link(
        self,
        *,
        sender_channel_address: str,
        receiver_channel_address: str,
        name: str = "",
        description: str = "created by HA",
    ) -> bool:
        """Create a direct link (sender → receiver). Returns ``False`` on a daemon refusal."""
        device, _ = _split_channel_address(channel_address=sender_channel_address)
        try:
            await self._client.links.add_link(
                address=device,
                sender_address=sender_channel_address,
                receiver_address=receiver_channel_address,
                name=name or f"{sender_channel_address} -> {receiver_channel_address}",
                description=description,
            )
        except BaseLoomException:
            _LOGGER.debug("add_link %s -> %s failed", sender_channel_address, receiver_channel_address, exc_info=True)
            return False
        return True

    async def remove_link(self, *, sender_channel_address: str, receiver_channel_address: str) -> bool:
        """Remove a direct link. Returns ``False`` on a daemon refusal."""
        device, _ = _split_channel_address(channel_address=sender_channel_address)
        try:
            await self._client.links.remove_link(
                address=device, sender=sender_channel_address, receiver=receiver_channel_address
            )
        except BaseLoomException:
            _LOGGER.debug(
                "remove_link %s -> %s failed", sender_channel_address, receiver_channel_address, exc_info=True
            )
            return False
        return True

    async def get_device_links(self, *, device_address: str, locale: str = "en") -> tuple[DeviceLink, ...]:
        """Return the device's direct links as aiohomematic ``DeviceLink`` dataclasses."""
        links = await self._client.links.list_links(address=device_address, locale=locale)
        return tuple(_to_device_link(link=link) for link in links)

    async def get_linkable_channels(
        self, *, interface_id: str, source_channel_address: str, role: str, locale: str = "en"
    ) -> tuple[LinkableChannel, ...]:
        """
        Return the channels eligible to link against ``source_channel_address``.

        Async on the loom backend (the daemon computes the candidates from the
        link-peer role metadata, which the client store does not hold), whereas
        aiohomematic answers it synchronously from its cached model. The HA
        handler dual-awaits via ``isawaitable``, the same accommodation it
        already makes for ``get_paramset_description``.
        """
        device, channel = _split_channel_address(channel_address=source_channel_address)
        payload = await self._client.links.linkable_channels(
            address=device,
            channel=channel,
            role=role,
            interface=interface_id,
            locale=locale,
        )
        entries = payload.get("channels", []) if isinstance(payload, dict) else (payload or [])
        return tuple(_to_linkable_channel(entry=entry) for entry in entries)


def _paramset_token(*, paramset_key: Any) -> str:
    """Normalise a ParamsetKey enum / string to the daemon's wire token."""
    return str(getattr(paramset_key, "value", paramset_key))


def _split_channel_address(*, channel_address: str) -> tuple[str, int]:
    """Split ``ABC1234567:3`` into ``("ABC1234567", 3)`` (channel 0 if absent)."""
    device, _, channel = channel_address.partition(":")
    return device, int(channel) if channel else 0


@dataclass(frozen=True, slots=True)
class _PutParamsetResult:
    """
    Structural twin of aiohomematic's ``PutParamsetResult``.

    ``homematicip_local``'s ``ws_put_paramset`` / ``ws_session_save`` read only
    ``success`` / ``validated`` / ``validation_errors`` off the result, so the
    loom facade returns this duck-typed record instead of importing the deep
    coordinator internal.
    """

    success: bool
    validated: bool
    validation_errors: Mapping[str, str]


# aiohomematic OPERATIONS / FLAGS bitmasks (aiohomematic.const.Operations / Flag).
_OP_READ: Final = 1
_OP_WRITE: Final = 2
_OP_EVENT: Final = 4
_FLAG_VISIBLE: Final = 1
_FLAG_INTERNAL: Final = 2
_FLAG_SERVICE: Final = 8


def _ui_schema_to_parameter_data(*, ui_schema: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """
    Translate the daemon's channel *ui-schema* into aiohomematic's ``ParameterData`` map.

    The daemon serves a rich, list-shaped renderable descriptor
    (``{parameters: [{name, type, min, max, operations: {read,write,event},
    flags: {visible,…}, value_list: [{value,key,label}]}]}``), but
    ``homematicip_local``'s ``FormSchemaGenerator`` and the config-session
    validator (both from ``aiohomematic_config``) expect aiohomematic's
    ``Mapping[str, ParameterData]`` — parameter *name* → a dict with the
    upper-cased ``TYPE`` / ``MIN`` / ``MAX`` / ``DEFAULT`` / ``UNIT`` /
    ``VALUE_LIST`` / ``OPERATIONS`` / ``FLAGS`` keys and integer operation/flag
    bitmasks. Without this the panel's form generation and change validation
    see an empty descriptor and render/validate nothing.
    """
    result: dict[str, dict[str, Any]] = {}
    for param in ui_schema.get("parameters") or ():
        name = param.get("name")
        if not name:
            continue
        ops = param.get("operations") or {}
        flags = param.get("flags") or {}
        data: dict[str, Any] = {
            "ID": name,
            "TYPE": param.get("type"),
            "OPERATIONS": (
                (_OP_READ if ops.get("read") else 0)
                | (_OP_WRITE if ops.get("write") else 0)
                | (_OP_EVENT if ops.get("event") else 0)
            ),
            "FLAGS": (
                (_FLAG_VISIBLE if flags.get("visible") else 0)
                | (_FLAG_INTERNAL if flags.get("internal") else 0)
                | (_FLAG_SERVICE if flags.get("service") else 0)
            ),
        }
        for wire_key, pd_key in (("min", "MIN"), ("max", "MAX"), ("default", "DEFAULT"), ("unit", "UNIT")):
            if (value := param.get(wire_key)) is not None:
                data[pd_key] = value
        if value_list := param.get("value_list"):
            # aiohomematic's VALUE_LIST is an index-ordered tuple of the enum keys.
            data["VALUE_LIST"] = tuple(entry["key"] for entry in sorted(value_list, key=lambda e: e.get("value", 0)))
        result[name] = data
    return result


class _Configuration:
    """
    ``central.configuration`` surface (paramset values + descriptors).

    The daemon exposes the renderable parameter descriptions as the
    channel *ui-schema* (``GET /devices/{addr}/channels/{no}/ui-schema``,
    ``paramset=VALUES|MASTER|LINK``), so the description getters are async
    here — unlike aiohomematic's cached, synchronous variants. HA's config
    websocket handlers must ``await`` them on the loom backend.
    """

    def __init__(self, *, client: LoomClient) -> None:
        self._client = client

    async def get_paramset(
        self,
        *,
        paramset_key: Any,
        channel_address: str | None = None,
        address: str | None = None,
        interface_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """Read current paramset values. Wire: ``GET /devices/{addr}/paramsets/{key}``."""
        target = channel_address or address
        if target is None:
            raise ValueError("get_paramset requires channel_address (or address)")
        return await self._client.datapoints.get_paramset(
            address=target, paramset_key=_paramset_token(paramset_key=paramset_key)
        )

    async def get_paramset_description(
        self,
        *,
        channel_address: str,
        paramset_key: Any,
        peer: str | None = None,
        locale: str = "en",
        expert: bool | None = None,
        interface_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """Return the channel paramset descriptions as aiohomematic ``ParameterData`` (from the daemon ui-schema)."""
        device, channel = _split_channel_address(channel_address=channel_address)
        ui_schema = await self._client.devices.get_ui_schema(
            address=device,
            channel=channel,
            paramset=_paramset_token(paramset_key=paramset_key),
            peer=peer,
            locale=locale,
            expert=expert,
        )
        return _ui_schema_to_parameter_data(ui_schema=ui_schema)

    async def put_paramset(
        self,
        *,
        channel_address: str,
        paramset_key: Any,
        values: dict[str, Any],
        validate: bool = True,
        interface_id: str | None = None,
        **_kwargs: Any,
    ) -> _PutParamsetResult:
        """
        Validate (against the ui-schema descriptions) and write a channel paramset.

        Mirrors aiohomematic's ``ConfigurationCoordinator.put_paramset``: when
        ``validate`` is set, the values are checked against the parameter
        descriptions first and a failing result is returned *without* writing;
        otherwise the whole map is written transactionally
        (``PUT /devices/{addr}/paramsets/{key}``). The daemon raises a typed
        ``BaseHomematicException`` on a rejected write, which the handler maps
        to ``write_failed``.
        """
        token = _paramset_token(paramset_key=paramset_key)
        if validate:
            descriptions = await self.get_paramset_description(
                channel_address=channel_address, paramset_key=paramset_key
            )
            if failures := validate_paramset(descriptions=descriptions, values=values):
                return _PutParamsetResult(
                    success=False,
                    validated=True,
                    validation_errors={param: result.reason for param, result in failures.items()},
                )
        await self._client.datapoints.put_paramset(address=channel_address, paramset_key=token, values=values)
        return _PutParamsetResult(success=True, validated=validate, validation_errors={})

    async def get_link_paramset_description(
        self,
        *,
        channel_address: str,
        peer: str,
        locale: str = "en",
        expert: bool | None = None,
        interface_id: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """Return LINK-paramset descriptions (as aiohomematic ``ParameterData``) between a channel and a peer."""
        device, channel = _split_channel_address(channel_address=channel_address)
        ui_schema = await self._client.devices.get_ui_schema(
            address=device,
            channel=channel,
            paramset="LINK",
            peer=peer,
            locale=locale,
            expert=expert,
        )
        return _ui_schema_to_parameter_data(ui_schema=ui_schema)

    def get_configurable_devices(self, *, locale: str = "en", **_kwargs: Any) -> tuple[ConfigurableDevice, ...]:
        """Return configurable-device descriptors for the config UI."""
        return build_configurable_devices(store=self._client.store)


class LoomCentralAdapter:
    """Presents the ``aiohomematic.CentralUnit`` surface over ``LoomClient``."""

    def __init__(
        self,
        *,
        client: LoomClient,
        name: str,
        serial: str | None = None,
        locale: str = "en",
    ) -> None:
        """Wire the coordinator surface and data-point factories onto ``client``."""
        self._client = client
        self._name = name
        # CCU serial injected by the integration (HA's ``entry.unique_id``).
        # When set it fills the central-id slot of canonical HA routing
        # keys and wins over the serial reported on ``/system/ccu`` — so
        # the live keys match the one-time HA registry migration.
        self._serial = serial
        self._state: CentralState = CentralState.Stopped
        # Pending "report the disconnect" timer; cancelled by a reconnect
        # inside the grace window and by stop().
        self._degraded_task: asyncio.Task[None] | None = None
        self._catch_up_task: asyncio.Task[None] | None = None
        self._refused_task: asyncio.Task[None] | None = None
        # The clock of a longer outage, and the flag it sets; the data points
        # read that flag. Cancelled and cleared by a reconnect.
        self._outage_task: asyncio.Task[None] | None = None
        # Unique ids of the sysvars and programs of the last announcement, to
        # find those the CCU deleted while the stream was down.
        self._announced_hub_ids: frozenset[str] = frozenset()
        # False until the start has announced the model; a device read before
        # that waits in the set and is built right after.
        self._model_announced = False
        self._devices_before_announcement: set[str] = set()
        # Devices of whose custom or calculated data points a read failed.
        self._incomplete_devices: set[str] = set()
        # One build of this layer at a time: the re-bootstrap's and that of a
        # single device would otherwise both make a data point of one key.
        self._build_lock: Final = asyncio.Lock()
        self._system_information = make_system_information()
        # Whether a system-information read has completed. Until it has, the
        # value above is a placeholder, and replacing it is a population, not
        # a change worth announcing.
        self._system_information_read = False
        # The central's last /system/ccu entry and the daemon's feature
        # catalog, read with the system information; feature_overview is
        # built from both. The catalog is static, so it is read until one
        # read settles it (a body, or a 404 from a daemon without it).
        self._ccu_entry: SystemCCUEntry | None = None
        self._feature_catalog: FeatureCatalog | None = None
        self._feature_catalog_settled = False
        # Make the store build categorised Dp* / CustomDp* instances so
        # HA-side isinstance dispatch works on the live objects. Must be
        # set before bootstrap() runs.
        client.store.set_data_point_factory(factory=make_generic_data_point)
        client.store.set_calculated_data_point_factory(factory=make_calculated_data_point)
        client.store.set_custom_data_point_factory(factory=make_custom_data_point)
        client.store.set_generic_event_factory(factory=make_generic_event)
        client.store.set_alarm_panel_factory(factory=make_alarm_panel_data_point)
        # Hub entities follow the same rule: one live object per entity, owned
        # by the store, so a catalogue refresh or a push reaches the instance
        # HA holds instead of a copy beside it.
        client.store.set_hub_data_point_factories(
            program_factory=make_program_data_points,
            sysvar_factory=make_sysvar_data_point,
        )
        # HA links every device to this central via Device.central_info.name,
        # which must equal the adapter name (the integration's instance name).
        client.store.set_central_name(central_name=name)
        # The HA UI language; entities read it back through
        # ``device.config_provider.config.locale`` (schedule names).
        client.store.set_locale(locale=locale)
        self._refresh_group: Any = None
        self._hub_reconcile_task: asyncio.Task[None] | None = None
        # Alarm-panel unique_ids already announced to HA via
        # DataPointsCreatedEvent — a live ``alarm.panel_changed`` push for a
        # panel outside this set means a new zone appeared at runtime and its
        # entity must be spawned (mirrors the device.created reconcile).
        self._announced_alarm_panel_ids: set[str] = set()
        # In-flight triggered-motion refresh. The daemon broadcasts no latch
        # event, so the counts have to be re-read — but the wire bus fans out
        # sequentially, so awaiting a REST call inside a handler would stall
        # every later subscriber. One coalesced background task instead: a
        # burst of alarm events produces a single re-read.
        self._triggered_motion_task: asyncio.Task[None] | None = None
        # In-flight system-information re-read after a features_changed
        # broadcast, plus a flag recording that another broadcast arrived
        # while it ran — that one may describe a state the running read
        # already missed, so the task reads once more instead of dropping it.
        self._features_refresh_task: asyncio.Task[None] | None = None
        self._features_refresh_again = False
        # HA entities subscribe on aiohomematic's *own* event bus and match
        # events by ``type(event)``/``.key``. The adapter therefore exposes a
        # real aiohomematic EventBus (not the loom wire bus) as ``event_bus``
        # and the bridges publish real aiohomematic events onto it.
        self._looper: Final = Looper()
        self._ha_bus: Final = AioEventBus(task_scheduler=self._looper)
        # Adapter-built data points without a store summary (week
        # profiles, schedule switches, combined numbers); shared with
        # the query facade so the platforms see them. Keyed by unique_id so a
        # re-bootstrap updates the instances HA holds instead of adding twins.
        self._extra_data_points: Final = _ExtraDataPoints()
        # One firmware-update data point per device, kept across passes for the
        # same reason: HA holds the instance the first announce carried.
        self._update_data_points: Final[dict[str, DpUpdate]] = {}
        self._last_seen_data_points: Final[dict[str, LoomDpLastSeen]] = {}
        # locale-aware labels of suppressed calculated DPs, keyed by
        # (device_address, channel_no, name) — consumed by the combined-DP
        # bootstrap to name the replacement number like the reference.
        self._suppressed_calc_labels: Final[dict[tuple[str, int, str], str]] = {}
        # Announces the devices the daemon holds back unbuilt as DELAYED
        # lifecycle events; the device coordinator reads the same held set to
        # accept and release them.
        self._held_devices: Final = HeldDeviceAnnouncer(client=client, ha_bus=self._ha_bus)
        # The daemon's open diagnoses (ADR 0098), reconciled from its snapshot
        # and the diagnosis.changed broadcasts.
        self._diagnoses: Final = DiagnosisTracker(client=client, ha_bus=self._ha_bus, central_name=name)
        self.device_coordinator: Final = _DeviceCoordinator(client=client, held_devices=self._held_devices)
        self.hub_coordinator: Final = _HubCoordinator(
            client=client,
            ha_bus=self._ha_bus,
        )
        self.query_facade: Final = _QueryFacade(client=client, extra_data_points=self._extra_data_points)
        self.client_coordinator: Final = _ClientCoordinator(client=client)
        self.cache_coordinator: Final = _CacheCoordinator(client=client, looper=self._looper)
        self.json_rpc_client: Final = _JsonRpcClient(client=client)
        self.link: Final = _LinkCoordinator(client=client)
        self.device_firmware: Final = DeviceFirmware(client=client, get_ccu_entry=lambda: self._ccu_entry)
        self.configuration: Final = _Configuration(client=client)

    # ---- device editor relay ----

    @property
    def editor(self) -> EditorOperations:
        """
        Return the daemon's device editor relay (manifest, routes, relay, module).

        The integration that serves the editor component reaches the daemon
        through this rather than through the private client.
        """
        return self._client.editor

    # ---- identity ----

    @property
    def name(self) -> str:
        """Return the central's display name."""
        return self._name

    @property
    def diagnoses(self) -> Mapping[str, DiagnosisObject]:
        """
        Return the central's open diagnoses keyed by ``key`` (openccu-loom ADR 0098).

        The open set a consumer reconciles against; each change is published
        as a ``DiagnosesChangedEvent``. aiohomematic has no such accessor yet.
        """
        return self._diagnoses.open

    async def get_public_diagnostic_report(self, *, report_id: str) -> CCUReport:
        """
        Return one CCU diagnostic report in its public variant (openccu-loom ADR 0098).

        ``report_id`` is the ``report_id`` of an open diagnosis in
        :attr:`diagnoses`. The public variant replaces every identifier by a
        salted token and carries no salt, so it may go into a diagnostics
        download a user attaches to a public issue; the full variant is not
        offered here for that reason. A report the daemon no longer holds
        raises :class:`~openccu_loom_client.exceptions.LoomHttpError` with
        status 404. aiohomematic has no reports.
        """
        return await self._client.diagnostics.get_ccu_report(report_id=report_id, variant=CCUReportVariant.public)

    @property
    def model(self) -> str:
        """Return the backend model identifier."""
        return "openccu-loom"

    @property
    def version(self) -> str | None:
        """Return the daemon version, or ``None`` before the first refresh."""
        # Populated by start() / validate_config_and_get_system_information().
        return self._system_information.version

    @property
    def url(self) -> str:
        """Return the daemon's HTTP base URL."""
        return self._client.config.http_base_url

    @property
    def daemon_central_count(self) -> int:
        """
        Return how many CCUs this daemon mediates, or 0 before the bootstrap.

        Published for a consumer's diagnostics dump. Whether multi-CCU
        deployments occur at all was an open question no repository could
        answer — and the answer decides whether server-side scoping is a
        correctness fix or a footnote. The client learns the number while
        resolving its own central, so surfacing it costs nothing and reports
        nothing: it reaches anyone only if a user attaches their own
        diagnostics to a bug report.
        """
        return self._client.store.daemon_central_count

    @property
    def config_ui_url(self) -> str:
        """
        Return the browser-reachable Config-UI address, or ``""``.

        Distinct from :attr:`url`, and the distinction is the whole point.
        :attr:`url` is how THIS process reaches the daemon — a container
        address, a LAN host behind a reverse proxy — which a browser on
        someone's desk may not be able to follow. This is the address the
        operator declared for people, via ``north.rest.public_url``.

        Empty when unconfigured, or against a daemon older than API
        5.14.0. Callers that need a link either fall back to deriving one
        from :attr:`url` or offer none; guessing here would override a
        caller that knows its own network better.
        """
        info = self._client.info
        return getattr(info, "config_ui_url", "") or ""

    @property
    def state(self) -> CentralState:
        """Return the current central lifecycle state."""
        return self._state

    @property
    def available(self) -> bool:
        """Return whether the central is running or degraded, and the daemon not out of reach for too long."""
        return self._state in (CentralState.Running, CentralState.Degraded) and not self._client.store.daemon_lost

    @property
    def system_information(self) -> SystemInformation:
        """Return the cached daemon + CCU system information."""
        return self._system_information

    @property
    def feature_overview(self) -> FeatureOverview:
        """
        Return the backend variant, the runtime state per catalog feature, and the catalog.

        The loom twin of aiohomematic's ``central.feature_overview``: same
        ``as_dict()`` shape, ``path`` ``loom``, built from the daemon's
        feature map of this central and its feature catalog.
        """
        info = self._system_information
        return build_feature_overview(
            entry=self._ccu_entry,
            catalog=self._feature_catalog,
            ccu_type=str(info.ccu_type),
            is_ha_app=info.is_ha_app,
            version=info.version,
            interfaces=info.available_interfaces,
        )

    @property
    def config(self) -> Any:
        """Return the underlying client's :class:`LoomConfig`."""
        return self._client.config

    @property
    def events(self) -> EventBus:
        """Return the client's event bus."""
        return self._client.events

    @property
    def event_bus(self) -> AioEventBus:
        """Return the real aiohomematic event bus HA entities subscribe on."""
        return self._ha_bus

    @property
    def health(self) -> CentralHealth:
        """
        Return the central's health as aiohomematic's ``CentralHealth``.

        A *property* (``ws_get_system_health`` does ``central.health.to_dict()``
        with no await) returning the **real upstream record**, not the daemon's
        ``/health`` probe: the integration dashboard's health card is typed
        against ``SystemHealthData`` — ``central_state`` + ``overall_health_score``
        + ``client_health`` — which is exactly what ``CentralHealth.to_dict()``
        emits. Handing it the daemon's ``{status, components}`` probe instead gave
        the card none of the fields it renders.

        Built fresh from the live state (lifecycle state + one connection record
        per wired interface), so it needs no refresh cadence of its own.
        """
        health = CentralHealth()
        health.update_central_state(state=_to_aio_central_state(state=self._state))
        for state in self.client_coordinator.states:
            interface = _to_aio_interface(value=getattr(state, "interface", None))
            if interface is None:
                continue
            connection = health.register_client(interface_id=state.id, interface=interface)
            connection.client_state = (
                AioClientState.CONNECTED if getattr(state, "connected", False) else AioClientState.DISCONNECTED
            )
            if health.primary_interface is None:
                health.primary_interface = interface
        return health

    # ---- lifecycle ----

    async def start(self) -> None:
        """Connect, bootstrap the store, open the event stream, and install the refresh bridge."""
        try:
            await self._client.connect(required_capabilities=_LIFECYCLE_CAPABILITIES)
            await self._refresh_system_information()
            await self.client_coordinator.refresh()
            self._state = CentralState.Starting
            # Wait for the daemon's southbound bring-up before paying for the
            # snapshot walk. `GET /snapshot` answers 200 with empty lists while
            # the central is still in waiting_for_ccu and never 5xx, so
            # bootstrapping early "succeeds" into an empty model and HA spawns
            # no entities at all. Bounded, and a timeout is not fatal: the walk
            # runs anyway and the daemon's resync push re-bootstraps once the
            # CCU arrives — which now reaches this layer too, via the hook
            # installed below.
            await self._client.wait_until_ready()
            # The transport reports a rejected credential once, possibly while
            # the model is still being read.
            self._refresh_group = self._client.events.create_subscription_group(name="loom-compat-refresh")
            self._refresh_group.subscribe(event_type=LoomAuthFailedEvent, handler=self._on_auth_failed)
            # Subscribed first, and the events held back until start_events()
            # below: a door that opens or an alarm that fires while the model
            # is read is applied on top of it instead of being lost.
            await self._client.subscribe_events()
            await self._bootstrap_model()
            await self.query_facade.prefetch_un_ignore_candidates()
            # Repeat this layer's half of the bootstrap whenever the client
            # re-walks the store (replay lost, queue overflow, or the daemon's
            # resync when the CCU finally arrives). Without it the store gains
            # devices that never become entities.
            self._client.set_rebootstrap_hook(self._on_store_rebootstrapped)
            self._client.set_new_device_hook(self._on_store_device_read)
            await self._client.start_events()
            # Ahead of the bridge below, which passes the daemon's state on:
            # the entities that follow it then read the new availability.
            self._refresh_group.subscribe(
                event_type=LoomCentralStateChangedEvent, handler=self._on_daemon_central_state
            )
            self._refresh_group.subscribe(
                event_type=LoomHubConnectivityChangedEvent, handler=self._on_interface_connectivity
            )
            # Fan the daemon's typed value events into the uniform
            # DataPointStateChangedEvent the HA entities subscribe to.
            install_refresh_bridge(
                group=self._refresh_group,
                store=self._client.store,
                ha_bus=self._ha_bus,
                central_name=self._name,
                event_group_resolver=self.query_facade.find_event_group,
                layered_data_points=self._layered_data_points_of,
            )
            # Route the daemon's hub-singleton push broadcasts (alarm/service/inbox
            # counts, metrics, connectivity, system-update, install-mode) straight
            # onto the singletons — this replaces the old 30 s poll loop. The
            # cold-start fetch above seeded the values once; the pushes keep them live.
            self.hub_coordinator.install_push_routing(group=self._refresh_group)
            # Spawn the HA entity for an alarm panel that appears at runtime
            # (zone created / master materialising at the second zone). The
            # wire bridge seeded the store stub before this handler runs —
            # subscription groups fan out in registration order.
            self._refresh_group.subscribe(event_type=LoomAlarmPanelChangedEvent, handler=self._on_alarm_panel_changed)
            # Latched-detector counts. Subscribed to the three events that can
            # plausibly move a latch — readiness (a detector blocking an arm is
            # exactly the case), a trigger, and a panel change. Deliberately
            # *not* the countdown tick, which fires every second and never
            # changes the latch set.
            for latch_event in (
                LoomAlarmReadinessChangedEvent,
                LoomAlarmTriggeredEvent,
                LoomAlarmPanelChangedEvent,
            ):
                self._refresh_group.subscribe(event_type=latch_event, handler=self._on_possible_latch_change)
            # Availability. Without these the central stayed Running through
            # any outage — a dropped socket, a 60 s ping timeout, a daemon
            # killed outright — and HA rendered its last values as live.
            self._refresh_group.subscribe(
                event_type=LoomConnectionStateChangedEvent, handler=self._on_connection_state_changed
            )
            # Diagnoses: subscribed before the first snapshot is read, so a
            # change racing it waits for the snapshot and is applied on top.
            # A reconnect reads it again (_read_after_return).
            self._refresh_group.subscribe(event_type=LoomDiagnosisChangedEvent, handler=self._diagnoses.on_changed)
            await self._diagnoses.sync()
            # What this central offers (backup, system update) changes when its
            # first bring-up resolves the system or the daemon's credential
            # gains or loses a scope. Not keyed: the broadcast names the
            # central as the daemon does, which need not be this central's name.
            self._refresh_group.subscribe(
                event_type=LoomCentralFeaturesChangedEvent, handler=self._on_central_features_changed
            )
            # Announce every data point (generic + custom) in one batch *after*
            # the custom DPs are attached, so HA's platforms spawn entities for
            # them too. Published on the real aiohomematic bus as the real
            # DataPointsCreatedEvent HA subscribes to.
            await self._emit_data_points_created()
            self._model_announced = True
            while self._devices_before_announcement:
                await self._on_store_device_read(self._devices_before_announcement.pop())
            # Devices the daemon holds back unbuilt: announce them now, and
            # again whenever the inbox changes. The device events only drop an
            # address from the announced set — a created or removed device is
            # no longer the held device that was announced.
            self._refresh_group.subscribe(event_type=LoomHubInboxChangedEvent, handler=self._on_inbox_changed)
            self._refresh_group.subscribe(event_type=LoomDeviceCreatedEvent, handler=self._on_device_arrived_or_left)
            self._refresh_group.subscribe(event_type=LoomDeviceRemovedEvent, handler=self._on_device_arrived_or_left)
            await self._held_devices.sync()
            # Slow reconcile backstop: re-seed the singletons from the aggregate so
            # a missed push can't drift. Every singleton (system_update included) is
            # push-driven now; this loop is pure resilience.
            self._hub_reconcile_task = asyncio.create_task(self._hub_reconcile_loop(), name="loom-hub-reconcile")
            # A credential rejected meanwhile has degraded the central; that stands.
            if self._state is not CentralState.Degraded:
                self._state = CentralState.Running
            if not self._client.connected:
                # A first connection that never succeeds is no transition, so
                # nothing announces it: start the grace period and the outage
                # clock here.
                await self._on_connection_state_changed(new_connection_state_changed_event(connected=False))
            await self._set_ccu_lost(lost=self.client_coordinator.all_disconnected)
        except BaseException as err:
            # A failure or a cancellation partway through start() would otherwise orphan the
            # HTTP session, the WS reader + dispatch tasks, and the reconcile
            # loop — they accumulate across HA setup retries. stop() is
            # idempotent and None-safe, so it cleans up whatever was created.
            await self.stop()
            if isinstance(err, ValidationError):
                # An answer this build cannot read does not get better by
                # asking again; the daemon or this package has to be updated.
                msg = f"the daemon's answer does not fit this version of the client: {first_error(err=err)}"
                raise LoomIncompatibleVersionError(msg) from err
            raise

    async def _bootstrap_model(self) -> None:
        """
        Build this layer's model on top of a freshly-populated store.

        Shared by :meth:`start` and the re-bootstrap hook so the two cannot
        drift — the drift is the bug: a re-bootstrap that refills the store
        without rebuilding the custom data points, schedules and combined
        numbers leaves HA holding entities backed by nothing.

        The store's own walk is the caller's job; this is everything layered on
        top of it. Custom DPs come first: schedule discovery and the combined
        duration number both key off the devices' CDP catalogue.
        """
        await self._client.bootstrap()
        await self._bootstrap_hub_catalogue()
        await self.hub_coordinator.fetch_hub_singleton_data()
        await self._bootstrap_custom_data_points()
        await self._bootstrap_schedules()
        await self._bootstrap_combined_data_points()

    async def _on_store_rebootstrapped(self) -> None:
        """
        Rebuild this layer and re-announce, after the client re-walked the store.

        The client's re-bootstrap has already refilled the store by the time
        this runs, so only the layered model and the announcement are missing.
        Both are idempotent for what HA already has: the store, the update
        cache and the extras registry keep every instance HA holds and update
        it in place, the announcement carries only the un-registered data
        points, and the alarm-panel announce keeps its own identity set — so
        against an unchanged store the second announce is empty (#236).

        The registered ones are refreshed instead: their values may have
        changed while the stream was down, and no push follows for that.

        A failure here counts as a failed walk: the client repeats both until
        they succeed, because the entities stay outdated until then.
        """
        if self._state in (CentralState.Stopped, CentralState.Failed):
            return
        _LOGGER.info("central %s: store re-bootstrapped — rebuilding the compat model", self._name)
        async with self._build_lock:
            await self._rebuild_model()

    async def _rebuild_model(self) -> None:
        """Body of :meth:`_on_store_rebootstrapped`, run under the build lock."""
        # The lost replay may have held an interface's connection change.
        self._client.store.clear_forced_availability()
        # The daemon may be another build now, or have reached its CCU only
        # after the start: what it offers and its interfaces are read again.
        self._schedule_system_information_refresh()
        await self.client_coordinator.refresh()
        await self._set_ccu_lost(lost=self.client_coordinator.all_disconnected)
        await self._bootstrap_hub_catalogue()
        await self.hub_coordinator.fetch_hub_singleton_data()
        await self._bootstrap_custom_data_points()
        await self._bootstrap_schedules()
        await self._bootstrap_combined_data_points()
        await self._announce_removed_hub_data_points()
        await self._emit_data_points_created()
        await self._refresh_registered_data_points()
        # A re-bootstrap follows a lost replay, so an inbox push or a
        # diagnosis change may have been lost with it.
        await self._held_devices.sync()
        await self._diagnoses.sync()

    async def _on_store_device_read(self, address: str, /) -> None:
        """
        Build this layer for one device the client read at runtime, and announce it.

        A device paired, released or returned while Home Assistant runs: the
        client has put it into the store, and without this half it would stay
        without entities until the next start.
        """
        if self._state in (CentralState.Stopped, CentralState.Failed) and self._model_announced:
            return
        if not self._model_announced:
            self._devices_before_announcement.add(address)
            return
        async with self._build_lock:
            device = self._client.store.get_device(address=address)
            if device is None:
                return
            await self._bootstrap_custom_data_points(devices=[device])
            await self._bootstrap_schedules(devices=[device])
            await self._bootstrap_combined_data_points(devices=[device])
            await self._emit_data_points_created(address=address)
            await self._refresh_registered_data_points(address=address)

    async def _on_inbox_changed(self, event: LoomHubInboxChangedEvent, /) -> None:
        """Re-read the inbox and announce newly held devices (the push carries only a count)."""
        if self._held_devices.matches_central(central=event.payload.central):
            await self._held_devices.sync()

    async def _on_device_arrived_or_left(self, event: LoomDeviceCreatedEvent | LoomDeviceRemovedEvent, /) -> None:
        """Drop a created or removed device from the announced held set."""
        self._held_devices.forget(address=event.payload.device_address)

    async def _on_connection_state_changed(self, event: LoomConnectionStateChangedEvent, /) -> None:
        """
        Track push availability in the central's lifecycle state.

        ``Degraded`` rather than ``Stopped``: REST is very likely still
        reachable (the WS drop may be a proxy, an idle NAT mapping, a restarting
        daemon), the store keeps its contents, and writes may well succeed. It
        is aiohomematic's word for "running, but do not trust this as live", and
        :attr:`available` deliberately still answers True for it — flipping
        every entity to unavailable on a five-second reconnect would be worse
        than the staleness it reports. Only an outage of
        :data:`_OUTAGE_SECONDS` does that, see :meth:`_set_outage`.

        A disconnect is reported only after :data:`_DEGRADED_GRACE_SECONDS`,
        because most of them do not last: the transport's first retry is 0.5 s
        away and a flap is over before anything above could act on it. A
        consumer that renders the transition (``homematicip_local`` fires a bus
        event on the way back to Running, which automations can subscribe to)
        would see a pair of transitions for an outage nobody noticed.

        A new connection ends neither count by itself. It does once the store
        is current again (:meth:`LoomClient.wait_until_current`): until then
        the entities show what was true before the gap, and a daemon that
        accepts a connection and dies again never gets there.

        Never overrides a terminal state: once ``stop()`` has run, a late
        transition from the transport winding down must not resurrect the
        central into Running.
        """
        if self._state in (CentralState.Stopped, CentralState.Failed):
            return
        if self._catch_up_task is not None:
            self._catch_up_task.cancel()
            self._catch_up_task = None
        if not event.connected:
            self._start_outage_clock()
            if self._degraded_task is None or self._degraded_task.done():
                self._degraded_task = asyncio.create_task(self._degrade_after_grace(), name="loom-degrade-after-grace")
        elif self._client.is_current:
            await self._on_stream_current()
        else:
            self._catch_up_task = asyncio.create_task(self._await_stream_current(), name="loom-catch-up")

    async def _await_stream_current(self) -> None:
        """Wait until the gap is made up for, then end the outage; another connection change cancels this."""
        try:
            async with asyncio.timeout(_CATCH_UP_LIMIT_SECONDS):
                await self._client.wait_until_current()
        except TimeoutError:
            _LOGGER.warning(
                "central %s: connected, but the model could not be read again for %.0f minutes — "
                "states that do not change may be outdated",
                self._name,
                _CATCH_UP_LIMIT_SECONDS / 60,
            )
        await self._on_stream_current()

    async def _on_stream_current(self) -> None:
        """End what the lost connection started: both counts, the outage, and the wait for a credential."""
        for task in (self._degraded_task, self._outage_task, self._refused_task):
            if task is not None:
                task.cancel()
        self._degraded_task = self._outage_task = self._refused_task = None
        await self._set_outage(active=False)
        await self._apply_connection_state(connected=True)
        # In a task of its own: this may run where the stream is dispatched.
        self._looper.create_task(target=self._read_after_return(), name="loom-read-after-return")

    async def _read_after_return(self) -> None:
        """Read what no replay carries: the state of the interfaces, and the open diagnoses."""
        await self._read_ccu_state()
        await self._diagnoses.sync()

    def _start_outage_clock(self) -> None:
        """Count the outage from now, unless it is being counted already."""
        if self._outage_task is None:
            self._outage_task = asyncio.create_task(self._outage_after_limit(), name="loom-outage-clock")

    async def _outage_after_limit(self) -> None:
        """Report the outage once it has lasted; a reconnect before that cancels this task."""
        await asyncio.sleep(_OUTAGE_SECONDS)
        if self._state in (CentralState.Stopped, CentralState.Failed):
            return
        _LOGGER.warning(
            "central %s: the daemon has been unreachable for %.0f minutes — its entities are not available "
            "until it is back",
            self._name,
            _OUTAGE_SECONDS / 60,
        )
        await self._set_outage(active=True)

    async def _set_outage(self, *, active: bool) -> None:
        """
        Move the outage flag and have every entity re-read its availability.

        The central's state does not change with it, and is announced as
        unchanged all the same: that is what the entities without a state of
        their own follow (buttons, event entities).
        """
        store = self._client.store
        if active is store.daemon_lost:
            return
        store.daemon_lost = active
        await self._ping(data_points=self._stateful_data_points())
        if active:
            await self._publish_central_state(old=self._state, new=self._state)

    async def _ping(self, *, data_points: Iterable[Any]) -> None:
        """Have the entities of ``data_points`` re-read them."""
        now = datetime.now(tz=UTC)
        for data_point in data_points:
            await self._ha_bus.publish(
                event=AioDataPointStateChangedEvent(timestamp=now, unique_id=data_point.unique_id, new_value=None)
            )

    async def _publish_central_state(self, *, old: CentralState, new: CentralState) -> None:
        await self._ha_bus.publish(
            event=AioCentralStateChangedEvent(
                timestamp=datetime.now(tz=UTC),
                central_name=self._name,
                old_state=_to_aio_central_state(state=old),
                new_state=_to_aio_central_state(state=new),
                trigger=None,
            )
        )

    async def _read_ccu_state(self) -> None:
        """Read the daemon's interfaces; none connected means it lost its CCU. A failed read changes nothing."""
        try:
            await self.client_coordinator.refresh()
        except Exception:
            _LOGGER.debug("central %s: reading the interfaces failed", self._name, exc_info=True)
            return
        await self._set_ccu_lost(lost=self.client_coordinator.all_disconnected)

    async def _set_ccu_lost(self, *, lost: bool, announce: bool = True) -> None:
        """
        Note whether the daemon has lost its CCU, and have the hub entities re-read their availability.

        Devices are not touched: the daemon announces each of them. The
        central's own state stays as it is, it is about the daemon; what the
        daemon's central is in is announced unless its own push already was.
        """
        store = self._client.store
        if lost is store.ccu_lost:
            return
        store.ccu_lost = lost
        await self._ping(data_points=self.hub_coordinator.get_hub_data_points())
        if announce:
            states = (CentralState.Running, CentralState.Failed)
            await self._publish_central_state(old=states[not lost], new=states[lost])

    async def _on_daemon_central_state(self, event: LoomCentralStateChangedEvent, /) -> None:
        """Follow the daemon's central: ``failed`` is no interface connected, ``degraded`` still has one."""
        if not self._held_devices.matches_central(central=event.payload.central):
            return
        state = str(event.payload.new_state)
        if state == CentralState.Failed.value:
            await self._set_ccu_lost(lost=True, announce=False)
        elif state in (CentralState.Running.value, CentralState.Degraded.value):
            await self._set_ccu_lost(lost=False, announce=False)

    async def _on_interface_connectivity(self, event: LoomHubConnectivityChangedEvent, /) -> None:
        """Keep the interface states behind the health view current."""
        self.client_coordinator.apply(interface_id=event.payload.interface_id, connected=event.payload.reachable)

    async def _degrade_after_grace(self) -> None:
        """Report the disconnect once it has outlived the grace window."""
        # A reconnect inside the window cancels this task, so CancelledError
        # propagating is the normal path out — the state simply never moves.
        await asyncio.sleep(_DEGRADED_GRACE_SECONDS)
        if self._state in (CentralState.Stopped, CentralState.Failed):
            return
        await self._apply_connection_state(connected=False)

    async def _apply_connection_state(self, *, connected: bool) -> None:
        """Move the lifecycle state and tell HA, if this is actually a change."""
        new_state = CentralState.Running if connected else CentralState.Degraded
        if new_state is self._state:
            return
        old_state = self._state
        self._state = new_state
        _LOGGER.info(
            "central %s: %s -> %s (event stream %s)",
            self._name,
            old_state,
            new_state,
            "connected" if connected else "disconnected",
        )
        if connected:
            # A connection change of an interface may have gone unseen meanwhile.
            self._client.store.clear_forced_availability()
        # The daemon-connection sensor mirrors the same fact, and a killed
        # daemon sends no daemon_status.changed to move it — this is the only
        # thing that does.
        for dp in self.hub_coordinator._apply_daemon_connection(connected=connected):
            await self._ha_bus.publish(
                event=AioDataPointStateChangedEvent(
                    timestamp=datetime.now(tz=UTC), unique_id=dp.unique_id, new_value=dp.value
                )
            )
        await self._publish_central_state(old=old_state, new=new_state)
        if connected and self._client.store.ccu_lost:
            # Running is about the daemon; its CCU is still away.
            await self._publish_central_state(old=CentralState.Running, new=CentralState.Failed)

    async def _on_auth_failed(self, _event: LoomAuthFailedEvent, /) -> None:
        """
        Degrade on a rejected credential, which the transport does not retry.

        Distinct from a connection drop in one way that matters to a consumer:
        as a rule this one does not resolve on its own. The reconnect loop has
        stopped; only every :data:`_REFUSED_RETRY_SECONDS` one attempt follows,
        for the refusal of a proxy whose daemon was just starting. So it is
        reported, once, without the grace window, and the
        system status event names the cause, from which ``homematicip_local``
        starts its re-authentication. The outage clock runs from the drop, or
        from here if the stream was still up.
        """
        if self._state in (CentralState.Stopped, CentralState.Failed) or self._refused_task is not None:
            return
        _LOGGER.error(
            "central %s: the daemon rejected this client's credential — push has stopped until it is replaced",
            self._name,
        )
        self._refused_task = asyncio.create_task(self._retry_refused_stream(), name="loom-retry-refused")
        if (pending := self._degraded_task) is not None:
            pending.cancel()
            self._degraded_task = None
        self._start_outage_clock()
        await self._apply_connection_state(connected=False)
        # The daemon refuses this client as a whole, so every interface behind
        # it is cut off for that reason. Without a known interface the central
        # itself stands in: a consumer needs one entry to see the cause.
        interface_ids = [state.id for state in self.client_coordinator.states] or [self._name]
        await self._ha_bus.publish(
            event=AioSystemStatusChangedEvent(
                timestamp=datetime.now(tz=UTC),
                central_state=AioCentralState.DEGRADED,
                degraded_interfaces=dict.fromkeys(interface_ids, FailureReason.AUTH),
            )
        )

    async def _retry_refused_stream(self) -> None:
        """Open the event stream again now and then; the connection that succeeds cancels this."""
        while True:
            await asyncio.sleep(_REFUSED_RETRY_SECONDS)
            try:
                await self._client.start_events()
            except Exception:
                _LOGGER.debug("central %s: opening the event stream again failed", self._name, exc_info=True)

    async def _on_possible_latch_change(self, event: Any, /) -> None:
        """
        Schedule a latched-detector re-read, coalescing bursts into one.

        Returns immediately — the wire bus fans out sequentially, so a
        REST round-trip here would delay every later subscriber, and an
        arm sequence emits several of these events back to back. While a
        refresh is in flight further events are dropped rather than
        queued: they would all read the same endpoint and write the same
        answer.
        """
        if self._triggered_motion_task is not None and not self._triggered_motion_task.done():
            return
        self._triggered_motion_task = asyncio.create_task(
            self._refresh_triggered_motion(), name="loom-triggered-motion"
        )

    async def _on_central_features_changed(self, event: LoomCentralFeaturesChangedEvent, /) -> None:
        """
        Schedule a re-read of this central's system information.

        Returns immediately for the same reason as the latch handler: the wire
        bus fans out sequentially, and the re-read is several REST calls.
        Another central's broadcast is dropped.
        """
        if event.payload.central != self._name and not self._held_devices.matches_central(
            central=event.payload.central
        ):
            return
        self._schedule_system_information_refresh()

    def _schedule_system_information_refresh(self) -> None:
        """Re-read the system information in the background, once more if one is running."""
        if self._features_refresh_task is not None and not self._features_refresh_task.done():
            self._features_refresh_again = True
            return
        self._features_refresh_task = asyncio.create_task(
            self._refresh_system_information_after_features_change(), name="loom-features-refresh"
        )

    async def _refresh_system_information_after_features_change(self) -> None:
        """Re-read the system information; a failure is logged, never raised."""
        while True:
            self._features_refresh_again = False
            try:
                await self._refresh_system_information()
            except Exception as err:  # noqa: BLE001 — a background refresh must not die silently or raise
                _LOGGER.warning(
                    "central %s: re-reading system information after a feature change failed: %s",
                    self._name,
                    err,
                )
            if not self._features_refresh_again:
                return

    async def _refresh_triggered_motion(self) -> None:
        """
        Re-read the counts, then ping the panels so HA re-renders them.

        The ping is the second half of the job: the refresh bridge
        already pinged on the originating event, but that ran *before*
        this read finished, so without a second one the new count would
        sit in the store until the next unrelated alarm event.
        """
        await self._client.refresh_triggered_motion()
        now = datetime.now(tz=UTC)
        for panel in self._client.store.alarm_panels:
            await self._ha_bus.publish(
                event=AioDataPointStateChangedEvent(timestamp=now, unique_id=panel.unique_id, new_value=panel.state)
            )

    async def _on_alarm_panel_changed(self, event: LoomAlarmPanelChangedEvent, /) -> None:
        """Announce a net-new alarm panel to HA (entity spawn at runtime)."""
        payload = event.payload
        if payload.removed:
            self._announced_alarm_panel_ids.discard(payload.unique_id)
            return
        if payload.unique_id in self._announced_alarm_panel_ids:
            return
        panel = self._client.store.get_alarm_panel(unique_id=payload.unique_id)
        category = getattr(panel, "category", None)
        if panel is None or category is None:
            return
        try:
            aio_category = AioDataPointCategory(str(getattr(category, "value", category)))
        except ValueError:
            return  # installed aiohomematic lacks the category — same gate as the batch announce
        self._announced_alarm_panel_ids.add(payload.unique_id)
        await self._ha_bus.publish(
            event=AioDataPointsCreatedEvent(
                timestamp=datetime.now(tz=UTC),
                # The compat panel satisfies the callback protocol structurally
                # (register/unregister via the hub-entity surface); the domain
                # base type the store getter returns doesn't carry that in its
                # static type, hence the cast.
                new_data_points={aio_category: (cast("Any", panel),)},
            )
        )

    async def _hub_reconcile_loop(self) -> None:
        """Re-seed the hub singletons from the aggregate every reconcile interval."""
        while True:
            await asyncio.sleep(_HUB_RECONCILE_INTERVAL)
            try:
                await self.hub_coordinator.fetch_hub_singleton_data(scheduled=True)
                if self.hub_coordinator.take_new_singletons():
                    await self._emit_data_points_created()
            except Exception:
                _LOGGER.debug("hub singleton reconcile failed", exc_info=True)
            await self._read_ccu_state()
            for address in sorted(self._incomplete_devices):
                try:
                    await self._on_store_device_read(address)
                except Exception:
                    _LOGGER.debug("device %s is still not read completely", address, exc_info=True)

    def _layered_data_points_of(self, address: str, /) -> tuple[Any, ...]:
        """Return the data points of a device this adapter built on top of the store."""
        singles = (self._update_data_points.get(address), self._last_seen_data_points.get(address))
        return (
            *(dp for dp in self._extra_data_points.values() if _belongs_to(data_point=dp, address=address)),
            *(dp for dp in singles if dp is not None),
        )

    def _stateful_data_points(self) -> tuple[Any, ...]:
        """
        Return every data point whose entity renders a state.

        Event groups are not among them: their entity fires its last trigger
        again on every state-changed event.
        """
        return (
            *self._client.store.data_points,
            *self._client.store.custom_data_points,
            *self._extra_data_points.values(),
            # Hub data points (sysvars, programs) ride along: HA's platforms
            # may finish their initial get_new_hub_data_points() scan before
            # the snapshot is loaded, and no later event would re-announce
            # them — without this the hub layer never spawns.
            *self.hub_coordinator.get_hub_data_points(),
            # One firmware-update data point per updatable device (uid
            # ``loom_<address>_update``), mirroring aiohomematic's DpUpdate.
            *self._update_data_points_of_store(),
            # One "last seen" timestamp sensor per device (uid
            # ``loom_<address>_last_seen``); openccu-loom only.
            *self._last_seen_data_points_of_store(),
            *self._client.store.alarm_panels,
        )

    async def _refresh_registered_data_points(self, *, address: str | None = None) -> None:
        """Have the entities HA already holds re-read their data point, all or those of one device."""
        await self._ping(
            data_points=[
                data_point
                for data_point in self._stateful_data_points()
                if getattr(data_point, "is_registered", False) and _belongs_to(data_point=data_point, address=address)
            ]
        )

    def _hub_ids(self) -> frozenset[str]:
        """Return the unique ids of the system variables and programs in the store."""
        return frozenset(
            str(data_point.unique_id)  # type: ignore[union-attr]
            for data_point in self.hub_coordinator.get_hub_data_points()
            if isinstance(data_point, Sysvar | Program)
        )

    async def _announce_removed_hub_data_points(self) -> None:
        """Have Home Assistant drop the entities of deleted system variables, programs and alarm panels."""
        panels = {panel.unique_id for panel in self._client.store.alarm_panels}
        gone_panels = self._announced_alarm_panel_ids - panels
        self._announced_alarm_panel_ids -= gone_panels
        gone_hub_ids = self._announced_hub_ids - self._hub_ids()
        self._announced_hub_ids -= gone_hub_ids
        for unique_id in sorted(gone_hub_ids | gone_panels):
            await self._ha_bus.publish(event=AioDeviceRemovedEvent(timestamp=datetime.now(tz=UTC), unique_id=unique_id))

    async def _emit_data_points_created(self, *, address: str | None = None) -> None:
        """
        Publish a real ``DataPointsCreatedEvent`` grouped by aiohomematic category.

        With ``address`` only for the data points of that device.
        """
        if address is None:
            self._announced_hub_ids |= self._hub_ids()
        grouped: dict[AioDataPointCategory, list[Any]] = {}
        event_groups = self.query_facade.get_event_groups(registered=False)
        # Identity map so only panels that actually survive the category gate
        # below count as announced — a gated panel must stay un-announced so
        # the runtime announce can pick it up once aiohomematic is capable.
        alarm_panel_uid_by_id = {id(panel): panel.unique_id for panel in self._client.store.alarm_panels}
        for dp in (*self._stateful_data_points(), *event_groups):
            loom_category = getattr(dp, "category", None)
            if loom_category is None or not _belongs_to(data_point=dp, address=address):
                continue
            if not _is_creatable(dp=dp):
                continue
            # HA already holds an entity for a registered data point. A
            # re-announce (a re-bootstrap after a lost replay) would spawn it a
            # second time, which HA rejects with "does not generate unique IDs".
            if getattr(dp, "is_registered", False):
                continue
            # Loom and aiohomematic share identical category *values*; map by
            # value (the loom StrEnum's ``str()`` yields its repr, not the value).
            category_value = getattr(loom_category, "value", loom_category)
            try:
                aio_category = AioDataPointCategory(category_value)
            except ValueError:
                # A loom-only category the installed aiohomematic does not know
                # yet (e.g. alarm_control_panel before its enum lands upstream)
                # — skip rather than crash; the entities appear once
                # aiohomematic ships the member.
                _LOGGER.debug("skipping %s data points — aiohomematic lacks the category", category_value)
                continue
            grouped.setdefault(aio_category, []).append(dp)
            if (panel_uid := alarm_panel_uid_by_id.get(id(dp))) is not None:
                self._announced_alarm_panel_ids.add(panel_uid)
        if grouped:
            await self._ha_bus.publish(
                event=AioDataPointsCreatedEvent(
                    timestamp=datetime.now(tz=UTC),
                    new_data_points={category: tuple(dps) for category, dps in grouped.items()},
                )
            )

    def _is_orphaned(self, *, address: str, held: Any) -> bool:
        """Return whether the device object ``held`` is neither in the store nor kept for its return."""
        store = self._client.store
        device = store.get_device(address=address)
        return not store.is_retired(address=address) if device is None else device is not held

    def _update_data_points_of_store(self) -> list[DpUpdate]:
        """
        Return the firmware-update data point of every updatable device, cached.

        A device keeps its ``DpUpdate`` across calls — HA registers the instance
        it was announced with, and a fresh one per call would never be
        registered and so be announced again. An entry is dropped once its
        device left the store (or was replaced by a new object), and a device
        that turns non-updatable keeps its entry, so turning back does not mint
        a second instance for the entity HA still holds.
        """
        store = self._client.store
        devices = {device.address: device for device in store.devices}
        for address in [
            a for a, dp in self._update_data_points.items() if self._is_orphaned(address=a, held=dp.device)
        ]:
            del self._update_data_points[address]
        out: list[DpUpdate] = []
        for address, device in devices.items():
            if not device.summary.updatable:
                continue
            dp = self._update_data_points.get(address)
            if dp is None:
                dp = make_update_data_point(device=device, store=store, ha_bus=self._ha_bus)
                self._update_data_points[address] = dp
            out.append(dp)
        return out

    def _last_seen_data_points_of_store(self) -> list[LoomDpLastSeen]:
        """
        Return the "last seen" data point of every device, cached.

        Same identity rule as :meth:`_update_data_points_of_store`: a device
        keeps the instance HA registered, and an entry is dropped once its
        device left the store or was replaced by a new object.
        """
        store = self._client.store
        devices = {device.address: device for device in store.devices}
        for address in [
            a for a, dp in self._last_seen_data_points.items() if self._is_orphaned(address=a, held=dp.device)
        ]:
            del self._last_seen_data_points[address]
        out: list[LoomDpLastSeen] = []
        for address, device in devices.items():
            dp = self._last_seen_data_points.get(address)
            if dp is None:
                dp = LoomDpLastSeen(device=device, store=store)
                self._last_seen_data_points[address] = dp
            out.append(dp)
        return out

    def _retain_extra_data_points(self) -> None:
        """Drop the adapter-built data points of devices that left the store."""
        store = self._client.store
        self._extra_data_points.retain(
            addresses={device.address for device in store.devices},
            may_return=lambda address: store.is_retired(address=address),
        )

    async def _bootstrap_hub_catalogue(self) -> None:
        """
        Merge the complete sysvar/program catalogue into the store.

        The snapshot's hub block only covers the daemon's snapshot index
        (first central in multi-central deployments); the dedicated
        endpoints return everything. Failures are non-fatal — the hub
        layer then degrades to whatever the snapshot carried.
        """
        try:
            sysvars = await self._client.hub.list_sysvars()
            programs = await self._client.hub.list_programs()
        except Exception:
            _LOGGER.debug("hub catalogue refresh failed during bootstrap", exc_info=True)
            return
        self._client.store.attach_hub_catalogue(sysvars=sysvars, programs=programs)

    async def _bootstrap_custom_data_points(self, *, devices: Iterable[Device] | None = None) -> None:
        """
        Fetch each device's Custom DPs into the store (categorised).

        The core bootstrap covers devices/channels/generic data points;
        custom DPs are an HA-backend concern, so the adapter pulls them
        here. State arrives later via ``custom_data_point.state_changed``.

        An answer that concerns one device only leaves that device without
        them, and the reconcile loop asks for it again. When the daemon cannot
        answer at all, or refuses every one of several devices, the walk fails.
        """
        devices = list(self._client.store.devices if devices is None else devices)
        failed: list[str] = []
        for device in devices:
            try:
                await self._read_custom_data_points(device=device)
            except (LoomHttpError, LoomUnusableAnswerError, ValidationError) as err:
                if isinstance(err, _DAEMON_WIDE_ERRORS):
                    raise
                failed.append(device.address)
                _LOGGER.debug("custom data points of %s could not be read", device.address, exc_info=True)
                if len(failed) == len(devices) > 1:
                    raise
            else:
                self._incomplete_devices.discard(device.address)
        if news := [address for address in failed if address not in self._incomplete_devices]:
            self._incomplete_devices.update(news)
            _LOGGER.warning(
                "central %s: %d device(s) lack their custom entities, the daemon's answer was not usable; "
                "they are asked for again: %s",
                self._name,
                len(news),
                ", ".join(news[:10]),
            )

    async def _read_custom_data_points(self, *, device: Device) -> None:
        """Read one device's custom and calculated data points into the store."""
        cdps = await self._client.custom_data_points.list_for_device(address=device.address)
        if cdps:
            self._client.store.attach_custom_data_points(device_address=device.address, cdps=cdps)
        for channel in device.channels:
            calculated = await self._client.devices.list_calculated_data_points(
                address=device.address, channel=channel.number
            )
            # The combined data points replace these calculated
            # records — but take over their locale-aware labels.
            for calc in calculated:
                if calc.name in _SUPPRESSED_CALCULATED_NAMES and calc.translated_name:
                    self._suppressed_calc_labels[(device.address, channel.number, calc.name)] = str(
                        calc.translated_name
                    )
            calculated = [calc for calc in calculated if calc.name not in _SUPPRESSED_CALCULATED_NAMES]
            if calculated:
                self._client.store.attach_channel_calculated_data_points(
                    device_address=device.address,
                    channel_number=channel.number,
                    calculated=calculated,
                )

    async def _bootstrap_schedules(self, *, devices: Iterable[Device] | None = None) -> None:
        """
        Build the week-profile and schedule-switch data points.

        aiohomematic initialises a device's week profile only through a
        custom data point, so devices without a CDP never spawn schedule
        entities. A device has up to two schedule channels, as in
        aiohomematic's ``Device``: the channel whose type ends in
        ``WEEK_PROFILE``, and the climate CDP's own channel, probed directly
        (a 404 means no schedule there). A thermostat has the second only, a
        switch actor the first only, an HmIP-WGT/WGTC both (switch schedule on
        channel 7, heating schedule on channel 8). Per schedule found, the
        daemon's week-profile descriptor spawns one :class:`WeekProfileDp`
        (entry count loaded from the channel schedule, fetch errors degrade
        to "unknown") plus — on the WEEK_PROFILE channel only, like
        aiohomematic — one :class:`ScheduleChannelSwitch` per
        ``schedule_enabled`` key.

        The WEEK_PROFILE channel is probed first, so it wins a conflict: a
        second schedule of a kind the device already has, or one whose
        ``unique_id`` the first already carries, is not spawned. The second
        case is a daemon before api 15.6.0, which keyed both schedules of a
        device ``loom_week_profile_<device>_week_profile``; there the device
        keeps its switch schedule only, as before.

        A second pass (a re-bootstrap) finds every data point it would spawn in
        the extras registry and updates that instance in place, appending
        nothing — HA already holds it.
        """
        store = self._client.store
        self._retain_extra_data_points()
        for device in list(store.devices if devices is None else devices):
            cdps = store.custom_data_points_of(address=device.address)
            if not cdps:
                continue
            climate_cdp = next((cdp for cdp in cdps if (cdp.summary.category or "") == "climate"), None)
            week_profile_channel_no = next(
                (
                    channel.number
                    for channel in store.channels_of(address=device.address)
                    if (channel.channel_type or "").endswith(_WEEK_PROFILE_CHANNEL_SUFFIX)
                ),
                None,
            )
            # Per-channel schedule switches are bound only to the schedule on
            # the WEEK_PROFILE channel, mirroring the reference, which gates
            # the switches on the week profile NOT being a ClimateWeekProfile.
            schedule_channels: list[tuple[int, bool]] = []
            if week_profile_channel_no is not None:
                schedule_channels.append((week_profile_channel_no, True))
            if climate_cdp is not None and climate_cdp.summary.channel_no != week_profile_channel_no:
                schedule_channels.append((climate_cdp.summary.channel_no, False))
            spawned = _SpawnedSchedules()
            for channel_no, with_switches in schedule_channels:
                await self._spawn_schedule_data_points(
                    device=device, channel_no=channel_no, with_switches=with_switches, spawned=spawned
                )

    async def _spawn_schedule_data_points(
        self, *, device: Device, channel_no: int, with_switches: bool, spawned: _SpawnedSchedules
    ) -> None:
        """Probe one schedule channel and spawn its week-profile (+switch) DPs."""
        store = self._client.store
        try:
            week_profile = await self._client.schedules.get_channel_week_profile(
                address=device.address, channel=channel_no
            )
        except Exception:
            _LOGGER.debug("no week profile on %s:%s", device.address, channel_no, exc_info=True)
            return
        # Climate schedules get the ClimateWeekProfileDp (satisfies
        # ClimateWeekProfileDataPointProtocol); simple schedules get the base
        # WeekProfileDp — the isinstance split the schedule facade and the HA
        # climate/sensor entities branch on, mirroring the reference's
        # ClimateWeekProfile / DefaultWeekProfile classes.
        climate = str(getattr(week_profile.schedule_type, "value", "")) == "climate"
        if climate in spawned.kinds or week_profile.unique_id in spawned.unique_ids:
            _LOGGER.debug(
                "week profile on %s:%s skipped: the device already has a %s schedule or one keyed %s",
                device.address,
                channel_no,
                "climate" if climate else "default",
                week_profile.unique_id,
            )
            return
        spawned.kinds.add(climate)
        spawned.unique_ids.add(week_profile.unique_id)
        wp_cls = ClimateWeekProfileDp if climate else WeekProfileDp
        existing = self._extra_data_points.get(unique_id=week_profile.unique_id)
        wp_dp: WeekProfileDp
        if type(existing) is wp_cls and existing.device is device:
            # A re-bootstrap: HA holds this instance — refresh it in place.
            wp_dp = existing
            wp_dp._replace_week_profile(week_profile=week_profile)
        else:
            wp_dp = wp_cls(
                store=store,
                device=device,
                channel_no=channel_no,
                week_profile=week_profile,
                schedules_ops=self._client.schedules,
            )
        try:
            schedule = await self._client.schedules.get_channel_schedule(address=device.address, channel=channel_no)
        except Exception:
            _LOGGER.debug("schedule fetch failed for %s:%s", device.address, channel_no, exc_info=True)
        else:
            wp_dp.update_from(schedule=schedule)
        self._extra_data_points.put(address=device.address, data_point=wp_dp)
        # Register on the store so the base Device can expose it as
        # ``week_profile_data_point`` / ``climate_week_profile_data_point``
        # (the HA climate entity and schedule services reach it there).
        store.set_week_profile_data_point(address=device.address, data_point=wp_dp, climate=climate)
        if not with_switches:
            return
        for channel_key in week_profile.schedule_enabled or {}:
            held = self._extra_data_points.get(unique_id=wp_dp.target_channel_unique_id(channel_key=channel_key))
            if isinstance(held, ScheduleChannelSwitch) and held._week_profile_dp is wp_dp:
                continue  # HA holds it; it reads its state through wp_dp
            self._extra_data_points.put(
                address=device.address,
                data_point=ScheduleChannelSwitch(
                    store=store,
                    device=device,
                    channel_no=channel_no,
                    channel_key=channel_key,
                    week_profile_dp=wp_dp,
                    schedules_ops=self._client.schedules,
                ),
            )

    async def _bootstrap_combined_data_points(self, *, devices: Iterable[Device] | None = None) -> None:
        """
        Build the duration number of siren channels and the mode select of garages.

        aiohomematic's only *visible* combined timer is
        ``CustomDpIpSiren._dp_duration`` (sound players declare the
        DURATION pair too, but invisible), so the seconds-typed number
        spawns solely on channels hosting a plain siren CDP that carries
        both ``DURATION_VALUE`` and ``DURATION_UNIT``.

        A second pass keeps the instance HA holds and only refreshes its
        summary (the label may have changed); see :class:`_ExtraDataPoints`.
        """
        store = self._client.store
        self._retain_extra_data_points()
        for device in list(store.devices if devices is None else devices):
            for cdp in store.custom_data_points_of(address=device.address):
                if isinstance(cdp, CustomDpGarage):
                    self._attach_garage_door_mode(garage=cdp)
                    continue
                if not isinstance(cdp, BaseCustomDpSiren) or isinstance(cdp, CustomDpSoundPlayer):
                    continue
                channel_no = cdp.summary.channel_no
                if channel_has_duration_pair(store=store, address=device.address, channel_no=channel_no):
                    # Built first so the unique_id format stays in one place;
                    # discarded when HA already holds an instance of it.
                    combined = CombinedDurationDp(
                        store=store,
                        device=device,
                        channel_no=channel_no,
                        translated_name=self._suppressed_calc_labels.get((device.address, channel_no, "DURATION")),
                    )
                    held = self._extra_data_points.get(unique_id=combined.unique_id)
                    if isinstance(held, CombinedDurationDp):
                        held._replace_summary(summary=combined.summary)
                        continue
                    self._extra_data_points.put(address=device.address, data_point=combined)

    def _attach_garage_door_mode(self, *, garage: CustomDpGarage) -> None:
        """Build the garage's door mode select, or refresh the instance HA already holds."""
        store = self._client.store
        address, channel_no = garage.device_address, garage.summary.channel_no
        if store.get_data_point(address=address, channel=channel_no, parameter=PARAMETER_DOOR_STATE) is None:
            return
        door_mode = CombinedGarageDoorModeDp(
            store=store,
            garage=garage,
            ha_bus=self._ha_bus,
            translated_name=self._suppressed_calc_labels.get((address, channel_no, PARAMETER_DOOR_MODE)),
        )
        held = self._extra_data_points.get(unique_id=door_mode.unique_id)
        if isinstance(held, CombinedGarageDoorModeDp):
            held.rebind(other=door_mode)
            door_mode = held
        else:
            self._extra_data_points.put(address=address, data_point=door_mode)
        garage.door_mode = door_mode

    async def stop(self) -> None:
        """Cancel the reconcile loop + refresh bridge, close the client, and stop."""
        tasks = [
            task
            for task in (self._hub_reconcile_task, self._triggered_motion_task, self._features_refresh_task)
            if task is not None
        ]
        self._hub_reconcile_task = self._triggered_motion_task = self._features_refresh_task = None
        for task in tasks:
            task.cancel()
        # What one of them died of must not keep the rest from being closed.
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                _LOGGER.warning("central %s: a background task had failed: %s", self._name, result)
        if self._refresh_group is not None:
            self._refresh_group.cancel()
            self._refresh_group = None
        self._looper.cancel_tasks()
        for data_point in self._extra_data_points.values():
            if isinstance(data_point, CombinedGarageDoorModeDp):
                data_point.stop_waiting()
        for pending in (self._degraded_task, self._outage_task, self._catch_up_task, self._refused_task):
            if pending is not None:
                pending.cancel()
        self._degraded_task = self._outage_task = self._catch_up_task = self._refused_task = None
        self._client.set_rebootstrap_hook(None)
        self._client.set_new_device_hook(None)
        await self._held_devices.aclose()
        await self._client.close()
        self._state = CentralState.Stopped

    async def validate_config_and_get_system_information(self) -> SystemInformation:
        """
        Pre-flight used by the HA config flow.

        Opens the session (capability handshake), reads daemon + CCU
        metadata, and returns it without starting the event stream. Declares
        only :data:`_PREFLIGHT_CAPABILITIES` — no event stream is opened here,
        and a config flow that refused a daemon over a capability this call
        never touches would be the old version lockout in a new place.
        """
        try:
            await self._client.connect(required_capabilities=_PREFLIGHT_CAPABILITIES)
            await self._refresh_system_information()
        except Exception:
            # Pre-flight failure must not leave the just-opened HTTP session
            # dangling (config-flow retries would leak one per attempt).
            await self._client.close()
            raise
        return self._system_information

    async def create_backup_and_download(self) -> BackupData | None:
        """
        Create a CCU backup and download it.

        Mirrors aiohomematic's ``CentralUnit.create_backup_and_download``: the
        HA consumers (the "create backup" button, the HA backup agent, the
        update entity and the WS API) read ``.filename`` / ``.content`` off the
        result, so this returns a :class:`BackupData` — not the daemon's raw
        trigger dict, which those consumers cannot read.

        The daemon's ``POST /backups`` is asynchronous: it returns a job id.
        This triggers the backup, waits until the daemon has the archive, then
        downloads it and deletes it from the daemon. Returns ``None`` if the
        backup could not be created, failed, did not complete within
        :data:`_CREATE_BACKUP_LIMIT_S`, or failed to download; it then stays on
        the daemon, as does every backup this call did not trigger.
        """
        try:
            trigger = await self._client.backup.trigger_backup()
        except LoomForbiddenError:
            # An operator-role token hitting the admin-tier backup route —
            # a permission fact, not a transient failure. Re-raised so the
            # HA surfaces can say "needs an admin token on the daemon"
            # instead of a generic "backup failed".
            raise
        except Exception:  # noqa: BLE001 — a failed trigger is reported as None, like aiohomematic
            _LOGGER.warning("create_backup: trigger failed")
            return None
        backup_id = str(trigger.get("id", "")) if isinstance(trigger, dict) else ""
        if not backup_id:
            _LOGGER.warning("create_backup: daemon returned no backup id")
            return None
        try:
            async with asyncio.timeout(_CREATE_BACKUP_LIMIT_S):
                entry = await self._wait_for_backup(backup_id=backup_id)
        except TimeoutError:
            _LOGGER.warning(
                "create_backup: backup %s did not complete within %.0fs; if it still does, it stays on the daemon",
                backup_id,
                _CREATE_BACKUP_LIMIT_S,
            )
            return None
        if entry is None:
            return None
        try:
            content = await self._client.backup.download_backup(backup_id=backup_id)
        except Exception:  # noqa: BLE001 — a failed download is reported as None
            _LOGGER.warning("create_backup: download of %s failed; it stays on the daemon", backup_id)
            return None
        if len(content) != entry.bytes:
            _LOGGER.warning(
                "create_backup: %s has %d bytes, %d arrived; it stays on the daemon",
                backup_id,
                entry.bytes,
                len(content),
            )
            return None
        await self._delete_downloaded_backup(backup_id=backup_id)
        return BackupData(filename=self._archive_filename(entry=entry), content=content)

    async def _wait_for_backup(self, *, backup_id: str) -> BackupEntry | None:
        """
        Wait until the daemon has the archive; the caller sets the limit.

        Returns ``None`` for a run that failed or that the daemon lost. A
        daemon that does not serve the run's state is asked for its list
        instead, which cannot tell a failure from a run still going.
        """
        backup = self._client.backup
        known = False
        while True:
            try:
                run = await backup.get_backup_run(backup_id=backup_id)
            except LoomHttpError as exc:
                if exc.status in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):
                    if not known:
                        break
                    _LOGGER.warning("create_backup: the daemon lost backup %s, it was probably restarted", backup_id)
                    return None
                _LOGGER.debug("create_backup: backup-run poll failed, retrying")
            except Exception:  # noqa: BLE001 — a transient failure just retries
                _LOGGER.debug("create_backup: backup-run poll failed, retrying")
            else:
                known = True
                if run.state == BackupRunState.failed:
                    _LOGGER.warning("create_backup: backup %s failed: %s", backup_id, run.error or "no reason given")
                    return None
                if run.backup is not None:
                    return run.backup
            await asyncio.sleep(_CREATE_BACKUP_POLL_INTERVAL_S)
        while True:
            try:
                for entry in await backup.list_backups():
                    if entry.id == backup_id:
                        return entry
            except Exception:  # noqa: BLE001 — a transient list failure just retries
                _LOGGER.debug("create_backup: backup-list poll failed, retrying")
            await asyncio.sleep(_CREATE_BACKUP_POLL_INTERVAL_S)

    async def _delete_downloaded_backup(self, *, backup_id: str) -> None:
        """
        Delete the archive this client had made and holds completely now.

        Nothing else removes it: the daemon prunes only what its own schedule
        took. The download counts also when this fails.
        """
        try:
            await self._client.backup.delete_backup(backup_id=backup_id)
        except Exception as err:  # noqa: BLE001 — the backup itself succeeded
            _LOGGER.warning("create_backup: %s was downloaded but stays on the daemon: %s", backup_id, err)

    def _archive_filename(self, *, entry: BackupEntry | None) -> str:
        """
        Name the downloaded archive, preferring the daemon's own record.

        Since daemon api 7.1.0 a backup entry carries the name the archive was
        taken under, and that is the authoritative one: the daemon builds it
        from the CCU's reported hostname and firmware version at the moment of
        the backup, which is what the name is supposed to state. Rebuilding it
        here reads the *current* system information instead, so an archive
        downloaded after a firmware update would claim the new version.

        The local construction stays as the fallback for an older daemon, and
        for an archive the daemon could not name because the CCU had not
        reported its system information yet.

        Either way the name is one plain file name: consumers join it to a
        directory. The names the daemon and a CCU use pass unchanged.
        """
        if entry is not None and entry.filename and (name := _plain_file_name(name=entry.filename)):
            return name
        return _plain_file_name(name=self._backup_filename())

    def _backup_filename(self) -> str:
        """Backup filename, mirroring the reference's ``hostname-version-timestamp.sbk``."""
        info = self._system_information
        hostname = info.hostname or info.serial or self._serial or self._name or "CCU"
        version = info.version or "unknown"
        timestamp = datetime.now(tz=UTC).strftime("%Y-%m-%d-%H%M")
        return f"{hostname}-{version}-{timestamp}.sbk"

    # ---- internals ----

    async def _read_feature_catalog(self) -> None:
        """Read the daemon's feature catalog once; a 404 settles it as absent, other errors retry later."""
        if self._feature_catalog_settled:
            return
        try:
            self._feature_catalog = await self._client.system.get_feature_catalog()
        except LoomNotFoundError:
            _LOGGER.debug("daemon serves no feature catalog")
        except Exception:
            _LOGGER.debug("feature catalog unavailable during system-information refresh", exc_info=True)
            return
        self._feature_catalog_settled = True

    async def _refresh_system_information(self) -> None:
        info = await self._client.system.get_info()
        try:
            ccus = await self._client.system.list_system_ccus()
        except Exception:  # noqa: BLE001 — system/ccu endpoint is optional
            _LOGGER.debug("system/ccu unavailable during system-information refresh")
            ccus = []
        # The daemon manages multiple centrals; pick the entry matching this
        # central's name (falling back to the first) — taking ccus[0] blindly
        # stamps the WRONG serial in a multi-central deployment and corrupts
        # every hub / internal / virtual-remote routing key.
        # The daemon's name of this central counts once it is known; the
        # instance name of Home Assistant may be a different one.
        names = (self._client.store.central_id, self._name)
        ccu_entry = next((c for name in names if name for c in ccus if getattr(c, "name", None) == name), None)
        if ccu_entry is None and ccus:
            ccu_entry = ccus[0]
        self._ccu_entry = ccu_entry
        await self._read_feature_catalog()
        # The daemon builds every hub / internal / virtual-remote key from
        # the central's key anchor (``key_serial``, daemon api 20.3.0, ADR
        # 0096), which stays the first serial the central resolved when the
        # system moves to new hardware; ``serial`` is the live one and then
        # differs. An older daemon reports no anchor: its keys use ``serial``.
        daemon_serial = (
            (getattr(ccu_entry, "key_serial", None) or getattr(ccu_entry, "serial", None))
            if ccu_entry is not None
            else None
        )
        # An injected serial (HA's entry.unique_id) wins over the daemon's,
        # so the live keys match the HA registry migration exactly.
        serial = self._serial or daemon_serial
        # The serial is the central-id slot of every canonical HA routing
        # key (hub / internal / virtual-remote); record it before bootstrap
        # so the categorised data-point layer builds matching unique_ids.
        if not serial:
            # Since daemon api 7.6.0 the CCU's network coordinates on
            # ``GET /system/ccu`` — serial and hostname among them — are
            # admin-only: a viewer/operator token reads them as empty
            # strings, which is indistinguishable here from a CCU the
            # daemon has not reached yet. Naming both causes keeps the one
            # that is a credentials question from being diagnosed as an
            # outage.
            _LOGGER.warning(
                "No CCU serial available (neither injected nor reported by the "
                "daemon) — canonical unique_ids for hub / internal / "
                "virtual-remote data points will carry an empty central-id "
                "slot (loom__…) and break the HA registry contract. Either the "
                "daemon has not connected to the CCU yet, or this client's "
                "credentials are not admin, for which the daemon narrows the "
                "CCU coordinates away"
            )
        self._client.store.set_serial(serial=serial)
        interfaces: tuple[str, ...] = ()
        try:
            interfaces = tuple(i.id for i in await self._client.system.list_interfaces())
        except Exception:  # noqa: BLE001 — interfaces endpoint is optional
            _LOGGER.debug("interfaces unavailable during system-information refresh")
        # `GET /info` reports the daemon's own build version — never the
        # CCU's. aiohomematic's SystemInformation.version is documented (and
        # consumed, e.g. _generate_backup_filename) as the CCU firmware
        # version, so it must come from the /system/ccu entry instead. That
        # field is only populated once the daemon has reached the CCU, so
        # fall back to the daemon version rather than leaving it empty.
        ccu_version = getattr(ccu_entry, "version", None) if ccu_entry is not None else None
        # What kind of system this central is, and whether it offers backup and
        # system update, come from the daemon: the type from system_type +
        # model, the two offers from the central's feature map (None when the
        # daemon reports no such key, which falls back to the type rule).
        features = (getattr(ccu_entry, "features", None) or {}) if ccu_entry is not None else {}
        previous = self._system_information
        current = make_system_information(
            ccu_type=ccu_type_for_central(
                system_type=getattr(ccu_entry, "system_type", None) if ccu_entry is not None else None,
                model=getattr(ccu_entry, "model", None) if ccu_entry is not None else None,
            ),
            backup_available=_feature_available(features=features, key=_FEATURE_BACKUP_CREATE),
            system_update_available=_feature_available(features=features, key=_FEATURE_SYSTEM_UPDATE_INSTALL),
            serial=serial,
            version=ccu_version or info.version,
            available_interfaces=interfaces,
            # The CCU dashboard renders these; the daemon reports them on the
            # /system/ccu entry. The two security flags describe the *CCU's
            # own* posture (api ≥ 3.5.0) — not this client's auth, which is
            # always on. They stay ``None`` on an older daemon or before the
            # first successful CCU connect, which the dashboard renders as
            # "unknown" rather than as a claim either way.
            hostname=getattr(ccu_entry, "hostname", None) if ccu_entry is not None else None,
            is_ha_app=bool(getattr(ccu_entry, "is_ha_app", False)) if ccu_entry is not None else False,
            auth_enabled=getattr(ccu_entry, "auth_enabled", None) if ccu_entry is not None else None,
            https_redirect_enabled=(
                getattr(ccu_entry, "https_redirect_enabled", None) if ccu_entry is not None else None
            ),
        )
        self._system_information = current
        announce = self._system_information_read and current != previous
        self._system_information_read = True
        if announce:
            # The integration reads system_information once, when it creates
            # its entities; this is how it learns that the type or a
            # capability moved since. aiohomematic's bus isolates handler
            # errors, so a failing subscriber cannot fail this refresh.
            await self._ha_bus.publish(
                event=SystemInformationChangedEvent(
                    timestamp=datetime.now(tz=UTC),
                    central_name=self._name,
                    previous=previous,
                    current=current,
                )
            )
