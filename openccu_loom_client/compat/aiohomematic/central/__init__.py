# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
``aiohomematic.central``-compatible surface backed by :class:`LoomClient`.

Three symbols are exported to satisfy the ``homematicip_local`` imports:

- :class:`CentralUnit` — alias for :class:`LoomCentralAdapter`, which
  presents the ``aiohomematic`` central + coordinator surface on top of
  a :class:`LoomClient`.
- :class:`CentralConfig` — accepts the ``aiohomematic``-style keyword
  arguments the component already passes (host, name, credentials, …),
  ignores the ones the daemon makes obsolete (callback host/port,
  per-interface ports, storage dir), and ``create_central()`` returns a
  ready-but-unstarted :class:`LoomCentralAdapter`.
- :func:`check_config` — async pre-flight that the HA config-flow runs
  to validate the user's input before committing the entry.

The ``events`` sub-module ships its own aliases — see
``openccu_loom_client.compat.aiohomematic.central.events``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from openccu_loom_client.auth import BasicAuth, BearerAuth, NoAuth
from openccu_loom_client.client import LoomClient
from openccu_loom_client.compat.aiohomematic.central.adapter import _PREFLIGHT_CAPABILITIES, LoomCentralAdapter
from openccu_loom_client.config import DEFAULT_BOX_INGRESS_PATH_PREFIX, BoxIngressConfig, LoomConfig
from openccu_loom_client.transport import HttpTransport

if TYPE_CHECKING:
    from openccu_loom_client.auth import AuthMethod

# ``CentralUnit`` is the adapter — the component holds it and reaches
# into its coordinator surface (device_coordinator, hub_coordinator, …).
CentralUnit = LoomCentralAdapter

# Prefix of the box-ingress keywords. The catch-all kwargs on
# CentralConfig / check_config exist so the component can pass
# aiohomematic's CCU-specific keyword set; a ``box_*`` key is never one of
# those, so one that reaches the catch-all is a typo or a version skew
# between the component and this client. Swallowing it would silently
# connect directly instead of through the box.
_BOX_KWARG_PREFIX: Final = "box_"


def _reject_unknown_box_kwargs(*, kwargs: dict[str, Any], owner: str) -> None:
    """Raise ``TypeError`` for any ``box_*`` key left in a catch-all kwargs dict."""
    if unknown := sorted(key for key in kwargs if key.startswith(_BOX_KWARG_PREFIX)):
        msg = f"{owner}() got unexpected box-ingress keyword argument(s): {', '.join(unknown)}"
        raise TypeError(msg)


def _build_box_ingress(
    *,
    box_token: str | None,
    box_port: int | None,
    box_path_prefix: str | None,
) -> BoxIngressConfig | None:
    """Return the box-ingress config the ``box_*`` keywords describe, or ``None`` without a box token."""
    if not box_token:
        return None
    return BoxIngressConfig(
        token=box_token,
        port=box_port,
        path_prefix=box_path_prefix or DEFAULT_BOX_INGRESS_PATH_PREFIX,
    )


class CentralConfig:
    """
    ``aiohomematic.CentralConfig``-shaped factory for the loom backend.

    The component constructs this with the full aiohomematic keyword
    set; only the daemon-relevant subset is honoured. Authentication
    resolves in priority order: an explicit ``auth`` method, then a
    bearer ``token``, then ``username``/``password`` (HTTP Basic against
    the daemon's user store).

    ``box_token`` / ``box_port`` / ``box_path_prefix`` route the connection
    through an openccu-lite box's ingress (:class:`BoxIngressConfig`). In
    that mode the box token is the only credential — the daemon signs the
    request in with it (:class:`NoAuth`) — so a daemon credential passed
    beside it raises ``ValueError``. A ``box_*`` keyword this class does not
    know raises ``TypeError`` rather than being ignored. Everything CCU-/callback-specific
    (``callback_host``, ``callback_port_xml_rpc``, ``interface_configs``,
    ``storage_directory``, …) is accepted and ignored — the daemon owns it.
    """

    def __init__(
        self,
        *,
        name: str | None = None,
        host: str,
        auth: AuthMethod | None = None,
        token: str | None = None,
        username: str | None = None,
        password: str | None = None,
        port: int | None = None,
        tls: bool = True,
        verify_tls: bool = True,
        serial: str | None = None,
        client_session: Any | None = None,
        locale: str = "en",
        box_token: str | None = None,
        box_port: int | None = None,
        box_path_prefix: str | None = None,
        **_ignored: Any,
    ) -> None:
        """Capture the daemon-relevant config and resolve the auth method."""
        _reject_unknown_box_kwargs(kwargs=_ignored, owner="CentralConfig")
        self._name = name or host
        self._host = host
        self._port = port
        self._tls = tls
        self._verify_tls = verify_tls
        # HA's UI language — drives the locale-aware schedule names the
        # HA entities read off ``device.config_provider.config.locale``.
        self._locale = locale
        # Optional CCU serial injected by the integration (HA's
        # ``entry.unique_id``). It fills the central-id slot of canonical
        # HA routing keys; when given it wins over the serial the daemon
        # reports on ``/system/ccu``, guaranteeing the live keys match the
        # one-time HA registry migration. Falls back to the daemon's
        # serial when omitted.
        self._serial = serial
        self._client_session = client_session
        # Sysvar/program visibility (marker filter + enabled-by-default) is
        # resolved daemon-side (api ≥ 1.9.0); any markers the integration
        # still passes are absorbed by **_ignored and intentionally unused.
        self._box_ingress = _build_box_ingress(
            box_token=box_token,
            box_port=box_port,
            box_path_prefix=box_path_prefix,
        )
        self._auth = self._resolve_auth(
            auth=auth,
            token=token,
            username=username,
            password=password,
            box_mode=self._box_ingress is not None,
        )

    @staticmethod
    def _resolve_auth(
        *,
        auth: AuthMethod | None,
        token: str | None,
        username: str | None,
        password: str | None,
        box_mode: bool,
    ) -> AuthMethod:
        if box_mode:
            # Behind the box the token that opens the gate is the credential:
            # it occupies the Authorization header, and the daemon signs the
            # request in with it. A daemon credential could not ride beside it.
            if auth is not None or token or username:
                msg = "box_token is the only credential behind the box: drop auth, token and username"
                raise ValueError(msg)
            return NoAuth()
        if auth is not None:
            return auth
        if token:
            return BearerAuth(token=token)
        if username and password is not None:
            return BasicAuth(username=username, password=password)
        msg = "CentralConfig needs an auth method, a token, or username+password"
        raise ValueError(msg)

    async def create_central(self) -> LoomCentralAdapter:
        """Build the unstarted adapter. Call ``adapter.start()`` to connect."""
        config = LoomConfig(
            host=self._host,
            port=self._port,
            tls=self._tls,
            verify_tls=self._verify_tls,
            auth=self._auth,
            box_ingress=self._box_ingress,
        )
        transport = HttpTransport(config=config, session=self._client_session)
        client = LoomClient(config=config, http_transport=transport)
        return LoomCentralAdapter(
            client=client,
            name=self._name,
            serial=self._serial,
            locale=self._locale,
        )


async def check_config(
    *,
    central_name: str,
    host: str,
    username: str | None = None,
    password: str | None = None,
    callback_host: str | None = None,
    callback_port_xml_rpc: int | None = None,
    json_port: int | None = None,
    storage_directory: str | None = None,
    box_token: str | None = None,
    box_port: int | None = None,
    box_path_prefix: str | None = None,
    **_kwargs: object,
) -> list[str]:
    """
    HA config-flow pre-flight — returns the list of failure messages.

    Aiohomematic's original implementation tried CCU connectivity here
    and returned every problem it could detect. In the daemon-mediated
    setup the connectivity check moves to :meth:`LoomClient.connect`,
    which raises ``LoomAuthError`` / ``LoomTransportError`` on the
    real failures. This shim does cheap static validation only — the
    callback-host / XML-RPC port / JSON-RPC port arguments are no
    longer meaningful but are accepted for signature parity.

    The ``box_*`` keywords are checked for being half-configured only; an
    unknown ``box_*`` keyword raises ``TypeError`` instead of being ignored.
    A box port or path prefix without a box token configures nothing.
    """
    _reject_unknown_box_kwargs(kwargs=_kwargs, owner="check_config")
    failures: list[str] = []
    if not central_name:
        failures.append("central_name is required")
    if not host:
        failures.append("host is required")
    if username is not None and not username:
        failures.append("username, if given, must not be empty")
    if not box_token and (box_port is not None or box_path_prefix):
        failures.append("box_token is required when box_port or box_path_prefix is given")
    return failures


async def list_ccus(
    *,
    host: str,
    token: str | None = None,
    port: int | None = None,
    tls: bool = False,
    verify_tls: bool = True,
    base_path: str | None = None,
    client_session: Any = None,
    box_token: str | None = None,
    box_port: int | None = None,
    box_path_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """
    Return the daemon's CCUs for the HA config flow's CCU-selection step.

    Connects to the daemon (raising ``LoomAuthError`` / ``LoomTransportError``
    on bad token / unreachable host), reads ``GET /system/ccu`` and returns a
    plain-dict projection (``name``, ``serial``, ``host``, ``model``,
    ``available``, ``system_type``, ``variant``, ``features``) so the caller
    stays decoupled from the wire types.

    ``system_type`` is ``"ccu"`` or ``"openccu-lite"``, ``None`` until the
    central's first bring-up or on an older daemon; ``variant`` is the
    central's feature-catalog column (``ccu``, ``openccu``, ``openccu_ha_app``,
    ``openccu_lite``), ``None`` until the product is resolved. ``features``
    maps each feature key to ``{"available", "reason", "scope", "addon",
    "delivery", "poll_interval_s", "unlock"}`` as plain values (``None`` when
    absent, ``unlock`` a list of ``{"kind", "value", "note"?}``); an empty map
    means the daemon does not report features, not that the central offers
    nothing.

    ``serial`` and ``host`` are admin-only since daemon api 7.6.0 and read
    as empty strings for a viewer or operator token. The config flow needs
    the serial — it becomes the entry's ``unique_id`` and thereby the
    central-id slot of every hub / internal / virtual-remote routing key —
    so the token this step is given has to be an admin one.

    The ``box_*`` keywords route the call through an openccu-lite box's
    ingress, as on :class:`CentralConfig`. There the box token is the only
    credential and ``token`` must be empty: the daemon signs the request in
    with the box token — the add-on scope as operator, which reads the serial
    (daemon api 13.3.0).
    """
    box_ingress = _build_box_ingress(
        box_token=box_token,
        box_port=box_port,
        box_path_prefix=box_path_prefix,
    )
    if box_ingress is not None and token:
        msg = "box_token is the only credential behind the box: drop token"
        raise ValueError(msg)
    # Outside box mode a blank token yields an empty bearer; the daemon then
    # rejects with LoomAuthError, which the config flow maps to invalid_auth.
    auth: AuthMethod = NoAuth() if box_ingress is not None else BearerAuth(token=token or "")
    config_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "tls": tls,
        "verify_tls": verify_tls,
        "auth": auth,
        "box_ingress": box_ingress,
    }
    if base_path is not None:
        config_kwargs["base_path"] = base_path
    config = LoomConfig(**config_kwargs)
    transport = HttpTransport(config=config, session=client_session)
    client = LoomClient(config=config, http_transport=transport)
    try:
        # Same short gate as the adapter's own pre-flight: this reads
        # /system/ccus over REST and maps a rejected credential through the
        # problem+json exception classes. It opens no event stream, so
        # ws.broadcasts.v1 is deliberately not required here.
        await client.connect(required_capabilities=_PREFLIGHT_CAPABILITIES)
        ccus = await client.system.list_system_ccus()
    finally:
        await client.close()
    return [
        {
            "name": ccu.name,
            "serial": ccu.serial,
            "key_serial": ccu.key_serial,
            "host": ccu.host,
            "model": ccu.model,
            "available": ccu.available,
            "system_type": _plain(value=ccu.system_type),
            "variant": _plain(value=ccu.variant),
            "features": {
                key: {
                    "available": state.available,
                    "reason": _plain(value=state.reason),
                    "scope": state.scope,
                    "addon": state.addon,
                    "delivery": _plain(value=state.delivery),
                    "poll_interval_s": state.poll_interval_s,
                    "unlock": [req.model_dump(mode="json", exclude_none=True) for req in (state.unlock or ())],
                }
                for key, state in (ccu.features or {}).items()
            },
        }
        for ccu in ccus
    ]


def _plain(*, value: Any) -> str | None:
    """Return a wire enum as its string value, ``None`` as ``None``."""
    if value is None:
        return None
    return str(getattr(value, "value", value))


__all__: Final = [
    # General
    "BasicAuth",
    "BearerAuth",
    "CentralConfig",
    "CentralUnit",
    "HttpTransport",
    "LoomCentralAdapter",
    "LoomClient",
    "LoomConfig",
    "check_config",
    "list_ccus",
]
