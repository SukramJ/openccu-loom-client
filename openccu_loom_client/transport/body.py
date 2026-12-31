# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Taking an answer's body into memory: how much of it, and which JSON.

The one reader for every answer this package takes — the daemon's REST
answers, error bodies, downloads, the probe and both pairings. Sizes count
after decompression, because that is what ends up in memory.
"""

from __future__ import annotations

from http import HTTPStatus
from io import BytesIO
import json
import math
from typing import Any, Final, NoReturn

import aiohttp

from openccu_loom_client.exceptions import LoomUnusableAnswerError

# A JSON answer. The largest is ``GET /snapshot``: the daemon's notes put it at
# 60 MB for an installation of 80 000 data points
# (``notes/reference/external-client-asks.md``), and this leaves four times that.
MAX_JSON_BYTES: Final = 256 * 1024 * 1024

# An error body, ``/info`` and the pairing answers: a few KiB each. The daemon
# takes request bodies up to the same size.
MAX_SMALL_BYTES: Final = 1024 * 1024

_CHUNK_BYTES: Final = 64 * 1024


async def read_capped(*, resp: aiohttp.ClientResponse, url: str, max_bytes: int | None, cut: bool = False) -> bytes:
    """
    Read a body of at most ``max_bytes`` into memory.

    A larger one raises :class:`LoomUnusableAnswerError`, or with ``cut`` ends
    at the limit. Either way the connection is closed instead of draining the
    rest. ``max_bytes=None`` reads without a limit.
    """
    if max_bytes is None:
        return await resp.read()
    # getvalue() hands the buffer over without copying it, so a large download
    # is held once.
    buffer = BytesIO()
    async for chunk in resp.content.iter_chunked(_CHUNK_BYTES):
        room = max_bytes - buffer.tell()
        if len(chunk) <= room:
            buffer.write(chunk)
            continue
        resp.close()
        if cut:
            buffer.write(chunk[:room])
            break
        msg = f"answer from {url} is larger than the {max_bytes} bytes this client takes"
        raise LoomUnusableAnswerError(msg)
    return buffer.getvalue()


async def read_answer(*, resp: aiohttp.ClientResponse, url: str, max_bytes: int | None) -> bytes:
    """
    Read a body by what the status makes of it.

    A success may hold ``max_bytes``. Anything else is an error body: it is
    cut at :data:`MAX_SMALL_BYTES`, so an oversized one still reaches the
    caller with its status.
    """
    if HTTPStatus.OK <= resp.status < HTTPStatus.MULTIPLE_CHOICES:
        return await read_capped(resp=resp, url=url, max_bytes=max_bytes)
    limit = MAX_SMALL_BYTES if max_bytes is None else min(max_bytes, MAX_SMALL_BYTES)
    return await read_capped(resp=resp, url=url, max_bytes=limit, cut=True)


def decode_json(*, raw: bytes | str) -> Any:
    """
    Decode JSON text.

    Text that is not JSON raises :class:`UnicodeDecodeError` or
    :class:`json.JSONDecodeError`. JSON this client cannot carry on — nested
    deeper than the interpreter follows, or with a number JSON does not have
    (``NaN``, ``Infinity``) or Python does not read — raises
    :class:`LoomUnusableAnswerError`.
    """
    text = raw if isinstance(raw, str) else raw.decode("utf-8")
    try:
        return json.loads(text, parse_constant=_refuse_constant, parse_float=_finite_float)
    except json.JSONDecodeError:
        raise
    except ValueError, RecursionError:
        # Raised below instead of here, so no part of the answer travels in a chained error.
        pass
    msg = "the JSON is nested too deeply or holds a number outside the range of JSON"
    raise LoomUnusableAnswerError(msg)


def decode_json_or_none(*, raw: bytes) -> Any:
    """Decode a JSON body, or return ``None`` for an empty one and for anything unreadable."""
    if not raw:
        return None
    try:
        return decode_json(raw=raw)
    except UnicodeDecodeError, json.JSONDecodeError, LoomUnusableAnswerError:
        return None


def _refuse_constant(name: str) -> NoReturn:  # kwonly: disable
    """Refuse ``NaN``, ``Infinity`` and ``-Infinity``, which ``json`` takes by default."""
    raise ValueError(name)


def _finite_float(text: str) -> float:  # kwonly: disable
    """Read a float, refusing one that overflows to infinity."""
    if math.isinf(value := float(text)):
        raise ValueError(text)
    return value
