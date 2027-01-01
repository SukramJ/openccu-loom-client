# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Common ground for all operation modules: the transport handle + helpers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
import logging
from typing import TYPE_CHECKING, Any, Final, TypeVar
from urllib.parse import quote
from uuid import uuid4

import aiohttp
from pydantic import BaseModel, ValidationError

from openccu_loom_client.exceptions import (
    LoomConflictError,
    LoomPathSegmentError,
    LoomSupersededError,
    LoomTransportError,
    LoomWriteOutcomeUnknownError,
)

if TYPE_CHECKING:
    from openccu_loom_client.transport.http import HttpTransport

_LOGGER: Final = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=BaseModel)

# Segments a URL parser resolves instead of sending; quoting leaves them as
# they are, and an empty one shifts every segment behind it.
_UNADDRESSABLE_SEGMENTS: Final = frozenset({"", ".", ".."})


def path_segment(value: str | int, /) -> str:
    """
    Return ``value`` as exactly one segment of a request path.

    Everything a path gives a meaning to (``/``, ``?``, ``#``, ``%``) is
    percent-encoded, so a name reaches the daemon as the name it is and the
    request stays on the route the caller chose. An empty value, ``.`` and
    ``..`` cannot be sent as a segment and raise
    :class:`LoomPathSegmentError`.

    The daemon routes on the decoded path (openccu-loom
    ``internal/north/rest/routing_decode.go``): an encoded ``/`` separates
    segments there, so a name with a slash is answered with 404.
    """
    text = str(value)
    if text in _UNADDRESSABLE_SEGMENTS:
        msg = f"{text!r} cannot be addressed at the daemon"
        raise LoomPathSegmentError(msg)
    return quote(text, safe="")


# The daemon's answer to a second request with the key of one it is still
# executing: 409 ``conflict`` with this title (openccu-loom
# ``internal/north/rest/middleware/idempotency.go``). An overtaken write has
# the same status and problem type and the title "Superseded by a newer write"
# (``internal/north/rest/handlers/write.go``).
_IN_FLIGHT_TITLE: Final = "Request already in flight"


def first_error(*, err: ValidationError) -> str:
    """Return where a payload first failed validation and why, without the value."""
    details = err.errors(include_url=False, include_context=False, include_input=False)[0]
    return f"{'.'.join(str(part) for part in details['loc'])}: {details['msg']}"[:200]


def once_headers() -> dict[str, str]:
    """
    Return the headers of a write the daemon must execute at most once.

    Goes with ``allow_retry=False``. That alone stops only this package's
    repeat: aiohttp itself sends a PUT a second time when the connection
    drops before the answer. The second request carries the same key, and the
    daemon answers it from the first one instead of running it again
    (``middleware.Idempotency``, mounted for every mutating route).
    """
    return {"Idempotency-Key": uuid4().hex}


@contextmanager
def ccu_write(*, once: bool = False) -> Iterator[None]:
    """
    Raise the 409 of a write to the CCU as :class:`LoomSupersededError`.

    On the routes that write values to the CCU, the daemon answers 409 only
    for a write a newer one overtook. A locked channel or a missing edit lock
    has the same problem type ``conflict`` with status 423 and stays a plain
    :class:`LoomConflictError`.

    A write sent with :func:`once_headers` can meet itself: the daemon
    answers 409 when the connection was lost and the write arrived again while
    the first one was still running. That is
    :class:`LoomWriteOutcomeUnknownError`. So is, for a write sent ``once``,
    an answer that did not come in time or a connection that ended before it.
    """
    try:
        yield
    except LoomTransportError as err:
        # A connection that never came about is no lost answer.
        if (
            not once
            or not isinstance(err.__cause__, (TimeoutError, aiohttp.ServerDisconnectedError))
            or isinstance(err.__cause__, aiohttp.ConnectionTimeoutError)
        ):
            raise
        msg = f"the daemon did not answer the write; whether it took effect is not known ({err})"
        raise LoomWriteOutcomeUnknownError(msg) from err
    except LoomConflictError as err:
        if err.status != HTTPStatus.CONFLICT:
            raise
        if err.problem is not None and err.problem.title == _IN_FLIGHT_TITLE:
            msg = (
                "the connection was lost while the daemon was executing the write; whether it took effect is not known"
            )
            raise LoomWriteOutcomeUnknownError(msg) from err
        raise LoomSupersededError(
            status=err.status, problem=err.problem, raw_body=err.raw_body, method=err.method, url=err.url
        ) from err


class _OperationsBase:
    """Holds the transport handle the concrete modules use, plus shared helpers."""

    __slots__ = ("_transport",)

    def __init__(self, *, transport: HttpTransport) -> None:
        self._transport = transport

    async def _request_list(
        self,
        *,
        method: str,
        path: str,
        model: type[_ModelT],
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        allow_retry: bool | None = None,
        skip_unusable: bool = False,
    ) -> list[_ModelT]:
        """
        Run a request whose body is a JSON array and validate each item.

        Centralises the null-guard (a daemon returning ``null`` / a non-list
        for an empty collection then yields ``[]`` instead of crashing — the
        B7 fragility class) and the per-item ``model_validate`` the operation
        modules repeat ~20×.

        ``skip_unusable`` leaves out an item that does not validate instead of
        failing the whole list. Only for a caller that does not take a missing
        item for a deleted one.
        """
        payload = await self._transport.request(
            method=method, path=path, params=params, json_body=json_body, allow_retry=allow_retry
        )
        items = payload if isinstance(payload, list) else []
        if not skip_unusable:
            return [model.model_validate(item) for item in items]
        usable: list[_ModelT] = []
        for item in items:
            try:
                usable.append(model.model_validate(item))
            except ValidationError as err:
                _LOGGER.warning("%s: one %s left out, %s", path, model.__name__, first_error(err=err))
        return usable

    @staticmethod
    def _to_json_body(model: BaseModel) -> Any:
        """
        Serialise a request model to a JSON-ready body (drops unset fields).

        ``by_alias=True`` is not cosmetic: the generator renames every
        field colliding with a Python keyword, so ``AlarmOutput``'s
        ``class`` becomes ``class_``, and a ``from`` becomes ``from_``. Dumping by field name sent the daemon
        ``{"class_": …}`` for a property its schema requires as
        ``class`` — the wire name is the alias, always.
        """
        return model.model_dump(mode="json", by_alias=True, exclude_none=True)
