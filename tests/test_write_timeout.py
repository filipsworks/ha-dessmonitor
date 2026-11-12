"""A lost ctrlDevice reply is settled by read-back, never by aborting.

Seen live: writes reported as "timed out after 30s" had already changed the
inverter within a second, confirmed on an external power meter. Automations
wait on the service call, so an exception there stops them.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.dessmonitor.api import (
    DessMonitorAPI,
    DessMonitorConnectionError,
    DessMonitorError,
    DessMonitorTimeoutError,
)
from custom_components.dessmonitor.button import DessMonitorButton
from custom_components.dessmonitor.datetime import DessMonitorDateTime
from custom_components.dessmonitor.number import DessMonitorNumber
from custom_components.dessmonitor.select import DessMonitorSelect
from custom_components.dessmonitor.time import DessMonitorTime

DEVICE = {"alias": "Inverter", "devcode": 6544, "devaddr": 1}
COLLECTOR = {"pn": "PN-1"}
LOST = DessMonitorTimeoutError("Request timed out")
ACK = {"err": 0}


def _coordinator(writes: list[Any], reads: list[Any]) -> MagicMock:
    """Writes and read-backs answer in the given order (exceptions are raised)."""
    coordinator = MagicMock()
    coordinator.data = {"SN-1": {"device": DEVICE, "collector": COLLECTOR, "data": []}}
    coordinator.ctrl_value_cache = {"SN-1": {}}
    coordinator.api.set_device_control_value = AsyncMock(side_effect=writes)
    coordinator.api.get_device_control_value = AsyncMock(side_effect=reads)
    return coordinator


def _number(coordinator: MagicMock) -> DessMonitorNumber:
    return DessMonitorNumber(
        coordinator=coordinator,
        device_sn="SN-1",
        device_meta=DEVICE,
        collector_meta=COLLECTOR,
        name="Maximum mains charging current",
        api_name="Maximum mains charging current",
        param_id="bat_current",
        initial_value="9",
        unit="A",
        hint=None,
    )


async def _set_number(coordinator: MagicMock, value: float) -> DessMonitorNumber:
    entity = _number(coordinator)
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_native_value(value)
    return entity


async def test_lost_reply_confirmed_by_read_back() -> None:
    """The write landed; one read confirms it and nothing is raised."""
    coordinator = _coordinator([LOST], [{"val": "25.0"}])

    entity = await _set_number(coordinator, 25.0)

    assert entity.native_value == 25.0
    assert coordinator.ctrl_value_cache["SN-1"]["bat_current"] == "25.0"
    coordinator.api.set_device_control_value.assert_awaited_once()
    coordinator.api.get_device_control_value.assert_awaited_once_with(
        "PN-1", 6544, 1, "SN-1", "bat_current", timeout=5
    )


async def test_old_value_on_read_back_triggers_one_resend() -> None:
    """The command never landed: resending a setting is harmless."""
    coordinator = _coordinator([LOST, ACK], [{"val": "9"}])

    entity = await _set_number(coordinator, 25.0)

    assert entity.native_value == 25.0
    assert coordinator.api.set_device_control_value.await_count == 2


async def test_device_still_refusing_after_resend_is_a_real_failure() -> None:
    """Only verified non-application fails the call."""
    coordinator = _coordinator([LOST, LOST], [{"val": "9"}, {"val": "9"}])
    entity = _number(coordinator)

    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError, match="still reports 9"),
    ):
        await entity.async_set_native_value(25.0)

    assert entity.native_value == 9.0


async def test_no_answer_at_all_leaves_value_unconfirmed_not_failed() -> None:
    """A hung read is retried once; with no evidence the call still succeeds."""
    coordinator = _coordinator([LOST], [LOST, DessMonitorError("offline")])

    entity = await _set_number(coordinator, 25.0)

    assert entity.native_value == 25.0
    assert coordinator.api.get_device_control_value.await_count == 2


async def test_dropped_connection_is_verified_like_a_timeout() -> None:
    """Any reply-less outcome goes through the same read-back."""
    dropped = DessMonitorConnectionError("Request failed (ServerDisconnectedError)")
    coordinator = _coordinator([dropped], [{"val": "25.0"}])

    entity = await _set_number(coordinator, 25.0)

    assert entity.native_value == 25.0


async def test_definite_api_rejection_still_fails_without_read_back() -> None:
    """A malformed request is a real error, not an unknown outcome."""
    coordinator = _coordinator([DessMonitorError("ERR_FORMAT_ERROR")], [])
    entity = _number(coordinator)

    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(DessMonitorError, match="ERR_FORMAT_ERROR"),
    ):
        await entity.async_set_native_value(25.0)

    coordinator.api.get_device_control_value.assert_not_awaited()


async def test_select_read_back_label_matches_the_key_written() -> None:
    """queryDeviceCtrlValue reports labels, the write takes keys."""
    coordinator = _coordinator([LOST], [{"val": "Utility"}])
    entity = DessMonitorSelect(
        coordinator,
        "SN-1",
        DEVICE,
        COLLECTOR,
        "Output mode",
        "mode",
        {"0": "Utility", "1": "Solar"},
        "Solar",
    )

    with patch.object(entity, "async_write_ha_state"):
        await entity.async_select_option("Utility")

    assert entity.current_option == "Utility"
    coordinator.api.set_device_control_value.assert_awaited_once()


async def test_time_read_back_confirms_the_timer() -> None:
    """Clock controls use the same routine."""
    coordinator = _coordinator([LOST], [{"val": "07:30"}])
    entity = DessMonitorTime(
        coordinator, "SN-1", DEVICE, COLLECTOR, "Start", "start", "00:00"
    )

    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_value(time(7, 30))

    assert entity.native_value == time(7, 30)
    coordinator.api.set_device_control_value.assert_awaited_once()


async def test_datetime_read_back_tolerates_the_running_clock() -> None:
    """The inverter clock moves on; a few seconds' drift is still a match."""
    target = datetime(2026, 9, 14, 12, 0, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    later = (target + timedelta(seconds=40)).strftime("%Y-%m-%d %H:%M:%S")
    coordinator = _coordinator([LOST], [{"val": later}])
    entity = DessMonitorDateTime(
        coordinator, "SN-1", DEVICE, COLLECTOR, "Inverter Date", "clock", None
    )

    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_value(dt_util.as_utc(target))

    coordinator.api.set_device_control_value.assert_awaited_once()  # no resend
    assert entity.native_value == target + timedelta(seconds=40)


async def test_button_lost_reply_is_neither_repeated_nor_raised() -> None:
    """A one-shot action cannot be verified and must never be sent twice."""
    coordinator = _coordinator([LOST], [])
    entity = DessMonitorButton(
        coordinator, "SN-1", DEVICE, COLLECTOR, "Exit Fault Mode", "fault", "1"
    )

    await entity.async_press()  # must not raise

    coordinator.api.set_device_control_value.assert_awaited_once()
    coordinator.api.get_device_control_value.assert_not_awaited()


def test_cloud_side_timeout_is_an_unknown_outcome_not_a_rejection() -> None:
    """err 2 (ERR_TIMEOUT) is verified; other API errors stay definite."""
    with pytest.raises(DessMonitorTimeoutError):
        DessMonitorAPI._validate_api_response("ctrlDevice", {"err": 2})
    with pytest.raises(DessMonitorError) as rejected:
        DessMonitorAPI._validate_api_response("ctrlDevice", {"err": 6})
    assert not isinstance(rejected.value, DessMonitorConnectionError)


async def test_ctrl_device_gives_up_after_five_seconds() -> None:
    """A write answers in about a second or never; don't block for 30 s."""
    api = DessMonitorAPI("user", "pass", session=MagicMock())
    api._make_request = AsyncMock(return_value=ACK)  # type: ignore[method-assign]

    await api.set_device_control_value("PN-1", 6544, 1, "SN-1", "id", "1")

    assert api._make_request.await_args.kwargs["timeout"] == 5
