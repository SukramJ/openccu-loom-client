# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.
"""The device firmware files of a CCU: the operations and ``central.device_firmware``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from aiohomematic.exceptions import BaseHomematicException
import pytest

from openccu_loom_client import LoomConfig
from openccu_loom_client.compat.aiohomematic.central.device_firmware import DeviceFirmware
from openccu_loom_client.exceptions import (
    LoomDeviceFirmwareError,
    LoomForbiddenError,
    LoomNotFoundError,
    LoomTransportError,
    LoomUnsupportedOperationError,
)
from openccu_loom_client.operations import DeviceFirmwareOperations, WarningsOperations
from openccu_loom_client.transport import HttpTransport
from openccu_loom_client.wire import DAEMON_API_VERSION
from openccu_loom_client.wire.rest import SystemCCUEntry
from tests.helpers import MockDaemon

_INFO = {
    "version": "0.127.0",
    "api_version": DAEMON_API_VERSION,
    "commit": "deadbeef",
    "build_date": "2026-12-29T10:00:00Z",
    "addon_build": False,
    "started_at": "2026-12-29T10:01:00Z",
    "uptime": "PT60S",
    "capabilities": ["rest.v1"],
    "schema_digest": "sha256:test",
    "config_ui_url": "",
}
_BASE = "/api/v1/device-firmware/ccu 1"
_FILE = {"id": "321", "name": "HmIP-SWDO-I", "version": "1.18.10", "min_system_version": "3.65.11"}
_CHANGE = {"file": _FILE, "refresh_failed": ["BidCos-RF"]}
_OFFER = {"name": "HmIP-SAM", "version": "1.4.6", "installed_version": "1.4.0", "device_count": 2, "stored": False}


def _entry(*, features: dict[str, Any]) -> SystemCCUEntry:
    return SystemCCUEntry.model_validate(
        {
            "name": "ccu 1",
            "host": "ccu.local",
            "available": True,
            "is_ha_app": False,
            "configured_interfaces": [],
            "readiness": {"phase": "ready", "ready": True, "interfaces_loaded": 1, "interfaces_total": 1},
            "features": features,
        }
    )


class _Client:
    def __init__(self, *, transport: HttpTransport) -> None:
        self.device_firmware = DeviceFirmwareOperations(transport=transport)
        self.warnings = WarningsOperations(transport=transport)


def _facade(*, transport: HttpTransport, features: dict[str, Any]) -> DeviceFirmware:
    entry = _entry(features=features)
    return DeviceFirmware(client=_Client(transport=transport), get_ccu_entry=lambda: entry)  # type: ignore[arg-type]


_OFFERED = {"device.firmware_files": {"available": True}}


@pytest.fixture
async def http(mock_daemon: MockDaemon) -> AsyncIterator[tuple[HttpTransport, MockDaemon]]:
    transport = HttpTransport(config=mock_daemon.config, backoff_sequence=(0.0,))
    mock_daemon.get(
        "/api/v1/info",
        payload=_INFO,
    )
    await transport.connect()
    yield transport, mock_daemon
    await transport.close()


class TestFacade:
    async def test_round_trips(self, http) -> None:
        transport, mock = http
        facade = _facade(transport=transport, features=_OFFERED)
        assert facade.is_supported is True

        mock.get(_BASE, payload={"items": [_FILE]})
        assert [file.name for file in await facade.get_files()] == ["HmIP-SWDO-I"]

        mock.get(f"{_BASE}/321/changelog", payload={"text": "Version 1"})
        assert await facade.get_changelog(file_id="321") == "Version 1"

        mock.post(_BASE, payload=_CHANGE, status=201)
        change = await facade.upload_file(filename="fw.tgz", content=b"\x1f\x8bdata")
        assert change.file.id == "321"
        assert change.refresh_failed == ["BidCos-RF"]
        body = mock.requests[-1].body
        assert b'name="file"; filename="fw.tgz"' in body
        assert b"\x1f\x8bdata" in body

        mock.delete(f"{_BASE}/321", payload=_CHANGE)
        assert (await facade.delete_file(file_id="321")).file.version == "1.18.10"

        mock.get(f"{_BASE}/downloads", payload={"items": [_OFFER]})
        assert [(offer.name, offer.device_count) for offer in await facade.get_offers()] == [("HmIP-SAM", 2)]

        mock.post(f"{_BASE}/downloads", payload=_CHANGE, status=201)
        await facade.download_offer(name="HmIP-SAM")
        assert mock.requests[-1].json() == {"name": "HmIP-SAM"}

    async def test_a_named_reason_is_typed(self, http) -> None:
        transport, mock = http
        mock.post(
            _BASE,
            status=422,
            content_type="application/problem+json",
            payload={
                "type": "https://openccu-loom.dev/errors/validation",
                "title": "Device firmware file rejected",
                "status": 422,
                "detail": "needs CCU firmware 3.65.11",
                "errors": [{"field": "file", "reason": "needs_newer_system", "min": "3.65.11"}],
            },
        )
        with pytest.raises(LoomDeviceFirmwareError) as err:
            await _facade(transport=transport, features=_OFFERED).upload_file(filename="a.tgz", content=b"x")
        assert (err.value.reason, err.value.min_system_version) == ("needs_newer_system", "3.65.11")
        assert str(err.value) == "needs CCU firmware 3.65.11"
        assert isinstance(err.value, BaseHomematicException)

    @pytest.mark.parametrize(
        ("status", "problem", "expected"),
        [(403, "forbidden", LoomForbiddenError), (404, "not_found", LoomNotFoundError)],
    )
    async def test_other_errors_stay_typed(self, http, status: int, problem: str, expected: type[Exception]) -> None:
        transport, mock = http
        mock.delete(
            f"{_BASE}/321",
            status=status,
            content_type="application/problem+json",
            payload={"type": f"https://openccu-loom.dev/errors/{problem}", "title": "x", "status": status},
        )
        with pytest.raises(expected):
            await _facade(transport=transport, features=_OFFERED).delete_file(file_id="321")

    @pytest.mark.parametrize(
        "features",
        [{}, {"device.firmware_files": {"available": False, "reason": "not_supported_by_system"}}],
    )
    async def test_not_offered_sends_nothing(self, http, features: dict[str, Any]) -> None:
        transport, mock = http
        sent = len(mock.requests)
        facade = _facade(transport=transport, features=features)
        assert facade.is_supported is False
        with pytest.raises(LoomUnsupportedOperationError):
            await facade.get_files()
        assert len(mock.requests) == sent


async def test_a_slow_change_outlasts_the_request_timeout(mock_daemon: MockDaemon) -> None:
    """The daemon answers a change after its work; the configured timeout holds for the other calls."""
    config = mock_daemon.config
    short = LoomConfig(**{**_fields(config=config), "request_timeout_seconds": 0.3})
    transport = HttpTransport(config=short, backoff_sequence=())
    mock_daemon.get("/api/v1/info", payload=_INFO)
    await transport.connect()
    operations = DeviceFirmwareOperations(transport=transport)
    try:
        mock_daemon.post(_BASE, payload=_CHANGE, status=201, delay=0.8)
        await operations.upload_file(central="ccu 1", content=b"x", filename="a.tgz")
        mock_daemon.delete(f"{_BASE}/321", payload=_CHANGE, delay=0.8)
        await operations.delete_file(central="ccu 1", file_id="321")
        mock_daemon.get(_BASE, payload={"items": []}, delay=0.8)
        with pytest.raises(LoomTransportError):
            await operations.list_files(central="ccu 1")
    finally:
        await transport.close()


def _fields(*, config: LoomConfig) -> dict[str, Any]:
    return {name: getattr(config, name) for name in config.__dataclass_fields__}


async def test_new_firmware_is_the_warning_of_this_ccu(http: tuple[HttpTransport, MockDaemon]) -> None:
    """Another CCU's warning, a silenced one and other warnings do not count."""
    transport, daemon = http
    warning = {
        "id": "device-firmware:ccu 1",
        "severity": "warning",
        "central": "ccu 1",
        "message_key": "warnings.device_firmware",
        "args": {"central": "ccu 1", "count": "2", "firmware": "HmIP-FSM 1.22.8, HmIP-SAM 1.4.6"},
        "silenced": False,
    }
    found = ("HmIP-FSM 1.22.8", "HmIP-SAM 1.4.6")
    firmware = _facade(transport=transport, features=_OFFERED)
    payload: dict[str, Any] = {}
    daemon.get("/api/v1/warnings", payload=payload)
    for change, expected in (
        ({}, found),
        ({"central": "ccu 2"}, ()),
        ({"silenced": True}, ()),
        ({"message_key": "warnings.service_messages"}, ()),
    ):
        payload["items"] = [{**warning, **change}]
        assert await firmware.get_new_firmware() == expected, change
    assert await _facade(transport=transport, features={}).get_new_firmware() == ()
