"""Read-only driver for Sandi/Anenji inverters on the 2024 Modbus map.

The map is ``Modbus_RTU Communication Description, Version 1.0, November 2024``:
protocol number 3-6 in register 184, DessMonitor devcode 6544. It shares the
EyeBond tunnel, the register-201 mode codes and the serial block with the
SMG-II map, so the SMG plausibility checks pass on it as well, but most
telemetry sits at other addresses (battery at 277 instead of 215). This driver
therefore runs before the SMG driver and only claims a route whose register
184 says 3-6. Register addresses and scaling match
tools/arduino/sandi_modbus_mqtt/sandi_map.h. No write functions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .modbus import ModbusError, to_signed_16
from .protocol import ProtocolError
from .smg import (
    _OPERATING_MODES,
    SMG_TUNNEL_COLLECTOR_ADDRESS,
    SendCommand,
    SmgRoute,
    _read_serial,
    _tunnel_device_codes,
    read_holding_registers,
)

SANDI_PROTOCOL = "sandi_modbus"
SANDI_CLOUD_DEVICE_CODE = 6544
SANDI_LAYOUT_CODES = range(3, 7)
_LAYOUT_REGISTER = 184
_MODE_REGISTER = 201


@dataclass(frozen=True, slots=True)
class _Field:
    register: int
    title: str
    divisor: int = 1
    signed: bool = True
    words: int = 1
    labels: tuple[str, ...] = ()


_OUTPUT_PRIORITIES = ("OFF", "SUB", "SBU", "SUF")
_CHARGER_PRIORITIES = ("OFF", "SOF", "SNU", "OSO", "SOR")

# Titles are the ones devcode 6544 cloud data maps to, so hybrid mode replaces
# the cloud value in place and existing entities keep their unique IDs.
# Each block covers whole values only: the inverter answers a read that starts
# or ends inside a reserved range with zeros.
_LIVE_BLOCKS: tuple[tuple[int, int, tuple[_Field, ...]], ...] = (
    (
        201,
        7,
        (
            _Field(202, "grid current", 10),
            _Field(203, "Grid Frequency", 100),
            _Field(204, "Grid Power"),
            _Field(206, "AC charging power"),
        ),
    ),
    (
        226,
        6,
        (
            _Field(226, "Inverter Current", 10),
            _Field(227, "Inverter frequency", 100),
            _Field(230, "AC charging current", 10),
            _Field(231, "Inverter Temperature"),
        ),
    ),
    (
        252,
        5,
        (
            _Field(252, "Output Current", 10),
            _Field(253, "Output Frequency", 100),
            _Field(254, "Output Active Power"),
            _Field(255, "Output Apparent Power"),
            _Field(256, "Load Percent"),
        ),
    ),
    (
        277,
        5,
        (
            _Field(277, "Battery Voltage", 10),
            _Field(278, "Battery Current", 10),
            _Field(279, "Battery Power"),
            _Field(280, "SOC", signed=False),
            _Field(281, "DC Module Temperature"),
        ),
    ),
    (
        302,
        4,
        (
            _Field(302, "PV Power"),
            _Field(303, "PV Total Charger Power"),
            _Field(304, "PV Charging Current", 10),
            _Field(305, "PV Temperature"),
        ),
    ),
    (
        338,
        16,
        (
            _Field(338, "Grid Voltage", 10),
            _Field(342, "Inverter Voltage", 10),
            _Field(346, "Output Voltage", 10),
            _Field(351, "PV1 Voltage", 10),
            _Field(352, "PV1 Charger Current", 10),
            _Field(353, "PV1 Charger Power"),
        ),
    ),
    (
        384,
        8,
        (
            _Field(384, "Second Output Voltage", 10),
            _Field(389, "PV2 Voltage", 10),
            _Field(390, "PV2 Charger Current", 10),
            _Field(391, "PV2 Charger Power"),
        ),
    ),
)

# Settings and energy counters change slowly; they are read every sixth poll.
_SLOW_BLOCKS: tuple[tuple[int, int, tuple[_Field, ...]], ...] = (
    (
        605,
        2,
        (
            _Field(605, "Output priority", signed=False, labels=_OUTPUT_PRIORITIES),
            _Field(606, "Output Voltage Setting", 10, signed=False),
        ),
    ),
    (
        636,
        1,
        (
            _Field(
                636, "Charger Source Priority", signed=False, labels=_CHARGER_PRIORITIES
            ),
        ),
    ),
    (
        702,
        3,
        (
            _Field(702, "Energy Today", 100, signed=False),
            _Field(703, "Energy Total", 100, signed=False, words=2),
        ),
    ),
)


def decode_block(
    start: int, registers: tuple[int, ...], fields: tuple[_Field, ...]
) -> dict[str, Any]:
    """Decode one block; labelled values without a label are left out."""
    values: dict[str, Any] = {}
    if start == _MODE_REGISTER:
        mode = registers[0]
        if mode not in _OPERATING_MODES:
            raise ModbusError(f"Sandi operating mode {mode} is not plausible")
        values["Operating mode"] = _OPERATING_MODES[mode]
    for field in fields:
        offset = field.register - start
        raw = registers[offset]
        if field.words == 2:
            raw = (raw << 16) | registers[offset + 1]
        elif field.signed:
            raw = to_signed_16(raw)
        if field.labels:
            if raw < len(field.labels):
                values[field.title] = field.labels[raw]
            continue
        values[field.title] = (
            raw
            if field.divisor == 1
            else round(raw / field.divisor, len(str(field.divisor)) - 1)
        )
    return values


@dataclass(frozen=True, slots=True)
class SandiDevice:
    """Sandi inverter discovered behind a collector."""

    route: SmgRoute
    serial: str
    layout_code: int


async def _layout_code(send: SendCommand, route: SmgRoute) -> int:
    return (await read_holding_registers(send, route, _LAYOUT_REGISTER, 1))[0]


async def _find_route(
    send: SendCommand, configured_device_code: int, reported_device_code: int
) -> SmgRoute:
    """Return the first tunnel route that answers register 184 with 3-6."""
    configured = (
        0
        if configured_device_code == SANDI_CLOUD_DEVICE_CODE
        else configured_device_code
    )
    for device_code in _tunnel_device_codes(configured, reported_device_code):
        for collector_address in (SMG_TUNNEL_COLLECTOR_ADDRESS, 1):
            route = SmgRoute(device_code, collector_address, 1)
            try:
                layout = await _layout_code(send, route)
            except (TimeoutError, ProtocolError):
                continue
            if layout not in SANDI_LAYOUT_CODES:
                # This route answers, so it is the inverter, just another map.
                raise ModbusError(f"register 184 = {layout}: not the 2024 Sandi map")
            return route
    raise ModbusError("no Sandi Modbus inverter responded")


async def discover_sandi(
    send: SendCommand,
    *,
    collector_product_number: str,
    configured_device_code: int = 0,
    reported_device_code: int = 0,
    max_address: int = 16,
) -> tuple[SandiDevice, ...]:
    """Find the tunnel route, then every slave whose register 184 says 3-6."""
    if not 1 <= max_address <= 247:
        raise ModbusError("maximum Modbus slave address must be between 1 and 247")
    route = await _find_route(send, configured_device_code, reported_device_code)
    devices: list[SandiDevice] = []
    serials: set[str] = set()
    for slave_address in range(1, max_address + 1):
        slave = SmgRoute(route.device_code, route.collector_address, slave_address)
        try:
            layout = await _layout_code(send, slave)
            await poll_sandi(send, slave)  # proves the live map decodes
        except (TimeoutError, ProtocolError):
            if devices:
                break
            continue
        if layout not in SANDI_LAYOUT_CODES:
            break
        serial = await _read_serial(send, slave)
        if serial in serials:
            break  # firmware that ignores the slave field answers every address
        serials.add(serial)
        devices.append(
            SandiDevice(
                route=slave,
                serial=serial or f"{collector_product_number}-{slave_address}",
                layout_code=layout,
            )
        )
        if not serial:
            break  # uniqueness of further addresses cannot be proven
    if not devices:
        raise ModbusError("no Sandi Modbus inverter responded")
    return tuple(devices)


async def poll_sandi(
    send: SendCommand, route: SmgRoute, *, include_slow: bool = False
) -> dict[str, Any]:
    """Read the live blocks, plus settings and energy when asked."""
    values: dict[str, Any] = {}
    blocks = _LIVE_BLOCKS + (_SLOW_BLOCKS if include_slow else ())
    for start, count, fields in blocks:
        try:
            registers = await read_holding_registers(send, route, start, count)
        except (TimeoutError, ProtocolError):
            if start == _MODE_REGISTER:
                raise
            continue
        values.update(decode_block(start, registers, fields))
    return values
