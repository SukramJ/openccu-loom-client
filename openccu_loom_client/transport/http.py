# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Async REST transport for the openccu-loom daemon.

This module wraps :class:`aiohttp.ClientSession` with the daemon
contract specifics:

- RFC 9457 ``application/problem+json`` parsing into typed
  exceptions (see :mod:`openccu_loom_client.exceptions`).
- Retry with exponential backoff for transient failures on idempotent
  verbs: the daemon's ``upstream_unavailable`` (502) / ``service_unready``
  (503), **and** any wrapped network/timeout error (``aiohttp.ClientError``
  / ``TimeoutError`` → :class:`LoomTransportError`). All attempts share one
  total-deadline budget (``request_timeout_seconds``), so the worst-case
  wall-clock is that budget — not N × per-request timeout. Never applied to
  non-idempotent verbs (POST / PATCH) unless the caller opts in.
- Box-ingress mode (``LoomConfig.box_ingress``): every request carries the
  box API token the openccu-lite gate reads, and an answer the gate gave
  instead of the daemon raises at once (see :mod:`openccu_loom_client.boxgate`).
- One-shot capability handshake against ``GET /info`` at
  :meth:`HttpTransport.connect`. The **capabilities** the caller declares
  are the hard gate: a missing one raises. The daemon's ``api_version``
  is reported, never enforced — a major bump routinely removes surface no
  generated client ever referenced, so refusing on the number alone locked
  out working pairings in both directions.

The transport itself is generic — domain-specific operation modules
(``operations/devices.py``, ``operations/datapoints.py`` …) layer
on top in subsequent phases.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
import json
import logging
from typing import TYPE_CHECKING, Any, Final, Self
from urllib.parse import quote, unquote

import aiohttp
import yarl

from openccu_loom_client import wire
from openccu_loom_client.boxgate import gate_refusal
from openccu_loom_client.daemon_info import Info
from openccu_loom_client.exceptions import (
    BaseLoomException,
    LoomBoxGateError,
    LoomIncompatibleVersionError,
    LoomRateLimitedError,
    LoomServiceUnreadyError,
    LoomTransportError,
    LoomUnusableAnswerError,
    LoomUpstreamUnavailableError,
    http_error_from_problem,
    parse_problem,
)
from openccu_loom_client.transport.body import MAX_JSON_BYTES, decode_json, decode_json_or_none, read_answer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from types import TracebackType

    from openccu_loom_client.config import LoomConfig

_LOGGER: Final = logging.getLogger(__name__)

# Idempotent HTTP verbs that are safe to auto-retry. POST/PATCH are
# excluded by default because they typically carry side effects.
_RETRY_SAFE_METHODS: Final = frozenset({"GET", "HEAD", "PUT", "DELETE"})

# Exception types that justify a retry. Both are wire-level signals
# from the daemon that the failure is transient.
_RETRYABLE_EXCEPTIONS: Final = (
    LoomServiceUnreadyError,
    LoomUpstreamUnavailableError,
    LoomTransportError,
)

# The shortest wait after a 429, also when the daemon names none.
_MIN_RATE_LIMIT_WAIT: Final = 0.1

# Backoff schedule (seconds) used on retryable failures: three attempts
# total (initial + two retries) ride out the typical CCU reconnect window
# the daemon manages south-bound. The total wall-clock is capped by the
# shared deadline budget in ``request()`` (``request_timeout_seconds``),
# not the sum of per-attempt timeouts.
_DEFAULT_BACKOFF_SEQUENCE: Final = (0.5, 2.0)

# Hard ceiling on a binary download (backup / capture archives), which has no
# overall timeout and is held in memory as a whole. 512 MiB is far above any
# real CCU backup and is what the daemon itself takes as an upload; callers may
# override per request via ``max_bytes``.
_DEFAULT_MAX_DOWNLOAD_BYTES: Final = 512 * 1024 * 1024

# Content type the daemon expects for an uploaded CCU backup archive. The
# ``.sbk`` is a tar, but the daemon inspects the bytes rather than trusting
# the label, so the generic octet-stream is the honest one to send.
_UPLOAD_CONTENT_TYPE: Final = "application/octet-stream"

# Statuses ``request_with_status`` retries on an idempotent verb: the
# daemon's ``upstream_unavailable`` (502) and ``service_unready`` (503), the
# two ``request`` retries as exceptions.
_RETRYABLE_STATUSES: Final = frozenset({HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE})

# What ``request_with_status`` leaves unencoded in a caller's path: RFC 3986
# ``pchar`` plus ``/``, and ``%`` so an existing percent-escape is kept
# rather than encoded a second time.
_RAW_PATH_SAFE: Final = "/%:@!$&'()*+,;=-._~"

# The query parameter a device-addressed route reads its central from
# (openccu-loom ``middleware.DeviceCentralQuery``).
DEVICE_CENTRAL_QUERY: Final = "central"

# ``/devices/<segment>`` paths that are not a device address: the daemon
# routes them as static siblings of ``/devices/{addr}`` and they take no
# central binding (``internal/north/rest/router.go``, ``"/devices/refresh"``,
# ``"/devices/firmware/refresh"``, ``"/devices/values:batch"``).
_DEVICE_STATIC_SEGMENTS: Final = frozenset({"refresh", "firmware", "values:batch"})


def _retry_after(*, header: str | None) -> float | None:
    """Return the seconds a ``Retry-After`` names; its date form and anything unreadable are ``None``."""
    return float(header) if header is not None and header.isascii() and header.isdigit() else None


def is_device_addressed(*, path: str) -> bool:
    """
    Report whether ``path`` names one device: ``/devices/{addr}`` or below it.

    These are exactly the routes on which the daemon honours ``?central=``.
    """
    if not path.startswith("/devices/"):
        return False
    segment = path.removeprefix("/devices/").split("/", 1)[0].split("?", 1)[0]
    return bool(segment) and unquote(segment) not in _DEVICE_STATIC_SEGMENTS


class HttpTransport:
    """
    REST transport for one openccu-loom daemon.

    Lifecycle: construct → :meth:`connect` (opens the session and runs
    the capability handshake) → use → :meth:`close` (or async-context
    exit). Re-entry after close is allowed: a fresh :meth:`connect`
    re-opens the session.
    """

    def __init__(
        self,
        *,
        config: LoomConfig,
        session: aiohttp.ClientSession | None = None,
        backoff_sequence: tuple[float, ...] = _DEFAULT_BACKOFF_SEQUENCE,
    ) -> None:
        """Configure the transport; the session opens on :meth:`connect`."""
        self._config: Final = config
        self._external_session: Final = session
        # Applied per request, not only on the connector this transport builds:
        # a session handed in by the caller (Home Assistant's shared one)
        # verifies certificates whatever ``verify_tls`` says.
        self._ssl: Final = config.verify_tls
        self._backoff_sequence: Final = backoff_sequence
        self._session: aiohttp.ClientSession | None = session
        self._info: Info | None = None
        # What the caller declared at connect(). Kept so recheck_contract()
        # can re-apply the same gate to a daemon swapped underneath a live
        # session — the version numbers no longer catch that for us.
        self._required_capabilities: tuple[str, ...] = ()
        # Where the central every device-addressed call is bound to comes
        # from; see bind_device_central().
        self._device_central: Callable[[], str] | None = None

    # ---- central binding ----

    def bind_device_central(self, *, source: Callable[[], str] | None) -> None:
        """
        Bind every device-addressed call to the central ``source()`` names.

        Device addresses repeat across CCUs, and a daemon mediating several
        resolves an unbound ``/devices/{addr}`` on the first central that
        holds the address. With a binding, each such call carries
        ``?central=<name>``, so the daemon answers from that central or with
        404 — never with another CCU's device.

        ``source`` is read per request, so a central resolved after connect
        applies from then on; while it returns ``""`` calls go out unbound.
        A ``central`` the caller passes itself is kept. ``None`` removes the
        binding.
        """
        self._device_central = source

    def _bound_params(self, *, path: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return ``params`` with the bound central added to a device-addressed call."""
        if self._device_central is None or not is_device_addressed(path=path):
            return params
        if not (central := self._device_central()):
            return params
        if params is not None and DEVICE_CENTRAL_QUERY in params:
            return params
        return {**(params or {}), DEVICE_CENTRAL_QUERY: central}

    # ---- context manager ----

    async def __aenter__(self) -> Self:
        """Connect and return the transport."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
        /,
    ) -> None:
        """Close the session on context exit."""
        await self.close()

    # ---- lifecycle ----

    async def connect(self, *, required_capabilities: Iterable[str] = ()) -> Info:
        """
        Open the underlying session and run the capability handshake.

        Returns the parsed ``/info`` payload so callers can record the
        daemon's version and capability set without an extra round-trip.
        Raises :class:`LoomTransportError` if the daemon is unreachable
        or returns a non-2xx status, and
        :class:`LoomIncompatibleVersionError` when the daemon does not
        advertise one of ``required_capabilities`` — the only compatibility
        condition that refuses a connection. Declare what this caller truly
        cannot work without and nothing more: every token named here is a
        daemon somebody cannot connect to.
        """
        self._required_capabilities = tuple(required_capabilities)
        created_here = False
        if self._session is None or self._session.closed:
            self._session = self._external_session or aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._config.verify_tls),
                timeout=aiohttp.ClientTimeout(total=self._config.request_timeout_seconds),
            )
            created_here = True

        try:
            info_payload = await self.request(method="GET", path="/info")
            # BEFORE model validation, deliberately. The types package
            # mirrors one daemon API version, and a payload field this
            # release requires is simply absent on an older daemon —
            # validating first turns "your daemon is too old" into a
            # pydantic error naming whichever field happened to be added
            # last, which sends the reader after the wrong thing. The
            # version note now only logs, so it still has to be emitted
            # before whatever the payload does next.
            self._report_api_version(
                api_version=info_payload.get("api_version", "") if isinstance(info_payload, dict) else "",
            )
            self._info = Info.model_validate(info_payload)
            self._assert_capabilities()
            self._check_schema_digest(info_payload=info_payload)
        except BaseException:
            # A failed handshake must not leak the session we just opened
            # (unreachable daemon, capability mismatch, cancellation). Only
            # tear down a session this call created and owns — never a
            # caller-supplied one, and never one a prior connect() opened.
            if created_here and self._external_session is None and self._session is not None:
                await self._session.close()
                self._session = None
            self._info = None
            raise

        _LOGGER.info(
            "connected to openccu-loom %s at %s (api_version=%s)",
            self._info.version,
            self._config.host,
            self._info.api_version,
        )
        return self._info

    def _check_schema_digest(self, *, info_payload: Any) -> None:
        """
        Compare the daemon's ``schema_digest`` with the installed types package.

        The reference value is stamped into ``openccu_loom_client.wire``
        at generation time (daemon ADR 0028); equality means the generated
        wire types match the daemon build exactly. A mismatch is logged, not
        raised: the contract may still be compatible — ``api_version`` and the
        capability set govern hard compatibility. It is a WARNING only when the
        daemon's API major differs from the one this build was generated for
        (or either version is unparsable), and INFO otherwise: a daemon an
        additive minor ahead is the ordinary state after a daemon update and
        must not warn on every connect. The same split as
        :meth:`_report_api_version`. Silently skipped when either side predates
        the digest (old daemon or unstamped wire layer).
        """
        daemon_digest = info_payload.get("schema_digest", "") if isinstance(info_payload, dict) else ""
        types_digest = getattr(wire, "SCHEMA_DIGEST", "")
        if not daemon_digest or not types_digest:
            return
        if daemon_digest != types_digest:
            built_for = getattr(wire, "DAEMON_API_VERSION", "?")
            daemon_api = self._info.api_version if self._info else "?"
            built_mm = self._parse_major_minor(built_for)
            daemon_mm = self._parse_major_minor(daemon_api)
            same_major = built_mm is not None and daemon_mm is not None and built_mm[0] == daemon_mm[0]
            _LOGGER.log(
                logging.INFO if same_major else logging.WARNING,
                "this build's wire types were generated from a different daemon build: "
                "daemon at %s reports schema_digest=%s, this build carries %s "
                "(built for daemon_api_version=%s, daemon reports api_version=%s) — "
                "install the openccu-loom-client release matching the daemon",
                self._config.host,
                daemon_digest,
                types_digest,
                built_for,
                daemon_api,
            )

    def _assert_capabilities(self) -> None:
        """
        Enforce the capabilities the caller declared at :meth:`connect`.

        This is the hard compatibility gate. The caller names the daemon
        features it cannot work without; a daemon that does not advertise one
        of them will never serve this caller, however the version numbers on
        either side compare. Nothing else about the handshake refuses a
        connection.

        Raises :class:`LoomIncompatibleVersionError` — a subclass of
        :class:`LoomTransportError`, so handlers that catch the transport
        error keep working, but distinguishable, and the distinction is the
        whole point: an absent capability does not clear on its own, while an
        unreachable host does. Home Assistant asks exactly that question when
        it chooses between ``ConfigEntryNotReady`` and ``ConfigEntryError``.
        """
        if not self._required_capabilities or self._info is None:
            return
        have = set(self._info.capabilities or [])
        # str() on purpose: a required capability may arrive as a Capability
        # StrEnum member, whose repr is "<Capability.PROBLEM_DETAILS: '…'>".
        # This message reaches an operator through Home Assistant, where the
        # only useful spelling is the wire token the daemon would advertise.
        missing = [str(c) for c in self._required_capabilities if c not in have]
        if missing:
            msg = (
                f"daemon at {self._config.host} is missing required capabilities: "
                f"{sorted(missing)} — got {sorted(have)}"
            )
            raise LoomIncompatibleVersionError(msg)

    def _report_api_version(self, *, api_version: str) -> None:
        """
        Log — never raise — when the daemon's API version differs from the types.

        This package's wire layer is generated against one daemon API version
        (``DAEMON_API_VERSION``), and refusing to connect unless the daemon
        matched (same major, minor at least as high) was wrong in both
        directions:

        - *Major.* The daemon's major moved 7 → 8 → 9 → 10 → 11 inside one
          release window. The first three removed surface no generated client
          referenced; 11 changed the meaning of one endpoint rather than
          removing it (``POST /system/firmware/download`` stopped fetching a
          caller-supplied URL), and this client has no method that calls it.
          The number said "breaking" each time; nothing this client calls
          actually broke.
        - *Minor.* HACS updates the Home Assistant integration before the
          operator updates the daemon, so ``minor(daemon) < minor(types)`` is
          the ordinary state of an additive daemon release — and it hard-failed
          setup for a contract that was fully present.

        The question the client actually needs answered is "is the surface I
        call still here", which the capability set answers directly; see
        :meth:`_assert_capabilities`. So this reports the drift for a reader
        looking at a log and lets the connection proceed: a call that does hit
        removed surface fails on its own, at the call, naming it.

        Silent when either version is absent or unparsable (old daemon or
        unstamped types package), and when the two agree.

        Takes the raw ``api_version`` string rather than reading the parsed
        model, because it runs before that model exists — see connect().
        """
        expected = getattr(wire, "DAEMON_API_VERSION", "")
        expected_mm = self._parse_major_minor(expected)
        daemon_mm = self._parse_major_minor(api_version)
        if expected_mm is None or daemon_mm is None:
            return
        exp_major, exp_minor = expected_mm
        got_major, got_minor = daemon_mm
        if got_major != exp_major:
            _LOGGER.warning(
                "daemon at %s reports API version %s; this openccu-loom-client build was generated "
                "against %s. The majors differ, so the daemon may have added or removed contract "
                "surface — connecting anyway, since a major bump usually touches surface this "
                "client never calls. If calls start failing, install the openccu-loom-client "
                "release matching the daemon.",
                self._config.host,
                api_version,
                expected,
            )
        elif got_minor != exp_minor:
            _LOGGER.info(
                "daemon at %s reports API version %s; this openccu-loom-client build was generated "
                "against %s. Same major — %s.",
                self._config.host,
                api_version,
                expected,
                "the daemon carries additive surface this build does not use"
                if got_minor > exp_minor
                else "the daemon predates additive surface of that minor; anything this build "
                "needs from it is gated by the capability handshake",
            )

    @staticmethod
    def _parse_major_minor(version: str) -> tuple[int, int] | None:
        """Parse ``(major, minor)`` from a dotted version; ``None`` if unparsable."""
        parts = version.split(".")
        if len(parts) < 2:
            return None
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            return None

    async def close(self) -> None:
        """Tear down the session (only if this transport owns it)."""
        if self._session is None or self._session.closed:
            return
        if self._external_session is None:
            await self._session.close()
        self._session = None
        self._info = None

    @property
    def info(self) -> Info | None:
        """Return the last ``/info`` payload, or ``None`` before connect."""
        return self._info

    @property
    def is_connected(self) -> bool:
        """Return whether a session is open, i.e. between :meth:`connect` and :meth:`close`."""
        return self._session is not None and not self._session.closed

    async def recheck_contract(self) -> bool:
        """
        Re-run the ``/info`` handshake against a daemon that may have changed.

        The connect-time handshake fixes the contract for the lifetime of the
        session, which is exactly as long as the caller keeps the client alive —
        so a daemon upgraded underneath a running connection was never noticed.
        The mismatch then surfaced far from its cause, as a pydantic error in
        whichever call first met a reshaped payload.

        Call this when the connection has just come back after an interruption
        long enough for the peer to have restarted. Returns ``True`` when the
        daemon still serves this caller, ``False`` when ``/info`` could not be
        read (a transient failure — the caller keeps going and tries again
        later), and raises :class:`LoomIncompatibleVersionError` when the
        daemon on the other end has dropped a capability the caller declared
        at :meth:`connect` — the same gate, re-applied, because a swapped
        daemon is exactly the case the connect-time check cannot see. A
        differing API version is reported to the log and nothing more.
        """
        previous = self._info
        try:
            payload = await self.request(method="GET", path="/info")
        except BaseLoomException as err:
            _LOGGER.debug("contract re-check could not read /info (keeping the previous handshake): %s", err)
            return False
        api_version = payload.get("api_version", "") if isinstance(payload, dict) else ""
        self._report_api_version(api_version=api_version)
        # A peer that fails the capability gate must leave the previous
        # handshake standing rather than half-replace it with the contract we
        # just refused, so the assignment below is rolled back on refusal.
        self._info = Info.model_validate(payload)
        try:
            self._assert_capabilities()
        except LoomIncompatibleVersionError:
            self._info = previous
            raise
        self._check_schema_digest(info_payload=payload)
        if previous is not None and previous.version != self._info.version:
            _LOGGER.info(
                "daemon at %s changed build across the reconnect: %s -> %s (api_version %s -> %s)",
                self._config.host,
                previous.version,
                self._info.version,
                previous.api_version,
                self._info.api_version,
            )
        return True

    # ---- core request ----

    async def request(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        allow_retry: bool | None = None,
        total_timeout_seconds: float | None = None,
    ) -> Any:
        """
        Run one REST request against the daemon.

        ``path`` is appended to ``config.http_base_url``. ``params``
        and ``json_body`` are passed through to aiohttp.

        Successful 2xx responses are returned as the decoded JSON body
        (``None`` for 204). Errors raise the most specific subclass of
        :class:`LoomHttpError` derived from the ``problem+json`` ``type``.
        An answer larger than 256 MiB, or JSON this client cannot carry on,
        raises :class:`LoomUnusableAnswerError` and is not asked for again.

        Retry: enabled by default for idempotent verbs, disabled for
        POST/PATCH. Override via ``allow_retry``.

        ``total_timeout_seconds`` replaces the configured request timeout
        for a call the daemon answers only after slow work of its own.

        A 429 on a repeatable call is waited out, for as long as the daemon
        names and the time budget allows: it refused before doing anything.
        """
        if not self.is_connected:
            msg = "HttpTransport not connected — call connect() first"
            raise LoomTransportError(msg)

        url = self._config.http_base_url + self._checked_path(path=path)
        params = self._bound_params(path=path, params=params)
        merged_headers = self._build_headers(extra=headers)
        budget = self._config.request_timeout_seconds if total_timeout_seconds is None else total_timeout_seconds
        retry = allow_retry if allow_retry is not None else method.upper() in _RETRY_SAFE_METHODS

        # Single total-deadline budget shared across all attempts: each retry's
        # per-request timeout is the *remaining* budget, so the worst case is
        # ``request_timeout_seconds`` overall — not N × timeout. Backoff that
        # would overrun the deadline is skipped.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        attempt_delays = (0.0, *self._backoff_sequence) if retry else (0.0,)
        last_exc: Exception | None = None
        for delay in attempt_delays:
            remaining = deadline - loop.time()
            if remaining <= 0 or (delay and delay >= remaining):
                break  # no budget left for another attempt (or its backoff)
            if delay:
                await asyncio.sleep(delay)
                remaining = deadline - loop.time()
            try:
                while True:
                    try:
                        return await self._do_once(
                            method=method,
                            url=url,
                            params=params,
                            json_body=json_body,
                            headers=merged_headers,
                            client_timeout=aiohttp.ClientTimeout(total=deadline - loop.time()),
                        )
                    except LoomRateLimitedError as exc:
                        wait = _MIN_RATE_LIMIT_WAIT if exc.retry_after_seconds is None else exc.retry_after_seconds
                        wait = max(wait, _MIN_RATE_LIMIT_WAIT)
                        if not retry or wait >= deadline - loop.time():
                            raise
                        _LOGGER.debug("%s %s is rate limited, asking again in %.1fs", method, url, wait)
                        await asyncio.sleep(wait)
            except LoomBoxGateError, LoomUnusableAnswerError:
                # The gate refused the box token itself; that never clears on
                # its own, so a backoff retry would only repeat the refusal.
                # Neither does an answer that is too large or unreadable.
                raise
            except _RETRYABLE_EXCEPTIONS as exc:
                last_exc = exc
                _LOGGER.debug(
                    "retryable failure on %s %s: %s",
                    method,
                    url,
                    exc,
                )
        if last_exc is not None:
            raise last_exc
        # Only reachable if the configured budget was ≤ 0 (no attempt ran).
        msg = f"request to {url}: no time budget ({budget}s)"
        raise LoomTransportError(msg)

    async def request_with_status(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        allow_retry: bool | None = None,
    ) -> tuple[int, Any]:
        """
        Run one REST request and return the daemon's status with its decoded body.

        Unlike :meth:`request`, no HTTP status raises: a 409, a 423 or a 500
        answer is returned as ``(status, body)`` exactly like a 200 or a 204,
        because a relay hands the daemon's answer on rather than judging it.
        ``body`` is the decoded JSON, the text of a body that is not JSON, or
        ``None`` for an empty one. Only a call that did not reach the daemon
        raises — :class:`LoomTransportError` and its subclasses, the box gate's
        refusal among them.

        ``path`` is appended to ``config.http_base_url`` as given, so a
        percent-encoded segment (``A%3A1``) reaches the daemon unchanged rather
        than being decoded or encoded a second time. Characters a URL path
        cannot carry raw are encoded; an existing ``%XX`` is kept.

        Retry follows :meth:`request`: on for idempotent verbs, off for
        POST / PATCH unless ``allow_retry`` says otherwise. A retried 502 / 503
        that stays a 502 / 503 is returned, not raised.
        """
        if not self.is_connected:
            msg = "HttpTransport not connected — call connect() first"
            raise LoomTransportError(msg)

        url = yarl.URL(
            self._config.http_base_url + quote(self._checked_path(path=path), safe=_RAW_PATH_SAFE), encoded=True
        )
        params = self._bound_params(path=path, params=params)
        merged_headers = self._build_headers(extra=headers)
        retry = allow_retry if allow_retry is not None else method.upper() in _RETRY_SAFE_METHODS

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.request_timeout_seconds
        attempt_delays = (0.0, *self._backoff_sequence) if retry else (0.0,)
        last_exc: LoomTransportError | None = None
        last_answer: tuple[int, Any] | None = None
        for delay in attempt_delays:
            remaining = deadline - loop.time()
            if remaining <= 0 or (delay and delay >= remaining):
                break
            if delay:
                await asyncio.sleep(delay)
                remaining = deadline - loop.time()
            try:
                answer = await self._status_once(
                    method=method,
                    url=url,
                    params=params,
                    json_body=json_body,
                    headers=merged_headers,
                    client_timeout=aiohttp.ClientTimeout(total=remaining),
                )
            except LoomBoxGateError, LoomUnusableAnswerError:
                raise
            except LoomTransportError as exc:
                last_exc, last_answer = exc, None
                _LOGGER.debug("retryable failure on %s %s: %s", method, url, exc)
                continue
            if answer[0] not in _RETRYABLE_STATUSES:
                return answer
            last_exc, last_answer = None, answer
        if last_answer is not None:
            return last_answer
        if last_exc is not None:
            raise last_exc
        msg = f"request to {url}: no time budget ({self._config.request_timeout_seconds}s)"
        raise LoomTransportError(msg)

    async def _status_once(
        self,
        *,
        method: str,
        url: yarl.URL,
        params: dict[str, Any] | None,
        json_body: Any | None,
        headers: dict[str, str],
        client_timeout: aiohttp.ClientTimeout,
    ) -> tuple[int, Any]:
        """Run one attempt of :meth:`request_with_status`."""
        assert self._session is not None  # noqa: S101 — narrowed by the connected-state guard above
        try:
            async with self._session.request(
                method,
                url,
                ssl=self._ssl,
                params=params,
                json=json_body,
                headers=headers,
                timeout=client_timeout,
                # Same reasoning as ``_do_once``: a 3xx would carry the
                # credential to wherever the daemon points.
                allow_redirects=False,
            ) as resp:
                self._raise_on_gate_bounce(status=resp.status, content_type=resp.headers.get("Content-Type", ""))
                raw = await read_answer(resp=resp, url=str(url), max_bytes=MAX_JSON_BYTES)
                return resp.status, self._decode_body(raw)
        except aiohttp.ClientError as exc:
            msg = f"transport error talking to {url}: {exc}"
            raise LoomTransportError(msg) from exc
        except TimeoutError as exc:
            msg = f"request to {url} timed out after {self._config.request_timeout_seconds}s"
            raise LoomTransportError(msg) from exc

    async def request_origin_bytes(self, *, path: str, max_bytes: int | None = _DEFAULT_MAX_DOWNLOAD_BYTES) -> bytes:
        """
        ``GET`` a file the daemon serves at its origin, outside ``/api/v1``.

        The URL is :meth:`LoomConfig.create_central_url` (scheme, authority
        and, behind an openccu-lite box, the ingress prefix) plus ``path``.
        Such files are served without a session, so the daemon credential is
        not sent; behind a box the box token is, because the box's gate fronts
        every path. Errors raise like :meth:`request_bytes`, and the body is
        read under the same ``max_bytes`` ceiling.
        """
        if not self.is_connected:
            msg = "HttpTransport not connected — call connect() first"
            raise LoomTransportError(msg)
        url = self._config.create_central_url() + self._checked_path(path=path)
        headers: dict[str, str] = {"User-Agent": self._config.user_agent, **self._config.extra_headers}
        if self._config.box_ingress is not None:
            self._config.box_ingress.apply_to_headers(headers=headers)
        timeout = aiohttp.ClientTimeout(
            sock_connect=self._config.request_timeout_seconds,
            sock_read=self._config.request_timeout_seconds,
        )
        return await self._bytes_once(
            method="GET", url=url, params=None, headers=headers, client_timeout=timeout, max_bytes=max_bytes
        )

    async def request_bytes(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        total_timeout_seconds: float | None = None,
        max_bytes: int | None = _DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> bytes:
        """
        Fetch a non-JSON (binary) body — backup / capture downloads.

        Returns the raw response body. Errors still go through the
        ``problem+json`` path, so a 4xx/5xx raises the same typed
        exceptions as :meth:`request`. Not retried by default — these
        endpoints stream sizeable archives where a blind retry is
        wasteful.

        These archives can take far longer to transfer than a JSON call,
        so this method does *not* inherit the session-wide total timeout
        (default 30s), which would guarantee failure on any sizeable
        download over a slow link. Instead it applies a per-chunk *read*
        timeout (so a genuinely stalled transfer still fails fast) and no
        total cap, unless the caller passes ``total_timeout_seconds`` to
        impose an explicit ceiling. Setting an explicit timeout on the
        request also makes behaviour deterministic when the transport runs
        on a caller-supplied session whose default is unknown.

        The body is read with a ``max_bytes`` ceiling (default
        :data:`_DEFAULT_MAX_DOWNLOAD_BYTES`) so a daemon streaming an
        unbounded body cannot exhaust host memory; crossing it raises
        :class:`LoomUnusableAnswerError`. Pass ``max_bytes=None`` to opt out.
        """
        if self._session is None or self._session.closed:
            msg = "HttpTransport not connected — call connect() first"
            raise LoomTransportError(msg)
        url = self._config.http_base_url + self._checked_path(path=path)
        params = self._bound_params(path=path, params=params)
        merged = self._build_headers(extra=headers)
        merged.setdefault("Accept", "application/octet-stream")
        timeout = aiohttp.ClientTimeout(
            total=total_timeout_seconds,
            sock_connect=self._config.request_timeout_seconds,
            sock_read=self._config.request_timeout_seconds,
        )
        return await self._bytes_once(
            method=method, url=url, params=params, headers=merged, client_timeout=timeout, max_bytes=max_bytes
        )

    async def _bytes_once(
        self,
        *,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        headers: dict[str, str],
        client_timeout: aiohttp.ClientTimeout,
        max_bytes: int | None,
    ) -> bytes:
        """Run one binary download attempt; see :meth:`request_bytes`."""
        assert self._session is not None  # noqa: S101 — narrowed by the connected-state guard above
        try:
            async with self._session.request(
                method,
                url,
                ssl=self._ssl,
                params=params,
                headers=headers,
                timeout=client_timeout,
                # No legitimate redirect in the daemon contract; refuse to
                # follow one so the auth header can't leak to another host.
                allow_redirects=False,
            ) as resp:
                self._raise_on_gate_bounce(status=resp.status, content_type=resp.headers.get("Content-Type", ""))
                raw = await read_answer(resp=resp, url=url, max_bytes=max_bytes)
                if HTTPStatus.OK <= resp.status < HTTPStatus.MULTIPLE_CHOICES:
                    return raw
                payload = decode_json_or_none(raw=raw)
                problem = parse_problem(payload=payload)
                raise http_error_from_problem(
                    status=resp.status,
                    problem=problem,
                    raw_body=raw if problem is None else None,
                    method=method,
                    url=url,
                )
        except aiohttp.ClientError as exc:
            msg = f"transport error talking to {url}: {exc}"
            raise LoomTransportError(msg) from exc
        except TimeoutError as exc:
            msg = f"request to {url} timed out after {self._config.request_timeout_seconds}s"
            raise LoomTransportError(msg) from exc

    async def request_upload(
        self,
        *,
        method: str,
        path: str,
        field_name: str,
        filename: str,
        content: bytes,
        content_type: str = _UPLOAD_CONTENT_TYPE,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        total_timeout_seconds: float | None = None,
        answer_timeout_seconds: float | None = None,
    ) -> Any:
        """
        Send one ``multipart/form-data`` upload and decode the JSON answer.

        The mirror image of :meth:`request_bytes`: the daemon's upload
        routes carry a file part rather than a JSON body, and the response
        is ordinary JSON (or ``problem+json`` on error, which raises the
        same typed exceptions as :meth:`request`).

        Like a download, an upload is far larger and slower than a JSON
        call — a real CCU backup is tens of megabytes — so this does *not*
        inherit the session-wide total timeout that would guarantee failure
        on a slow link. A per-chunk *write*/read timeout still fails a
        genuinely stalled transfer fast; pass ``total_timeout_seconds`` to
        impose an explicit ceiling. ``answer_timeout_seconds`` replaces the
        per-chunk read timeout for a route that answers only after slow work
        of its own.

        Never retried: re-sending the body wastes the whole transfer, and
        the daemon's upload routes are not idempotent (each accepted
        archive becomes a separate stored backup).
        """
        if self._session is None or self._session.closed:
            msg = "HttpTransport not connected — call connect() first"
            raise LoomTransportError(msg)
        url = self._config.http_base_url + self._checked_path(path=path)
        params = self._bound_params(path=path, params=params)
        merged = self._build_headers(extra=headers)
        timeout = aiohttp.ClientTimeout(
            total=total_timeout_seconds,
            sock_connect=self._config.request_timeout_seconds,
            sock_read=self._config.request_timeout_seconds
            if answer_timeout_seconds is None
            else answer_timeout_seconds,
        )

        form = aiohttp.FormData()
        form.add_field(field_name, content, filename=filename, content_type=content_type)
        return await self._upload_once(
            method=method, url=url, params=params, form=form, headers=merged, client_timeout=timeout
        )

    async def _upload_once(
        self,
        *,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        form: aiohttp.FormData,
        headers: dict[str, str],
        client_timeout: aiohttp.ClientTimeout,
    ) -> Any:
        """Run one multipart upload attempt; see :meth:`request_upload`."""
        assert self._session is not None  # noqa: S101 — narrowed by the connected-state guard in request_upload
        try:
            async with self._session.request(
                method,
                url,
                ssl=self._ssl,
                params=params,
                data=form,
                headers=headers,
                timeout=client_timeout,
                # Same reasoning as ``_do_once``: a 3xx would carry the
                # Authorization header — and the archive — to another host.
                allow_redirects=False,
            ) as resp:
                self._raise_on_gate_bounce(status=resp.status, content_type=resp.headers.get("Content-Type", ""))
                if resp.status == HTTPStatus.NO_CONTENT:
                    return None
                raw = await read_answer(resp=resp, url=url, max_bytes=MAX_JSON_BYTES)
                if HTTPStatus.OK <= resp.status < HTTPStatus.MULTIPLE_CHOICES:
                    return self._decode_answer(raw)
                payload = decode_json_or_none(raw=raw)
                problem = parse_problem(payload=payload)
                raise http_error_from_problem(
                    status=resp.status,
                    problem=problem,
                    raw_body=raw if problem is None else None,
                    method=method,
                    url=url,
                )
        except aiohttp.ClientError as exc:
            msg = f"transport error talking to {url}: {exc}"
            raise LoomTransportError(msg) from exc
        except TimeoutError as exc:
            msg = f"upload to {url} timed out"
            raise LoomTransportError(msg) from exc

    # ---- internals ----

    @staticmethod
    def _checked_path(*, path: str) -> str:
        """Return ``path`` when it starts with a slash; anything else would continue the host."""
        if not path.startswith("/"):
            msg = f"request path does not start with a slash: {path[:100]!r}"
            raise LoomTransportError(msg)
        return path

    def _raise_on_gate_bounce(self, *, status: int, content_type: str) -> None:
        """
        Raise when the box gate answered in place of the daemon (box-ingress mode only).

        Outside ingress mode this is a no-op, and a redirect or a non-problem
        401/403 keeps its treatment as an HTTP error.
        """
        if self._config.box_ingress is None:
            return
        if (refusal := gate_refusal(status=status, content_type=content_type, host=self._config.host)) is not None:
            raise refusal

    def _build_headers(self, *, extra: dict[str, str] | None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": self._config.user_agent,
            **self._config.extra_headers,
        }
        if extra:
            headers.update(extra)
        self._config.auth.apply_to_headers(headers=headers)
        if self._config.box_ingress is not None:
            # Last, so nothing above can displace the token the gate reads.
            self._config.box_ingress.apply_to_headers(headers=headers)
        return headers

    async def _do_once(
        self,
        *,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        json_body: Any | None,
        headers: dict[str, str],
        client_timeout: aiohttp.ClientTimeout | None = None,
    ) -> Any:
        assert self._session is not None  # noqa: S101 — narrowed by the connected-state guard above
        # ``timeout=None`` in aiohttp DISABLES the timeout; to keep the session
        # default we must omit the kwarg entirely, so pass it only when set.
        extra: dict[str, Any] = {"timeout": client_timeout} if client_timeout is not None else {}
        try:
            async with self._session.request(
                method,
                url,
                ssl=self._ssl,
                params=params,
                json=json_body,
                headers=headers,
                # The daemon REST contract defines no redirects, so none is
                # followed: where a request goes is the caller's configuration
                # and never the answer's choice.
                allow_redirects=False,
                **extra,
            ) as resp:
                self._raise_on_gate_bounce(status=resp.status, content_type=resp.headers.get("Content-Type", ""))
                if resp.status == HTTPStatus.NO_CONTENT:
                    return None
                raw = await read_answer(resp=resp, url=url, max_bytes=MAX_JSON_BYTES)
                if HTTPStatus.OK <= resp.status < HTTPStatus.MULTIPLE_CHOICES:
                    return self._decode_answer(raw)
                # Error path — try problem+json first.
                payload = decode_json_or_none(raw=raw)
                problem = parse_problem(payload=payload)
                error = http_error_from_problem(
                    status=resp.status,
                    problem=problem,
                    raw_body=raw if problem is None else None,
                    method=method,
                    url=url,
                )
                if isinstance(error, LoomRateLimitedError):
                    error.retry_after_seconds = _retry_after(header=resp.headers.get("Retry-After"))
                raise error
        except aiohttp.ClientError as exc:
            msg = f"transport error talking to {url}: {exc}"
            raise LoomTransportError(msg) from exc
        except TimeoutError as exc:
            msg = f"request to {url} timed out"
            raise LoomTransportError(msg) from exc

    @staticmethod
    def _decode_body(raw: bytes) -> Any:
        """Decode a body to JSON, to its text when it is not JSON, or to ``None`` when empty."""
        if not raw:
            return None
        text = raw.decode("utf-8", errors="replace")
        try:
            return decode_json(raw=text)
        except json.JSONDecodeError:
            return text

    @staticmethod
    def _decode_answer(raw: bytes) -> Any:
        """
        Decode a success body; ``None`` when it is empty or not JSON.

        aiohttp's ``resp.json()`` guesses the content type; decoding the raw
        bytes keeps an answer readable whatever its label.
        """
        if not raw:
            return None
        try:
            return decode_json(raw=raw)
        except UnicodeDecodeError, json.JSONDecodeError:
            return None
