# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""A state the daemon does not know is ``None``, never "unlocked", "off", "closed" or "open"."""

from __future__ import annotations

from typing import Any

import pytest

from openccu_loom_client.wire.rest import CustomDataPointStateChangedPayload
from tests.unit.test_parity_round5 import _cdp_summary, _channel, _store_with_device

_UNKNOWN: tuple[Any, ...] = ("missing", None, "false", 0)


def _cdp(*, category: str, kind: str, state: dict[str, Any]) -> Any:
    store = _store_with_device(channels=[_channel(address="VCU1", number=1, name="D:1")])
    store.attach_custom_data_points(
        device_address="VCU1",
        cdps=[_cdp_summary(name="X", category=category, kind=kind, channel_no=1, state=state)],
    )
    return store.get_custom_data_point(address="VCU1", name="X")


def _state(*, key: str, value: Any) -> dict[str, Any]:
    # A second key keeps the state non-empty, as the daemon's is.
    return {"state_uncertain": True} | ({} if value == "missing" else {key: value})


class TestLock:
    @pytest.mark.parametrize("key", ["is_locked", "is_locking", "is_unlocking", "is_jammed"])
    @pytest.mark.parametrize("value", _UNKNOWN)
    def test_unknown(self, key: str, value: Any) -> None:
        assert getattr(_cdp(category="lock", kind="lock", state=_state(key=key, value=value)), key) is None

    @pytest.mark.parametrize("key", ["is_locked", "is_locking", "is_unlocking", "is_jammed"])
    @pytest.mark.parametrize("value", [True, False])
    def test_known(self, key: str, value: bool) -> None:
        assert getattr(_cdp(category="lock", kind="lock", state={key: value}), key) is value

    def test_an_unknown_lock_is_not_replaced_by_the_restored_state(self) -> None:
        """homematicip_local shows ``is_locked`` of a valid lock as it is, ``None`` included."""
        assert _cdp(category="lock", kind="lock", state={"is_locked": None}).is_valid is True


class TestSiren:
    @pytest.mark.parametrize("kind", ["siren", "siren_smoke", "siren_sound"])
    @pytest.mark.parametrize("value", [*_UNKNOWN, "unknown"])
    def test_unknown(self, kind: str, value: Any) -> None:
        siren = _cdp(category="siren", kind=kind, state=_state(key="state", value=value))
        assert siren.is_on is None
        assert siren.is_valid is False

    @pytest.mark.parametrize(("value", "expected"), [("on", True), ("off", False), ("ON", True)])
    def test_known(self, value: str, expected: bool) -> None:
        siren = _cdp(category="siren", kind="siren", state={"state": value})
        assert siren.is_on is expected
        assert siren.is_valid is True


class TestValve:
    @pytest.mark.parametrize("value", _UNKNOWN)
    def test_unknown(self, value: Any) -> None:
        valve = _cdp(category="valve", kind="valve_irrigation", state=_state(key="is_open", value=value))
        assert valve.is_open is None
        assert valve.value is None
        assert valve.is_valid is False

    @pytest.mark.parametrize("value", [True, False])
    def test_known(self, value: bool) -> None:
        valve = _cdp(category="valve", kind="valve_irrigation", state={"is_open": value})
        assert valve.is_open is value
        assert valve.value is value
        assert valve.is_valid is True


class TestSwitchLightAndCover:
    def test_switch(self) -> None:
        assert _cdp(category="switch", kind="switch", state={"is_on": None}).is_valid is False
        assert _cdp(category="switch", kind="switch", state={"is_on": False}).is_valid is True

    def test_light(self) -> None:
        light = _cdp(category="light", kind="light", state={"state": None})
        assert light.is_on is None
        assert light.is_valid is False
        assert _cdp(category="light", kind="light", state={"state": "OFF"}).is_on is False

    @pytest.mark.parametrize("kind", ["cover", "cover_garage"])
    def test_cover(self, kind: str) -> None:
        assert _cdp(category="cover", kind=kind, state={"state": None, "current_position": None}).is_closed is None
        assert _cdp(category="cover", kind=kind, state={"state": None, "current_position": 0}).is_closed is True
        assert _cdp(category="cover", kind=kind, state={"state": "open"}).is_closed is False


def test_a_push_may_carry_null() -> None:
    lock = _cdp(category="lock", kind="lock", state={"is_locked": True})
    payload = CustomDataPointStateChangedPayload.model_validate(
        {
            "central": "home",
            "device_address": "VCU1",
            "channel": 1,
            "name": "X",
            "unique_id": "loom_test_x",
            "state": {"lock_state": None, "is_locked": None},
        }
    )
    lock._store.apply_custom_data_point_state_changed(payload=payload)
    assert lock.is_locked is None
