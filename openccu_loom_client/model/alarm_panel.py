# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Alarm-panel domain model — wraps AlarmPanelEntity (+ live zone detail)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from openccu_loom_client.exceptions import BaseLoomException, LoomAlarmZonesError

if TYPE_CHECKING:
    from openccu_loom_client.store import LoomStore
    from openccu_loom_client.wire.rest import (
        AlarmModeReadiness,
        AlarmMotionResetResult,
        AlarmPanelEntity,
        AlarmZoneStatus,
    )

_LOGGER: Final = logging.getLogger(__name__)

# What one zone's command may fail with without keeping the others from being
# asked; ValueError is an answer that does not have the documented shape.
_ZONE_FAILURES: Final = (BaseLoomException, ValueError)

# The daemon's pseudo-zone id of the aggregate master panel
# (``alarmpanel.MasterZoneID``, wire-stable).
MASTER_ZONE_ID = "master"

# Catalogue keys naming the two entities a consumer builds *beside* a
# panel, and the separator the daemon joins them to the panel name with.
# All three mirror ``internal/north/mqtt/alarm_discovery.go``, so the
# same zone reads identically whether Home Assistant learned it from
# this client or from the daemon's own MQTT discovery.
_RESET_MOTION_NAME_KEY: Final = "discovery.alarm_reset_motion"
_TRIGGERED_MOTION_NAME_KEY: Final = "discovery.alarm_triggered_motion"
_COMPANION_NAME_SEPARATOR: Final = " — "


def _token(*, value: Any) -> str | None:
    """Return the string token of an enum-or-string wire value (``None`` passes)."""
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _zone_label(*, panel: AlarmPanel, taken: dict[str, str]) -> str:
    """Return the zone's name, with its id when another zone of that name is already listed."""
    return panel.name if panel.name not in taken else f"{panel.name} ({panel.zone_id})"


def _zones_error(*, what: str, errors: dict[str, str]) -> LoomAlarmZonesError:
    """Build the one error a master command ends with."""
    named = "; ".join(f"{zone}: {reason}" for zone, reason in errors.items())
    return LoomAlarmZonesError(message=f"{what} — {named}" if named else what, errors=errors)


class AlarmPanel:
    """
    Store-aware wrapper around one alarm-control-panel entity.

    The daemon models the panel as a first-class entity (one per alarm
    zone, plus — with ≥ 2 zones — an aggregate master panel). The
    summary carries the daemon-computed ``unique_id`` and the *HA state
    token* (``disarmed``/``arming``/``pending``/``triggered``/
    ``armed_home``/…), so consumers never re-derive either.

    Real-zone panels additionally hold live zone detail — mode,
    countdown, readiness, incident — seeded from ``GET /alarm/state``
    at bootstrap and updated by the ``alarm.*`` pushes. The auto-named
    payload enums differ per wire schema (``Mode`` vs ``Mode2``, …), so
    the live fields are kept as plain Python values instead of inside
    the wire status model. The master panel aggregates and carries no
    zone detail.
    """

    __slots__ = (
        "_bypassed",
        "_countdown_kind",
        "_countdown_remaining_s",
        "_countdown_total_s",
        "_last_incident_cause",
        "_last_incident_id",
        "_last_incident_sensor",
        "_mode",
        "_readiness",
        "_store",
        "_summary",
        "_triggered_motion_count",
        "_walktest_active",
    )

    def __init__(self, *, summary: AlarmPanelEntity, store: LoomStore) -> None:
        """Bind this wrapper to its wire summary and owning store."""
        self._summary = summary
        self._store = store
        self._mode: str | None = None
        self._bypassed: tuple[str, ...] = ()
        self._countdown_kind: str | None = None
        self._countdown_remaining_s: int | None = None
        self._countdown_total_s: int | None = None
        self._readiness: dict[str, AlarmModeReadiness] = {}
        self._walktest_active = False
        self._last_incident_id: int | None = None
        self._last_incident_cause: str | None = None
        self._last_incident_sensor: str | None = None
        self._triggered_motion_count = 0

    @property
    def summary(self) -> AlarmPanelEntity:
        """Return the backing wire summary."""
        return self._summary

    @property
    def unique_id(self) -> str:
        """The daemon-computed stable entity id (``openccu-loom_alarm_<zone>``)."""
        return self._summary.unique_id

    @property
    def zone_id(self) -> str:
        """The alarm zone id, or ``"master"`` for the aggregate panel."""
        return self._summary.zone_id

    @property
    def name(self) -> str:
        """The display name (the zone name; master name is daemon-localised)."""
        return self._summary.name

    @property
    def state(self) -> str:
        """
        The HA alarm state token, daemon-computed.

        One of ``disarmed``/``arming``/``pending``/``triggered``/
        ``armed_home``/``armed_away``/``armed_night``/``armed_vacation``/
        ``armed_custom_bypass``.
        """
        return _token(value=self._summary.state) or ""

    @property
    def available(self) -> bool:
        """The alarm-health verdict for this entity."""
        return self._summary.available

    @property
    def is_master(self) -> bool:
        """Whether this is the aggregate master panel."""
        return bool(self._summary.master)

    @property
    def supported_modes(self) -> tuple[str, ...]:
        """The armable protection modes (``perimeter``/``full``/``night``/…)."""
        return tuple(self._summary.supported_modes or ())

    @property
    def code_arm_required(self) -> bool:
        """
        Effective code requirement for arming, daemon-computed.

        True exactly when the daemon will demand a code: the zone's
        code policy AND an applicable enabled PIN code exists (master
        aggregates any-zone). Live policy edits arrive via
        ``alarm.panel_changed``.
        """
        return bool(self._summary.code_arm_required)

    @property
    def code_disarm_required(self) -> bool:
        """Effective code requirement for disarming (same derivation)."""
        return bool(self._summary.code_disarm_required)

    # ---- live zone detail (real zones only) ----

    @property
    def mode(self) -> str | None:
        """The active protection mode while armed/arming, else ``None``."""
        return self._mode

    @property
    def bypassed(self) -> tuple[str, ...]:
        """Sensor ids bypassed for the current arming cycle."""
        return self._bypassed

    @property
    def countdown_kind(self) -> str | None:
        """``exit``/``entry`` while a countdown runs, else ``None``."""
        return self._countdown_kind

    @property
    def countdown_remaining_s(self) -> int | None:
        """Remaining countdown seconds, ``None`` outside a countdown."""
        return self._countdown_remaining_s

    @property
    def countdown_total_s(self) -> int | None:
        """Total countdown length in seconds, ``None`` outside a countdown."""
        return self._countdown_total_s

    @property
    def readiness(self) -> dict[str, AlarmModeReadiness]:
        """Per-mode readiness (blockers/warnings), empty until seeded."""
        return dict(self._readiness)

    @property
    def walktest_active(self) -> bool:
        """Whether a walk test is running on this zone."""
        return self._walktest_active

    @property
    def last_incident_id(self) -> int | None:
        """The most recent incident id seen via ``alarm.triggered``."""
        return self._last_incident_id

    @property
    def last_incident_cause(self) -> str | None:
        """The most recent trigger cause (machine string)."""
        return self._last_incident_cause

    @property
    def last_incident_sensor(self) -> str | None:
        """The sensor name behind the most recent trigger, if any."""
        return self._last_incident_sensor

    @property
    def triggered_motion_count(self) -> int:
        """
        How many latched detectors a :meth:`reset_motion` would clear.

        The master panel carries the total across all zones. Zero until
        :meth:`LoomStore.apply_triggered_motion` has run once — the
        daemon broadcasts no latch event, so this is refreshed by
        re-reading ``GET /alarm/triggered-motion``, never pushed.
        """
        return self._triggered_motion_count

    # ---- companion entity names ----

    @property
    def reset_motion_name(self) -> str | None:
        """
        The daemon's name for this panel's motion-reset button, or ``None``.

        A consumer that gives the reset its own entity gets the name
        from here rather than wording it again: the daemon is the single
        naming authority (ADR 0046) and has carried these words in its
        i18n catalogue all along — they simply never left the MQTT
        discovery plane, so the second consumer of the same surface kept
        a second copy that drifted on the first edit to either.

        ``None`` when the catalogue has not been read, or has been read
        from a daemon that does not carry the key. Both mean the same
        thing to a caller: fall back to your own wording.
        """
        return self._companion_name(key=_RESET_MOTION_NAME_KEY)

    @property
    def triggered_motion_name(self) -> str | None:
        """The daemon's name for this panel's latched-detector counter, or ``None``."""
        return self._companion_name(key=_TRIGGERED_MOTION_NAME_KEY)

    def _companion_name(self, *, key: str) -> str | None:
        """Compose ``<panel name> — <catalogue label>`` for one companion entity."""
        label = self._store.entity_names.get(key)
        if not label:
            return None
        return f"{self.name}{_COMPANION_NAME_SEPARATOR}{label}"

    # ---- write-back ----

    async def arm(
        self,
        *,
        mode: str,
        code: str | None = None,
        force: bool | None = None,
        skip_delay: bool | None = None,
        bypass: list[str] | None = None,
    ) -> None:
        """
        Arm this panel's zone (master: every zone configuring the mode).

        The master asks every zone that offers ``mode``, as the daemon's MQTT
        ``MasterArm`` does; a zone whose configuration does not offer it is
        left alone. The zones that could not be armed are collected and raised
        at the end as one :class:`LoomAlarmZonesError`, the others stay armed.
        A zone whose modes are not known yet is read again, and named in that
        error when they stay unknown. No zone offering the mode is an error,
        too: nothing was armed.
        """
        if not self.is_master:
            await self._store.arm_alarm_zone(
                zone_id=self.zone_id, mode=mode, code=code, force=force, skip_delay=skip_delay, bypass=bypass
            )
            return
        if not all(self._modes_known(panel=panel) for panel in self._zone_panels()):
            try:
                await self._store.refresh_alarm_panels()
            except _ZONE_FAILURES as err:
                _LOGGER.warning("the arming modes of the alarm zones could not be read: %s", err)
        errors: dict[str, str] = {}
        zones = self._zone_panels()
        asked = False
        for panel in zones:
            if not self._modes_known(panel=panel):
                errors[_zone_label(panel=panel, taken=errors)] = "its arming modes are not known"
                continue
            if mode not in panel.supported_modes:
                continue
            asked = True
            try:
                await self._store.arm_alarm_zone(
                    zone_id=panel.zone_id, mode=mode, code=code, force=force, skip_delay=skip_delay, bypass=bypass
                )
            except _ZONE_FAILURES as err:
                errors[_zone_label(panel=panel, taken=errors)] = str(err)
        if not asked and not errors:
            for panel in zones:
                errors[_zone_label(panel=panel, taken=errors)] = f"does not offer the mode {mode!r}"
            raise _zones_error(what=f"no alarm zone offers the mode {mode!r}", errors=errors)
        if errors:
            raise _zones_error(what="not every alarm zone was armed", errors=errors)

    def _zone_panels(self) -> list[AlarmPanel]:
        """Return the panels of the real zones."""
        return [panel for panel in self._store.alarm_panels if not panel.is_master]

    def _modes_known(self, *, panel: AlarmPanel) -> bool:
        return self._store.alarm_panel_modes_known(unique_id=panel.unique_id)

    async def disarm(self, *, code: str | None = None) -> None:
        """
        Disarm this panel's zone (master: every zone).

        The master asks every zone, also after one refused; the refusals are
        raised at the end as one :class:`LoomAlarmZonesError`.
        """
        if not self.is_master:
            await self._store.disarm_alarm_zone(zone_id=self.zone_id, code=code)
            return
        errors: dict[str, str] = {}
        for panel in self._zone_panels():
            try:
                await self._store.disarm_alarm_zone(zone_id=panel.zone_id, code=code)
            except _ZONE_FAILURES as err:
                errors[_zone_label(panel=panel, taken=errors)] = str(err)
        if errors:
            raise _zones_error(what="not every alarm zone was disarmed", errors=errors)

    async def silence(self, *, code: str | None = None) -> None:
        """Silence sounding outputs (master: daemon-side silence-all)."""
        if self.is_master:
            await self._store.silence_all_alarm_zones()
            return
        await self._store.silence_alarm_zone(zone_id=self.zone_id, code=code)

    async def acknowledge(self, *, code: str | None = None) -> None:
        """Acknowledge this zone's ended incident (clears the latch)."""
        await self._store.acknowledge_alarm_zone(zone_id=self.zone_id, code=code)

    async def reset_motion(self) -> AlarmMotionResetResult:
        """
        Clear latched motion/presence detectors (master: daemon-side reset-all).

        The master delegates to the daemon's aggregate route rather than
        looping the zones, mirroring :meth:`silence` — one pass, one set
        of counters, and detectors shared between zones are written once.

        Takes no code: the reset clears a *blocker*, it does not change
        the armed state, so it is not an authorization-bearing verb.
        """
        if self.is_master:
            return await self._store.reset_all_alarm_motion()
        return await self._store.reset_alarm_zone_motion(zone_id=self.zone_id)

    # ---- store-facing mutation (never rebuild) ----

    def _replace_summary(self, *, summary: AlarmPanelEntity) -> None:
        self._summary = summary

    def _replace_status(self, *, status: AlarmZoneStatus) -> None:
        """Seed the live detail from a full ``AlarmZoneStatus`` snapshot."""
        self._mode = _token(value=status.mode)
        self._bypassed = tuple(status.bypassed or ())
        countdown = status.countdown
        if countdown is not None:
            self._countdown_kind = _token(value=countdown.kind)
            self._countdown_remaining_s = countdown.remaining_s
            self._countdown_total_s = countdown.total_s
        else:
            self._clear_countdown()
        self._readiness = dict(status.readiness or {})
        self._walktest_active = bool(status.walktest_active)

    def _set_mode(self, *, mode: str | None) -> None:
        self._mode = mode

    def _set_countdown(self, *, kind: str | None, remaining_s: int, total_s: int) -> None:
        self._countdown_kind = kind
        self._countdown_remaining_s = remaining_s
        self._countdown_total_s = total_s

    def _clear_countdown(self) -> None:
        self._countdown_kind = None
        self._countdown_remaining_s = None
        self._countdown_total_s = None

    def _set_readiness(self, *, readiness: dict[str, AlarmModeReadiness]) -> None:
        self._readiness = dict(readiness)

    def _set_walktest_active(self, *, active: bool) -> None:
        self._walktest_active = active

    def _set_triggered_motion_count(self, *, count: int) -> None:
        self._triggered_motion_count = count

    def _record_incident(self, *, incident_id: int, cause: str, sensor_name: str | None) -> None:
        self._last_incident_id = incident_id
        self._last_incident_cause = cause
        self._last_incident_sensor = sensor_name

    def __repr__(self) -> str:
        """Return a debug representation with id, state and availability."""
        return f"AlarmPanel(unique_id={self.unique_id!r}, state={self.state!r}, available={self.available!r})"
