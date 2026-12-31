# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""Every name or address in a request path travels as exactly one segment."""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator
import pathlib

from aiohomematic.exceptions import BaseHomematicException
import pytest

from openccu_loom_client.exceptions import LoomPathSegmentError
from openccu_loom_client.operations._base import path_segment
from openccu_loom_client.operations.backup import BackupOperations
from openccu_loom_client.operations.datapoints import DataPointsOperations
from openccu_loom_client.operations.hub import HubOperations
from openccu_loom_client.transport import HttpTransport
from tests.unit.test_client_bootstrap import _INFO, MockDaemon

_OPERATIONS_DIR = pathlib.Path(__file__).resolve().parents[2] / "openccu_loom_client" / "operations"


@pytest.fixture
async def http(mock_daemon: MockDaemon) -> AsyncIterator[HttpTransport]:
    mock_daemon.get("/api/v1/info", payload=_INFO)
    transport = HttpTransport(config=mock_daemon.config, backoff_sequence=(0.0,))
    await transport.connect()
    transport.bind_device_central(source=lambda: "ccu1")
    yield transport
    await transport.close()


async def test_a_parameter_stays_on_the_value_route(mock_daemon: MockDaemon, http: HttpTransport) -> None:
    parameter = "../../../../../SYSVARS/X?CENTRAL=OTHER&A=#"
    path = f"/api/v1/devices/VCU1/channels/1/data-points/{parameter}/value"
    mock_daemon.put(path, status=202)
    await DataPointsOperations(transport=http).set_value(address="VCU1", channel=1, parameter=parameter, value=1)
    request = mock_daemon.requests[-1]
    assert request.path == path
    assert request.raw_path.split("?", 1)[0].count("/") == "/api/v1/devices/A/channels/1/data-points/P/value".count("/")
    assert request.query == {"central": "ccu1"}


@pytest.mark.parametrize("name", ["Küche Licht", "a/b", "100%", "%2e%2e", "Alarm?", "#1", "a+b", "x:y@z", "..."])
async def test_a_name_arrives_as_it_is(mock_daemon: MockDaemon, http: HttpTransport, name: str) -> None:
    mock_daemon.put(f"/api/v1/sysvars/{name}", status=202)
    await HubOperations(transport=http).set_sysvar(name=name, value=1)
    assert mock_daemon.requests[-1].path == f"/api/v1/sysvars/{name}"
    assert mock_daemon.requests[-1].raw_path.count("/") == 4


@pytest.mark.parametrize("value", ["", ".", ".."])
async def test_what_cannot_be_a_segment_is_refused(mock_daemon: MockDaemon, http: HttpTransport, value: str) -> None:
    before = len(mock_daemon.requests)
    with pytest.raises(LoomPathSegmentError) as err:
        await DataPointsOperations(transport=http).set_value(address="VCU1", channel=1, parameter=value, value=1)
    with pytest.raises(LoomPathSegmentError):
        await HubOperations(transport=http).set_sysvar(name=value, value=1)
    with pytest.raises(LoomPathSegmentError):
        await BackupOperations(transport=http).delete_backup(backup_id=value)
    assert isinstance(err.value, BaseHomematicException)
    assert len(mock_daemon.requests) == before


def test_a_channel_number_is_a_segment() -> None:
    assert path_segment(0) == "0"


def test_every_path_of_the_facades_is_built_from_segments() -> None:
    """An f-string path in operations/ takes no value that did not pass ``path_segment``."""
    offending: list[str] = []
    seen = 0
    for source in sorted(_OPERATIONS_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.JoinedStr) and node.values):
                continue
            first = node.values[0]
            if not (isinstance(first, ast.Constant) and str(first.value).startswith("/")):
                continue
            for part in node.values:
                if not isinstance(part, ast.FormattedValue):
                    continue
                seen += 1
                call = part.value
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "path_segment":
                    continue
                if isinstance(call, ast.Name) and call.id == "suffix":  # device_firmware: itself built from segments
                    continue
                offending.append(f"{source.name}:{node.lineno}")
    assert seen > 80
    assert offending == []
