"""Tests for the clock-shaped controls and the manual-derived number ranges."""

from __future__ import annotations

from datetime import datetime, time
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.number import NumberMode
from homeassistant.util import dt as dt_util

from custom_components.dessmonitor.clock_control import async_build_clock_entities
from custom_components.dessmonitor.datetime import DessMonitorDateTime
from custom_components.dessmonitor.device_support import get_control_range
from custom_components.dessmonitor.number import (
    DessMonitorNumber,
    _async_build_number_entities,
)
from custom_components.dessmonitor.time import DessMonitorTime
from custom_components.dessmonitor.utils import control_value_kind

DEVICE_META = {"alias": "Test inverter", "devcode": 6544, "devaddr": 1}

# Every control the inverter reports without a unit or an option list, as read
# back from a live ANJ-HHS-11KW-48V.
UNITLESS_CONTROLS = {
    "Secondary Output Priority Start Time": {
        "type": "value",
        "id": "bse_eybond_read_43979",
        "unit": None,
        "hint": None,
    },
    " Inverter Date": {
        "type": "value",
        "id": "sys_eybond_read_44023",
        "unit": None,
        "hint": None,
    },
    "Eq timeout exit": {
        "type": "value",
        "id": "bat_eybond_read_44006",
        "unit": "Min",
        "hint": None,
    },
}
UNITLESS_VALUES = {
    "bse_eybond_read_43979": "00:00",
    "sys_eybond_read_44023": "2026-09-07 02:03:09",
    "bat_eybond_read_44006": "120",
}


def _make_coordinator() -> MagicMock:
    """Coordinator surface exposing the three control shapes under test."""
    coordinator = MagicMock()
    coordinator.data = {
        "SN-1": {
            "device": DEVICE_META,
            "collector": {"pn": "PN-1"},
            "data": [],
        }
    }
    coordinator.ctrl_value_cache = {"SN-1": dict(UNITLESS_VALUES)}
    coordinator.async_get_controls_with_values = AsyncMock(
        return_value=(UNITLESS_CONTROLS, UNITLESS_VALUES)
    )
    coordinator.api.set_device_control_value = AsyncMock(return_value={"err": 0})
    return coordinator


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("00:00", "time"),
        ("23:59", "time"),
        ("2026-09-07 02:03:09", "datetime"),
        ("2026-09-07T02:03:09", "datetime"),
        ("120", None),
        ("48.1", None),
        ("24:00", None),
        ("00:60", None),
        ("SBU", None),
        (None, None),
        (120, None),
    ],
)
def test_control_value_kind(value: object, expected: str | None) -> None:
    """Clock values are recognised by shape without misreading plain numbers."""
    assert control_value_kind(value) == expected


async def test_clock_controls_leave_the_number_platform() -> None:
    """A timer and a timestamp go to time/datetime, the rest stays numeric."""
    coordinator = _make_coordinator()

    numbers = await _async_build_number_entities(coordinator, set())
    times = await async_build_clock_entities(
        coordinator, set(), "time", DessMonitorTime
    )
    datetimes = await async_build_clock_entities(
        coordinator, set(), "datetime", DessMonitorDateTime
    )

    assert [entity._param_id for entity in numbers] == ["bat_eybond_read_44006"]
    assert [entity._param_id for entity in times] == ["bse_eybond_read_43979"]
    assert [entity._param_id for entity in datetimes] == ["sys_eybond_read_44023"]


async def test_time_entity_reads_and_writes_hhmm() -> None:
    """The timer round-trips through the API's ``HH:MM`` representation."""
    coordinator = _make_coordinator()
    (entity,) = await async_build_clock_entities(
        coordinator, set(), "time", DessMonitorTime
    )
    entity.async_write_ha_state = MagicMock()

    assert entity.native_value == time(0, 0)

    await entity.async_set_value(time(7, 30))

    coordinator.api.set_device_control_value.assert_awaited_once()
    written = coordinator.api.set_device_control_value.await_args.kwargs["value"]
    assert written == "07:30"
    assert entity.native_value == time(7, 30)
    assert coordinator.ctrl_value_cache["SN-1"]["bse_eybond_read_43979"] == "07:30"


async def test_datetime_entity_converts_between_local_and_aware() -> None:
    """The inverter's naive local clock is exposed as an aware timestamp."""
    coordinator = _make_coordinator()
    (entity,) = await async_build_clock_entities(
        coordinator, set(), "datetime", DessMonitorDateTime
    )
    entity.async_write_ha_state = MagicMock()

    assert entity.native_value == datetime(
        2026, 9, 7, 2, 3, 9, tzinfo=dt_util.DEFAULT_TIME_ZONE
    )

    local = datetime(2026, 9, 7, 18, 30, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    await entity.async_set_value(dt_util.as_utc(local))

    written = coordinator.api.set_device_control_value.await_args.kwargs["value"]
    assert written == "2026-09-07 18:30:00"


async def test_unparseable_clock_value_yields_no_state() -> None:
    """A malformed value leaves the entity empty rather than raising."""
    coordinator = _make_coordinator()
    entity = DessMonitorTime(
        coordinator, "SN-1", DEVICE_META, {"pn": "PN-1"}, "Timer", "id", "--"
    )

    assert entity.native_value is None


def test_documented_range_overrides_the_guessed_one() -> None:
    """The manual's limits win over the heuristic fallback for known fields."""
    coordinator = _make_coordinator()
    entity = DessMonitorNumber(
        coordinator=coordinator,
        device_sn="SN-1",
        device_meta=DEVICE_META,
        collector_meta={"pn": "PN-1"},
        name="Eq timeout exit",
        api_name="Eq timeout exit",
        param_id="bat_eybond_read_44006",
        initial_value="120",
        unit="Min",
        hint=None,
    )

    # Without the table this control keeps Home Assistant's 0-100 default and
    # cannot even represent the 120 the device reports.
    assert (entity.native_min_value, entity.native_max_value) == (0.0, 900.0)
    assert entity.native_step == 5.0
    assert entity.native_value == 120.0
    assert entity.mode is not NumberMode.BOX

    # A later poll must not widen the documented limits.
    entity._expand_range_to_include(5000.0)
    assert entity.native_max_value == 900.0


def test_unknown_devcode_keeps_the_heuristic_range() -> None:
    """Devices without a documented table are unaffected by the lookup."""
    assert get_control_range(9999, "bat_eybond_read_44006") is None
    assert get_control_range(6544, "sys_eybond_read_44021") is None
