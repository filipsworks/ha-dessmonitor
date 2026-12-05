"""Security regression tests for cloud transport error handling."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.dessmonitor.api import DessMonitorAPI, DessMonitorError


async def test_transport_error_never_exposes_signed_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """aiohttp exceptions can contain their URL, including API credentials."""
    signed_url = (
        "https://api.example.invalid/?sign=SECRET-SIGNATURE&token=SECRET-TOKEN"
    )
    session = MagicMock()
    session.get.side_effect = aiohttp.InvalidURL(signed_url)
    api = DessMonitorAPI("user", "password", session=session)

    with caplog.at_level(logging.ERROR), pytest.raises(DessMonitorError) as raised:
        await api._fetch_json("queryDeviceLastData", signed_url)

    visible = f"{raised.value}\n{caplog.text}"
    assert "SECRET-SIGNATURE" not in visible
    assert "SECRET-TOKEN" not in visible
    assert signed_url not in visible
    assert "queryDeviceLastData" in visible


async def test_device_data_system_exception_is_not_logged_as_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """err 3 on queryDeviceLastData is handled by the coordinator, not an error."""
    api = DessMonitorAPI("user", "password", session=MagicMock())
    api._fetch_json = AsyncMock(
        return_value={"err": 3, "desc": "ERR_SYSTEM_EXCEPTION"}
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(DessMonitorError):
        await api.get_device_last_data("PN", 2452, 1, "SN")

    assert "ERR_SYSTEM_EXCEPTION" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
