# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.
"""
Feature overview of a loom central, in the shape of aiohomematic's ``FeatureOverview``.

aiohomematic (2026.12.8 on) derives ``central.feature_overview`` for the direct path from
its own clients. Behind the daemon that derivation is the daemon's: ``GET /system/ccu``
reports every feature of the central with its state, delivery and unlock hints, and the
central's catalog ``variant``; ``GET /system/feature-catalog`` serves the curated catalog
of openccu-data the daemon ships. This module only reshapes the two into the dict
``FeatureOverview.as_dict()`` emits, so a surface reads one shape for both backends.

What the daemon does not carry is filled in the way aiohomematic fills it on the direct
path: a catalog key the daemon does not report takes the own variant's ``loom`` cell, and
an unavailable feature whose own system lacks it names the other access path (``direct``)
and the other variants whose ``loom`` cell offers it.

The classes are structural twins, not subclasses: the compat layer must not need an
aiohomematic release that ships ``FeatureOverview``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from openccu_loom_client.wire.rest import CentralFeatureState, FeatureCatalog, FeatureCatalogEntry, SystemCCUEntry

__all__: Final = [
    "LOOM_PATH",
    "FeatureOverview",
    "FeatureState",
    "FeatureUnlock",
    "build_feature_overview",
]

#: The catalog's access path of this backend.
LOOM_PATH: Final = "loom"
_DIRECT_PATH: Final = "direct"
_VARIANT_UNKNOWN: Final = "unknown"
_SYSVARS_PUSH: Final = "hub.sysvars.push"
# Reasons whose fix lies with the own system: hints name only its own requirements.
_OWN_REQUIREMENTS_ONLY: Final[frozenset[str]] = frozenset({"not_configured", "missing_scope", "addon_not_running"})
_NOT_READY: Final = "not_ready"
_NOT_SUPPORTED: Final = "not_supported_by_system"


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureUnlock:
    """One hint what would make an unavailable feature available."""

    kind: str
    value: str
    note: Mapping[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the hint as a JSON-serialisable dict."""
        result: dict[str, Any] = {"kind": self.kind, "value": self.value}
        if self.note is not None:
            result["note"] = dict(self.note)
        return result


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureState:
    """The runtime state of one catalog feature on this central."""

    key: str
    available: bool
    reason: str | None
    delivery: str
    poll_interval_s: int | None = None
    unlock: tuple[FeatureUnlock, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return the state as a JSON-serialisable dict; ``poll_interval_s`` only when known."""
        result: dict[str, Any] = {
            "key": self.key,
            "available": self.available,
            "reason": self.reason,
            "delivery": self.delivery,
            "unlock": [hint.as_dict() for hint in self.unlock],
        }
        if self.poll_interval_s is not None:
            result["poll_interval_s"] = self.poll_interval_s
        return result


@dataclass(frozen=True, kw_only=True, slots=True)
class FeatureOverview:
    """
    What the system behind the daemon is and what this central offers, with the catalog.

    ``path`` is always ``loom``. ``catalog`` is the daemon's catalog document, ``None``
    when the daemon does not serve one; the feature order then follows the daemon's keys.
    """

    backend: str | None
    variant: str
    path: str
    ccu_type: str
    is_ha_app: bool
    version: str
    interfaces: tuple[str, ...]
    polled_interfaces: tuple[str, ...]
    value_change_supported: bool | None
    features: tuple[FeatureState, ...]
    catalog: Mapping[str, Any] | None = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        """Return the overview as a JSON-serialisable dict, the catalog document included."""
        return {
            "backend": self.backend,
            "variant": self.variant,
            "path": self.path,
            "ccu_type": self.ccu_type,
            "is_ha_app": self.is_ha_app,
            "version": self.version,
            "interfaces": list(self.interfaces),
            "polled_interfaces": list(self.polled_interfaces),
            "value_change_supported": self.value_change_supported,
            "features": [state.as_dict() for state in self.features],
            "catalog": None if self.catalog is None else dict(self.catalog),
        }

    def get(self, *, key: str) -> FeatureState | None:
        """Return the state of the feature with ``key``, or None."""
        return next((state for state in self.features if state.key == key), None)


def build_feature_overview(
    *,
    entry: SystemCCUEntry | None,
    catalog: FeatureCatalog | None,
    ccu_type: str,
    is_ha_app: bool,
    version: str,
    interfaces: Sequence[str],
) -> FeatureOverview:
    """
    Return the feature overview of one central.

    ``entry`` is the central's ``GET /system/ccu`` entry (``None`` before the first read:
    every catalog feature is then ``not_ready``); ``catalog`` the daemon's catalog
    (``None`` on a daemon without ``GET /system/feature-catalog``). The other arguments
    come from the adapter's ``SystemInformation``, so both surfaces agree.
    """
    variant = _plain(value=entry.variant) if entry is not None and entry.variant is not None else _VARIANT_UNKNOWN
    reported: Mapping[str, CentralFeatureState] = (entry.features or {}) if entry is not None else {}
    catalog_entries = {feature.key: feature for feature in catalog.features} if catalog is not None else {}
    variants = tuple(catalog.variants) if catalog is not None else ()
    keys = [*catalog_entries, *sorted(key for key in reported if key not in catalog_entries)]
    features = tuple(
        _feature_state(
            key=key,
            state=reported.get(key),
            feature=catalog_entries.get(key),
            variant=variant,
            variants=variants,
            entry_read=entry is not None,
        )
        for key in keys
    )
    return FeatureOverview(
        backend=(entry.model or None) if entry is not None else None,
        variant=variant,
        path=LOOM_PATH,
        ccu_type=ccu_type,
        is_ha_app=is_ha_app,
        version=version,
        interfaces=tuple(sorted(interfaces)),
        # The daemon reports no per-interface delivery; the feature states carry it.
        polled_interfaces=(),
        value_change_supported=_value_change_supported(state=reported.get(_SYSVARS_PUSH)),
        features=features,
        catalog=None if catalog is None else catalog.model_dump(mode="json", by_alias=True, exclude_none=True),
    )


def _feature_state(
    *,
    key: str,
    state: CentralFeatureState | None,
    feature: FeatureCatalogEntry | None,
    variant: str,
    variants: Sequence[str],
    entry_read: bool,
) -> FeatureState:
    """Return the state of one feature: the daemon's, else the own catalog cell."""
    default_delivery = _plain(value=feature.delivery) if feature is not None else "on_demand"
    if state is None:
        if not entry_read:
            return FeatureState(key=key, available=False, reason=_NOT_READY, delivery=default_delivery)
        available = feature is not None and _cell_status(feature=feature, variant=variant, path=LOOM_PATH) == (
            "supported"
        )
        return FeatureState(
            key=key,
            available=available,
            reason=None if available else _NOT_SUPPORTED,
            delivery=default_delivery,
            unlock=() if available else _catalog_unlock(feature=feature, variant=variant, variants=variants),
        )
    reason = None if state.available or state.reason is None else _plain(value=state.reason)
    unlock: tuple[FeatureUnlock, ...] = ()
    if not state.available and reason != _NOT_READY:
        own: list[FeatureUnlock] = []
        if reason == "missing_scope" and state.scope:
            own.append(FeatureUnlock(kind="scope", value=state.scope))
        if reason == "addon_not_running" and state.addon:
            own.append(FeatureUnlock(kind="addon", value=state.addon))
        daemon_hints = tuple(
            FeatureUnlock(kind=req.kind, value=req.value, note=req.note) for req in (state.unlock or ())
        )
        unlock = _merge_unlock(first=tuple(own), second=daemon_hints)
        if reason not in _OWN_REQUIREMENTS_ONLY:
            unlock = _merge_unlock(
                first=unlock, second=_catalog_unlock(feature=feature, variant=variant, variants=variants)
            )
    return FeatureState(
        key=key,
        available=state.available,
        reason=reason,
        delivery=_plain(value=state.delivery) if state.delivery is not None else default_delivery,
        poll_interval_s=state.poll_interval_s,
        unlock=unlock,
    )


def _value_change_supported(*, state: CentralFeatureState | None) -> bool | None:
    """
    Return the ValueChange probe result as aiohomematic reports it.

    ``True`` while the push runs, ``False`` when the probe found the system without it,
    ``None`` when the push is off, not yet probed, or not reported.
    """
    if state is None:
        return None
    if state.available:
        return True
    return False if state.reason is not None and _plain(value=state.reason) == "probe_failed" else None


def _cell_status(*, feature: FeatureCatalogEntry, variant: str, path: str) -> str | None:
    cell = feature.support.get(f"{variant}/{path}")
    return None if cell is None else _plain(value=cell.status)


def _catalog_unlock(
    *, feature: FeatureCatalogEntry | None, variant: str, variants: Sequence[str]
) -> tuple[FeatureUnlock, ...]:
    """
    Return the catalog's hints beyond the own system, aiohomematic's order mirrored.

    The other access path (``direct``) when it offers the feature on the own variant,
    then every other variant whose ``loom`` cell offers it.
    """
    if feature is None:
        return ()
    hints: list[FeatureUnlock] = []
    direct = _cell_status(feature=feature, variant=variant, path=_DIRECT_PATH)
    if direct is not None and direct != "unsupported":
        hints.append(FeatureUnlock(kind="path", value=_DIRECT_PATH))
    for other in variants:
        if other == variant:
            continue
        status = _cell_status(feature=feature, variant=other, path=LOOM_PATH)
        if status is not None and status != "unsupported":
            hints.append(FeatureUnlock(kind="variant", value=other))
    return tuple(hints)


def _merge_unlock(*, first: tuple[FeatureUnlock, ...], second: tuple[FeatureUnlock, ...]) -> tuple[FeatureUnlock, ...]:
    """Return ``first`` followed by the hints of ``second`` not already named; a later note fills a missing one."""
    by_key = {(hint.kind, hint.value): hint for hint in second}
    merged = tuple(
        by_key[key] if (key := (hint.kind, hint.value)) in by_key and hint.note is None else hint for hint in first
    )
    seen = {(hint.kind, hint.value) for hint in first}
    return merged + tuple(hint for hint in second if (hint.kind, hint.value) not in seen)


def _plain(*, value: Any) -> str:
    """Return a wire enum as its string value."""
    return str(getattr(value, "value", value))
