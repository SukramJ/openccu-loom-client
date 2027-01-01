# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Client token pairing against the daemon (its ADR 0076).

Instead of copying a bearer token by hand, the client asks the daemon
unauthenticated, both sides independently derive the same six-digit code,
a human shows that code to the daemon's administrator, and the
administrator approves by typing it into the daemon's tokens panel. The
approved token arrives on the next poll.

A daemon from api 21.32.0 on lets a program announce that it confirms its
token. This client does so by itself: a poll whose answer was lost is then
repeated, and a token that never arrived is revoked by the daemon. An older
daemon sends the token exactly once.

The code is bound to the TLS certificate this client actually saw: it is
six digits of ``SHA-256(nonce ‖ client_nonce ‖ fingerprint)``, where the
client commits to ``client_nonce`` (as its SHA-256) before it learns the
daemon's ``nonce`` and reveals it with the first poll. A daemon answer
naming a certificate the connection was not served with aborts the
attempt — the code would authenticate the interceptor. Without a certificate
check (``verify_tls=False``) every further request of the attempt goes only to
the certificate the first one saw.

Pairing runs BEFORE any credential exists, so it takes the transport
knobs directly instead of a :class:`~openccu_loom_client.config.LoomConfig`
(whose ``auth`` is required); the approved token then feeds one::

    session = await start_pairing(
        host="loom.local",
        app="openccu-loom-client",
        instance=socket.gethostname(),
        role="operator",
        purpose="Home Assistant device control",
    )
    show_to_user(session.code)          # the six digits
    result = await session.wait()       # blocks until decided / expired
    if result.state == "approved":
        config = LoomConfig(host="loom.local", auth=BearerAuth(token=result.token))
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
from dataclasses import dataclass, field
import hashlib
from http import HTTPStatus
import logging
import secrets
from typing import TYPE_CHECKING, Any, Final, Self
from urllib.parse import quote

import aiohttp
from pydantic import BaseModel, ValidationError

from openccu_loom_client.capabilities import Capability
from openccu_loom_client.config import (
    DEFAULT_BASE_PATH,
    DEFAULT_HTTP_PORT,
    DEFAULT_HTTPS_PORT,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    build_base_url,
)
from openccu_loom_client.exceptions import (
    BaseLoomException,
    LoomPairingSlowDownError,
    LoomTransportError,
    http_error_from_problem,
    parse_problem,
)
from openccu_loom_client.probe import probe_daemon
from openccu_loom_client.transport.body import MAX_SMALL_BYTES, decode_json_or_none, read_answer
from openccu_loom_client.wire.rest import PairingAnswer, PairingResult as WirePairingResult

if TYPE_CHECKING:
    from aiohttp.connector import Connection
    from aiohttp.tracing import Trace

__all__ = [
    "PAIRING_FINGERPRINT_MISMATCH",
    "PairingFingerprintMismatchError",
    "PairingResult",
    "PairingSession",
    "derive_pairing_code",
    "start_pairing",
]

_LOGGER: Final = logging.getLogger(__name__)

# One long poll per wait() iteration; the daemon caps at 30.
_LONG_POLL_SECONDS: Final = 25
# Ceiling for one HTTP round trip including the long poll.
_POLL_TIMEOUT_SECONDS: Final = 40.0

# Bounds on what a peer may ask for. Daemon and box both announce a poll every
# 2 seconds and a lifetime of 300 (``internal/pairing`` in either repository).
_MIN_POLL_GAP_SECONDS = 1.0
_MAX_LIFETIME_SECONDS = 900.0
# How long past the lifetime a decision can still be read: the daemon keeps a
# decided request for at least a minute.
_DECISION_GRACE_SECONDS = 60.0

# How long to look for the daemon's capabilities before asking without them.
_PROBE_SECONDS: Final = 5.0
# How many polls in a row may get no answer when a lost one can be repeated.
_MAX_LOST_POLLS: Final = 3
# How long to try the confirmation. The daemon keeps an unconfirmed token for
# at least a minute after it was first fetched.
_CONFIRM_SECONDS = 60.0

PAIRING_FINGERPRINT_MISMATCH: Final = (
    "pairing aborted: the certificate the daemon reports differs from the one this "
    "connection saw — possible interception"
)
_CERTIFICATE_UNREADABLE: Final = "pairing aborted: the certificate of this TLS connection could not be read"
_CERTIFICATE_CHANGED: Final = (
    "pairing aborted: this connection was served with another certificate than the one the code is bound to"
)


def derive_pairing_code(*, nonce: bytes, client_nonce: bytes, fingerprint: bytes) -> str:
    """
    Compute the six digits both sides derive.

    First four bytes of ``SHA-256(nonce ‖ client_nonce ‖ fingerprint)``,
    big-endian, modulo one million, zero-padded — the daemon's
    ``internal/pairing.Code`` verbatim.
    """
    digest = hashlib.sha256(nonce + client_nonce + fingerprint).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 1_000_000:06d}"


class PairingFingerprintMismatchError(LoomTransportError):
    """The daemon's answer names a certificate this connection did not serve."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PairingResult:
    """The terminal answer of a pairing request."""

    state: str
    """``approved``, ``rejected`` or ``expired``."""

    token: str | None = field(default=None, repr=False)
    """The API token — set only when ``approved``."""

    subject: str | None = None
    """The name the daemon keeps the token under."""

    role: str | None = None
    """The role the token holds."""


class PeerConnector(aiohttp.TCPConnector):
    """
    A connector that knows the certificate its connection was served with.

    It is read when the connection is made: once an answer has arrived
    completely, aiohttp has given the connection back and the response no
    longer leads to it. With ``only``, a connection served with any other
    certificate is closed before a request goes out on it.
    """

    def __init__(self, *, verify_tls: bool, only: bytes = b"") -> None:
        """Set up the connector; ``only`` is the SHA-256 of the one accepted certificate."""
        super().__init__(ssl=verify_tls)
        self._only_fingerprint: Final = only
        self.seen_fingerprint = b""
        """SHA-256 of the certificate of the last connection, ``b""`` over plain HTTP or when unreadable."""

    async def connect(  # kwonly: disable — aiohttp's signature
        self,
        req: aiohttp.ClientRequest,
        traces: list[Trace],
        timeout: aiohttp.ClientTimeout,  # noqa: ASYNC109 — aiohttp's signature
    ) -> Connection:
        """Connect and note the certificate."""
        connection = await super().connect(req, traces, timeout)
        self.seen_fingerprint = _certificate_fingerprint(connection=connection)
        if self._only_fingerprint and self.seen_fingerprint != self._only_fingerprint:
            connection.close()
            raise PairingFingerprintMismatchError(_CERTIFICATE_CHANGED)
        return connection


def _certificate_fingerprint(*, connection: Connection) -> bytes:
    """Return the SHA-256 of the certificate the peer served, or ``b""`` when there is none to read."""
    if (transport := connection.transport) is None:
        return b""
    if (ssl_object := transport.get_extra_info("ssl_object")) is None:
        return b""
    der = ssl_object.getpeercert(binary_form=True)
    return hashlib.sha256(der).digest() if der else b""


def check_certificate(*, reported: bytes, seen: bytes, tls: bool, unnamed_allowed: bool) -> None:
    """
    Compare the certificate an answer names with the one the connection was served with.

    The code is derived from the certificate the peer binds to, so it only
    says something about this connection when both are the same. Raises
    :class:`PairingFingerprintMismatchError` when the answer names one this
    connection did not see — none seen included —, when a TLS connection's
    certificate could not be read, and when a TLS peer names none although
    ``unnamed_allowed`` is off.
    """
    if reported != seen and (reported or not unnamed_allowed):
        raise PairingFingerprintMismatchError(PAIRING_FINGERPRINT_MISMATCH)
    if tls and not seen:
        raise PairingFingerprintMismatchError(_CERTIFICATE_UNREADABLE)


@dataclass(slots=True, kw_only=True)
class PollSchedule:
    """When to poll next, and when to stop: the peer's numbers within this package's bounds."""

    gap: float
    """Least seconds from one poll to the next."""

    deadline: float
    """Loop time after which no poll is sent."""

    @classmethod
    def start(cls, *, expires_in: float, interval: float) -> Self:
        """
        Begin at the answer to the request.

        The deadline lies past ``expires_in``, because the peer keeps a decided
        request readable for a while and says ``expired`` itself. A lifetime
        that is missing or not positive counts as the longest one.
        """
        lifetime = min(expires_in, _MAX_LIFETIME_SECONDS) if expires_in > 0 else _MAX_LIFETIME_SECONDS
        return cls(
            # This order, so an interval that is not a number falls back to the least gap.
            gap=max(_MIN_POLL_GAP_SECONDS, interval),
            deadline=asyncio.get_running_loop().time() + lifetime + _DECISION_GRACE_SECONDS,
        )

    @property
    def over(self) -> bool:
        """Whether the time for polling has passed."""
        return asyncio.get_running_loop().time() >= self.deadline

    async def pause(self, *, since: float) -> None:
        """
        Sleep until ``gap`` seconds after ``since``, but not past the deadline.

        A long poll that ran its time is past the gap already and is followed
        at once.
        """
        now = asyncio.get_running_loop().time()
        await asyncio.sleep(max(0.0, min(since + self.gap, self.deadline) - now))


def is_poll_secret(*, value: str) -> bool:
    """Report whether a peer's poll secret can stand in a request header."""
    return bool(value) and value.isascii() and value.isprintable()


@dataclass(slots=True, kw_only=True)
class PairingSession:
    """One running pairing attempt; created by :func:`start_pairing`."""

    code: str
    """The six digits to show the human who talks to the administrator."""

    expires_in: int
    """Seconds the request stays valid without a decision."""

    _base: str
    _verify_tls: bool
    _request_id: str
    _poll_secret: str = field(repr=False)
    _client_nonce: bytes = field(repr=False)
    _schedule: PollSchedule = field(repr=False)
    # The certificate every further connection must be served with; empty when
    # the certificate check or plain HTTP leaves nothing to hold on to.
    _only_fingerprint: bytes = field(repr=False)
    # Whether the daemon was told that this client confirms its token.
    _confirms: bool = field(default=False)
    _revealed: bool = field(default=False)

    def _connector(self) -> PeerConnector:
        return PeerConnector(verify_tls=self._verify_tls, only=self._only_fingerprint)

    @property
    def _url(self) -> str:
        return f"{self._base}/pairing/{quote(self._request_id, safe='')}"

    async def wait(self) -> PairingResult:
        """
        Poll until the administrator decides or the request expires.

        Returns the terminal :class:`PairingResult`; ``state`` is
        ``approved`` (with ``token``), ``rejected`` or ``expired`` — the last
        one also when the daemon keeps answering ``pending`` past the request's
        lifetime, or has revoked the token before it was confirmed. Transport
        errors raise, and so does an answer this client cannot read. Towards a
        daemon that takes a confirmation, a few lost answers in a row are asked
        for again first, and the token is confirmed before this returns.
        """
        headers = {"Authorization": f"Pairing {self._poll_secret}"}
        timeout = aiohttp.ClientTimeout(total=_POLL_TIMEOUT_SECONDS)
        with _as_transport_error(what="pairing poll", base=self._base):
            return await self._poll(headers=headers, client_timeout=timeout)

    async def _poll(self, *, headers: dict[str, str], client_timeout: aiohttp.ClientTimeout) -> PairingResult:
        """Run the poll loop of :meth:`wait`."""
        loop = asyncio.get_running_loop()
        async with aiohttp.ClientSession(connector=self._connector(), timeout=client_timeout) as session:
            lost = 0
            while not self._schedule.over:
                params = {"wait": str(_LONG_POLL_SECONDS)}
                if not self._revealed:
                    params["client_nonce"] = self._client_nonce.hex()
                asked_at = loop.time()
                try:
                    async with session.get(self._url, params=params, headers=headers, allow_redirects=False) as resp:
                        raw = await read_answer(resp=resp, url=self._url, max_bytes=MAX_SMALL_BYTES)
                except aiohttp.ClientError, TimeoutError:
                    # The lost answer may have been the one with the token.
                    lost += 1
                    if not self._confirms or lost > _MAX_LOST_POLLS:
                        raise
                    await self._schedule.pause(since=loop.time())
                    continue
                lost = 0
                payload = decode_json_or_none(raw=raw)
                if resp.status != HTTPStatus.OK:
                    error = http_error_from_problem(
                        status=resp.status,
                        problem=parse_problem(payload=payload),
                        raw_body=None,
                        method="GET",
                        url=self._url,
                    )
                    if isinstance(error, LoomPairingSlowDownError):
                        await self._schedule.pause(since=loop.time())
                        continue
                    raise error
                self._revealed = True
                result = _parse(model=WirePairingResult, payload=payload, what="pairing poll")
                if result.state != "pending":
                    if (
                        self._confirms
                        and result.token
                        and not await self._confirm(session=session, headers=headers, token=result.token)
                    ):
                        return PairingResult(state="expired")
                    return PairingResult(
                        state=result.state.value, token=result.token, subject=result.subject, role=result.role
                    )
                await self._schedule.pause(since=asked_at)
        return PairingResult(state="expired")

    async def _confirm(self, *, session: aiohttp.ClientSession, headers: dict[str, str], token: str) -> bool:
        """
        Tell the daemon that the token arrived; report whether the token is good.

        Repeated until it is answered, because the daemon revokes a token that
        is not confirmed. Raises :class:`LoomTransportError` when that fails:
        the token would stop working a moment later.
        """
        loop = asyncio.get_running_loop()
        give_up = loop.time() + _CONFIRM_SECONDS
        url = f"{self._url}/confirm"
        while True:
            with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                async with session.post(url, headers=headers, allow_redirects=False) as resp:
                    await read_answer(resp=resp, url=url, max_bytes=MAX_SMALL_BYTES)
                if resp.status == HTTPStatus.NO_CONTENT:
                    return True
                if resp.status == HTTPStatus.NOT_FOUND:
                    # Revoked, or the daemon restarted: that forgets the request
                    # and keeps the token. Only the token itself can tell.
                    me = f"{self._base}/auth/me"
                    async with session.get(
                        me, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False
                    ) as resp:
                        await read_answer(resp=resp, url=me, max_bytes=MAX_SMALL_BYTES)
                    if resp.status == HTTPStatus.UNAUTHORIZED:
                        return False
                    if resp.status == HTTPStatus.OK:
                        return True
            if loop.time() + self._schedule.gap >= give_up:
                msg = "the daemon did not take the confirmation of the paired token; pair again"
                raise LoomTransportError(msg)
            await asyncio.sleep(self._schedule.gap)

    async def withdraw(self) -> None:
        """Give the request up; the admin card drops it immediately."""
        headers = {"Authorization": f"Pairing {self._poll_secret}"}
        timeout = aiohttp.ClientTimeout(total=DEFAULT_REQUEST_TIMEOUT_SECONDS)
        with _as_transport_error(what="pairing withdrawal", base=self._base):
            async with (
                aiohttp.ClientSession(connector=self._connector(), timeout=timeout) as session,
                session.delete(self._url, headers=headers, allow_redirects=False) as resp,
            ):
                raw = await read_answer(resp=resp, url=self._url, max_bytes=MAX_SMALL_BYTES)
        if resp.status not in (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_FOUND):
            raise http_error_from_problem(
                status=resp.status,
                problem=parse_problem(payload=decode_json_or_none(raw=raw)),
                raw_body=None,
                method="DELETE",
                url=self._url,
            )


def _parse[ModelT: BaseModel](*, model: type[ModelT], payload: Any, what: str) -> ModelT:
    """
    Validate an answer, or raise :class:`LoomTransportError` without any of it.

    pydantic's own error quotes the input, which holds the poll secret or the
    token.
    """
    with contextlib.suppress(ValidationError):
        return model.model_validate(payload)
    msg = f"{what} got an answer this client cannot read"
    raise LoomTransportError(msg)


@contextlib.contextmanager
def _as_transport_error(*, what: str, base: str) -> Iterator[None]:
    """
    Turn a connection-level failure into :class:`LoomTransportError`.

    aiohttp raises its own classes for a refused connection, a TLS handshake
    against a plain-HTTP daemon, or a timeout. A caller that handles this
    package's exceptions — Home Assistant's config flow maps
    :class:`LoomTransportError` to "cannot connect" — had no branch for them.
    """
    try:
        yield
    except (aiohttp.ClientError, TimeoutError) as exc:
        msg = f"{what} at {base} failed: {type(exc).__name__}: {exc}"
        raise LoomTransportError(msg) from exc


async def _takes_confirmation(*, host: str, port: int | None, tls: bool, verify_tls: bool, base_path: str) -> bool:
    """
    Report whether the daemon lists :attr:`Capability.PAIRING_CONFIRM`.

    An older daemon refuses the announcement as an unknown field, so it has to
    be known beforehand. Any failure here counts as no: the request that
    follows says itself what is wrong.
    """
    with contextlib.suppress(BaseLoomException, TimeoutError):
        async with asyncio.timeout(_PROBE_SECONDS):
            probe = await probe_daemon(host=host, port=port, tls=tls, verify_tls=verify_tls, base_path=base_path)
        return Capability.PAIRING_CONFIRM in probe.capabilities
    return False


async def start_pairing(
    *,
    host: str,
    app: str,
    role: str,
    port: int | None = None,
    tls: bool = True,
    verify_tls: bool = True,
    base_path: str = DEFAULT_BASE_PATH,
    app_version: str = "",
    instance: str = "",
    name: str = "",
    purpose: str = "",
) -> PairingSession:
    """
    Ask the daemon for a token; returns the session carrying the code.

    ``role`` is ``viewer`` or ``operator`` — the daemon never pairs
    ``admin``. Raises the mapped problem exception when the daemon
    refuses (:class:`~openccu_loom_client.exceptions.LoomPairingOffError`,
    :class:`~openccu_loom_client.exceptions.LoomPairingNotLocalError`,
    rate limits), :class:`LoomTransportError` when it cannot be reached or
    its answer cannot be read, and :class:`PairingFingerprintMismatchError`
    when the daemon's answer names a certificate this connection did not see
    or the certificate of a TLS connection could not be read.
    """
    resolved_port = port if port is not None else (DEFAULT_HTTPS_PORT if tls else DEFAULT_HTTP_PORT)
    base = build_base_url(scheme="https" if tls else "http", host=host, port=resolved_port, path=base_path)
    client_nonce = secrets.token_bytes(32)
    commit = hashlib.sha256(client_nonce).hexdigest()
    confirms = await _takes_confirmation(host=host, port=port, tls=tls, verify_tls=verify_tls, base_path=base_path)
    ask: dict[str, Any] = {
        "app": app,
        "app_version": app_version,
        "instance": instance,
        "name": name,
        "role": role,
        "purpose": purpose,
        "commit": commit,
    }
    if confirms:
        ask["confirm"] = True
    url = f"{base}/pairing"
    timeout = aiohttp.ClientTimeout(total=DEFAULT_REQUEST_TIMEOUT_SECONDS)
    connector = PeerConnector(verify_tls=verify_tls)
    with _as_transport_error(what="pairing request", base=base):
        async with (
            aiohttp.ClientSession(connector=connector, timeout=timeout) as session,
            session.post(url, json=ask, allow_redirects=False) as resp,
        ):
            raw = await read_answer(resp=resp, url=url, max_bytes=MAX_SMALL_BYTES)
    seen = connector.seen_fingerprint
    payload = decode_json_or_none(raw=raw)
    if resp.status != HTTPStatus.ACCEPTED:
        raise http_error_from_problem(
            status=resp.status,
            problem=parse_problem(payload=payload),
            raw_body=None,
            method="POST",
            url=url,
        )
    answer = _parse(model=PairingAnswer, payload=payload, what="pairing request")
    try:
        nonce = bytes.fromhex(answer.nonce)
        reported = bytes.fromhex(answer.fingerprint)
    except ValueError:
        nonce = reported = b""
    if not nonce or not is_poll_secret(value=answer.poll):
        msg = "pairing request got an answer this client cannot read"
        raise LoomTransportError(msg)
    # The code uses the fingerprint the daemon binds to, because both sides
    # must hash the same bytes; the check below makes it the one this
    # connection was served with.
    pairing_session = PairingSession(
        code=derive_pairing_code(nonce=nonce, client_nonce=client_nonce, fingerprint=reported),
        expires_in=answer.expires_in,
        _base=base,
        _verify_tls=verify_tls,
        _request_id=answer.id,
        _poll_secret=answer.poll,
        _client_nonce=client_nonce,
        _schedule=PollSchedule.start(expires_in=answer.expires_in, interval=answer.interval),
        _only_fingerprint=b"" if verify_tls else seen,
        _confirms=confirms,
    )
    try:
        # A daemon names no certificate only when it serves plain HTTP; TLS on
        # this side is then a reverse proxy's, a setup it documents. A daemon
        # that does serve TLS hashes its certificate into its own code whether
        # or not the answer still names it when it arrives here.
        check_certificate(reported=reported, seen=seen, tls=tls, unnamed_allowed=True)
    except PairingFingerprintMismatchError:
        # Best effort: the request expires on its own either way.
        with contextlib.suppress(BaseLoomException):
            await pairing_session.withdraw()
        raise
    if tls and not reported and not verify_tls:
        _LOGGER.warning(
            "the pairing code of %s is not bound to a certificate: a proxy in front of the daemon serves TLS, "
            "and the certificate check is off",
            host,
        )
    return pairing_session
