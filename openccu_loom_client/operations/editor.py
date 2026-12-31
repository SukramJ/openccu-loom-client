# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
Relay the daemon's device editor component (openccu-loom ADR 0089).

An embedding integration serves the editor's web component from its own
origin and forwards the component's REST calls to the daemon. Everything
HTTP-shaped about that relay lives here, so the integration only maps its
own concepts (who is asking, which CCU the device belongs to) onto it:

- :meth:`EditorOperations.manifest` reads where the module is and which
  calls it makes;
- :func:`route_allowed` is the daemon's rule for whether a call is one of
  them;
- :meth:`EditorOperations.relay` forwards a covered call and hands back the
  daemon's status and body, whatever the status;
- :meth:`EditorOperations.fetch_module` reads the module from the daemon's
  origin;
- :meth:`EditorOperations.resolve_central` names the daemon central of a CCU
  serial;
- :meth:`EditorOperations.open_stream` relays the daemon's event stream for
  one central, frame by frame, as the component parses it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import unquote

from openccu_loom_client.exceptions import (
    LoomEditorCentralUnresolvedError,
    LoomEditorModuleUrlError,
    LoomEditorRouteRefusedError,
    LoomNotFoundError,
)
from openccu_loom_client.on_behalf_of import ON_BEHALF_OF_HEADER
from openccu_loom_client.operations._base import _OperationsBase, once_headers
from openccu_loom_client.operations.system import SystemOperations
from openccu_loom_client.transport.http import DEVICE_CENTRAL_QUERY
from openccu_loom_client.transport.ws import WsTransport
from openccu_loom_client.wire.rest import EditorComponentManifest, EditorRoute

if TYPE_CHECKING:
    from openccu_loom_client.config import LoomConfig
    from openccu_loom_client.transport.http import HttpTransport

# Where the daemon serves the editor module (``EditorComponentManifest.module_url``).
_MODULE_PATH_PREFIX: Final = "/app/component/"
_MODULE_SUFFIX: Final = ".js"

# Ceiling on the module download. A built web component is a few hundred
# kilobytes; the cap only bounds what a misbehaving daemon can make the host
# buffer.
_MODULE_MAX_BYTES: Final = 16 * 1024 * 1024

# The headers a relayed call carries from the component, compared
# case-insensitively. Everything else is left out: the credential headers, the
# host and the framing are the transport's, and ``X-On-Behalf-Of`` names the
# person only the relay knows. The editor itself sends ``Content-Type`` and
# ``X-Edit-Token``, without which the daemon refuses a configuration write
# (openccu-loom ``assets/ui/src/lib/api/client.ts``).
_FORWARDED_HEADERS: Final = frozenset(
    {"accept", "accept-language", "content-type", "idempotency-key", "if-match", "x-edit-token"}
)

# Path segments that would move a call out of the route that covered it.
_DOT_SEGMENTS: Final = frozenset({".", ".."})

# What the editor stream subscribes to: everything, as the daemon's own UI
# does — the component picks the frames it renders.
_STREAM_TOPICS: Final = ("*",)

EditorFrameHandler = Callable[[dict[str, Any]], None]
"""Receives each frame of an :class:`EditorFrameStream`, as decoded from the wire."""


@dataclass(frozen=True, slots=True, kw_only=True)
class EditorRelayResponse:
    """
    The daemon's answer to a relayed call, as it gave it.

    ``status`` is the HTTP status for every outcome, a 409 or a 423 as much as
    a 200. ``body`` is the decoded JSON body (a ``problem+json`` document on
    an error), the text of a body that is not JSON, or ``None`` when the body
    is empty.
    """

    status: int
    # Wire-decoded JSON of an arbitrary editor route, handed on undecided.
    body: Any | None


def route_allowed(*, routes: Iterable[EditorRoute], method: str, path: str) -> bool:
    """
    Report whether one of ``routes`` covers ``method path``.

    The daemon's rule, ported from openccu-loom ``pkg/hmapi/editor_component.go``
    (``EditorRoute``: "Prefix covers itself and every path below it, segment
    by segment; a ``*`` segment matches exactly one non-empty segment") and
    from the SPA's implementation of it, ``assets/ui/src/component/routes.ts``
    ``routeAllowed``: the method is compared upper-case; path and prefix are
    split on ``/``; the path has at least as many segments as the prefix; and
    each prefix segment equals the path segment, or is ``*`` and the path
    segment is non-empty.

    ``path`` is matched as given — percent-encoded segments stay encoded.
    """
    verb = method.upper()
    segments = path.split("/")
    for route in routes:
        if str(route.method) != verb:
            continue
        want = route.prefix.split("/")
        if len(segments) < len(want):
            continue
        if all(segments[i] != "" if seg == "*" else seg == segments[i] for i, seg in enumerate(want)):
            return True
    return False


def _writes_values(*, method: str, path: str) -> bool:
    """
    Report whether a decoded call writes control values.

    Wire: ``PUT …/data-points/{param}/value`` and ``PUT …/paramsets/VALUES``.
    Either can press a button, and the relay does not know the parameter's type.
    """
    match path.split("/"):
        case [*_, "data-points", _, "value"]:
            return method.upper() == "PUT"
        case [*_, "paramsets", key]:
            return method.upper() == "PUT" and key.upper() == "VALUES"
    return False


class EditorFrameStream:
    """
    The daemon's event stream for one editor central, relayed frame by frame.

    A connection of its own, never the consumer's event stream: it subscribes
    to every topic and without the onboarding filter (``released_only``),
    because the editor configures exactly the devices an ecosystem backend
    withholds until they are released. The stream answers the daemon's
    heartbeat and resumes after a reconnect itself; what reaches the handler
    is each broadcast frame and each ``replay_lost`` as the daemon sent it,
    which the component parses itself.

    A frame whose payload names another central (``payload.central``) is
    dropped: one daemon can front several CCUs, and their devices share
    addresses such as the CCU's own radio channels, so the editor would show
    another CCU's values. A frame naming no central passes.

    Create it through :meth:`EditorOperations.open_stream`.
    """

    __slots__ = ("_central", "_on_frame", "_on_rejected", "_ws")

    def __init__(
        self,
        *,
        config: LoomConfig,
        central: str,
        on_frame: EditorFrameHandler,
        on_rejected: Callable[[], None] | None = None,
    ) -> None:
        """Bind the stream to ``central``; the connection opens on :meth:`start`."""
        self._central: Final = central
        self._on_frame: Final = on_frame
        self._on_rejected: Final = on_rejected
        self._ws: Final = WsTransport(
            config=replace(config, released_only=False),
            initial_subscriptions=list(_STREAM_TOPICS),
            on_frame=self._deliver,
            on_auth_failed=self._rejected,
        )

    @property
    def central(self) -> str:
        """The daemon central whose frames the stream relays."""
        return self._central

    async def start(self) -> None:
        """Open the connection and start relaying."""
        await self._ws.start()

    async def stop(self) -> None:
        """Close the connection; no frame is relayed afterwards."""
        await self._ws.stop()

    def _deliver(self, frame: dict[str, object], /) -> None:
        payload = frame.get("payload")
        if isinstance(payload, dict):
            named = payload.get("central")
            if isinstance(named, str) and named and named != self._central:
                return
        self._on_frame(frame)

    async def _rejected(self) -> None:
        # The daemon refused the credential; the transport has stopped
        # reconnecting, so the stream is over until the host opens a new one.
        if self._on_rejected is not None:
            self._on_rejected()


class EditorOperations(_OperationsBase):
    """The device editor relay: manifest, route check, relay, module, central, stream."""

    __slots__ = ("_config", "_system")

    def __init__(self, *, transport: HttpTransport, config: LoomConfig) -> None:
        """Hold the transport, the config a stream connects with, and the system operations ``resolve_central`` reads."""
        super().__init__(transport=transport)
        self._config: Final = config
        self._system: Final = SystemOperations(transport=transport)

    async def manifest(self) -> EditorComponentManifest | None:
        """
        Read where the editor module is and which calls it makes.

        Wire: ``GET /ui/editor-component``. ``None`` when the daemon answers
        404 — a build without the component bundle, or a daemon older than
        the editor.
        """
        try:
            payload = await self._transport.request(method="GET", path="/ui/editor-component")
        except LoomNotFoundError:
            return None
        return EditorComponentManifest.model_validate(payload)

    async def relay(
        self,
        *,
        routes: Iterable[EditorRoute],
        method: str,
        path: str,
        query: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
        body: Any | None,
        central: str,
        on_behalf_of: str | None,
    ) -> EditorRelayResponse:
        """
        Forward one call of the editor component and return the daemon's answer.

        ``path`` is the call's path below ``/api/v1`` as the component sent it,
        percent-encoded segments included; it reaches the daemon unchanged.
        ``body`` is the call's JSON body, ``None`` for none.

        The call is refused with :class:`LoomEditorRouteRefusedError`, and
        nothing is sent, when no entry of ``routes`` covers it
        (:func:`route_allowed`) or the path holds a ``.`` / ``..`` segment.
        Both are checked on the path as given and on the decoded one, because
        the daemon routes on the decoded path (openccu-loom
        ``internal/north/rest/routing_decode.go``): an encoded ``/`` separates
        segments there.
        ``central`` names the daemon central the device belongs to
        (:meth:`resolve_central`) and is required: it replaces any
        ``central`` the component put in ``query``.

        Of the component's headers only :data:`_FORWARDED_HEADERS` are passed
        on; ``on_behalf_of`` (a value from
        :func:`openccu_loom_client.on_behalf_of_label`) names the person.

        Every HTTP status is returned as :class:`EditorRelayResponse`; only a
        call that did not reach the daemon raises (:class:`LoomTransportError`).
        A write of control values is sent at most once
        (:func:`~openccu_loom_client.operations._base.once_headers`): it can be
        a button press.
        """
        if not central:
            msg = "an editor call needs the daemon central of its device"
            raise LoomEditorCentralUnresolvedError(msg)
        decoded = unquote(path)
        routes = tuple(routes)
        if not all(route_allowed(routes=routes, method=method, path=seen) for seen in (path, decoded)):
            msg = f"the editor manifest covers no route for {method.upper()} {path}"
            raise LoomEditorRouteRefusedError(msg)
        if any(segment in _DOT_SEGMENTS for segment in decoded.split("/")):
            msg = f"the editor call {method.upper()} {path} holds a dot segment"
            raise LoomEditorRouteRefusedError(msg)

        params: dict[str, Any] = {**(query or {}), DEVICE_CENTRAL_QUERY: central}
        forwarded = {k: v for k, v in (headers or {}).items() if k.lower() in _FORWARDED_HEADERS}
        if on_behalf_of:
            forwarded[ON_BEHALF_OF_HEADER] = on_behalf_of
        once = _writes_values(method=method, path=decoded)
        if once and not any(name.lower() == "idempotency-key" for name in forwarded):
            forwarded.update(once_headers())
        status, payload = await self._transport.request_with_status(
            method=method.upper(),
            path=path,
            params=params,
            json_body=body,
            headers=forwarded,
            allow_retry=False if once else None,
        )
        return EditorRelayResponse(status=status, body=payload)

    async def fetch_module(self, *, module_url: str) -> bytes:
        """
        Read the editor module from the daemon's origin.

        ``module_url`` is :attr:`EditorComponentManifest.module_url`; it must be
        a ``.js`` file below ``/app/component/`` without a ``.`` / ``..``
        segment, else :class:`LoomEditorModuleUrlError` is raised before any
        request. The module is read from the daemon's origin, not below
        ``/api/v1``: behind an openccu-lite box through the ingress prefix and
        with the box token. A non-2xx answer raises like any other call.
        """
        if (
            not module_url.startswith(_MODULE_PATH_PREFIX)
            or not module_url.endswith(_MODULE_SUFFIX)
            or any(ch in module_url for ch in "?#\\")
            or any(unquote(segment) in _DOT_SEGMENTS for segment in module_url.split("/"))
        ):
            msg = f"refusing to fetch editor module {module_url!r}: not a .js file below {_MODULE_PATH_PREFIX}"
            raise LoomEditorModuleUrlError(msg)
        return await self._transport.request_origin_bytes(path=module_url, max_bytes=_MODULE_MAX_BYTES)

    async def resolve_central(self, *, serial: str) -> str:
        """
        Name the daemon central of the CCU with serial ``serial``.

        Wire: ``GET /system/ccu``; the result is the ``name`` of the entry
        whose key anchor (``key_serial``, daemon api 20.3.0) equals
        ``serial``, else of the entry whose live ``serial`` does. The anchor
        comes first: a caller keyed on it (Home Assistant's entry unique_id)
        keeps naming the same central after the system moved to hardware
        with another serial, and the daemon refuses an anchor another
        central holds. Raises :class:`LoomEditorCentralUnresolvedError` for
        an empty ``serial`` and when no entry reports it. Not cached: a
        caller that keeps the name resolves it again after a reconnect.
        """
        if not serial:
            msg = "cannot resolve a daemon central for an empty CCU serial"
            raise LoomEditorCentralUnresolvedError(msg)
        entries = await self._system.list_system_ccus()
        for entry in entries:
            if entry.key_serial and entry.key_serial == serial:
                return entry.name
        for entry in entries:
            if entry.serial and entry.serial == serial:
                return entry.name
        msg = f"no central of the daemon reports CCU serial {serial!r}"
        raise LoomEditorCentralUnresolvedError(msg)

    async def open_stream(
        self,
        *,
        central: str,
        on_frame: EditorFrameHandler,
        on_rejected: Callable[[], None] | None = None,
    ) -> EditorFrameStream:
        """
        Open the daemon's event stream for the editor of ``central``.

        ``central`` is the name :meth:`resolve_central` returns; frames naming
        another central are dropped (:class:`EditorFrameStream`). ``on_frame``
        runs on the stream's read loop for every relayed frame and must not
        block. ``on_rejected`` runs once if the daemon refuses the credential,
        after which the stream relays nothing more. The caller stops the
        returned stream with :meth:`EditorFrameStream.stop`.

        Raises :class:`LoomEditorCentralUnresolvedError` for an empty
        ``central``, before connecting.
        """
        if not central:
            msg = "an editor stream needs the daemon central of its devices"
            raise LoomEditorCentralUnresolvedError(msg)
        stream = EditorFrameStream(config=self._config, central=central, on_frame=on_frame, on_rejected=on_rejected)
        await stream.start()
        return stream
