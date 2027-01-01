# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Both pairings against a real listener: certificate, polling, answers.

The six-digit code is bound to the certificate the client saw, so what the
client saw is measured here on a real TLS connection. Every answer leaves the
server in one write, the case in which aiohttp has handed the connection back
before the caller sees the response.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import ssl
from typing import Any

import pytest

from openccu_loom_client import (
    BaseLoomException,
    LoomHttpError,
    LoomTransportError,
    PairingFingerprintMismatchError,
    boxpairing,
    pairing,
    start_box_pairing,
    start_pairing,
)
from tests.helpers.raw_server import OPENSSL, RawAnswer, RawRequest, SelfSigned, raw_server, self_signed

needs_openssl = pytest.mark.skipif(OPENSSL is None, reason="needs the openssl command line tool")

_POLL_SECRET = "poll-secret-value"
_TOKEN = "token-secret-value"


async def _daemon(*, port: int, tls: bool, verify_tls: bool = False) -> Any:
    return await start_pairing(host="127.0.0.1", port=port, tls=tls, verify_tls=verify_tls, app="app", role="operator")


async def _box(*, port: int, tls: bool, verify_tls: bool = False) -> Any:
    return await start_box_pairing(host="127.0.0.1", port=port, tls=tls, verify_tls=verify_tls, app="app")


Start = Callable[..., Awaitable[Any]]
both = pytest.mark.parametrize("start", [_daemon, _box], ids=["daemon", "box"])


def _peer(
    *, fingerprint: str, polls: list[Any] | None = None, expires_in: Any = 300, interval: Any = 2, **more: Any
) -> Callable[[RawRequest], RawAnswer]:
    """Play the answering side; ``polls`` are the poll answers in order, the last one repeats."""
    queue = list(polls or [{"state": "pending"}])

    def handle(request: RawRequest) -> RawAnswer:
        if request.path.endswith("/info"):
            return RawAnswer(status=404)
        if request.method == "DELETE":
            return RawAnswer(status=204)
        if request.method == "POST":
            return RawAnswer.of_json(
                {
                    "id": "req1",
                    "poll": _POLL_SECRET,
                    "nonce": "aa" * 32,
                    "expires_in": expires_in,
                    "interval": interval,
                    "fingerprint": fingerprint,
                    **more,
                },
                status=202,
            )
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return answer if isinstance(answer, RawAnswer) else RawAnswer.of_json(answer)

    return handle


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> SelfSigned:
    return self_signed(directory=tmp_path_factory.mktemp("cert"))


@pytest.fixture(scope="module")
def other_certificate(tmp_path_factory: pytest.TempPathFactory) -> SelfSigned:
    return self_signed(directory=tmp_path_factory.mktemp("other-cert"))


@pytest.fixture
def trusted(certificate: SelfSigned, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the test certificate one the client's certificate check accepts."""
    context = ssl.create_default_context(cafile=str(certificate.cert_file))
    monkeypatch.setattr("aiohttp.connector._SSL_CONTEXT_VERIFIED", context)


@needs_openssl
class TestCertificate:
    @both
    async def test_the_certificate_the_answer_names_is_accepted_when_it_was_served(
        self, start: Start, certificate: SelfSigned
    ) -> None:
        async with raw_server(
            handler=_peer(fingerprint=certificate.fingerprint, polls=[{"state": "approved", "token": _TOKEN}]),
            context=certificate.context,
        ) as server:
            session = await start(port=server.port, tls=True)
            assert (await session.wait()).token == _TOKEN

    @both
    async def test_another_certificate_than_the_served_one_aborts_and_withdraws(
        self, start: Start, certificate: SelfSigned
    ) -> None:
        async with raw_server(handler=_peer(fingerprint="ab" * 32), context=certificate.context) as server:
            for _ in range(5):
                with pytest.raises(PairingFingerprintMismatchError):
                    await start(port=server.port, tls=True)
        assert [r.method for r in server.requests if not r.path.endswith("/info")] == ["POST", "DELETE"] * 5

    @both
    async def test_a_named_certificate_over_plain_http_aborts(self, start: Start) -> None:
        async with raw_server(handler=_peer(fingerprint="ab" * 32)) as server:
            with pytest.raises(PairingFingerprintMismatchError):
                await start(port=server.port, tls=False)

    @both
    async def test_plain_http_without_a_named_certificate_pairs(self, start: Start) -> None:
        async with raw_server(handler=_peer(fingerprint="")) as server:
            assert len((await start(port=server.port, tls=False)).code) == 6

    @both
    async def test_a_tls_connection_without_a_readable_certificate_aborts(
        self, start: Start, certificate: SelfSigned, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ssl.SSLObject, "getpeercert", lambda self, binary_form=False: None)
        for fingerprint in ("", certificate.fingerprint):
            async with raw_server(handler=_peer(fingerprint=fingerprint), context=certificate.context) as server:
                with pytest.raises(PairingFingerprintMismatchError):
                    await start(port=server.port, tls=True)

    @both
    @pytest.mark.usefixtures("trusted")
    async def test_a_checked_certificate_the_answer_does_not_name_pairs(
        self, start: Start, certificate: SelfSigned
    ) -> None:
        """A reverse proxy terminates TLS, and what it stands in front of serves plain HTTP."""
        async with raw_server(handler=_peer(fingerprint=""), context=certificate.context) as server:
            assert len((await start(port=server.port, tls=True, verify_tls=True)).code) == 6

    async def test_a_box_answering_over_unchecked_tls_names_its_certificate(self, certificate: SelfSigned) -> None:
        """An openccu-lite box leaves the fingerprint empty only for a request that reached it over plain HTTP."""
        async with raw_server(handler=_peer(fingerprint=""), context=certificate.context) as server:
            with pytest.raises(PairingFingerprintMismatchError):
                await _box(port=server.port, tls=True)

    async def test_a_daemon_behind_a_proxy_with_a_self_signed_certificate_pairs(self, certificate: SelfSigned) -> None:
        """
        The daemon documents a TLS-terminating proxy in front of its plain listener.

        A daemon that serves TLS itself puts its certificate into its own half
        of the code whatever the answer says, so leaving the name out of the
        answer makes the codes differ.
        """
        async with raw_server(handler=_peer(fingerprint=""), context=certificate.context) as server:
            assert len((await _daemon(port=server.port, tls=True)).code) == 6

    @both
    async def test_the_poll_goes_only_to_the_certificate_the_code_is_bound_to(
        self, start: Start, certificate: SelfSigned, other_certificate: SelfSigned
    ) -> None:
        async with raw_server(
            handler=_peer(fingerprint=certificate.fingerprint), context=certificate.context
        ) as server:
            session = await start(port=server.port, tls=True)
        async with raw_server(
            handler=_peer(fingerprint="", polls=[{"state": "approved", "token": _TOKEN}]),
            context=other_certificate.context,
        ) as other:
            session._base = session._base.replace(str(server.port), str(other.port))
            with pytest.raises(PairingFingerprintMismatchError):
                await session.wait()
            assert other.requests == [], "nothing may be sent to another certificate"

    async def test_an_unanswered_withdrawal_does_not_hide_the_mismatch(self, certificate: SelfSigned) -> None:
        peer = _peer(fingerprint="ab" * 32)

        def refuse_delete(request: RawRequest) -> RawAnswer:
            return RawAnswer(status=500) if request.method == "DELETE" else peer(request)

        async with raw_server(handler=refuse_delete, context=certificate.context) as server:
            with pytest.raises(PairingFingerprintMismatchError):
                await _daemon(port=server.port, tls=True)


@both
class TestPolling:
    async def test_a_peer_that_answers_pending_at_once_is_not_asked_in_a_tight_loop(self, start: Start) -> None:
        async with raw_server(handler=_peer(fingerprint="", interval=0)) as server:
            session = await start(port=server.port, tls=False)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(1.5):
                    await session.wait()
        assert len([r for r in server.requests if r.method == "GET" and not r.path.endswith("/info")]) <= 2

    @pytest.mark.parametrize("expires_in", [1, 10**9, 0])
    async def test_the_wait_ends_by_itself(
        self, start: Start, expires_in: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pairing, "_MIN_POLL_GAP_SECONDS", 0.05, raising=False)
        monkeypatch.setattr(pairing, "_DECISION_GRACE_SECONDS", 0.1, raising=False)
        monkeypatch.setattr(pairing, "_MAX_LIFETIME_SECONDS", 1.0, raising=False)
        async with raw_server(handler=_peer(fingerprint="", interval=0, expires_in=expires_in)) as server:
            session = await start(port=server.port, tls=False)
            async with asyncio.timeout(5):
                result = await session.wait()
        assert result.state == "expired"

    async def test_an_endless_interval_does_not_stretch_the_wait(
        self, start: Start, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pairing, "_DECISION_GRACE_SECONDS", 0.1, raising=False)
        async with raw_server(handler=_peer(fingerprint="", interval=10**9, expires_in=1)) as server:
            session = await start(port=server.port, tls=False)
            async with asyncio.timeout(5):
                assert (await session.wait()).state == "expired"


class TestAnswers:
    @both
    async def test_no_secret_is_in_a_repr(self, start: Start) -> None:
        async with raw_server(handler=_peer(fingerprint="", polls=[{"state": "approved", "token": _TOKEN}])) as server:
            session = await start(port=server.port, tls=False)
            result = await session.wait()
        assert result.token == _TOKEN
        text = f"{session!r} {result!r}"
        assert _POLL_SECRET not in text
        assert _TOKEN not in text
        assert session._client_nonce.hex() not in text
        assert repr(session._client_nonce) not in text

    @both
    @pytest.mark.parametrize(
        "answer",
        [
            {"token": _TOKEN},
            {"state": "approved", "token": {"x": _TOKEN}},
            [_TOKEN],
            RawAnswer(body=b"[" * 400_000),
            RawAnswer(body=b'{"state": "approved", "token": ' + b"9" * 5000 + b"}"),
            RawAnswer(body=b"not json"),
        ],
        ids=["no-state", "token-type", "list", "nested", "long-integer", "text"],
    )
    async def test_a_malformed_decision_is_this_packages_error_without_the_token(
        self, start: Start, answer: Any
    ) -> None:
        async with raw_server(handler=_peer(fingerprint="", polls=[answer])) as server:
            session = await start(port=server.port, tls=False)
            with pytest.raises(BaseLoomException) as err:
                async with asyncio.timeout(3):
                    await session.wait()
        chain, seen = err.value, []
        while chain is not None:
            seen.append(str(chain))
            chain = chain.__cause__ or chain.__context__
        assert not any(_TOKEN in text for text in seen)

    @both
    @pytest.mark.parametrize(
        "changed",
        [
            {"nonce": "zz"},
            {"fingerprint": "zz"},
            {"poll": "a\r\nb"},
            {"id": None, "nonce": None},
            {"expires_in": 1e999},
        ],
        ids=["nonce", "fingerprint", "poll", "missing", "infinite"],
    )
    async def test_a_malformed_request_answer_is_this_packages_error(
        self, start: Start, changed: dict[str, Any]
    ) -> None:
        async with raw_server(handler=_peer(**{"fingerprint": "", **changed})) as server:
            with pytest.raises(BaseLoomException) as err:
                async with asyncio.timeout(3):
                    await (await start(port=server.port, tls=False)).wait()
        assert _POLL_SECRET not in str(err.value)

    @both
    async def test_an_oversized_answer_is_refused(self, start: Start) -> None:
        async with raw_server(handler=lambda _r: RawAnswer(status=202, body=b" " * (3 << 20) + b"{}")) as server:
            with pytest.raises(LoomTransportError):
                await start(port=server.port, tls=False)

    @both
    async def test_a_redirect_is_not_followed(self, start: Start) -> None:
        async with raw_server(handler=_peer(fingerprint="")) as target:

            def redirect(request: RawRequest) -> RawAnswer:
                return RawAnswer(status=307, headers={"Location": f"http://127.0.0.1:{target.port}{request.path}"})

            async with raw_server(handler=redirect) as server:
                with pytest.raises(BaseLoomException):
                    await start(port=server.port, tls=False)
            assert target.requests == []

    async def test_a_redirected_poll_is_not_followed(self) -> None:
        async with raw_server(handler=_peer(fingerprint="")) as target:
            away = RawAnswer(status=307, headers={"Location": f"http://127.0.0.1:{target.port}/x"})
            async with raw_server(handler=_peer(fingerprint="", polls=[away])) as server:
                session = await _daemon(port=server.port, tls=False)
                with pytest.raises(LoomHttpError):
                    await session.wait()
            assert target.requests == []


def test_the_client_side_bounds_are_wider_than_the_peers() -> None:
    """Daemon and box keep a request for five minutes and ask for two seconds between polls."""
    assert pairing._MAX_LIFETIME_SECONDS >= 300
    assert pairing._MIN_POLL_GAP_SECONDS <= 2
    assert boxpairing.pairing is pairing
