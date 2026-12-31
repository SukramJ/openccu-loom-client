# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
A small HTTP server that decides itself how its answers go out.

``aiohttp.web`` writes headers and body as it sees fit. Some behaviour of the
client depends on it — an answer that arrives in one piece is read to its end
before the caller sees the response — so this server writes each answer with
exactly one ``write``, over plain TCP or TLS.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import shutil
import ssl
import subprocess
from typing import Any
from urllib.parse import parse_qsl, urlsplit

OPENSSL = shutil.which("openssl")


@dataclass(slots=True)
class RawRequest:
    """One request as the server read it."""

    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes


@dataclass(slots=True)
class RawAnswer:
    """What the server writes back, in one piece."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of_json(cls, payload: Any, *, status: int = 200) -> RawAnswer:
        """Build a JSON answer."""
        return cls(status=status, body=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})


Handler = Callable[[RawRequest], RawAnswer]


@dataclass(slots=True)
class RawServer:
    """The running server; ``requests`` records what arrived."""

    port: int
    requests: list[RawRequest] = field(default_factory=list)


@contextlib.asynccontextmanager
async def raw_server(*, handler: Handler, context: ssl.SSLContext | None = None) -> AsyncIterator[RawServer]:
    """Serve ``handler`` on a free port of 127.0.0.1."""
    running = RawServer(port=0)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            request_line, *lines = head.rstrip("\r\n").split("\r\n")
            method, target, _version = request_line.split(" ", 2)
            headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
            split = urlsplit(target)
            request = RawRequest(
                method=method,
                path=split.path,
                query=dict(parse_qsl(split.query)),
                headers=headers,
                body=await reader.readexactly(int(headers.get("content-length", "0"))),
            )
            running.requests.append(request)
            answer = handler(request)
            head_lines = [
                f"HTTP/1.1 {answer.status} Answer",
                f"Content-Length: {len(answer.body)}",
                "Connection: close",
                *(f"{name}: {value}" for name, value in answer.headers.items()),
            ]
            writer.write("\r\n".join(head_lines).encode() + b"\r\n\r\n" + answer.body)
            await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError, ssl.SSLError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    running.port = server.sockets[0].getsockname()[1]
    try:
        yield running
    finally:
        server.close()


@dataclass(frozen=True, slots=True)
class SelfSigned:
    """A self-signed certificate for 127.0.0.1 with its fingerprint."""

    context: ssl.SSLContext
    cert_file: Path
    fingerprint: str


def self_signed(*, directory: Path) -> SelfSigned:
    """Create a certificate below ``directory`` with the ``openssl`` command line tool."""
    directory.mkdir(parents=True, exist_ok=True)
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(  # noqa: S603 — fixed argv, no shell, test-only
        [
            str(OPENSSL),
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    return SelfSigned(context=context, cert_file=cert, fingerprint=hashlib.sha256(der).hexdigest())
