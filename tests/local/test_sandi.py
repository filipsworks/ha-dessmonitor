"""Tests for the read-only Sandi 2024 Modbus driver."""

from __future__ import annotations

import pytest

from custom_components.dessmonitor.local.drivers import discover_supported_devices
from custom_components.dessmonitor.local.modbus import (
    ModbusError,
    build_read_holding_response,
    crc16_modbus,
)
from custom_components.dessmonitor.local.sandi import discover_sandi, poll_sandi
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
