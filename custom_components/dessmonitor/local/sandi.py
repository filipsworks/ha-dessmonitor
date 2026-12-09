"""Driver for Sandi/Anenji inverters on the 2024 Modbus map.

The map is ``Modbus_RTU Communication Description, Version 1.0, November 2024``:
protocol number 3-6 in register 184, DessMonitor devcode 6544. It shares the
EyeBond tunnel, the register-201 mode codes and the serial block with the
SMG-II map, so the SMG plausibility checks pass on it as well, but most
telemetry sits at other addresses (battery at 277 instead of 215). This driver
therefore runs before the SMG driver and only claims a route whose register
184 says 3-6. Register addresses and scaling match
tools/arduino/sandi_modbus_mqtt/sandi_map.h.

While local mode holds the collector the DessMonitor cloud cannot reach the
inverter, so the settings the cloud exposes as controls are read and written
here instead, one register at a time, only for the registers in
SANDI_SETTINGS.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .modbus import (
    ModbusError,
    build_write_registers_request,
    parse_write_registers_response,
    to_signed_16,
)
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


@dataclass(frozen=True, slots=True)
class SandiSetting:
    """One writable setting: its registers and how its value is written."""

    register: int
    kind: str  # "number", "select", "time", "datetime" or "button"
    divisor: int = 1
    labels: tuple[tuple[str, int], ...] = ()  # select: (label, raw); button: one raw
    words: int = 1


def _number(register: int, divisor: int = 1) -> SandiSetting:
    return SandiSetting(register, "number", divisor)


def _select(register: int, *labels: str | tuple[str, int]) -> SandiSetting:
    """A select; a bare label takes its position as raw value (0, 1, 2...)."""
    return SandiSetting(
        register,
        "select",
        labels=tuple(
            (label, index) if isinstance(label, str) else label
            for index, label in enumerate(labels)
        ),
    )


def _button(register: int, raw: int) -> SandiSetting:
    return SandiSetting(register, "button", labels=(("PRESS", raw),))


_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# Keyed like the control entities' unique IDs: the devcode 6544 control name,
# lower case, spaces and dashes as underscores. Option labels are the cloud's,
# with the raw values of the 2024 map. Ranges stay with the entities
# (devcode_6544.CONTROL_RANGES); the inverter rejects anything else itself.
SANDI_SETTINGS: dict[str, SandiSetting] = {
    "output_mode": _select(
        600, "Single", "Parallel", "3P1", "3P2", "3P3", "2P1", "2P2"
    ),
    "main_output_priority": _select(601, ("SUB", 1), ("SBU", 2), ("SUF", 3)),
    "secondary_output_priority": _select(602, "OFF", "SUB", "SBU", "SUF"),
    "secondary_output_priority_start_time": SandiSetting(603, "time"),
    "secondary_output_priority_end_time": SandiSetting(604, "time"),
    "output_voltage_setting": _select(
        606, ("220V", 2200), ("230V", 2300), ("240V", 2400)
    ),
    "output_frequency_setting": _select(607, ("50Hz", 5000), ("60Hz", 6000)),
    "op2_overload_alarm_setting": _number(608),
    "whether_the_op2_allows_the_output": _select(609, "Prohibit", "Allow"),
    "battery_type": _select(
        630,
        ("AGM", 0),
        ("FLD", 1),
        ("USER", 2),
        ("Li2", 4),
        ("Li4", 6),
        ("LiB", 8),
    ),
    "battery_overvoltage_protection_point": _number(631, 10),
    "charger_source_priority": _select(
        632, ("SOF", 1), ("SNU", 2), ("OSO", 3), ("SOR", 4)
    ),
    "secondary_charging_priority": _select(633, "OFF", "SOF", "SNU", "OSO", "SOR"),
    "secondary_charging_priority_start_time": SandiSetting(634, "time"),
    "secondary_charging_priority_end_time": SandiSetting(635, "time"),
    "maximum_charging_voltage": _number(637, 10),
    "floating_charge_voltage": _number(638, 10),
    "constant_pressure_to_float_waiting_time": _number(639),
    "maximum_charging_current": _number(640, 10),
    "maximum_mains_charging_current": _number(641, 10),
    "maximum_discharge_current_protection": _number(642),
    "mains_mode_battery_discharge_recovery_point": _number(643, 10),
    "mains_mode_battery_low_voltage_protection_point": _number(644, 10),
    "off_grid_mode_op1_battery_low_voltage_protection_point": _number(645, 10),
    "off_grid_mode_battery_low_voltage_protection_point": _number(646, 10),
    "low_dc_protection_soc_in_ac_mode": _number(647),
    "low_dc_recovery_soc_in_ac_mode": _number(648),
    "soc_protection_value_of_op1__in_off_grid_mode": _number(649),
    "battery_low_cut_off_soc": _number(650),
    "battery_eq_mode_enable": _select(651, "Prohibit", "Enable"),
    "eq_charging_voltage": _number(652, 10),
    "bat_eq_time": _number(653),
    "eq_timeout_exit": _number(654),
    "eq_charging_interval": _number(655),
    "equalization_activated_immediately": _button(656, 1),
    "input_mode": _select(677, "APL", "UPS", "GNT"),
    "buzzer_mode": _select(
        678,
        "Beeps OFF",
        "Beeps ON",
        "Mute when input source changes",
        "Beeps only in fault mode",
    ),
    "lcd_backlight": _select(679, "Timed off", "Always on"),
    "lcd_automatically_returns_to_the_homepage": _select(
        680, "Do not return automatically", "Return automatically after 1 minute"
    ),
    "energy_saving_mode_switch": _select(
        681, "Energy saving mode off", "Energy saving mode is on"
    ),
    "overload_automatic_restart": _select(
        682,
        "Overload failure does not restart",
        "Automatic restart after overload failure",
    ),
    "automatic_restart_when_over_temperature": _select(
        683,
        "Over temperature failure will not restart",
        "Auto restart after over temperature failure",
    ),
    "overload_transfer_to_bypass_enable": _select(684, "Prohibit", "Enable"),
    "dry_contact": _select(689, "Normal mode", "Ground box mode"),
    "automatic_mains_output_enable": _select(
        690,
        "Do not press the boot will not output",
        "Do not press the boot will also be output",
    ),
    "boot_method": _select(
        693,
        "Can be powered on locally or remotely",
        "Only boot locally",
        "Only remote boot",
    ),
    "remote_switch": _select(694, "Remote shutdown", "Remote boot"),
    "exit_fault_mode": _button(695, 1),
    # Year, month, day, hours, minutes, seconds in 696-701, as one write.
    "_inverter_date": SandiSetting(696, "datetime", words=6),
    "clean_generation_power": _button(705, 0xAA),
}

# Whole-value blocks holding every readable setting (buttons are write-only).
_SETTING_BLOCKS = ((600, 12), (630, 26), (677, 25))


def encode_setting(setting: SandiSetting, value: str) -> tuple[int, ...]:
    """Convert a control value (number, label, HH:MM, timestamp) to register values."""
    text = str(value).strip()
    if setting.kind == "button":
        return (setting.labels[0][1],)
    if setting.kind == "select":
        for label, raw in setting.labels:
            if label == text:
                return (raw,)
        raise ValueError(f"{text!r} is not an option of register {setting.register}")
    if setting.kind == "time":
        hours, _, minutes = text.partition(":")
        if not (hours.isdigit() and minutes.isdigit()):
            raise ValueError(f"{text!r} is not a HH:MM time")
        if int(hours) > 23 or int(minutes) > 59:
            raise ValueError(f"{text!r} is not a valid time of day")
        return (int(hours) * 100 + int(minutes),)
    if setting.kind == "datetime":
        stamp = datetime.strptime(text, _DATETIME_FORMAT)
        return (
            stamp.year,
            stamp.month,
            stamp.day,
            stamp.hour,
            stamp.minute,
            stamp.second,
        )
    raw = round(float(text) * setting.divisor)
    if not 0 <= raw <= 0xFFFF:
        raise ValueError(f"{text} does not fit register {setting.register}")
    return (raw,)


def decode_setting(setting: SandiSetting, words: Sequence[int]) -> str:
    """Convert raw register values to the text the control entities show."""
    raw = words[0]
    if setting.kind == "select":
        return next(
            (label for label, value in setting.labels if value == raw), str(raw)
        )
    if setting.kind == "time":
        return f"{raw // 100:02d}:{raw % 100:02d}"
    if setting.kind == "datetime":
        year, month, day, hours, minutes, seconds = words
        return (
            f"{year:04d}-{month:02d}-{day:02d} {hours:02d}:{minutes:02d}:{seconds:02d}"
        )
    if setting.divisor == 1:
        return str(raw)
    return f"{raw / setting.divisor:.1f}"


async def read_settings(send: SendCommand, route: SmgRoute) -> dict[str, str]:
    """Read every readable setting in three block reads; unreadable blocks are left out."""
    registers: dict[int, int] = {}
    for start, count in _SETTING_BLOCKS:
        try:
            words = await read_holding_registers(send, route, start, count)
        except (TimeoutError, ProtocolError):
            continue
        registers.update(zip(range(start, start + count), words))
    values = {}
    for key, setting in SANDI_SETTINGS.items():
        span = range(setting.register, setting.register + setting.words)
        if setting.kind != "button" and all(address in registers for address in span):
            values[key] = decode_setting(setting, [registers[a] for a in span])
    return values


async def read_setting(
    send: SendCommand, route: SmgRoute, setting: SandiSetting
) -> str:
    """Read one setting live."""
    words = await read_holding_registers(send, route, setting.register, setting.words)
    return decode_setting(setting, words)


async def write_setting(
    send: SendCommand, route: SmgRoute, setting: SandiSetting, value: str
) -> str:
    """Write one setting and return what the inverter reports afterwards."""
    raw = encode_setting(setting, value)
    if setting.kind != "button":
        current = await read_holding_registers(
            send, route, setting.register, setting.words
        )
        if tuple(current) == raw:
            # Rewriting an unchanged value would only wear the inverter's EEPROM.
            return decode_setting(setting, raw)
    request = build_write_registers_request(route.slave_address, setting.register, raw)
    response = await send(request, route.device_code, route.collector_address)
    parse_write_registers_response(
        response,
        slave_address=route.slave_address,
        register=setting.register,
        count=len(raw),
    )
    if setting.kind == "button":
        return str(value)
    return await read_setting(send, route, setting)
