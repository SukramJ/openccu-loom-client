# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Device-trigger event groups: read from the daemon, gated locally on usage."""

from __future__ import annotations

from types import SimpleNamespace

from aiohomematic.async_support import Looper
from aiohomematic.central.events import DataPointStateChangedEvent, EventBus as AioEventBus
import pytest

from openccu_loom_client.compat.aiohomematic.central.refresh import install_refresh_bridge
from openccu_loom_client.compat.aiohomematic.model.event_group import ChannelEventGroup, build_event_groups
from openccu_loom_client.events import EventBus
from openccu_loom_client.events.types import DeviceTriggerEvent
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.enums import DeviceTriggerEventType
from openccu_loom_client.wire.rest import WsEnvelopeKind
from openccu_loom_client.wire.ws import DeviceTriggerPayload


def _group(
    parameter: str = "PRESS_SHORT", unique_id: str = "loom_event_group_keypress_vcu1769958_1"
) -> ChannelEventGroup:
    channel = SimpleNamespace(address="VCU1769958:1", device=SimpleNamespace(name="Switch", available=True))
    return ChannelEventGroup(
        channel=channel,
        event_type=DeviceTriggerEventType.Keypress,
        events=(SimpleNamespace(parameter=parameter),),
        unique_id=unique_id,
    )


def _dp(parameter: str, usage: str | None) -> SimpleNamespace:
    return SimpleNamespace(parameter=parameter, emits_events=True, summary=SimpleNamespace(usage=usage))


def _declared(kind: str, parameters: list[str], unique_id: str) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, parameters=parameters, unique_id=unique_id)


def _channel(address: str, data_points: list[SimpleNamespace], declared: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(
        address=address,
        data_points=data_points,
        summary=SimpleNamespace(event_groups=declared),
    )


def test_unique_id_is_the_daemons_key_verbatim() -> None:
    """
    The key is served, not rebuilt.

    It used to be recomputed from the namespace, the flavour slug and the
    channel id — byte-identical to the daemon's answer, which is exactly why
    the duplication stayed invisible. A value that differs from the daemon's
    must now surface here rather than being silently reconstructed into
    agreement.
    """
    assert _group(unique_id="loom_event_group_keypress_deadbeef_9").unique_id == "loom_event_group_keypress_deadbeef_9"


def test_event_types_lowercased() -> None:
    assert _group(parameter="PRESS_LONG").event_types == ("press_long",)


def test_register_unregister() -> None:
    group = _group()
    assert group.is_registered is False
    group.register()
    assert group.is_registered is True
    group.unregister()
    assert group.is_registered is False


def test_groups_follow_the_daemons_declaration() -> None:
    """Flavour, membership and key all come from ChannelSummary.event_groups."""
    channel = _channel(
        "VCU100:2",
        [_dp("PRESS_SHORT", "event"), _dp("SEQUENCE_OK", "event")],
        [
            _declared("keypress", ["PRESS_SHORT"], "loom_event_group_keypress_vcu100_2"),
            _declared("impulse", ["SEQUENCE_OK"], "loom_event_group_impulse_vcu100_2"),
        ],
    )
    store = SimpleNamespace(devices=[SimpleNamespace(channels=[channel])])

    groups = sorted(build_event_groups(store=store, central_id=""), key=lambda g: g.unique_id)
    assert [g.unique_id for g in groups] == [
        "loom_event_group_impulse_vcu100_2",
        "loom_event_group_keypress_vcu100_2",
    ]
    assert [g.translation_key for g in groups] == ["impulse", "keypress"]


def test_unknown_flavour_is_skipped_not_guessed() -> None:
    """
    A kind this client does not model yet spawns nothing.

    Inventing a DeviceTriggerEventType for it would create an entity Home
    Assistant has no translation for; skipping keeps the daemon free to add a
    flavour before the client models it.
    """
    channel = _channel(
        "VCU100:3",
        [_dp("SOMETHING_NEW", "event")],
        [_declared("something_new", ["SOMETHING_NEW"], "loom_event_group_something_new_vcu100_3")],
    )
    store = SimpleNamespace(devices=[SimpleNamespace(channels=[channel])])
    assert build_event_groups(store=store, central_id="") == ()


def test_build_event_groups_skips_suppressed_usage() -> None:
    """
    no_create/ignored DPs never feed a group (HmIP-PS click suppression).

    This gate stays local on purpose: the daemon groups every event source a
    channel has, while the reference stack never spawns an event for a
    suppressed parameter. It is a consumer-side visibility rule, not a fact
    about the device — so a group whose members are all suppressed does not
    materialise even though the daemon declares it.
    """
    suppressed = _channel(
        "VCU100:1",
        [_dp("PRESS_SHORT", "no_create"), _dp("PRESS_LONG", "ignored")],
        [_declared("keypress", ["PRESS_SHORT", "PRESS_LONG"], "loom_event_group_keypress_vcu100_1")],
    )
    live = _channel(
        "VCU100:2",
        [_dp("PRESS_SHORT", "event"), _dp("PRESS_LONG", None)],
        [_declared("keypress", ["PRESS_SHORT", "PRESS_LONG"], "loom_event_group_keypress_vcu100_2")],
    )
    store = SimpleNamespace(devices=[SimpleNamespace(channels=[suppressed, live])])

    groups = build_event_groups(store=store, central_id="")
    assert [g.channel.address for g in groups] == ["VCU100:2"]
    assert set(groups[0].event_types) == {"press_long", "press_short"}


def test_internal_press_parameters_belong_to_the_keypress_group() -> None:
    """
    A key with a live press parameter reports all of its press parameters.

    The CCU flags PRESS_CONT and PRESS_LONG_RELEASE of an HM-PB-6-WM55 as
    internal and the daemon marks them ``ignored``, yet it sends their
    triggers. Left out of ``event_types``, such a trigger makes Home Assistant
    raise ``Invalid event type press_long_release``.
    """
    channel = _channel(
        "VCU100:1",
        [
            _dp("PRESS_SHORT", "data_point"),
            _dp("PRESS_LONG", "data_point"),
            _dp("PRESS_CONT", "ignored"),
            _dp("PRESS_LONG_RELEASE", "ignored"),
        ],
        [
            _declared(
                "keypress",
                ["PRESS_CONT", "PRESS_LONG", "PRESS_LONG_RELEASE", "PRESS_SHORT"],
                "loom_event_group_keypress_vcu100_1",
            )
        ],
    )
    store = SimpleNamespace(devices=[SimpleNamespace(channels=[channel])])

    (group,) = build_event_groups(store=store, central_id="")
    assert set(group.event_types) == {"press_cont", "press_long", "press_long_release", "press_short"}


def test_suppressed_error_parameter_stays_out_of_its_group() -> None:
    """Only the press parameters of a key belong together; an error parameter is judged on its own."""
    channel = _channel(
        "VCU100:1",
        [_dp("ERROR_JAMMED", "event"), _dp("ERROR", "ignored")],
        [_declared("device_error", ["ERROR", "ERROR_JAMMED"], "loom_event_group_device_error_vcu100_1")],
    )
    store = SimpleNamespace(devices=[SimpleNamespace(channels=[channel])])

    (group,) = build_event_groups(store=store, central_id="")
    assert group.event_types == ("error_jammed",)


@pytest.mark.parametrize(("parameter", "fires"), [("PRESS_LONG", True), ("PRESS_LONG_RELEASE", False)])
async def test_only_a_member_trigger_reaches_the_event_entity(parameter: str, fires: bool) -> None:
    """Home Assistant refuses an event type the entity did not declare, so such a trigger is not recorded."""
    looper = Looper()
    ha_bus = AioEventBus(task_scheduler=looper)
    seen: list[str] = []
    ha_bus.create_subscription_group(name="entity").subscribe(
        event_type=DataPointStateChangedEvent,
        event_key=None,
        handler=lambda *, event: seen.append(event.unique_id),
    )
    group = _group(parameter="PRESS_LONG")
    bus = EventBus()
    install_refresh_bridge(
        group=bus.create_subscription_group(name="t"),
        store=LoomStore(),
        ha_bus=ha_bus,
        central_name="home",
        event_group_resolver=lambda **_kwargs: group,
    )
    await bus.publish(
        event=DeviceTriggerEvent(
            seq=1,
            kind=WsEnvelopeKind.change,
            ts="2026-12-30T08:00:00Z",
            payload=DeviceTriggerPayload.model_validate(
                {
                    "central": "home",
                    "interface_id": "home:BidCos-RF",
                    "device_address": "VCU1769958",
                    "channel": 1,
                    "event_type": "keypress",
                    "parameter": parameter,
                    "value": True,
                    "unique_id": "loom_test",
                }
            ),
        )
    )
    await looper.block_till_done()
    assert (group.last_triggered_event is not None) is fires
    assert seen == ([group.unique_id] if fires else [])
