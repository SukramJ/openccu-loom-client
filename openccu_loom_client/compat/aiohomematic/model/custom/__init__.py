# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.model.custom`` — categorised Custom-DP classes.

The daemon collapses a device's multi-parameter wiring into one Custom
Data Point per function (light, cover, climate, lock, siren, switch,
valve, text-display) and pushes its state as a flat ``state`` dict.
:func:`make_custom_data_point` maps the daemon's ``category`` / ``kind``
classifier to the concrete ``CustomDp*`` class the HA platform files
``isinstance``-dispatch on, and the classes derive typed HA properties
(``is_on``, ``brightness``, ``current_position``, ``hvac_mode``,
``is_locked`` …) from the ``state`` keys the daemon documents, driving
actions through ``invoke(operation, params=…)``.

State-key reference (daemon ``internal/payload/state.go`` +
``internal/model/custom/*/payload.go``):

* light    — ``state`` ("ON"/"OFF"), ``brightness`` (0-255)
* cover    — ``state``, ``current_position`` (0-100), ``current_tilt_position``
             (0-100, blinds), ``direction``
* climate  — ``hvac_mode``, ``preset_mode``, ``action``, profiles…
* lock     — ``lock_state``, ``is_locked``, ``is_locking``,
             ``is_unlocking``, ``is_jammed``
* siren    — ``state`` ("on"/"off")
* switch   — ``is_on`` (bool)
* valve    — ``is_open`` (bool) / ``current_level_pct`` (0-100)

A key that is null, missing or of another type means the daemon does not know
that state. It reads as ``None`` here, never as "unlocked", "off" or "closed".
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, ClassVar, Final

from openccu_loom_client.canonical import canonical_unique_id
from openccu_loom_client.capabilities import Capability
from openccu_loom_client.compat.aiohomematic._upstream import ClimateMode, ClimateProfile
from openccu_loom_client.compat.aiohomematic.model._protocol_surface import _CustomProtocolSurface, _NameData
from openccu_loom_client.model import CustomDataPoint
from openccu_loom_client.wire.enums import DataPointCategory

if TYPE_CHECKING:
    from openccu_loom_client.compat.aiohomematic.model.combined import CombinedGarageDoorModeDp
    from openccu_loom_client.store import LoomStore

_LOGGER: Final = logging.getLogger(__name__)

# Valid wire tokens for the aiohomematic climate enums; unknown daemon
# tokens are skipped instead of raising on enum construction.
_CLIMATE_MODE_VALUES: Final = {m.value for m in ClimateMode}
_CLIMATE_PROFILE_VALUES: Final = {p.value for p in ClimateProfile}

# aiohomematic's garage positions: the ventilation position reads as 10, and a
# requested position up to 10 closes the door, up to 50 ventilates it, above
# that opens it (``model/custom/cover.py``: _CoverPosition.VENT,
# _COVER_VENT_MAX_POSITION).
_GARAGE_VENT_POSITION: Final = 10
_GARAGE_VENT_MAX_POSITION: Final = 50
_DOOR_STATE_VENTILATION: Final = "VENTILATION_POSITION"

_KIND_SMOKE_SIREN: Final = "siren_smoke"
_SIREN_STATES: Final[dict[str, bool]] = {"on": True, "off": False}

# ``play_sound`` service fields the sound player's ``turn_on`` reads under
# another key; ``soundfile`` and ``ramp_time`` depend on the value and on the
# daemon and are mapped in :meth:`CustomDpSoundPlayer.play_sound`.
_PLAY_SOUND_KEYS: Final[dict[str, str]] = {
    "on_time": "duration",
    "repetitions": "repetitions_index",
}


def custom_unique_id(*, serial_suffix: str, device_address: str, channel_no: int) -> str:
    """
    Canonical HA unique id for a Custom-DP, matched by the refresh bridge.

    aiohomematic builds a custom data point's ``unique_id`` from its
    *primary channel address* (no parameter); the daemon's ``channel_no``
    is that primary channel. Built via the shared contract as
    ``loom_<address>`` — a normal device carries no serial prefix, so the
    canonical key is e.g. ``loom_vcu1234567_1``.
    """
    return canonical_unique_id(serial_suffix=serial_suffix, address=f"{device_address}:{channel_no}")


# HA-side capability names whose daemon flag is named differently. The
# daemon's own names are published as the open ``CustomDPCapability``
# vocabulary in its ``assets/schemas/enums.json``; these are the five where
# homematicip_local spells the same feature another way:
#
#   profiles          → profile     (ClimateEntityFeature.PRESET_MODE)
#   brightness        → dimmable    (ColorMode.BRIGHTNESS)
#   tones             → acoustic    (siren TONES)
#   hs_color          → color       (light.py:211)
#   color_temperature → color_temp  (light.py:213)
#
# The last two are why this table is not merely cosmetic. ``__getattr__``
# answers False for anything it does not know, so an unaliased name is
# indistinguishable from a capability the device lacks. Both light checks
# are written ``data_point.has_hs_color or capabilities.hs_color``, and the
# first half already resolves correctly here — so the miss is latent today
# rather than user-visible, and it stops being latent the moment the
# precedence branch is dropped or reordered.
_CAPABILITY_ALIASES: dict[str, str] = {
    "brightness": "dimmable",
    "color_temperature": "color_temp",
    "hs_color": "color",
    "profiles": "profile",
    "tones": "acoustic",
}


class _Capabilities:
    """
    Attribute-access view over the daemon's ``capabilities`` flag map.

    HA reads capability flags as attributes (``dp.capabilities.brightness``,
    ``.color``, ``.profiles``, ``.open``, ``.tones`` …). Unknown flags
    read as ``False`` so a missing capability never raises.
    """

    __slots__ = ("_flags",)

    def __init__(self, *, flags: dict[str, bool] | None) -> None:
        self._flags = flags or {}

    def __getattr__(self, name: str, /) -> bool:
        if name in self._flags:
            return bool(self._flags[name])
        if (alias := _CAPABILITY_ALIASES.get(name)) is not None:
            return bool(self._flags.get(alias, False))
        return False

    def __contains__(self, name: str, /) -> bool:
        return name in self._flags


def _as_float(*, value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _as_int(*, value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) else None


def _as_bool(*, value: Any) -> bool | None:
    """Return a state flag, ``None`` when it is missing, null or no boolean."""
    return value if isinstance(value, bool) else None


_CATEGORY_BY_STRING: dict[str, DataPointCategory] = {
    "light": DataPointCategory.Light,
    "cover": DataPointCategory.Cover,
    "climate": DataPointCategory.Climate,
    "lock": DataPointCategory.Lock,
    "siren": DataPointCategory.Siren,
    "switch": DataPointCategory.Switch,
    "valve": DataPointCategory.Valve,
    "text_display": DataPointCategory.TextDisplay,
}


class _CustomEntitySurface(_CustomProtocolSurface, CustomDataPoint):
    """Entity-facing surface shared by every ``CustomDp*`` class."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Switch

    @property
    def category(self) -> DataPointCategory:
        """Return the HA data-point category from the daemon string, else the class default."""
        # Prefer the daemon's category string; fall back to the class default.
        return _CATEGORY_BY_STRING.get(self._summary.category or "", self._category)

    @property
    def unique_id(self) -> str:
        """Return the daemon-owned canonical HA unique id (J1)."""
        return self.summary.unique_id

    @property
    def full_name(self) -> str:
        """Return the display name as ``<device name> <data-point name>``."""
        device = self.device
        device_name = device.name if device is not None else self._device_address
        return f"{device_name} {self.name}"

    @property
    def central(self) -> Any:
        """Return the owning central unit; always ``None`` under the daemon model."""
        return None

    @property
    def is_valid(self) -> bool:
        """Return whether a non-empty ``state`` has been received."""
        return bool(self._state)

    @property
    def available(self) -> bool:
        """Return the owning device's availability, defaulting to ``True`` when unknown."""
        if self._is_cut_off:
            return False
        device = self.device
        return bool(device.available) if device is not None else True

    @property
    def state_uncertain(self) -> bool:
        """Return the ``state_uncertain`` flag from the state dict."""
        return bool(self._state.get("state_uncertain", False))

    @property
    def enabled_default(self) -> bool:
        """Return whether the entity is enabled by default; always ``True``."""
        return True

    @property
    def capabilities(self) -> _Capabilities:
        """Return an attribute-access view over the summary's capability flags."""
        return _Capabilities(flags=self._summary.capabilities)

    def _config_value(self, *, key: str) -> Any:
        """Return one entry from the CDP's static ``config`` block, or ``None``."""
        config = getattr(self._summary, "config", None) or {}
        return config.get(key)

    def _generic_channel_value(self, *, parameter: str) -> Any:
        """Return the CDP channel's generic DP value (``None`` when absent/unobserved)."""
        dp = self._store.get_data_point(
            address=self._device_address,
            channel=self._summary.channel_no,
            parameter=parameter,
        )
        return dp.value if dp is not None else None

    def _name_parts(self) -> tuple[str | None, str]:
        """
        Return the ``(translated_name, parameter_name)`` pair from the daemon wire.

        The daemon is the single naming authority (>= 0.45.0): the CDP
        summary ships the composed channel-level display name (custom
        channel names verbatim, ``ch<no>``/``vch<no>`` group markers,
        button-lock postfix labels) and the untranslated marker/postfix
        portion. The fields reach this client with the wire types
        regenerated from that daemon release; ``getattr`` keeps an older
        build degrading to the device-name collapse instead of crashing
        (same pattern as the ``config`` block above).
        """
        summary = self._summary
        translated = getattr(summary, "translated_name", None) or None
        parameter = getattr(summary, "parameter_name", None) or ""
        return translated, parameter

    @property
    def translated_name(self) -> str | None:
        """
        Return the channel-derived display name, aiohomematic-style.

        Mirrors ``get_custom_data_point_name``: the device's only primary
        channel collapses to ``None`` (HA falls back to the device name),
        grouped channels carry a ``ch<no>``/``vch<no>`` marker and a
        user-renamed channel keeps its custom name (minus the device-name
        prefix). Primary channels come from aiohomematic's
        ``DeviceProfileRegistry`` — the ccu twin's exact source.
        """
        translated_name, _parameter_name = self._name_parts()
        return translated_name

    @property
    def name_data(self) -> _NameData:
        """Return the name parts HA reads (``parameter_name`` drives translation)."""
        translated_name, parameter_name = self._name_parts()
        return _NameData(
            parameter_name=parameter_name or self.name,
            name=translated_name or self.name,
            full_name=self.full_name,
        )

    @property
    def is_registered(self) -> bool:
        """Return whether the entity has been registered with HA."""
        return getattr(self, "_registered", False)

    def register(self) -> None:
        """Mark the entity as registered with HA."""
        self._registered = True

    def unregister(self) -> None:
        """Mark the entity as no longer registered with HA."""
        self._registered = False

    async def load_data_point_value(self, *, call_source: Any = None) -> None:
        """Refresh this custom data point's state from the daemon."""
        await self._store.refresh_custom_data_point(address=self._device_address, name=self.name)


# ---- switch ----


class CustomDpSwitch(_CustomEntitySurface):
    """Switch-style CDP (on/off)."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Switch

    @property
    def value(self) -> bool | None:
        """
        Return the raw ``is_on`` state value, or ``None`` if unknown.

        Falls back to the channel's generic ``STATE`` data point when the
        CDP ``state`` dict carries no ``is_on`` — mirroring the climate
        ``current_temperature`` field-DP fallback. The refresh bridge pings
        the channel's CDP on every member ``value_changed`` (``on_value`` →
        ``get_custom_data_point_by_channel``), so the HA entity re-renders on
        a ch-STATE event and reads the freshly-observed STATE value even if a
        ``custom_data_point.state_changed`` for the CDP is delayed or missing.
        """
        val = self._state.get("is_on")
        if val is not None:
            return bool(val)
        generic = self._generic_channel_value(parameter="STATE")
        return bool(generic) if generic is not None else None

    @property
    def is_valid(self) -> bool:
        """Return whether a state has been received and says whether the switch is on."""
        return super().is_valid and self.value is not None

    @property
    def is_on(self) -> bool:
        """Return whether the switch is on (``is_on`` state key, else generic ``STATE`` DP)."""
        return bool(self.value)

    @property
    def group_value(self) -> Any:
        """Return the group-channel aggregate; always ``None`` under the daemon model."""
        # aiohomematic exposes a group-channel aggregate here; the daemon
        # collapses that server-side, so there is no separate group value.
        return None

    async def turn_on(self, *, on_time: float | None = None, **_kwargs: Any) -> None:
        """
        Turn the switch on, bounded by an explicit or staged on-time.

        A bounded switch-on is one ``turn_on_for``: the daemon writes ON_TIME and
        STATE together, and does so even when the output is already on, so a
        running pump picks up the new timer.
        """
        if (seconds := self._consume_timer_on_time(on_time=on_time)) is not None:
            await self.invoke(operation="turn_on_for", params={"seconds": seconds})
            return
        await self.invoke(operation="turn_on")

    async def turn_off(self, **_kwargs: Any) -> None:
        """Turn the switch off and drop a staged on-time."""
        self.reset_timer_on_time()
        await self.invoke(operation="turn_off")


# ---- light ----


class CustomDpDimmer(_CustomEntitySurface):
    """Dimmable light CDP (and the base for colour/colour-temp variants)."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Light

    @property
    def is_valid(self) -> bool:
        """Return whether the light's state is known."""
        return self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the light is on ("ON"/"OFF" under ``state``), or ``None`` if that is not known."""
        state = self._state.get("state")
        return state.upper() == "ON" if isinstance(state, str) else None

    @property
    def brightness(self) -> int | None:
        """Return the brightness (0-255) from the ``brightness`` state key, or ``None``."""
        return _as_int(value=self._state.get("brightness"))

    @property
    def group_brightness(self) -> int | None:
        """Return the group-channel brightness (not modelled for loom)."""
        return None

    @property
    def brightness_pct(self) -> int | None:
        """
        Return the brightness as a percentage (0-100).

        aiohomematic derives this from its 0.0-1.0 level with
        ``int(level * 100)`` (``model/custom/mixins.py:287``) — truncating,
        not rounding. The daemon sends a 0-255 brightness instead
        (``internal/model/custom/light/payload.go:236``), so the same
        truncation is applied to that scale.
        """
        if (brightness := self.brightness) is None:
            return None
        return int(brightness / 255 * 100)

    @property
    def group_brightness_pct(self) -> int | None:
        """Return the group brightness as a percentage; ``None``, as :attr:`group_brightness` is."""
        if (brightness := self.group_brightness) is None:
            return None
        return int(brightness / 255 * 100)

    @property
    def has_color_temperature(self) -> bool:
        """Return whether the light supports colour temperature."""
        return self.capabilities.color_temp

    @property
    def has_hs_color(self) -> bool:
        """Return whether the light supports hue/saturation colour."""
        return self.capabilities.color

    @property
    def has_effects(self) -> bool:
        """Return whether the light supports effects."""
        return self.capabilities.effects

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the colour temperature in kelvin, or ``None`` if not surfaced."""
        return _as_int(value=self._state.get("color_temp_kelvin"))

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """
        Return the ``(hue, saturation)`` colour, or ``None`` if unavailable.

        The daemon emits a nested ``color: {h, s}`` object with hue in degrees
        [0,360] and **saturation already on HA's [0,100] scale** — no
        conversion is needed in either direction.

        That is worth stating, because the 0..1 fraction is real and this
        property used to scale for it. It lives on the other plane: the raw
        ``SATURATION`` data point carries what the CCU sent, while the
        custom-data-point plane normalises it once
        (``internal/model/custom/light/color.go:159`` multiplies by 100 so
        every north-bound consumer shares one unit, and ``:212`` divides by
        100 again on the way back). Multiplying here turned half saturation
        into 5000, which HA clamps to 100 — so every colour rendered fully
        saturated, and a full-saturation test could not see it.
        """
        color = self._state.get("color")
        if not isinstance(color, dict):
            return None
        hue = _as_float(value=color.get("h"))
        sat = _as_float(value=color.get("s"))
        return (hue, sat) if hue is not None and sat is not None else None

    @property
    def effect(self) -> str | None:
        """Return the active effect name, or ``None`` if not set."""
        val = self._state.get("effect")
        return str(val) if val is not None else None

    @property
    def effects(self) -> tuple[str, ...]:
        """
        Return the available effect names.

        The daemon publishes the list in the static ``config`` block
        (``config.effects``) for every light that has one — effect, RGBW and
        signal lights alike — and not in the state. The state key is read
        only as a fallback.
        """
        raw = self._config_value(key="effects") or self._state.get("effects") or ()
        return tuple(str(e) for e in raw)

    @property
    def last_level(self) -> int:
        """Return the last known brightness (0-255), defaulting to 0."""
        return _as_int(value=self._state.get("brightness")) or 0

    @staticmethod
    def level_to_brightness(level: float) -> int:
        """Convert a level (0.0-1.0) to a brightness value (0-255)."""
        return round(level * 255)

    @staticmethod
    def brightness_to_level(brightness: int) -> float:
        """Convert a brightness value (0-255) to a level (0.0-1.0)."""
        return brightness / 255.0

    def set_last_level(self, *, value: int) -> None:
        """Store the last brightness for HA-side restore; performs no daemon write."""
        # Last-brightness restore is HA-side bookkeeping; no daemon write.
        self._state["brightness"] = value

    async def turn_on(
        self,
        *,
        brightness: int | None = None,
        hs_color: tuple[float, float] | None = None,
        color_temp_kelvin: int | None = None,
        effect: str | None = None,
        **_kwargs: Any,
    ) -> None:
        """
        Turn the light on, optionally setting brightness, colour, kelvin, or effect.

        A switch-on that names any of them is one ``set_level`` call in Home
        Assistant's JSON-schema light shape — ``{"state": "ON",
        "brightness"?, "color"?: {"h", "s"}, "color_temp_kelvin"?, "effect"?,
        "seconds"?}`` — so the daemon sees the whole command at once and owns
        the order of the writes; when the command switches a signal light on,
        it takes LEVEL, COLOR and COLOR_BEHAVIOUR in one put_paramset that
        way. ``set_effect`` or ``set_color`` on its own sends no switch-on.

        A plain switch-on stays ``turn_on``. A staged or explicit on-time
        travels with the switch-on as ``seconds`` on a daemon that advertises
        ``cdp.bounded_on.v1``. An older daemon has only its own
        ``set_timer_on_time`` stage, consumed by its ``turn_on`` and by a
        ``set_level`` switch-on without ``brightness``; this client stages it
        only for a plain switch-on, where the two calls go back to back.

        The integration's ``ramp_time`` (Home Assistant's ``transition``)
        travels with either form as ``transition`` — see :meth:`_transition`
        for when it is sent at all.
        """
        seconds = self._consume_timer_on_time(on_time=_kwargs.pop("on_time", None))
        bounded = seconds is not None and self._store.has_capability(capability=Capability.CDP_BOUNDED_ON)
        transition = self._transition(ramp_time=_kwargs.pop("ramp_time", None))
        if hs_color is None and color_temp_kelvin is None and effect is None and brightness is None:
            plain: dict[str, Any] = {}
            if bounded:
                plain["seconds"] = seconds
            elif seconds is not None:
                await self.invoke(operation="set_timer_on_time", params={"seconds": seconds})
            if transition is not None:
                plain["transition"] = transition
            await self.invoke(operation="turn_on", params=plain or None)
            return
        params: dict[str, Any] = {"state": "ON"}
        if brightness is not None:
            params["brightness"] = int(brightness)
        if hs_color is not None:
            params["color"] = {"h": hs_color[0], "s": hs_color[1]}
        if color_temp_kelvin is not None:
            params["color_temp_kelvin"] = int(color_temp_kelvin)
        if effect is not None:
            params["effect"] = effect
        if seconds is not None:
            if bounded:
                params["seconds"] = seconds
            else:
                _LOGGER.warning(
                    "%s: on-time %.1f s not applied — the daemon takes no on-time with a light switch-on that "
                    "also sets brightness, colour or effect",
                    self.full_name,
                    seconds,
                )
        if transition is not None:
            params["transition"] = transition
        await self.invoke(operation="set_level", params=params)

    async def turn_off(self, **_kwargs: Any) -> None:
        """
        Turn the light off and drop a staged on-time.

        A fade-out is the switch-off ``set_level {"state": "OFF",
        "transition": …}``; the daemon's ``turn_off`` takes no parameters.
        """
        self.reset_timer_on_time()
        if (transition := self._transition(ramp_time=_kwargs.get("ramp_time"))) is not None:
            await self.invoke(operation="set_level", params={"state": "OFF", "transition": transition})
            return
        await self.invoke(operation="turn_off")

    def _transition(self, *, ramp_time: Any) -> float | None:
        """
        Return the transition to send with a light command, or ``None``.

        It is sent only to a daemon that advertises ``cdp.transition.v1`` and
        only for a light whose ``capabilities`` report ``transition``: the
        integration declares ``LightEntityFeature.TRANSITION`` for every
        light, and the daemon refuses a transition on a light that has none,
        which would fail the whole switch. A transition of ``0`` is an
        instant change and needs no key; a negative one, which the daemon
        refuses, is dropped as well.
        """
        if (value := _as_float(value=ramp_time)) is None or value <= 0:
            return None
        if not self._store.has_capability(capability=Capability.CDP_TRANSITION):
            return None
        if not self.capabilities.transition:
            _LOGGER.debug("%s: transition %.1f s dropped — this light has no transition", self.full_name, value)
            return None
        return value

    async def set_brightness(self, *, brightness: int) -> None:
        """Set the light brightness (0-255)."""
        await self.invoke(operation="set_level", params={"brightness": int(brightness)})


class CustomDpIpFixedColorLight(CustomDpDimmer):
    """HmIP fixed-colour light."""

    # Fixed-colour name state is not carried in the daemon's light CDP
    # state yet; these read as ``None`` until the daemon surfaces them.
    @property
    def color_name(self) -> str | None:
        """Return the active fixed-colour name, or ``None`` if not surfaced."""
        val = self._state.get("color_name")
        return str(val) if val is not None else None

    @property
    def channel_color_name(self) -> str | None:
        """Return the channel fixed-colour name, or ``None`` if not surfaced."""
        val = self._state.get("channel_color_name")
        return str(val) if val is not None else None


class CustomDpSoundPlayerLed(CustomDpDimmer):
    """Sound-player LED light variant."""

    # Colour state is not carried in the daemon's light CDP state yet;
    # these read as ``None`` until the daemon surfaces them.
    @property
    def available_colors(self) -> tuple[str, ...] | None:
        """Return the selectable LED colours, or ``None`` if not surfaced."""
        raw = self._state.get("available_colors")
        return tuple(str(c) for c in raw) if raw else None

    @property
    def color_name(self) -> str | None:
        """Return the active LED colour name, or ``None`` if not surfaced."""
        val = self._state.get("color_name")
        return str(val) if val is not None else None


# ---- cover / blind / garage ----


class _CoverSurface(_CustomEntitySurface):
    """
    The position/stop surface shared by the cover and garage twins.

    aiohomematic declares this surface on ``CustomDpCover`` and on
    ``CustomDpGarage`` independently — there, a garage is a *sibling* of a
    cover, not a subclass of one (``model/custom/cover.py``). That shape is
    load-bearing for the consumer: ``homematicip_local`` checks its cover
    tuple before its garage tuple (``cover.py:74`` then ``:81``), so a garage
    that were a cover would never reach the garage branch.

    This intermediate keeps the shape without duplicating the body.
    """

    _category: ClassVar[DataPointCategory] = DataPointCategory.Cover

    @property
    def current_position(self) -> int | None:
        """Return the current position (0-100) from ``current_position``, or ``None``."""
        return _as_int(value=self._state.get("current_position"))

    @property
    def current_channel_position(self) -> int | None:
        """Return the current position; alias of :attr:`current_position`."""
        return self.current_position

    @property
    def _state_token(self) -> str:
        """Return the lower-cased ``state`` token (e.g. "closed"/"opening"), empty if there is none."""
        state = self._state.get("state")
        return state.lower() if isinstance(state, str) else ""

    @property
    def is_closed(self) -> bool | None:
        """
        Return whether the cover is closed, per the daemon's ``state`` token.

        ``None`` when neither the token nor a position is known.

        Position 0 remains the fallback for a payload without a token: the
        daemon derives "closed" from exactly that (Position.Closed is
        ``level == 0``), so the two agree — unlike the direction-based
        derivations, which did not.
        """
        if self._state_token:
            return self._state_token == "closed"  # noqa: S105 # nosec B105 — cover state token, not a secret
        pos = self.current_position
        return pos == 0 if pos is not None else None

    @property
    def is_opening(self) -> bool:
        """
        Return whether the cover is opening, per the daemon's ``state`` token.

        Deliberately not derived from ``direction``: that field carries the
        CCU's raw travel direction, while the daemon's token already accounts
        for a channel wired with inverted control, where "up" on the wire
        means closing (see the daemon's Cover.IsOpening). Reading ``direction``
        here reported the opposite of what the daemon had determined.
        """
        return self._state_token == "opening"  # noqa: S105 # nosec B105 — cover state token, not a secret

    @property
    def is_closing(self) -> bool:
        """Return whether the cover is closing, per the daemon's ``state`` token (see :attr:`is_opening`)."""
        return self._state_token == "closing"  # noqa: S105 # nosec B105 — cover state token, not a secret

    async def open(self) -> None:
        """Open the cover fully."""
        await self.invoke(operation="open")

    async def close(self) -> None:
        """Close the cover fully."""
        await self.invoke(operation="close")

    async def stop(self) -> None:
        """Stop cover movement."""
        await self.invoke(operation="stop")

    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Move the cover to the given position (0-100); without one nothing is sent."""
        if position is not None:
            await self.invoke(operation="set_position", params={"position": position / 100.0})


class CustomDpCover(_CoverSurface):
    """Cover (shutter) CDP."""


class CustomDpBlind(CustomDpCover):
    """Cover with a tilt axis."""

    @property
    def current_tilt_position(self) -> int | None:
        """Return the current tilt position (0-100) from ``current_tilt_position``, or ``None``."""
        return _as_int(value=self._state.get("current_tilt_position"))

    @property
    def current_channel_tilt_position(self) -> int | None:
        """Return the current tilt position; alias of :attr:`current_tilt_position`."""
        return self.current_tilt_position

    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: Any = None,
        **_kwargs: Any,
    ) -> None:
        """Move the cover to the given position (0-100) and tilt position (0-100); an axis left out stays."""
        if position is not None:
            await self.invoke(operation="set_position", params={"position": position / 100.0})
        if tilt_position is not None:
            await self.invoke(operation="set_tilt", params={"tilt": tilt_position / 100.0})

    async def set_tilt_position(self, *, tilt_position: int) -> None:
        """Set the tilt position (0-100)."""
        await self.invoke(operation="set_tilt", params={"tilt": tilt_position / 100.0})

    async def open_tilt(self) -> None:
        """Open the tilt fully."""
        await self.invoke(operation="open_tilt")

    async def close_tilt(self) -> None:
        """Close the tilt fully."""
        await self.invoke(operation="close_tilt")

    async def stop_tilt(self) -> None:
        """Stop tilt movement."""
        await self.invoke(operation="stop_tilt")


class CustomDpIpBlind(CustomDpBlind):
    """HmIP blind."""

    @property
    def operation_mode(self) -> str | None:
        """Return the operation mode from the ``operation_mode`` state key, or ``None``."""
        val = self._state.get("operation_mode")
        return str(val) if val is not None else None


class CustomDpGarage(_CoverSurface):
    """
    Garage-door CDP.

    A sibling of :class:`CustomDpCover`, not a subclass — see
    :class:`_CoverSurface`.
    """

    # The select showing the door's mode, linked by the adapter that builds it.
    door_mode: CombinedGarageDoorModeDp | None = None

    @property
    def _is_safety_relevant(self) -> bool:
        """Return ``True``: nobody can confirm a closed door while the daemon is unreachable."""
        return True

    @property
    def current_position(self) -> int | None:
        """Return 0 (closed), 10 (ventilation) or 100 (open); the daemon reports ventilation as 50."""
        if self._state.get("door_state") == _DOOR_STATE_VENTILATION:
            return _GARAGE_VENT_POSITION
        return super().current_position

    async def _after_invoke(self, *, operation: str) -> None:
        """Tell the door mode what was commanded."""
        if self.door_mode is not None:
            await self.door_mode.note_operation(operation=operation)

    async def set_position(
        self,
        *,
        position: int | None = None,
        tilt_position: int | None = None,
        collector: Any = None,
        **_kwargs: Any,
    ) -> None:
        """
        Close, ventilate or open the door, whichever the position (0-100) stands for.

        The drive knows no positions in between and the daemon offers no
        ``set_position`` for it.
        """
        if position is None:
            return
        if position > _GARAGE_VENT_MAX_POSITION:
            await self.open()
        elif position > _GARAGE_VENT_POSITION:
            await self.vent()
        else:
            await self.close()

    async def vent(self) -> None:
        """
        Move the garage door to its ventilation position.

        Named for aiohomematic's ``CustomDpGarage.vent``, which is also the
        member ``GarageDataPointProtocol`` requires. The daemon's service is
        called ``ventilate``, so the wire name stays as it is.
        """
        await self.invoke(operation="ventilate")


# ---- climate ----


class BaseCustomDpClimate(_CustomEntitySurface):
    """
    Thermostat CDP.

    ``hvac_mode``/``preset_mode``/``action`` come straight from the
    daemon's climate state. Current/target temperature and humidity fall
    back to the channel's generic data points (``ACTUAL_TEMPERATURE``,
    ``SET_POINT_TEMPERATURE``, ``HUMIDITY``) when the daemon's CDP state
    does not carry them — mirroring aiohomematic's field data points;
    the setters drive the documented ``set_*`` operations.
    """

    _category: ClassVar[DataPointCategory] = DataPointCategory.Climate

    @property
    def hvac_mode(self) -> str:
        """Return the HVAC mode from the ``hvac_mode`` state key, defaulting to "off"."""
        return str(self._state.get("hvac_mode", "off"))

    @property
    def preset_mode(self) -> str:
        """Return the preset mode from the ``preset_mode`` state key, defaulting to "none"."""
        return str(self._state.get("preset_mode", "none"))

    @property
    def action(self) -> str | None:
        """Return the current HVAC action from the ``action`` state key, or ``None``."""
        val = self._state.get("action")
        return str(val) if val is not None else None

    @property
    def current_temperature(self) -> float | None:
        """Return the measured temperature (state key, else ``ACTUAL_TEMPERATURE`` DP)."""
        val = self._state.get("current_temperature")
        if isinstance(val, (int, float)):
            return float(val)
        return _as_float(value=self._generic_channel_value(parameter="ACTUAL_TEMPERATURE"))

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature (state key, else ``SET_POINT_TEMPERATURE`` DP)."""
        val = self._state.get("set_temperature", self._state.get("target_temperature"))
        if isinstance(val, (int, float)):
            return float(val)
        return _as_float(value=self._generic_channel_value(parameter="SET_POINT_TEMPERATURE"))

    @property
    def current_humidity(self) -> int | None:
        """Return the measured humidity (state key, else ``HUMIDITY`` DP)."""
        val = _as_int(value=self._state.get("current_humidity"))
        if val is not None:
            return val
        return _as_int(value=self._generic_channel_value(parameter="HUMIDITY"))

    @property
    def temperature_offset(self) -> str | None:
        """Return the temperature offset from the ``temperature_offset`` state key, or ``None``."""
        val = self._state.get("temperature_offset")
        return str(val) if val is not None else None

    @property
    def temperature_unit(self) -> str:
        """Return the temperature unit; always Celsius, as in aiohomematic."""
        return "°C"

    @property
    def min_max_value_not_relevant_for_manu_mode(self) -> bool:
        """
        Return whether min/max are irrelevant in manual mode.

        The daemon carries no such field — ``grep`` over ``internal/`` and
        ``assets/openapi.yaml`` finds nothing — so this is a protocol-tail
        member with no wire source. aiohomematic falls back to ``False`` when
        its data point is absent, and that is the honest answer here too.
        """
        return False

    @property
    def min_temp(self) -> float:
        """Return the device's minimum settable temperature (config), defaulting to 4.5."""
        return (
            _as_float(value=self._config_value(key="min_temp")) or _as_float(value=self._state.get("min_temp")) or 4.5
        )

    @property
    def max_temp(self) -> float:
        """Return the device's maximum settable temperature (config), defaulting to 30.5."""
        return (
            _as_float(value=self._config_value(key="max_temp")) or _as_float(value=self._state.get("max_temp")) or 30.5
        )

    @property
    def target_temperature_step(self) -> float:
        """Return the temperature step (config), defaulting to 0.5."""
        return (
            _as_float(value=self._config_value(key="temp_step"))
            or _as_float(value=self._state.get("target_temperature_step"))
            or 0.5
        )

    # ``mode``/``activity``/``profile`` are returned as the daemon's
    # lower-case string tokens (StrEnum hash-equality keeps dict lookups
    # against aiohomematic's Climate* enums working); ``modes``/``profiles``
    # return the real aiohomematic enums because HA reads ``.value`` off
    # their members.
    @property
    def mode(self) -> str:
        """Return the HVAC mode; alias of :attr:`hvac_mode`."""
        return self.hvac_mode

    @property
    def modes(self) -> tuple[ClimateMode, ...]:
        """Return the available HVAC modes (config ``hvac_modes``) as enums."""
        raw = self._config_value(key="hvac_modes") or self._state.get("hvac_modes") or ()
        modes = tuple(ClimateMode(str(m)) for m in raw if str(m) in _CLIMATE_MODE_VALUES)
        # aiohomematic guarantees at least HEAT so HA renders a usable
        # climate card even when the device reports nothing.
        return modes or (ClimateMode.HEAT,)

    @property
    def activity(self) -> str | None:
        """Return the current HVAC action; alias of :attr:`action`."""
        return self.action

    # Link-peer activity sources are a CCU-only mechanism (a thermostat
    # inferring "idle" from a linked actuator). The daemon reports the
    # action directly via ``activity``, so loom has no link peers.
    @property
    def _peer_level_dp(self) -> None:
        """Return the link-peer level data point (CCU-only; ``None`` on loom)."""
        return None

    @property
    def _peer_state_dp(self) -> None:
        """Return the link-peer state data point (CCU-only; ``None`` on loom)."""
        return None

    @property
    def profile(self) -> str:
        """Return the active profile; alias of :attr:`preset_mode`."""
        return self.preset_mode

    @property
    def profiles(self) -> tuple[ClimateProfile, ...]:
        """
        Return the available profiles (config ``preset_modes``) as enums.

        aiohomematic always lists :attr:`ClimateProfile.NONE` (it is the
        "no profile active" preset every thermostat supports), placed
        after the control-mode block (boost/comfort/eco/away) and before
        the week-program names. The daemon's list omits it, so it is
        inserted here.
        """
        raw = self._config_value(key="preset_modes") or self._state.get("available_profiles") or ()
        profiles = [ClimateProfile(str(p)) for p in raw if str(p) in _CLIMATE_PROFILE_VALUES]
        if ClimateProfile.NONE not in profiles:
            control_block = {
                ClimateProfile.AWAY,
                ClimateProfile.BOOST,
                ClimateProfile.COMFORT,
                ClimateProfile.ECO,
            }
            insert_at = 0
            while insert_at < len(profiles) and profiles[insert_at] in control_block:
                insert_at += 1
            profiles.insert(insert_at, ClimateProfile.NONE)
        return tuple(profiles)

    async def set_temperature(self, *, temperature: float) -> None:
        """Set the target temperature."""
        await self.invoke(operation="set_temperature", params={"temperature": float(temperature)})

    async def set_mode(self, *, mode: str) -> None:
        """Set the HVAC mode."""
        await self.invoke(operation="set_mode", params={"mode": str(mode)})

    async def set_profile(self, *, profile: str) -> None:
        """Set the active profile."""
        await self.invoke(operation="set_profile", params={"profile": str(profile)})

    async def enable_away_mode_by_duration(self, *, hours: int, away_temperature: float) -> None:
        """Enable away mode for a number of hours at the given temperature."""
        await self.invoke(
            operation="enable_away",
            params={"hours": hours, "temperature": away_temperature},
        )

    async def enable_away_mode_by_calendar(self, *, start: Any, end: Any, away_temperature: float) -> None:
        """Enable away mode between the given start and end at the given temperature."""
        await self.invoke(
            operation="enable_away",
            params={"start": start, "end": end, "temperature": away_temperature},
        )

    async def disable_away_mode(self) -> None:
        """Disable away mode."""
        await self.invoke(operation="disable_away")


class CustomDpIpThermostat(BaseCustomDpClimate):
    """HmIP thermostat."""


# ---- lock ----


class LockState:
    """Wire-side lock-state token constants."""

    LOCKED = "LOCKED"
    UNLOCKED = "UNLOCKED"
    OPEN = "OPEN"


class BaseCustomDpLock(_CustomEntitySurface):
    """Lock CDP."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Lock

    @property
    def data_point_name_postfix(self) -> str:
        """
        Return the data-point name postfix.

        Button locks carry their parameter name ("BUTTON_LOCK") so HA's
        entity-description registry matches the button-lock rule
        (entity_category=config, translation_key=button_lock) — exactly
        like aiohomematic's ``CustomDpButtonLock``.
        """
        name = self._summary.name.split("@", 1)[0]
        return name if name in ("BUTTON_LOCK", "GLOBAL_BUTTON_LOCK") else ""

    @property
    def _is_safety_relevant(self) -> bool:
        """Return whether this is a door lock; ``button`` marks a device's operating lock."""
        return not self.capabilities.button

    # ``is_valid`` stays "a state has been received" for an unknown lock:
    # ``homematicip_local`` then renders ``is_locked`` as it is, ``None``
    # included, while for an invalid lock it falls back to the restored state.

    @property
    def is_locked(self) -> bool | None:
        """Return whether the lock is locked, or ``None`` if the state is not known."""
        return _as_bool(value=self._state.get("is_locked"))

    @property
    def is_locking(self) -> bool | None:
        """Return whether the lock is currently locking, or ``None`` if that is not known."""
        return _as_bool(value=self._state.get("is_locking"))

    @property
    def is_unlocking(self) -> bool | None:
        """Return whether the lock is currently unlocking, or ``None`` if that is not known."""
        return _as_bool(value=self._state.get("is_unlocking"))

    @property
    def is_jammed(self) -> bool | None:
        """Return whether the lock is jammed, or ``None`` if that is not known."""
        return _as_bool(value=self._state.get("is_jammed"))

    async def lock(self) -> None:
        """Lock the device."""
        await self.invoke(operation="lock")

    async def unlock(self) -> None:
        """Unlock the device."""
        await self.invoke(operation="unlock")

    async def open(self) -> None:
        """Open (release) the lock latch."""
        await self.invoke(operation="open")


# ---- siren ----


class BaseCustomDpSiren(_CustomEntitySurface):
    """Siren CDP."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Siren

    @property
    def _is_safety_relevant(self) -> bool:
        """Return whether this is the siren of a smoke detector, whose state is the detector's alarm."""
        return self.kind == _KIND_SMOKE_SIREN

    @property
    def is_valid(self) -> bool:
        """Return whether the siren's state is known."""
        return self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the siren is on, or ``None`` if the ``state`` key is neither "on" nor "off"."""
        state = self._state.get("state")
        return _SIREN_STATES.get(state.lower()) if isinstance(state, str) else None

    @property
    def available_tones(self) -> Any:
        """Return the available tones (config ``available_tones``)."""
        return self._config_value(key="available_tones") or self._state.get("available_tones") or ()

    @property
    def available_lights(self) -> Any:
        """Return the available light patterns (config ``available_lights``)."""
        return self._config_value(key="available_lights") or self._state.get("available_lights") or ()

    async def turn_on(self, **params: Any) -> None:
        """Turn the siren on, passing through any tone/light/duration params."""
        await self.invoke(operation="turn_on", params=params or None)

    async def turn_off(self) -> None:
        """Turn the siren off."""
        await self.invoke(operation="turn_off")


class CustomDpSoundPlayer(BaseCustomDpSiren):
    """Sound-player variant of a siren."""

    @property
    def available_soundfiles(self) -> Any:
        """Return the available sound files from the ``available_soundfiles`` state key."""
        return self._state.get("available_soundfiles") or {}

    @property
    def current_soundfile(self) -> str | None:
        """Return the current sound file from the ``current_soundfile`` state key, or ``None``."""
        val = self._state.get("current_soundfile")
        return str(val) if val is not None else None

    async def play_sound(self, **params: Any) -> None:
        """
        Play a sound, with the ``play_sound`` service's fields renamed to the daemon's keys.

        ``soundfile`` is ``soundfile_index`` when it is a number and ``tone``
        (the label, verbatim) otherwise; ``on_time`` is ``duration``;
        ``repetitions`` is ``repetitions_index``, which counts the same way
        (``-1`` endless, ``0`` none, ``N`` repeats) up to the daemon's
        ceiling of 14 — a larger count, which the service offers up to 18,
        the daemon leaves unwritten; ``ramp_time`` is
        ``transition``, or ``ramp_time`` on a daemon without
        ``cdp.transition.v1``. ``volume`` and any other key pass unchanged.
        """
        ramp_key = "transition" if self._store.has_capability(capability=Capability.CDP_TRANSITION) else "ramp_time"
        wire: dict[str, Any] = {}
        for key, value in params.items():
            if key == "soundfile":
                is_index = isinstance(value, int) and not isinstance(value, bool)
                wire["soundfile_index" if is_index else "tone"] = value
            elif key == "ramp_time":
                wire[ramp_key] = value
            else:
                wire[_PLAY_SOUND_KEYS.get(key, key)] = value
        await self.invoke(operation="turn_on", params=wire or None)

    async def stop_sound(self) -> None:
        """Stop sound playback."""
        await self.invoke(operation="turn_off")


# ---- valve ----


class CustomDpIpIrrigationValve(_CustomEntitySurface):
    """Irrigation valve CDP."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.Valve

    @property
    def is_valid(self) -> bool:
        """Return whether the valve's state is known."""
        return self.is_open is not None

    @property
    def value(self) -> bool | None:
        """Return whether the valve is open, or ``None`` if the state is not known."""
        return self.is_open

    @property
    def is_open(self) -> bool | None:
        """Return whether the valve is open, or ``None`` if the state is not known."""
        return _as_bool(value=self._state.get("is_open"))

    @property
    def group_value(self) -> Any:
        """Return the group-channel aggregate; always ``None`` under the daemon model."""
        return None

    async def open(self, *, on_time: float | None = None, **_kwargs: Any) -> None:
        """
        Open the valve, bounded by an explicit or staged on-time.

        The duration goes as ``seconds``: the daemon reads a bare number under
        its ``duration`` alias as milliseconds.
        """
        if (seconds := self._consume_timer_on_time(on_time=on_time)) is not None:
            await self.invoke(operation="open", params={"seconds": seconds})
            return
        await self.invoke(operation="open")

    async def close(self, **_kwargs: Any) -> None:
        """Close the valve and drop a staged on-time."""
        self.reset_timer_on_time()
        await self.invoke(operation="close")


# ---- text display ----


def _repetitions_label(*, repeat: int) -> str:
    """Return the REPETITIONS label of a count: ``-1`` endless, ``0`` none, ``N`` repeats."""
    if repeat == -1:
        return "INFINITE_REPETITIONS"
    if repeat == 0:
        return "NO_REPETITION"
    return f"REPETITIONS_{repeat:03d}"


class CustomDpTextDisplay(_CustomEntitySurface):
    """Two-line text-display CDP."""

    _category: ClassVar[DataPointCategory] = DataPointCategory.TextDisplay

    # The daemon surfaces the selectable option lists in the CDP state as
    # ``[]string`` (omitted when empty); read them so the HA notify entity's
    # per-option ActionSelects populate.
    def _option_list(self, *, key: str) -> tuple[str, ...]:
        """Read a ``[]string`` option list from the CDP state (empty when omitted)."""
        return tuple(str(v) for v in (self._state.get(key) or ()))

    @property
    def available_icons(self) -> tuple[str, ...]:
        """Return the selectable icons."""
        return self._option_list(key="available_icons")

    @property
    def available_sounds(self) -> tuple[str, ...]:
        """Return the selectable sounds."""
        return self._option_list(key="available_sounds")

    @property
    def available_background_colors(self) -> tuple[str, ...]:
        """Return the selectable background colours."""
        return self._option_list(key="available_background_colors")

    @property
    def available_text_colors(self) -> tuple[str, ...]:
        """Return the selectable text colours."""
        return self._option_list(key="available_text_colors")

    @property
    def available_alignments(self) -> tuple[str, ...]:
        """Return the selectable alignments."""
        return self._option_list(key="available_alignments")

    @property
    def has_icons(self) -> bool:
        """Return whether the display offers selectable icons."""
        return bool(self.available_icons)

    @property
    def has_sounds(self) -> bool:
        """Return whether the display offers selectable sounds."""
        return bool(self.available_sounds)

    @property
    def burst_limit_warning(self) -> bool:
        """Return whether the display is in burst-limit warning (not surfaced yet)."""
        return False

    async def send_text(
        self,
        *,
        text: str,
        icon: str | None = None,
        background_color: str | None = None,
        text_color: str | None = None,
        alignment: str | None = None,
        display_id: int = 1,
        sound: str | None = None,
        repeat: int | None = None,
        interval: int | None = None,
    ) -> None:
        """
        Send text to one display line, mirroring aiohomematic's ``CustomDpTextDisplay.send_text``.

        Everything travels in one ``write``, a sound included. The daemon takes
        the repetitions as the device's REPETITIONS label and ``interval`` as
        the decimal string of an integer 1..15.
        """
        params: dict[str, Any] = {"id": int(display_id), "text": text}
        styling = {
            "icon": icon,
            "background_color": background_color,
            "text_color": text_color,
            "alignment": alignment,
        }
        params.update({key: value for key, value in styling.items() if value is not None})
        if sound is not None:
            params["sound"] = sound
            params["repetitions"] = _repetitions_label(repeat=1 if repeat is None else int(repeat))
            params["interval"] = str(1 if interval is None else int(interval))
        await self.invoke(operation="write", params=params)

    async def write(self, **params: Any) -> None:
        """Write text to the display, passing through line/content params."""
        await self.invoke(operation="write", params=params or None)

    async def clear(self) -> None:
        """Clear the display."""
        await self.invoke(operation="clear")


# ---- factory ----

_KIND_TO_CLASS: dict[str, type[_CustomEntitySurface]] = {
    "light": CustomDpDimmer,
    "light_color": CustomDpDimmer,
    "light_color_temp": CustomDpDimmer,
    "light_rgbw": CustomDpDimmer,
    "light_dali": CustomDpDimmer,
    "light_effect": CustomDpDimmer,
    "light_fixed_color": CustomDpIpFixedColorLight,
    "light_sound_led": CustomDpSoundPlayerLed,
    "cover": CustomDpCover,
    "cover_blind": CustomDpIpBlind,
    "cover_garage": CustomDpGarage,
    "climate_simple": BaseCustomDpClimate,
    "climate_rf": BaseCustomDpClimate,
    "climate_hmip": CustomDpIpThermostat,
    "lock": BaseCustomDpLock,
    "siren": BaseCustomDpSiren,
    _KIND_SMOKE_SIREN: BaseCustomDpSiren,
    "siren_sound": CustomDpSoundPlayer,
    "switch": CustomDpSwitch,
    "valve_irrigation": CustomDpIpIrrigationValve,
    "valve_modulating": CustomDpIpIrrigationValve,
    "text_display": CustomDpTextDisplay,
}

_CATEGORY_FALLBACK: dict[str, type[_CustomEntitySurface]] = {
    "light": CustomDpDimmer,
    "cover": CustomDpCover,
    "climate": BaseCustomDpClimate,
    "lock": BaseCustomDpLock,
    "siren": BaseCustomDpSiren,
    "switch": CustomDpSwitch,
    "valve": CustomDpIpIrrigationValve,
    "text_display": CustomDpTextDisplay,
}


def resolve_custom_class(*, kind: str | None, category: str | None) -> type[_CustomEntitySurface]:
    """Pick the ``CustomDp*`` class from the daemon's kind / category."""
    if kind and kind in _KIND_TO_CLASS:
        return _KIND_TO_CLASS[kind]
    return _CATEGORY_FALLBACK.get(category or "", CustomDpSwitch)


def make_custom_data_point(
    *,
    summary: Any,
    device_address: str,
    store: LoomStore,
    initial_state: dict[str, Any] | None = None,
) -> CustomDataPoint:
    """Store CDP factory: build the categorised ``CustomDp*`` instance."""
    cls = resolve_custom_class(kind=summary.kind, category=summary.category)
    return cls(
        summary=summary,
        device_address=device_address,
        store=store,
        initial_state=initial_state,
    )


__all__ = [
    # General
    "BaseCustomDpClimate",
    "BaseCustomDpLock",
    "BaseCustomDpSiren",
    "CustomDataPoint",
    "CustomDpBlind",
    "CustomDpCover",
    "CustomDpDimmer",
    "CustomDpGarage",
    "CustomDpIpBlind",
    "CustomDpIpFixedColorLight",
    "CustomDpIpIrrigationValve",
    "CustomDpIpThermostat",
    "CustomDpSoundPlayer",
    "CustomDpSoundPlayerLed",
    "CustomDpSwitch",
    "CustomDpTextDisplay",
    "DataPointCategory",
    "LockState",
    "canonical_unique_id",
    "custom_unique_id",
    "make_custom_data_point",
    "resolve_custom_class",
]
