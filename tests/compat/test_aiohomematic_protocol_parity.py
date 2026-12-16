# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Check compat data-point twins against aiohomematic's protocols.

Cross-package validation: do the compat shim's data-point classes
structurally satisfy ``aiohomematic``'s ``@runtime_checkable``
data-point protocols?

The Home Assistant component ``homematicip_local`` (and
``aiohomematic-config``) dispatch on ``isinstance(dp, SomeProtocol)``
where the protocols come from the real ``aiohomematic`` package. On the
openccu-loom backend the data points handed to the platforms are the
compat shim's ``Dp*`` / ``CustomDp*`` / ``Sysvar*`` / ``Program*``
twins. For protocol-based dispatch to work, those twins must
*structurally* expose every member each protocol declares.

This test constructs one instance of each compat class and checks it
against the corresponding aiohomematic protocol. It needs ``aiohomematic``
installed (a dev/test dependency, but not a core runtime dependency of
this package), so it skips cleanly when absent. The default dev setup
covers it::

    pip install -e '.[dev]'
    pytest tests/compat

The twins satisfy the protocols via the shared ``_protocol_surface``
mixins (``_GenericProtocolSurface`` / ``_CustomProtocolSurface`` /
``_SysvarProtocolSurface`` / ``_ProgramProtocolSurface``). If a protocol
member is dropped from a twin, the corresponding case fails with a
message listing the missing members. (Daemon-sourced *values* — accurate
per-parameter ``data_point_type``, rooms, translations — are a separate
Strategy-B refinement; this test guards structural satisfaction only.)
"""

from __future__ import annotations

from typing import Any

import pytest

from openccu_loom_client.compat.aiohomematic.model.week_profile import ClimateWeekProfileDp, WeekProfileDp

aiohomematic = pytest.importorskip("aiohomematic")

from aiohomematic.interfaces.custom import (
    CoverDataPointProtocol,
    GarageDataPointProtocol,
    SoundPlayerDataPointProtocol,
    TiltCoverDataPointProtocol,
)
from aiohomematic.interfaces.model import (
    CallbackDataPointProtocol,
    ClimateWeekProfileDataPointProtocol,
    CustomDataPointProtocol,
    DeviceProtocol,
    GenericDataPointProtocol,
    GenericProgramDataPointProtocol,
    GenericSysvarDataPointProtocol,
)

from openccu_loom_client.compat.aiohomematic.model import custom as _custom, generic as _generic, hub as _hub
from openccu_loom_client.model.device import Device
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.enums import DataPointCategory
from openccu_loom_client.wire.rest import CustomDPSummary, DataPointSummary, Operations, ProgramSummary, SysvarSummary

_DEVICE = "VCU0000001"
_OPS = Operations(read=True, write=True, event=True)


def _store() -> LoomStore:
    return LoomStore()


def _generic_instance(class_name: str) -> Any:
    summary = DataPointSummary(
        parameter="STATE", observed=True, operations=_OPS, type="BOOL", value=True, unique_id="loom_test_state"
    )
    cls = getattr(_generic, class_name)
    return cls(summary=summary, device_address=_DEVICE, channel_number=1, store=_store())


def _custom_instance(class_name: str) -> Any:
    summary = CustomDPSummary(
        name="cdp",
        category=DataPointCategory.Switch,
        channel_no=1,
        supported_operations=["set"],
        unique_id="loom_test_cdp",
    )
    cls = getattr(_custom, class_name)
    return cls(summary=summary, device_address=_DEVICE, store=_store())


def _sysvar_instance(class_name: str) -> Any:
    summary = SysvarSummary(name="sv", value_type="BOOL", observed=True, value=True, unique_id="loom_test_sv")
    cls = getattr(_hub, class_name)
    return cls(summary=summary, store=_store())


def _program_instance(class_name: str) -> Any:
    summary = ProgramSummary(id="1000", name="prog", unique_id="loom_test_prog")
    cls = getattr(_hub, class_name)
    return cls(summary=summary, store=_store())


# (compat class name, instance builder, aiohomematic protocol the platforms check against)
_CASES: list[tuple[str, Any, Any]] = [
    *(
        (n, _generic_instance, GenericDataPointProtocol)
        for n in (
            "DpSwitch",
            "DpBinarySensor",
            "DpSensor",
            "DpSelect",
            "DpText",
            "DpAction",
            "DpButton",
            "DpActionSelect",
        )
    ),
    *(
        (n, _custom_instance, CustomDataPointProtocol)
        for n in (
            "CustomDpSwitch",
            "CustomDpDimmer",
            "CustomDpCover",
            "CustomDpBlind",
            "CustomDpIpBlind",
            "CustomDpGarage",
            "CustomDpIpThermostat",
            "CustomDpSoundPlayer",
            "CustomDpSoundPlayerLed",
            "CustomDpIpIrrigationValve",
            "CustomDpTextDisplay",
            "CustomDpIpFixedColorLight",
        )
    ),
    *(
        (n, _sysvar_instance, GenericSysvarDataPointProtocol)
        for n in (
            "SysvarDpSwitch",
            "SysvarDpBinarySensor",
            "SysvarDpNumber",
            "SysvarDpSensor",
            "SysvarDpText",
            "SysvarDpSelect",
        )
    ),
    *((n, _program_instance, GenericProgramDataPointProtocol) for n in ("ProgramDpButton", "ProgramDpSwitch")),
    # `CallbackDataPointProtocol` is checked four times in the integration, on
    # data points of both kinds, and was not covered here. It is the
    # subscription surface — a twin that failed it would take its entity's
    # state updates with it.
    *(
        (n, _generic_instance, CallbackDataPointProtocol)
        for n in ("DpSwitch", "DpBinarySensor", "DpSensor", "DpSelect")
    ),
    *(
        (n, _custom_instance, CallbackDataPointProtocol)
        for n in ("CustomDpSwitch", "CustomDpDimmer", "CustomDpCover", "CustomDpIpThermostat")
    ),
]


def _protocol_attrs(protocol: Any) -> frozenset[str]:
    attrs = getattr(protocol, "__protocol_attrs__", None)
    if attrs is None:
        from typing import _get_protocol_attrs  # type: ignore[attr-defined]

        attrs = _get_protocol_attrs(protocol)
    return frozenset(attrs)


def _missing_members(instance: Any, protocol: Any) -> list[str]:
    missing: list[str] = []
    for attr in sorted(_protocol_attrs(protocol)):
        try:
            present = hasattr(instance, attr)
        except Exception as exc:  # a raising getter counts as "not satisfied"
            missing.append(f"{attr} (raises {type(exc).__name__})")
            continue
        if not present:
            missing.append(attr)
    return missing


@pytest.mark.parametrize(
    ("class_name", "builder", "protocol"),
    _CASES,
    ids=[f"{name}->{proto.__name__}" for name, _, proto in _CASES],
)
def test_compat_dp_satisfies_aiohomematic_protocol(class_name: str, builder: Any, protocol: Any) -> None:
    instance = builder(class_name)
    assert isinstance(instance, protocol), (
        f"{class_name} does not satisfy {protocol.__name__}; missing members: {_missing_members(instance, protocol)}"
    )


# --- drift guard: the upstream protocol surface itself ---

# Snapshot of every ``@runtime_checkable`` protocol exported by
# ``aiohomematic.interfaces.model`` at the pinned aiohomematic version.
# HA dispatches on these via ``isinstance``. The cases above structurally
# verify the four the loom twins must satisfy; the remaining protocols
# describe aiohomematic's own central/device/channel objects, which the
# loom backend does not hand to the platforms. If aiohomematic ADDS or
# REMOVES a model protocol, this test fails so a human decides whether a
# compat twin (and a parity case above) needs to follow — turning silent,
# runtime-only HA breakage into a loud CI failure. Bump the aiohomematic
# version bound (pyproject) and this snapshot together.
_KNOWN_AIOHM_MODEL_PROTOCOLS: frozenset[str] = frozenset(
    {
        "BaseDataPointProtocol",
        "BaseParameterDataPointProtocol",
        "CalculatedDataPointProtocol",
        "CallbackDataPointProtocol",
        "ChannelEventGroupProtocol",
        "ChannelProtocol",
        "ClimateWeekProfileDataPointProtocol",
        "CombinedDataPointProtocol",
        "CustomDataPointProtocol",
        "DeviceChannelAccessProtocol",
        "DeviceDescriptionProviderProtocol",
        "DeviceDetailsProviderProtocol",
        "DeviceIdentityProtocol",
        "DeviceProtocol",
        "DeviceRemovalInfoProtocol",
        "GenericDataPointProtocol",
        "GenericEventProtocol",
        "GenericHubDataPointProtocol",
        "GenericInstallModeDataPointProtocol",
        "GenericProgramDataPointProtocol",
        "GenericSysvarDataPointProtocol",
        "HubBinarySensorDataPointProtocol",
        "HubProtocol",
        "HubSensorDataPointProtocol",
        "ParameterVisibilityProviderProtocol",
        "ParamsetDescriptionProviderProtocol",
        "ScheduleChannelSwitchProtocol",
        "TaskSchedulerProtocol",
        "WeekProfileDataPointProtocol",
        "WeekProfileProtocol",
    }
)


def _runtime_checkable_model_protocols() -> frozenset[str]:
    from aiohomematic.interfaces import model

    names: set[str] = set()
    for name in dir(model):
        obj = getattr(model, name)
        if (
            isinstance(obj, type)
            and getattr(obj, "_is_protocol", False)
            and getattr(obj, "_is_runtime_protocol", False)
        ):
            names.add(name)
    return frozenset(names)


def test_aiohomematic_model_protocol_surface_has_not_drifted() -> None:
    current = _runtime_checkable_model_protocols()
    added = current - _KNOWN_AIOHM_MODEL_PROTOCOLS
    removed = _KNOWN_AIOHM_MODEL_PROTOCOLS - current
    assert not (added or removed), (
        "aiohomematic.interfaces.model runtime_checkable protocols drifted — review whether the "
        "compat twins / parity cases need to follow, then update the snapshot.\n"
        f"  added (new upstream protocols): {sorted(added)}\n"
        f"  removed (gone upstream): {sorted(removed)}"
    )


def test_climate_week_profile_twin_satisfies_its_protocol() -> None:
    """
    The climate twin must satisfy the protocol the integration gates on.

    `homematicip_local` reads `device.climate_week_profile_data_point` for the
    climate entity and dispatches the week-profile sensor and the schedule
    services on `ClimateWeekProfileDataPointProtocol` (`climate.py:141`,
    `sensor.py:328`). A twin that failed it would leave the climate entity
    without its week-profile surface, silently.

    Two classes serve that attribute and only one is supposed to match:
    `central/adapter.py` hands out `ClimateWeekProfileDp` for a climate
    schedule and the plain `WeekProfileDp` for a simple one, mirroring the
    reference's own split. This pins that split rather than assuming it —
    measuring the base class against the climate protocol and concluding
    something is broken is a mistake that has already been made once.
    """
    climate_missing = sorted(
        name for name in _protocol_attrs(ClimateWeekProfileDataPointProtocol) if not hasattr(ClimateWeekProfileDp, name)
    )
    assert climate_missing == [], (
        f"ClimateWeekProfileDp misses {climate_missing} — homematicip_local would drop the week-profile "
        "surface for every climate device on this backend, without an error"
    )
    base_missing = sorted(
        name for name in _protocol_attrs(ClimateWeekProfileDataPointProtocol) if not hasattr(WeekProfileDp, name)
    )
    assert base_missing, (
        "WeekProfileDp now satisfies the climate protocol too, so the isinstance split the adapter and the "
        "integration rely on no longer discriminates. Either that is intended and both sides need a new "
        "discriminator, or a climate-only member leaked onto the base class."
    )


# Week-profile members of aiohomematic's `DeviceProtocol` the loom `Device`
# does not carry. Three return aiohomematic's `WeekProfile` objects, the
# reference's internal schedule model, which this backend has no twin for: the
# daemon owns the schedule. Two are the reference model wiring itself up — a
# custom data point initialising the profile (`model/custom/data_point.py`) and
# the data-point factory registering its result
# (`model/week_profile_data_point.py`); the compat adapter does that job here.
# None of the five is read by homematicip_local or aiohomematic-config
# (`schedule_facade.py`); both go through the data points.
_DEVICE_WEEK_PROFILE_EXEMPT: dict[str, str] = {
    "climate_week_profile": "aiohomematic WeekProfile object; consumers read climate_week_profile_data_point",
    "has_week_profile": "reference model flag; no consumer reads it",
    "init_week_profile": "reference model wiring; the compat adapter spawns the schedules",
    "set_week_profile_data_point": "reference model wiring; the compat adapter registers on the store",
    "week_profile": "aiohomematic WeekProfile object; consumers read week_profile_data_point",
    "week_profiles": "aiohomematic WeekProfile objects; consumers read week_profile_data_points",
}


def test_device_carries_the_week_profile_data_points_of_the_reference() -> None:
    """
    The loom `Device` must expose every week-profile data point the reference device does.

    homematicip_local 2.12.4 reads `device.climate_week_profile_data_point` in
    the climate entity and `device.week_profile_data_points` in the
    week-profile sensor. A `Device` without them raised `AttributeError` in the
    platform setup and no climate entity was created on this backend at all.
    Nothing caught it: the protocol checks here covered data-point twins only,
    never the device they hang off. The member set is read from
    `DeviceProtocol` itself, so the next week-profile member upstream adds
    fails here instead of in a user's log.
    """
    members = sorted(name for name in _protocol_attrs(DeviceProtocol) if "week_profile" in name)
    stale = sorted(set(_DEVICE_WEEK_PROFILE_EXEMPT) - set(members))
    assert stale == [], f"exemptions name members DeviceProtocol no longer has: {stale}"
    missing = sorted(name for name in members if name not in _DEVICE_WEEK_PROFILE_EXEMPT and not hasattr(Device, name))
    assert missing == [], (
        f"loom Device misses {missing} of aiohomematic's DeviceProtocol — a consumer reading them raises "
        "AttributeError on this backend"
    )


# --- the category protocols: aiohomematic.interfaces.custom ---
#
# A second protocol module, and the one `homematicip_local` began dispatching
# on in its 2026-08-29 release (`cover.py:9`, `siren.py:9`). The guards above
# cover `aiohomematic.interfaces.model` only, so until this section existed
# nothing in either repository asserted that the loom twins satisfy the
# protocols HA now decides platform behaviour with — the dispatch moved and its
# guard did not.

# The ordered chain `homematicip_local/cover.py:61-87` runs. Order is the whole
# point: a data point lands in the branch of the FIRST protocol it satisfies,
# so a twin that also satisfies an earlier one silently takes the wrong branch.
# That is not hypothetical — it is how every loom garage door ended up in the
# cover branch while `CustomDpGarage` still subclassed `CustomDpCover`.
_COVER_DISPATCH_CHAIN: tuple[tuple[str, Any], ...] = (
    ("garage", GarageDataPointProtocol),
    ("tilt", TiltCoverDataPointProtocol),
    ("cover", CoverDataPointProtocol),
)

# Measured, not assumed: `CustomDpGarage` satisfies garage *and* cover but not
# tilt, the blinds satisfy tilt and cover but not garage, and `CustomDpCover`
# satisfies cover alone. Each therefore lands where HA means it to — and this
# table fails the moment one of them starts satisfying something earlier.
_COVER_EXPECTED_BRANCH: dict[str, str] = {
    "CustomDpCover": "cover",
    "CustomDpBlind": "tilt",
    "CustomDpIpBlind": "tilt",
    "CustomDpGarage": "garage",
}


@pytest.mark.parametrize(("class_name", "expected"), sorted(_COVER_EXPECTED_BRANCH.items()))
def test_cover_twin_lands_in_the_branch_ha_dispatches_it_to(class_name: str, expected: str) -> None:
    """Replay HA's ordered chain, rather than assert membership one protocol at a time."""
    instance = _custom_instance(class_name)
    landed = next((branch for branch, protocol in _COVER_DISPATCH_CHAIN if isinstance(instance, protocol)), None)
    assert landed == expected, (
        f"{class_name} lands in the {landed!r} branch of homematicip_local's cover dispatch, "
        f"expected {expected!r}. The chain is ordered (garage, tilt, cover) and takes the first match, "
        "so satisfying an earlier protocol than intended silently rehomes every entity of this class."
    )


# `siren.py` does not chain — it gates sound-player behaviour on one protocol
# (`:99`, `:136`, `:160`). Both directions matter: the sound player must satisfy
# it or its soundfile attributes and play/stop services go missing, and a plain
# siren must not, or it advertises services it cannot serve.
@pytest.mark.parametrize(
    ("class_name", "is_sound_player"),
    [("CustomDpSoundPlayer", True), ("BaseCustomDpSiren", False)],
)
def test_sound_player_gate_admits_exactly_the_sound_players(class_name: str, is_sound_player: bool) -> None:
    instance = _custom_instance(class_name)
    assert isinstance(instance, SoundPlayerDataPointProtocol) is is_sound_player, (
        f"{class_name} {'does not satisfy' if is_sound_player else 'unexpectedly satisfies'} "
        "SoundPlayerDataPointProtocol; homematicip_local gates play_sound / stop_sound and the "
        f"soundfile attributes on it. Missing members: {_missing_members(instance, SoundPlayerDataPointProtocol)}"
    )


# Same contract as the model snapshot above, for the second module. A protocol
# appearing here is a category HA may start dispatching on; one disappearing is
# a dispatch site that silently stops matching. Bump with the aiohomematic pin.
_KNOWN_AIOHM_CUSTOM_PROTOCOLS: frozenset[str] = frozenset(
    {
        "ClimateDataPointProtocol",
        "CoverDataPointProtocol",
        "CustomDataPointProtocol",
        "GarageDataPointProtocol",
        "LightDataPointProtocol",
        "LockDataPointProtocol",
        "SirenDataPointProtocol",
        "SoundPlayerDataPointProtocol",
        "TiltCoverDataPointProtocol",
    }
)


def _runtime_checkable_custom_protocols() -> frozenset[str]:
    from aiohomematic.interfaces import custom

    names: set[str] = set()
    for name in dir(custom):
        obj = getattr(custom, name)
        if (
            isinstance(obj, type)
            and getattr(obj, "_is_protocol", False)
            and getattr(obj, "_is_runtime_protocol", False)
        ):
            names.add(name)
    return frozenset(names)


def test_aiohomematic_custom_protocol_surface_has_not_drifted() -> None:
    current = _runtime_checkable_custom_protocols()
    added = current - _KNOWN_AIOHM_CUSTOM_PROTOCOLS
    removed = _KNOWN_AIOHM_CUSTOM_PROTOCOLS - current
    assert not (added or removed), (
        "aiohomematic.interfaces.custom runtime_checkable protocols drifted — homematicip_local "
        "dispatches platform behaviour on these, so decide whether a compat twin and a dispatch "
        "case above need to follow, then update the snapshot.\n"
        f"  added (new upstream protocols): {sorted(added)}\n"
        f"  removed (gone upstream): {sorted(removed)}"
    )


# --- call shape: sync vs. coroutine ---
#
# The protocol checks above prove a member *exists*; they cannot tell a
# coroutine from a plain method, and that difference is invisible until the
# integration calls it. `homematicip_local` calls `set_timer_on_time` without
# `await` (`switch.py`, `light.py`, `valve.py`); on the twins it was a
# coroutine, so the call created it and dropped it unrun and every
# `*_set_on_time` service did nothing. Here every public method a twin shares
# with its aiohomematic class must have the same call shape.
#
# The class pairing is the integration's own rule: `backend_types.py` pairs
# each aiohomematic class with the twin of the same name in the matching
# compat module (`_pair(CustomDpSwitch, "CustomDpSwitch", _c)`).
_CALL_SHAPE_MODULE_PAIRS: tuple[tuple[str, str], ...] = (
    ("aiohomematic.model.custom", "openccu_loom_client.compat.aiohomematic.model.custom"),
    ("aiohomematic.model.event", "openccu_loom_client.compat.aiohomematic.model.event"),
    ("aiohomematic.model.generic", "openccu_loom_client.compat.aiohomematic.model.generic"),
    ("aiohomematic.model.hub", "openccu_loom_client.compat.aiohomematic.model.hub"),
)

# Known divergences, by member name. None of these names is called on a data
# point by `homematicip_local` or `aiohomematic-config` (grep of both trees for
# `.<name>(` at the pinned versions). A name leaves this set when its twins are
# aligned; the test fails while a listed name no longer diverges, so the set
# cannot outlive its reason. A new divergence is not added here without
# checking the consumers first.
_KNOWN_CALL_SHAPE_DIVERGENCES: frozenset[str] = frozenset(
    {
        "finalize_init",
        "on_config_changed",
        "publish_data_point_updated_event",
        "publish_device_removed_event",
        "write_unconfirmed_value",
        "write_value",
    }
)


def _call_shape_divergences() -> dict[str, list[str]]:
    import importlib
    import inspect

    found: dict[str, list[str]] = {}
    for aio_name, loom_name in _CALL_SHAPE_MODULE_PAIRS:
        aio_mod = importlib.import_module(aio_name)
        loom_mod = importlib.import_module(loom_name)
        for cls_name in sorted(set(dir(aio_mod)) & set(dir(loom_mod))):
            aio_cls, loom_cls = getattr(aio_mod, cls_name), getattr(loom_mod, cls_name)
            if not (inspect.isclass(aio_cls) and inspect.isclass(loom_cls)):
                continue
            for member in sorted(set(dir(aio_cls)) & set(dir(loom_cls))):
                if member.startswith("_"):
                    continue
                if isinstance(inspect.getattr_static(aio_cls, member, None), property) or isinstance(
                    inspect.getattr_static(loom_cls, member, None), property
                ):
                    continue
                aio_fn, loom_fn = getattr(aio_cls, member), getattr(loom_cls, member)
                if not (callable(aio_fn) and callable(loom_fn)):
                    continue
                aio_async = inspect.iscoroutinefunction(aio_fn)
                if aio_async != inspect.iscoroutinefunction(loom_fn):
                    shape = "async" if aio_async else "sync"
                    found.setdefault(member, []).append(f"{cls_name} (aiohomematic: {shape})")
    return found


def test_twin_methods_have_the_reference_call_shape() -> None:
    found = _call_shape_divergences()
    new = {name: where for name, where in found.items() if name not in _KNOWN_CALL_SHAPE_DIVERGENCES}
    assert not new, (
        "compat twins differ from aiohomematic in sync/async call shape. A caller that does not await a "
        "coroutine drops it unrun; one that awaits a plain method gets a TypeError. Align the twin:\n"
        + "\n".join(f"  {name}: {', '.join(where)}" for name, where in sorted(new.items()))
    )
    stale = sorted(_KNOWN_CALL_SHAPE_DIVERGENCES - found.keys())
    assert not stale, f"no longer divergent, drop from _KNOWN_CALL_SHAPE_DIVERGENCES: {stale}"


# --- feature overview: the central surface homematicip_local reads on both backends ---


def test_adapter_satisfies_feature_overview_provider_protocol() -> None:
    """
    The compat central offers `feature_overview` like aiohomematic's central does.

    homematicip_local reads `central.feature_overview.as_dict()` for its diagnostics and
    the feature panel without asking which backend is connected.
    """
    from aiohomematic.interfaces.central import FeatureOverviewProviderProtocol

    from openccu_loom_client.compat.aiohomematic.central.adapter import LoomCentralAdapter

    missing = sorted(
        name for name in _protocol_attrs(FeatureOverviewProviderProtocol) if not hasattr(LoomCentralAdapter, name)
    )
    assert missing == [], f"LoomCentralAdapter misses {missing} of FeatureOverviewProviderProtocol"


@pytest.mark.parametrize("class_name", ["FeatureUnlock", "FeatureState", "FeatureOverview"])
def test_feature_overview_twin_has_the_reference_fields(class_name: str) -> None:
    """
    The twin dataclasses carry the reference's fields, so `as_dict()` yields the same shape.

    The values differ in type only (plain strings instead of aiohomematic's StrEnums), which
    `as_dict()` flattens to the same JSON on both sides.
    """
    from dataclasses import fields

    from aiohomematic.central import feature_overview as reference

    from openccu_loom_client.compat.aiohomematic.central import feature_overview as twin

    reference_fields = [f.name for f in fields(getattr(reference, class_name))]
    twin_fields = [f.name for f in fields(getattr(twin, class_name))]
    assert twin_fields == reference_fields
