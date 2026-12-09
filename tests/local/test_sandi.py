"""Tests for the read-only Sandi 2024 Modbus driver."""

from __future__ import annotations

import pytest

from custom_components.dessmonitor.local.drivers import discover_supported_devices
from custom_components.dessmonitor.local.modbus import (
    ModbusError,
    ModbusExceptionResponse,
    build_read_holding_response,
    crc16_modbus,
)
from custom_components.dessmonitor.local.sandi import (
    SANDI_SETTINGS,
    discover_sandi,
    encode_setting,
    poll_sandi,
    read_settings,
    write_setting,
)
from custom_components.dessmonitor.local.smg import SmgRoute

# Registers read from a real unit (protocol 4) through its EyeBond datalogger.
_SERIAL = b"SANDI1234567"
_BLOCKS: dict[int, list[int]] = {
    184: [4],
    201: [3, 0, 0, 0, 0, 0, 257],
    226: [0, 5001, 0, 0, 0, 28],
    252: [11, 5001, 193, 253, 2],
    277: [521, 0xFF06, 0xFB50, 79, 18],  # discharging: -25.0 A, -1200 W
    302: [1542, 1203, 222, 18],
    338: [0, 0, 0, 0, 2300, 34, 281, 0, 2300, 11, 195, 253, 2, 3751, 41, 1546],
    384: [0, 0, 0, 0, 0, 336, 0, 0],
    605: [2, 2300],
    636: [3],
    702: [107, 1, 17426],
}


def _sandi_send(calls: list[tuple[int, int, int, int, int]], layout: int = 4):
    async def send(payload: bytes, device_code: int, collector_address: int) -> bytes:
        assert len(payload) == 8
        assert int.from_bytes(payload[-2:], "little") == crc16_modbus(payload[:-2])
        slave, function = payload[0], payload[1]
        register = int.from_bytes(payload[2:4], "big")
        count = int.from_bytes(payload[4:6], "big")
        calls.append((device_code, collector_address, slave, function, register))
        if (device_code, collector_address, slave) != (1, 0xFF, 1):
            return b""
        if register == 186:
            raw = _SERIAL.ljust(count * 2, b"\x00")
            values = [int.from_bytes(raw[i : i + 2], "big") for i in range(0, count * 2, 2)]
        elif register == 184:
            values = [layout]
        elif register in _BLOCKS:
            values = _BLOCKS[register]
        else:
            return b""
        assert len(values) == count
        return build_read_holding_response(slave, values)

    return send


async def test_discovery_and_poll_decode_the_2024_map_read_only() -> None:
    """Values land on devcode 6544's titles with the sketch's scaling."""
    calls: list[tuple[int, int, int, int, int]] = []
    send = _sandi_send(calls)

    devices = await discover_sandi(
        send, collector_product_number="PN1", reported_device_code=258, max_address=2
    )
    assert [(d.serial, d.layout_code, d.route) for d in devices] == [
        ("SANDI1234567", 4, SmgRoute(1, 0xFF, 1))
    ]

    values = await poll_sandi(send, devices[0].route, include_slow=True)
    assert values == {
        "Operating mode": "Off-Grid Mode",
        "grid current": 0.0,
        "Grid Frequency": 0.0,
        "Grid Power": 0,
        "AC charging power": 0,
        "Inverter Current": 0.0,
        "Inverter frequency": 50.01,
        "AC charging current": 0.0,
        "Inverter Temperature": 28,
        "Output Current": 1.1,
        "Output Frequency": 50.01,
        "Output Active Power": 193,
        "Output Apparent Power": 253,
        "Load Percent": 2,
        "Battery Voltage": 52.1,
        "Battery Current": -25.0,
        "Battery Power": -1200,
        "SOC": 79,
        "DC Module Temperature": 18,
        "PV Power": 1542,
        "PV Total Charger Power": 1203,
        "PV Charging Current": 22.2,
        "PV Temperature": 18,
        "Grid Voltage": 0.0,
        "Inverter Voltage": 230.0,
        "Output Voltage": 230.0,
        "PV1 Voltage": 375.1,
        "PV1 Charger Current": 4.1,
        "PV1 Charger Power": 1546,
        "Second Output Voltage": 0.0,
        "PV2 Voltage": 33.6,
        "PV2 Charger Current": 0.0,
        "PV2 Charger Power": 0,
        "Output priority": "SBU",
        "Output Voltage Setting": 230.0,
        "Charger Source Priority": "OSO",
        "Energy Today": 1.07,
        "Energy Total": 829.62,
    }
    assert {call[3] for call in calls} == {3}

    fast = await poll_sandi(send, devices[0].route)
    assert "Energy Total" not in fast and "Output priority" not in fast


async def test_other_maps_are_rejected_after_one_answer() -> None:
    """An SMG-II answer in register 184 ends the probe instead of trying more routes."""
    calls: list[tuple[int, int, int, int, int]] = []
    with pytest.raises(ModbusError, match="register 184 = 1"):
        await discover_sandi(
            _sandi_send(calls, layout=1),
            collector_product_number="PN1",
            reported_device_code=258,
        )
    assert [call[4] for call in calls] == [184]


async def test_poll_fails_when_the_mode_block_is_unreadable() -> None:
    """The coordinator must see a failed poll, not a silently empty one."""

    async def send(payload: bytes, device_code: int, collector_address: int) -> bytes:
        return b""

    with pytest.raises(ModbusError):
        await poll_sandi(send, SmgRoute(1, 0xFF, 1))


async def test_driver_order_claims_sandi_before_smg() -> None:
    """The SMG checks pass on this map too, so Sandi has to be tried first."""
    driver, devices = await discover_supported_devices(
        _sandi_send([]),
        collector_product_number="PN1",
        reported_device_code=258,
        max_address=2,
    )
    assert driver.key == "sandi_modbus"
    assert devices[0].entity_device_code == 6544
    assert devices[0].values["Battery Voltage"] == 52.1
    assert devices[0].values["Charger Source Priority"] == "OSO"


# --- settings (written only while local mode holds the collector) -----------


class _Inverter:
    """Register bank answering function 3 and 16 like the real unit."""

    def __init__(self, registers: dict[int, int], reject: int | None = None) -> None:
        self.registers = dict(registers)
        self.writes: list[tuple[int, int]] = []
        self.reject = reject

    async def send(self, payload: bytes, device_code: int, collector_address: int) -> bytes:
        assert int.from_bytes(payload[-2:], "little") == crc16_modbus(payload[:-2])
        slave, function = payload[0], payload[1]
        register = int.from_bytes(payload[2:4], "big")
        if function == 0x10:
            count = int.from_bytes(payload[4:6], "big")
            assert payload[6] == count * 2 and len(payload) == 9 + count * 2
            values = [
                int.from_bytes(payload[7 + 2 * i : 9 + 2 * i], "big")
                for i in range(count)
            ]
            if values[0] == self.reject:
                frame = bytes((slave, 0x90, 3))
                return frame + crc16_modbus(frame).to_bytes(2, "little")
            for offset, value in enumerate(values):
                self.writes.append((register + offset, value))
                self.registers[register + offset] = value
            echo = payload[:6]
            return echo + crc16_modbus(echo).to_bytes(2, "little")
        count = int.from_bytes(payload[4:6], "big")
        return build_read_holding_response(
            slave, [self.registers.get(register + i, 0) for i in range(count)]
        )


_ROUTE = SmgRoute(1, 0xFF, 1)
# Settings read from the real unit through the bridge: OSO, SBU, LiB, 10 A AC.
_SETTINGS = {
    600: 0, 601: 2, 602: 0, 603: 0, 604: 0, 606: 2300, 607: 5000, 608: 50, 609: 0,
    630: 8, 631: 590, 632: 3, 633: 0, 634: 2330, 635: 600, 637: 564, 638: 564,
    639: 30, 640: 1500, 641: 100, 642: 0, 643: 0, 644: 520, 645: 480, 646: 400,
    647: 20, 648: 30, 649: 0, 650: 0, 651: 0, 652: 620, 653: 60, 654: 120,
    655: 30, 677: 1, 678: 0, 679: 0, 680: 0, 681: 0, 682: 1, 683: 1, 684: 0,
    689: 0, 690: 0, 693: 0, 694: 1, 696: 2026, 697: 12, 698: 9, 699: 16,
    700: 24, 701: 10,
}


async def test_settings_decode_to_the_cloud_control_values() -> None:
    """Labels, scaled numbers and HH:MM match what the 6544 controls show."""
    values = await read_settings(_Inverter(_SETTINGS).send, _ROUTE)
    assert values["charger_source_priority"] == "OSO"
    assert values["main_output_priority"] == "SBU"
    assert values["secondary_charging_priority"] == "OFF"
    assert values["battery_type"] == "LiB"
    assert values["output_voltage_setting"] == "230V"
    assert values["maximum_mains_charging_current"] == "10.0"
    assert values["floating_charge_voltage"] == "56.4"
    assert values["eq_timeout_exit"] == "120"
    assert values["secondary_charging_priority_start_time"] == "23:30"
    assert values["secondary_charging_priority_end_time"] == "06:00"
    assert values["buzzer_mode"] == "Beeps OFF"
    assert values["remote_switch"] == "Remote boot"
    assert values["overload_automatic_restart"] == (
        "Automatic restart after overload failure"
    )
    assert values["_inverter_date"] == "2026-12-09 16:24:10"
    assert "exit_fault_mode" not in values  # buttons are write-only
    buttons = [k for k, v in SANDI_SETTINGS.items() if v.kind == "button"]
    assert len(buttons) == 3
    assert len(values) == len(SANDI_SETTINGS) - len(buttons)


async def test_write_sends_one_function_16_and_reads_back() -> None:
    inverter = _Inverter(_SETTINGS)
    shown = await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["maximum_mains_charging_current"], "80.0"
    )
    assert inverter.writes == [(641, 800)]
    assert shown == "80.0"

    shown = await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["charger_source_priority"], "SOF"
    )
    assert inverter.writes[-1] == (632, 1) and shown == "SOF"

    await write_setting(
        inverter.send,
        _ROUTE,
        SANDI_SETTINGS["secondary_output_priority_start_time"],
        "07:45",
    )
    assert inverter.writes[-1] == (603, 745)

    await write_setting(inverter.send, _ROUTE, SANDI_SETTINGS["exit_fault_mode"], "1")
    assert inverter.writes[-1] == (695, 1)

    await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["buzzer_mode"], "Beeps only in fault mode"
    )
    assert inverter.writes[-1] == (678, 3)

    await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["clean_generation_power"], "1"
    )
    assert inverter.writes[-1] == (705, 0xAA)


async def test_clock_is_written_as_one_six_register_request() -> None:
    inverter = _Inverter(_SETTINGS)
    shown = await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["_inverter_date"], "2026-12-09 15:30:05"
    )
    assert inverter.writes == [
        (696, 2026),
        (697, 12),
        (698, 9),
        (699, 15),
        (700, 30),
        (701, 5),
    ]
    assert shown == "2026-12-09 15:30:05"
    with pytest.raises(ValueError):
        encode_setting(SANDI_SETTINGS["_inverter_date"], "2026-13-01 00:00:00")


async def test_unchanged_values_are_not_rewritten() -> None:
    """A rewrite of the same value would only wear the inverter's EEPROM."""
    inverter = _Inverter(_SETTINGS)
    shown = await write_setting(
        inverter.send, _ROUTE, SANDI_SETTINGS["charger_source_priority"], "OSO"
    )
    assert shown == "OSO" and inverter.writes == []


async def test_rejected_and_unencodable_writes_raise() -> None:
    inverter = _Inverter(_SETTINGS, reject=1300)
    with pytest.raises(ModbusExceptionResponse):
        await write_setting(
            inverter.send, _ROUTE, SANDI_SETTINGS["maximum_charging_current"], "130"
        )
    for key, value in (
        ("charger_source_priority", "OFF"),
        ("secondary_output_priority_start_time", "24:00"),
        ("maximum_charging_current", "abc"),
    ):
        with pytest.raises(ValueError):
            encode_setting(SANDI_SETTINGS[key], value)
    assert inverter.writes == []
