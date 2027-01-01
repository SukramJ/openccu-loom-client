# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Exception hierarchy for the openccu-loom client.

The daemon emits RFC 9457 `application/problem+json` for every error
response. The `type` field is one of a fixed set of URIs declared in
``openccu_loom_client.wire.rest.Code`` — this module maps each URI to a
typed Python exception so consumers can ``except`` on the failure
class rather than parse the status code or URI themselves.

The hierarchy is rooted in aiohomematic's ``BaseHomematicException`` (a hard
runtime dependency — see CLAUDE.md "alternative backend"). That is load-bearing
for the HA integration: ``homematicip_local`` catches
``aiohomematic.exceptions.BaseHomematicException`` — the *real* aiohomematic
class, not the compat shim's alias — around every backend call, and maps it to a
typed websocket error (``write_failed``, ``read_failed``, …). A loom exception
that did not derive from it escaped those handlers and surfaced to the config
panel as a generic ``unknown_error``, losing both the error code and the
daemon's problem+json title.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from aiohomematic.exceptions import BaseHomematicException

from openccu_loom_client.wire.rest import Code, Feature, Problem

# Stable problem-type URI prefix the daemon uses for its error catalogue.
# See assets/openapi.yaml -> components.schemas.Problem.type.enum.
_PROBLEM_URI_PREFIX = "https://openccu-loom.dev/errors/"

# Upper bound on the peer's text inside an exception message, which reaches
# log lines and forms.
_MESSAGE_TEXT_MAX = 200


def _one_line(*, text: str) -> str:
    """Return ``text`` as one bounded line of printable characters."""
    # Cut first: the rest of a long text is not worth walking.
    printable = "".join(c if c.isprintable() else " " for c in text[: 2 * _MESSAGE_TEXT_MAX])
    line = " ".join(printable.split())
    return line if len(line) <= _MESSAGE_TEXT_MAX else f"{line[:_MESSAGE_TEXT_MAX]}…"


class BaseLoomException(BaseHomematicException):
    """Base class for all exceptions raised by this package."""

    def __init__(self, *args: Any) -> None:
        """
        Initialize with the concrete class name, mirroring aiohomematic's convention.

        aiohomematic's base takes a leading ``name`` argument and reduces the
        remainder to the message (``ClientException("boom")`` → ``name`` =
        ``"ClientException"``, ``str(err)`` = ``"boom"``). Passing the concrete
        class name here keeps ``str(err)`` — which the HA handlers forward as the
        websocket error message — exactly what the raiser wrote.
        """
        super().__init__(type(self).__name__, *args)


class LoomTransportError(BaseLoomException):
    """
    No answer of the daemon: the network failed, or the time ran out.

    Examples: connection refused, DNS failure, TLS handshake error,
    timeout. After a timeout or a lost connection the daemon may have
    received the request and carried it out.
    """


class LoomIncompatibleVersionError(LoomTransportError):
    """
    The daemon's API version is incompatible with the installed types package.

    A subclass of :class:`LoomTransportError` so existing handlers that catch
    the transport error keep working, but distinguishable — and the distinction
    is the point. "Host unreachable" and "this daemon will never work with this
    build" both used to arrive as the same class, so a caller retrying a failed
    setup could not tell a condition that clears on its own from one that clears
    only when somebody upgrades. Home Assistant's split between
    ``ConfigEntryNotReady`` (retry me) and ``ConfigEntryError`` (tell the user)
    is exactly that question; catch this before the base class to answer it.
    """


class LoomUnusableAnswerError(LoomTransportError):
    """
    An answer arrived that this client does not take.

    It is larger than any the daemon has a reason to send, or its JSON is
    nested too deeply or holds a number JSON has no form for. The request did
    reach its target, and asking again would bring the same answer, so the
    client never retries it.
    """


class LoomBoxGateError(LoomTransportError):
    """
    An openccu-lite box's gate turned the request away.

    Only raised in box-ingress mode (``LoomConfig.box_ingress``). The gate in
    front of ``/addons/`` answered the request itself, so it never reached the
    daemon and nothing the daemon would have done has happened. Raised as is
    when the gate knows the box token but refuses it for this path — a token
    without the add-on's scope ``addon:openccu-loom``, one sent from outside
    the token's address ranges, or a wrong ingress path prefix.

    A subclass of :class:`LoomTransportError` because, from the daemon's
    point of view, it is one: the daemon never saw the request. None of these
    clears on its own, so the client never retries it; surface it instead.
    """


class LoomBoxTokenError(LoomBoxGateError):
    """
    The openccu-lite box does not accept the box token.

    Only raised in box-ingress mode: the gate answered 401 — the token is
    unknown to the box, expired, or revoked. A box that cannot be reached at
    all raises plain :class:`LoomTransportError` instead; that one clears on
    its own and is worth retrying, this one does not, so tell the user — a new
    token needs a new pairing (the WS reconnect loop stops on it for the same
    reason). A subclass of :class:`LoomBoxGateError` so a handler for "the
    gate is closed" covers it too.
    """


class LoomBoxPairingError(BaseLoomException):
    """
    The openccu-lite box refused or failed a pairing request.

    ``code`` is the box's short error code — ``pairing-off`` (the box does not
    allow programs to ask), ``not-local`` (this address is outside the box's
    local networks), ``limit`` (too many requests, or a ten-minute mute after
    a rejection), ``invalid`` (an add-on that is not installed, among
    others), ``forbidden`` — or ``""`` when the answer carried none.
    ``status`` is the HTTP status.
    """

    def __init__(self, *, message: str, code: str = "", status: int | None = None) -> None:
        """Record the box's code and status beside the message."""
        super().__init__(message)
        self.code = code
        self.status = status


class LoomUnsupportedOperationError(BaseLoomException):
    """
    The operation has no equivalent on the daemon-mediated backend.

    Not an HTTP failure — the request is never made. Raised where aiohomematic
    drives the CCU over raw XML-RPC and the daemon exposes no endpoint for it
    (e.g. ``determine_parameter``). Being a :class:`BaseLoomException` it is an
    aiohomematic exception too, so ``homematicip_local``'s handlers catch it and
    render their own typed error rather than a generic ``unknown_error``.
    """


class LoomPathSegmentError(BaseLoomException):
    """
    A name or an address cannot stand in a request path: it is empty, ``.`` or ``..``.

    Raised before any request is made.
    """


class LoomWriteOutcomeUnknownError(BaseLoomException):
    """
    The answer to a write that is sent only once did not arrive.

    The daemon may have taken the write, or still be working on it, so whether
    the device acted is not known. The write is not repeated: for a button
    press a second one could act twice.
    """


class LoomAlarmZonesError(BaseLoomException):
    """
    A command to the master alarm panel did not reach every zone.

    ``errors`` maps the display name of each zone that was not armed or
    disarmed to the reason. The other zones have been asked regardless.
    """

    def __init__(self, *, message: str, errors: Mapping[str, str]) -> None:
        """Record the failed zones beside the message."""
        super().__init__(message)
        self.errors: Final = dict(errors)


class LoomDeviceFirmwareError(BaseLoomException):
    """
    The daemon did not store or find device firmware and named the reason.

    ``reason`` is one of ``not_an_archive``, ``no_info``, ``no_firmware``,
    ``too_large``, ``needs_newer_system``, ``refused_by_system`` or
    ``source_unavailable`` (eQ-3's server); a newer daemon may add others.
    ``min_system_version`` is set for ``needs_newer_system``.
    """

    def __init__(self, *, message: str, reason: str, min_system_version: str | None = None) -> None:
        """Record the reason beside the message."""
        super().__init__(message)
        self.reason = reason
        self.min_system_version = min_system_version


class LoomEditorRouteRefusedError(BaseLoomException):
    """
    The device editor asked for a call its manifest's routes do not cover.

    Not an HTTP failure — the request is never sent. The daemon publishes the
    routes its editor component calls (``GET /ui/editor-component``), and a
    relay forwards nothing outside them.
    """


class LoomEditorModuleUrlError(BaseLoomException):
    """
    A manifest named an editor module this client will not fetch.

    The module must be a ``.js`` file below ``/app/component/`` on the
    daemon's origin; anything else is refused before a request is made.
    """


class LoomEditorCentralUnresolvedError(BaseLoomException):
    """
    No daemon central could be named for an editor call.

    Raised for an empty CCU serial, a serial no central of the daemon
    reports, and a relay asked to run without a central. The editor's calls
    are device-addressed, and an unbound one could resolve on another CCU's
    device of the same address.
    """


class LoomHttpError(BaseLoomException):
    """
    The daemon answered with a non-2xx status.

    Carries the parsed RFC 9457 problem document when one was supplied;
    if the response body wasn't problem+json (e.g. an upstream proxy
    returned plain HTML) ``problem`` is None and ``raw_body`` carries
    the bytes for diagnostics.
    """

    def __init__(
        self,
        *,
        status: int,
        problem: Problem | None = None,
        raw_body: bytes | None = None,
        method: str | None = None,
        url: str | None = None,
    ) -> None:
        """Store the HTTP status, parsed problem, and request context."""
        self.status = status
        self.problem = problem
        self.raw_body = raw_body
        self.method = method
        self.url = url
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        where = f"{self.method} {self.url}" if self.method and self.url else "<request>"
        if self.problem is not None:
            title = _one_line(text=self.problem.title or str(self.problem.type))
            return f"[{self.status}] {where}: {title}"
        return f"[{self.status}] {where}: <no problem+json body>"


# Per-code subclasses — one per stable URI. Consumers can `except
# LoomNotFoundError` instead of checking status==404 or type-URI.


class LoomValidationError(LoomHttpError):
    """422-class validation failure (input did not match schema)."""


class LoomBadRequestError(LoomHttpError):
    """400-class malformed request (parameter parse error, etc.)."""


class LoomNotFoundError(LoomHttpError):
    """The addressed device / channel / sysvar / program does not exist."""


class LoomConflictError(LoomHttpError):
    """State conflict — e.g. concurrent modification of a paramset."""


class LoomSupersededError(LoomConflictError):
    """
    A write to the CCU was not sent because a newer one to the same value was (409, api 21.25.0).

    The newer value stands, so the control paths (``LoomStore.set_value``,
    ``CustomDataPoint.invoke``, ``DeviceClient``) only log it. They raise it
    for a lock and a garage door: there the caller must learn that the
    command did not go out. It also reaches callers of the operations and an
    editor that writes a paramset through the configuration coordinator,
    because that edit did not take effect.
    """


class LoomAuthError(LoomHttpError):
    """Missing or invalid credentials (401)."""


class LoomForbiddenError(LoomHttpError):
    """Authenticated identity lacks the required role/scope (403)."""


class LoomUnsupportedError(LoomHttpError):
    """The operation is not supported on this interface or device."""


class LoomFeatureUnavailableError(LoomUnsupportedError):
    """
    The target central does not offer the feature the operation needs (422).

    The daemon answers ``feature_unavailable`` (api 11.5.0) when a central's
    system has no such thing, its credential lacks the scope, or it is not
    ready yet. A subclass of :class:`LoomUnsupportedError`, so a handler
    written for "not supported" keeps catching it; :attr:`feature` names the
    central, the feature key, the reason and — for a missing scope — the
    scope that would grant it.
    """

    @property
    def feature(self) -> Feature | None:
        """The ``feature`` member of the problem, when the daemon sent one."""
        return self.problem.feature if self.problem is not None else None


class LoomRateLimitedError(LoomHttpError):
    """Daemon refused due to throttling — retry after ``retry_after_seconds``, when it named a time."""

    retry_after_seconds: float | None = None


class LoomServiceUnreadyError(LoomHttpError):
    """Daemon is still warming up (e.g. initial CCU sync not done)."""


class LoomUpstreamUnavailableError(LoomHttpError):
    """The daemon reached the CCU but got an error back (502/503-class)."""


class LoomInternalError(LoomHttpError):
    """Daemon-internal failure that doesn't match any other category."""


class LoomPairingOffError(LoomServiceUnreadyError):
    """
    Pairing is switched off on this daemon (503, ``pairing_off``).

    An administrator enables it under ``north.rest.auth.pairing.enabled``
    or creates a token manually — the attempt is over, do not retry.
    """


class LoomPairingNotLocalError(LoomForbiddenError):
    """
    The daemon only pairs with local-network callers (403, ``pairing_not_local``).

    Judged by the connection's peer address on the daemon side; behind a
    reverse proxy the proxy is the peer, so this surfacing usually means
    the daemon was asked across a route it considers public.
    """


class LoomPairingSlowDownError(LoomRateLimitedError):
    """
    Polling faster than the announced interval (429, ``pairing_slow_down``).

    Unlike its parent this is not "give up": wait the announced interval
    (or ``retry_after_seconds``) and poll again. :func:`~openccu_loom_client.pairing.start_pairing`
    handles it internally; it only reaches callers driving the protocol by hand.
    """


# URI -> exception class. The mapping is exhaustive against
# `openccu_loom_client.wire.rest.Code`; tests assert that every Code enum
# value has a binding here so the mapping stays in sync with the
# wire contract.
_CODE_TO_EXCEPTION: dict[Code, type[LoomHttpError]] = {
    Code.validation: LoomValidationError,
    Code.bad_request: LoomBadRequestError,
    Code.not_found: LoomNotFoundError,
    Code.conflict: LoomConflictError,
    Code.unauthorized: LoomAuthError,
    Code.forbidden: LoomForbiddenError,
    Code.unsupported: LoomUnsupportedError,
    Code.feature_unavailable: LoomFeatureUnavailableError,
    Code.rate_limited: LoomRateLimitedError,
    Code.service_unready: LoomServiceUnreadyError,
    Code.upstream_unavailable: LoomUpstreamUnavailableError,
    Code.internal: LoomInternalError,
    Code.pairing_off: LoomPairingOffError,
    Code.pairing_not_local: LoomPairingNotLocalError,
    Code.pairing_slow_down: LoomPairingSlowDownError,
}


def _problem_code(*, problem: Problem) -> Code | None:
    """
    Extract the ``Code`` enum value from a Problem.

    The wire contract carries two parallel signals:

    1. ``Problem.code`` (optional) — the short code as a Code enum,
       set by the daemon for every error it produces.
    2. ``Problem.type`` (required) — the full URI under the daemon's
       error namespace, RFC 9457-conforming.

    We prefer ``code`` because it's direct (no string parsing) and
    fall back to URI parsing for resilience — older daemon versions
    or proxied responses might omit ``code``. Returns ``None`` only
    when neither path identifies a known code.
    """
    if problem.code is not None:
        return problem.code
    type_uri = problem.type.value if hasattr(problem.type, "value") else str(problem.type)
    if not type_uri.startswith(_PROBLEM_URI_PREFIX):
        return None
    tail = type_uri[len(_PROBLEM_URI_PREFIX) :]
    try:
        return Code(tail)
    except ValueError:
        return None


def http_error_from_problem(
    *,
    status: int,
    problem: Problem | None,
    raw_body: bytes | None,
    method: str,
    url: str,
) -> LoomHttpError:
    """
    Pick the most specific exception class for an HTTP failure.

    The status code is included for diagnostics, but the type URI is
    the authoritative dispatcher — the daemon contract guarantees that
    the URI carries the semantic category (per ADR-0020).
    """
    cls: type[LoomHttpError] = LoomHttpError
    if problem is not None:
        code = _problem_code(problem=problem)
        if code is not None:
            cls = _CODE_TO_EXCEPTION.get(code, LoomHttpError)
    return cls(
        status=status,
        problem=problem,
        raw_body=raw_body,
        method=method,
        url=url,
    )


def parse_problem(*, payload: Any) -> Problem | None:
    """
    Parse a JSON payload into a ``Problem``; return None on mismatch.

    Defensive against upstream proxies that swallow the body or replace
    it with their own HTML — we never want a generator-style parse
    error to mask the real HTTP failure that triggered it.
    """
    if not isinstance(payload, dict):
        return None
    try:
        return Problem.model_validate(payload)
    except Exception:  # noqa: BLE001 # pragma: no cover - pydantic catches everything specific
        return None
