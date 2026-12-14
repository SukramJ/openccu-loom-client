# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""A system variable's change time follows the daemon, catalogue and push alike."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from openccu_loom_client.compat.aiohomematic.model.hub import make_program_data_points, make_sysvar_data_point
from openccu_loom_client.store import LoomStore
from openccu_loom_client.wire.rest import SysvarSummary
from openccu_loom_client.wire.ws import SysvarChangedPayload

_CATALOGUE_CHANGED = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
_CATALOGUE_SEEN = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
_PUSH_CHANGED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def _store(**times: Any) -> LoomStore:
    store = LoomStore()
    store.set_hub_data_point_factories(
        program_factory=make_program_data_points,
        sysvar_factory=make_sysvar_data_point,
    )
    store._upsert_sysvar(
        summary=SysvarSummary.model_validate(
            {
                "name": "Testvar",
                "value": 1.0,
                "value_type": "FLOAT",
                "observed": True,
                "unique_id": "loom_sysvar_testvar",
                "central": "home",
                **times,
            }
        )
    )
    return store


def _push(store: LoomStore, **extra: Any) -> None:
    store.apply_sysvar_changed(
        payload=SysvarChangedPayload.model_validate(
            {"central": "home", "name": "Testvar", "value": 42.0, "unique_id": "loom_sysvar_testvar", **extra}
        )
    )


class TestSysvarChangeTime:
    """``Sysvar.last_changed_at`` / ``last_seen_at`` and the compat pair."""

    def test_catalogue_times_are_exposed(self) -> None:
        store = _store(last_changed_at=_CATALOGUE_CHANGED, last_seen_at=_CATALOGUE_SEEN)
        sysvar = store.get_sysvar(name="Testvar")
        assert sysvar is not None
        assert sysvar.last_changed_at == _CATALOGUE_CHANGED
        assert sysvar.last_seen_at == _CATALOGUE_SEEN
        # aiohomematic's hub pair: modified_at = change, refreshed_at = read.
        assert sysvar.modified_at == _CATALOGUE_CHANGED  # type: ignore[attr-defined]
        assert sysvar.refreshed_at == _CATALOGUE_SEEN  # type: ignore[attr-defined]

    def test_push_carries_its_change_time(self) -> None:
        store = _store(last_changed_at=_CATALOGUE_CHANGED, last_seen_at=_CATALOGUE_SEEN)
        sysvar = store.get_sysvar(name="Testvar")
        assert sysvar is not None

        _push(store, last_changed_at=_PUSH_CHANGED.isoformat())

        assert sysvar.value == 42.0
        assert sysvar.last_changed_at == _PUSH_CHANGED
        # A change is an observation: seen never trails changed.
        assert sysvar.last_seen_at == _PUSH_CHANGED

    def test_push_keeps_a_later_seen_time(self) -> None:
        later_seen = datetime(2026, 12, 14, 11, 0, tzinfo=UTC)
        store = _store(last_changed_at=_CATALOGUE_CHANGED, last_seen_at=later_seen)
        _push(store, last_changed_at=_PUSH_CHANGED.isoformat())

        sysvar = store.get_sysvar(name="Testvar")
        assert sysvar is not None
        assert sysvar.last_changed_at == _PUSH_CHANGED
        assert sysvar.last_seen_at == later_seen

    def test_push_without_change_time_keeps_the_cached_one(self) -> None:
        # Negative control: an older daemon (or a variable that left the hub)
        # sends no change time; that is not "never changed".
        store = _store(last_changed_at=_CATALOGUE_CHANGED, last_seen_at=_CATALOGUE_SEEN)
        _push(store)

        sysvar = store.get_sysvar(name="Testvar")
        assert sysvar is not None
        assert sysvar.value == 42.0
        assert sysvar.last_changed_at == _CATALOGUE_CHANGED
        assert sysvar.last_seen_at == _CATALOGUE_SEEN

    def test_older_daemon_reports_no_times(self) -> None:
        sysvar = _store().get_sysvar(name="Testvar")
        assert sysvar is not None
        assert sysvar.last_changed_at is None
        assert sysvar.last_seen_at is None
        assert sysvar.modified_at is None  # type: ignore[attr-defined]
