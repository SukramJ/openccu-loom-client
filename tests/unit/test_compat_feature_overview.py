# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.
"""The loom twin of aiohomematic's FeatureOverview: daemon feature map + catalog → as_dict()."""

from __future__ import annotations

from typing import Any

from openccu_loom_client.compat.aiohomematic.central.feature_overview import build_feature_overview
from openccu_loom_client.wire.rest import FeatureCatalog, SystemCCUEntry

_CATALOG: dict[str, Any] = {
    "schema_version": 1,
    "paths": {"direct": {"name": {"en": "Direct"}}, "loom": {"name": {"en": "loom"}}},
    "variants": {
        "ccu": {"name": {"en": "CCU"}, "paths": ["direct", "loom"]},
        "openccu": {"name": {"en": "OpenCCU"}, "paths": ["direct", "loom"]},
        "openccu_lite": {"name": {"en": "openccu-lite"}, "paths": ["loom"]},
    },
    "features": [
        {
            "key": "hub.sysvars",
            "group": "hub",
            "origin": "loom",
            "delivery": "poll",
            "name": {"en": "System variables"},
            "support": {"ccu/loom": {"status": "supported"}, "openccu/loom": {"status": "supported"}},
        },
        {
            "key": "hub.sysvars.push",
            "group": "hub",
            "origin": "loom",
            "delivery": "push",
            "name": {"en": "Pushed system variables"},
            "support": {"ccu/loom": {"status": "supported"}},
        },
        {
            "key": "system.recovery_mode",
            "group": "system",
            "origin": "loom",
            "delivery": "on_demand",
            "name": {"en": "Recovery mode"},
            "support": {
                "ccu/loom": {"status": "unsupported"},
                "ccu/direct": {"status": "unsupported"},
                "openccu/loom": {"status": "supported"},
                "openccu_lite/loom": {"status": "conditional"},
            },
        },
        {
            "key": "system.backup.create",
            "group": "system",
            "origin": "loom",
            "delivery": "on_demand",
            "name": {"en": "Backup"},
            "support": {"ccu/loom": {"status": "supported"}, "openccu/loom": {"status": "supported"}},
        },
        {
            "key": "loom.only_catalog",
            "group": "loom",
            "origin": "catalog",
            "delivery": "push",
            "name": {"en": "Catalog only"},
            "support": {"ccu/loom": {"status": "supported"}},
        },
    ],
}

_ENTRY: dict[str, Any] = {
    "name": "home",
    "host": "ccu.local",
    "available": True,
    "is_ha_app": False,
    "configured_interfaces": [],
    "model": "CCU",
    "variant": "ccu",
    "readiness": {"phase": "ready", "ready": True, "interfaces_loaded": 1, "interfaces_total": 1},
    "features": {
        "hub.sysvars": {"available": True, "delivery": "hybrid", "poll_interval_s": 30},
        "hub.sysvars.push": {"available": False, "reason": "probe_failed"},
        "system.recovery_mode": {"available": False, "reason": "not_supported_by_system"},
        "system.backup.create": {
            "available": False,
            "reason": "missing_scope",
            "scope": "backup",
            "unlock": [{"kind": "scope", "value": "backup", "note": {"en": "backup scope"}}],
        },
        "daemon.newer_key": {"available": True},
    },
}


def _build(*, entry: dict[str, Any] | None = _ENTRY, catalog: dict[str, Any] | None = _CATALOG) -> dict[str, Any]:
    return build_feature_overview(
        entry=None if entry is None else SystemCCUEntry.model_validate(entry),
        catalog=None if catalog is None else FeatureCatalog.model_validate(catalog),
        ccu_type="CCU",
        is_ha_app=False,
        version="3.83.6",
        interfaces=("home:HmIP-RF", "home:BidCos-RF"),
    ).as_dict()


def _features(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {state["key"]: state for state in result["features"]}


class TestShape:
    def test_top_level_keys_match_aiohomematic(self) -> None:
        # aiohomematic FeatureOverview.as_dict() keys (central/feature_overview.py).
        assert set(_build()) == {
            "backend",
            "variant",
            "path",
            "ccu_type",
            "is_ha_app",
            "version",
            "interfaces",
            "polled_interfaces",
            "value_change_supported",
            "features",
            "catalog",
        }

    def test_identity_fields(self) -> None:
        result = _build()
        assert result["backend"] == "CCU"
        assert result["variant"] == "ccu"
        assert result["path"] == "loom"
        assert result["ccu_type"] == "CCU"
        assert result["interfaces"] == ["home:BidCos-RF", "home:HmIP-RF"]
        assert result["polled_interfaces"] == []

    def test_catalog_order_first_then_daemon_only_keys(self) -> None:
        keys = [state["key"] for state in _build()["features"]]
        assert keys == [
            "hub.sysvars",
            "hub.sysvars.push",
            "system.recovery_mode",
            "system.backup.create",
            "loom.only_catalog",
            "daemon.newer_key",
        ]

    def test_catalog_document_is_carried(self) -> None:
        catalog = _build()["catalog"]
        assert catalog["schema_version"] == 1
        assert [f["key"] for f in catalog["features"]][0] == "hub.sysvars"


class TestStates:
    def test_daemon_delivery_and_interval_win(self) -> None:
        state = _features(_build())["hub.sysvars"]
        assert state == {
            "key": "hub.sysvars",
            "available": True,
            "reason": None,
            "delivery": "hybrid",
            "unlock": [],
            "poll_interval_s": 30,
        }

    def test_catalog_delivery_when_daemon_has_none(self) -> None:
        state = _features(_build())["system.recovery_mode"]
        assert state["delivery"] == "on_demand"
        assert "poll_interval_s" not in state

    def test_missing_scope_names_only_own_requirement_with_note(self) -> None:
        state = _features(_build())["system.backup.create"]
        assert state["reason"] == "missing_scope"
        assert state["unlock"] == [{"kind": "scope", "value": "backup", "note": {"en": "backup scope"}}]

    def test_unsupported_names_other_variants_on_loom(self) -> None:
        state = _features(_build())["system.recovery_mode"]
        assert state["unlock"] == [
            {"kind": "variant", "value": "openccu"},
            {"kind": "variant", "value": "openccu_lite"},
        ]

    def test_catalog_only_key_falls_back_to_own_loom_cell(self) -> None:
        state = _features(_build())["loom.only_catalog"]
        assert state["available"] is True
        assert state["delivery"] == "push"

    def test_daemon_only_key_is_kept(self) -> None:
        assert _features(_build())["daemon.newer_key"]["available"] is True


class TestValueChange:
    def test_probe_failed_is_false(self) -> None:
        assert _build()["value_change_supported"] is False

    def test_available_is_true(self) -> None:
        entry = {**_ENTRY, "features": {**_ENTRY["features"], "hub.sysvars.push": {"available": True}}}
        assert _build(entry=entry)["value_change_supported"] is True

    def test_not_configured_is_none(self) -> None:
        entry = {
            **_ENTRY,
            "features": {**_ENTRY["features"], "hub.sysvars.push": {"available": False, "reason": "not_configured"}},
        }
        assert _build(entry=entry)["value_change_supported"] is None


class TestDegraded:
    def test_before_the_first_read_every_feature_is_not_ready(self) -> None:
        result = _build(entry=None)
        assert result["variant"] == "unknown"
        assert result["backend"] is None
        assert {state["reason"] for state in result["features"]} == {"not_ready"}

    def test_without_catalog_daemon_keys_sorted(self) -> None:
        result = _build(catalog=None)
        assert result["catalog"] is None
        keys = [state["key"] for state in result["features"]]
        assert keys == sorted(_ENTRY["features"])
        # No catalog, so no hints beyond the daemon's own.
        assert _features(result)["system.recovery_mode"]["unlock"] == []
