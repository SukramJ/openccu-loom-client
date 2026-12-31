# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Async Python REST + WebSocket client for the openccu-loom daemon.

The public surface intentionally mirrors what the
`homematicip_local` Home Assistant integration imports from
`aiohomematic` today — see `compat/aiohomematic/` for the namespace
shim that ships alongside this package.

Stable wire types live in ``openccu_loom_client.wire`` (Pydantic models
+ enums, regenerated from the daemon's contract on every daemon release
and never hand-edited). This package adds the transport, event-bus and
domain-wrapper layers on top.
"""

from __future__ import annotations

from openccu_loom_client._version import __version__
from openccu_loom_client.auth import BasicAuth, BearerAuth, NoAuth, SessionAuth
from openccu_loom_client.boxpairing import BoxPairingResult, BoxPairingSession, start_box_pairing
from openccu_loom_client.capabilities import ALWAYS_ON, Capability, login_paths
from openccu_loom_client.client import LoomClient
from openccu_loom_client.config import BoxIngressConfig, LoomConfig
from openccu_loom_client.discovery import DiscoveredDaemon, parse_txt_record
from openccu_loom_client.exceptions import (
    BaseLoomException,
    LoomAlarmZonesError,
    LoomAuthError,
    LoomBadRequestError,
    LoomBoxGateError,
    LoomBoxPairingError,
    LoomBoxTokenError,
    LoomConflictError,
    LoomDeviceFirmwareError,
    LoomEditorCentralUnresolvedError,
    LoomEditorModuleUrlError,
    LoomEditorRouteRefusedError,
    LoomFeatureUnavailableError,
    LoomForbiddenError,
    LoomHttpError,
    LoomIncompatibleVersionError,
    LoomInternalError,
    LoomNotFoundError,
    LoomPairingNotLocalError,
    LoomPairingOffError,
    LoomPairingSlowDownError,
    LoomPathSegmentError,
    LoomRateLimitedError,
    LoomServiceUnreadyError,
    LoomSupersededError,
    LoomTransportError,
    LoomUnsupportedError,
    LoomUnsupportedOperationError,
    LoomUnusableAnswerError,
    LoomUpstreamUnavailableError,
    LoomValidationError,
    LoomWriteOutcomeUnknownError,
)
from openccu_loom_client.on_behalf_of import ON_BEHALF_OF_HEADER, on_behalf_of_label
from openccu_loom_client.operations.editor import EditorFrameStream, EditorRelayResponse, route_allowed
from openccu_loom_client.pairing import PairingFingerprintMismatchError, PairingSession, start_pairing
from openccu_loom_client.probe import DaemonProbe, ProbeOutcome, probe_daemon
from openccu_loom_client.store import LoomStore

__all__ = [
    # General
    "ALWAYS_ON",
    "BaseLoomException",
    "BasicAuth",
    "BearerAuth",
    "BoxIngressConfig",
    "BoxPairingResult",
    "BoxPairingSession",
    "Capability",
    "DaemonProbe",
    "DiscoveredDaemon",
    "EditorFrameStream",
    "EditorRelayResponse",
    "LoomAlarmZonesError",
    "LoomAuthError",
    "LoomBadRequestError",
    "LoomBoxGateError",
    "LoomBoxPairingError",
    "LoomBoxTokenError",
    "LoomClient",
    "LoomConfig",
    "LoomConflictError",
    "LoomDeviceFirmwareError",
    "LoomEditorCentralUnresolvedError",
    "LoomEditorModuleUrlError",
    "LoomEditorRouteRefusedError",
    "LoomFeatureUnavailableError",
    "LoomForbiddenError",
    "LoomHttpError",
    "LoomIncompatibleVersionError",
    "LoomInternalError",
    "LoomNotFoundError",
    "LoomPairingNotLocalError",
    "LoomPairingOffError",
    "LoomPairingSlowDownError",
    "LoomPathSegmentError",
    "LoomRateLimitedError",
    "LoomServiceUnreadyError",
    "LoomStore",
    "LoomSupersededError",
    "LoomTransportError",
    "LoomUnsupportedError",
    "LoomUnsupportedOperationError",
    "LoomUnusableAnswerError",
    "LoomUpstreamUnavailableError",
    "LoomValidationError",
    "LoomWriteOutcomeUnknownError",
    "NoAuth",
    "ON_BEHALF_OF_HEADER",
    "PairingFingerprintMismatchError",
    "PairingSession",
    "ProbeOutcome",
    "SessionAuth",
    "__version__",
    "login_paths",
    "on_behalf_of_label",
    "parse_txt_record",
    "probe_daemon",
    "route_allowed",
    "start_box_pairing",
    "start_pairing",
]
