"""Small driver boundary for local inverter protocols.

The coordinator owns connection lifecycle and scheduling; drivers own only
protocol detection, validation, and value decoding. New collector/inverter
families can therefore be added without duplicating network or HA logic.
Drivers are read-only unless they also define ``settings``,
``read_settings``, ``read_setting`` and ``write_setting`` (Sandi only).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .discovery import DiscoveryError, discover_p17, query_p17
from .profile import CommandNotSupported
from .protocol import ProtocolError
from .sandi import (
    SANDI_CLOUD_DEVICE_CODE,
    SANDI_PROTOCOL,
    SANDI_SETTINGS,
    discover_sandi,
    poll_sandi,
    read_setting,
    read_settings,
    write_setting,
)
from .smg import (
    SMG_CLOUD_DEVICE_CODE,
    SMG_PROTOCOL,
    SMG_REPORTED_COLLECTOR_CODES,
    SmgRoute,
    discover_smg,
    poll_smg,
)

SendCommand = Callable[[bytes, int, int], Awaitable[bytes]]

P17_PROTOCOL = "p17"


@dataclass(slots=True)
class LocalDevice:
    """Protocol-neutral description and runtime state for one inverter."""

    driver_key: str
    transport_device_code: int
    collector_address: int
    device_address: int
    entity_device_code: int
    serial: str
    model: str
    firmware: str
    metadata: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    disabled_queries: set[str] = field(default_factory=set)
    # Writable settings by key, for drivers that define them.
    settings: dict[str, str] = field(default_factory=dict)


class ReadOnlyLocalDriver(Protocol):
    """Interface implemented by every auditable, read-only local driver."""

    key: str

    async def discover(
        self,
        send: SendCommand,
        *,
        collector_product_number: str,
        configured_device_code: int,
        reported_device_code: int,
        max_address: int,
    ) -> tuple[LocalDevice, ...]:
        """Return verified devices or raise when this protocol does not match."""

    async def poll(
        self, send: SendCommand, device: LocalDevice, *, cycle: int
    ) -> dict[str, Any]:
        """Return one validated telemetry update."""


class P17Driver:
    """Read-only PI18/P17 ASCII driver."""

    key = P17_PROTOCOL

    async def discover(
        self,
        send: SendCommand,
        *,
        collector_product_number: str,
        configured_device_code: int,
        reported_device_code: int,
        max_address: int,
    ) -> tuple[LocalDevice, ...]:
        # 2376, 6544 and tunnel code 1 are Modbus hints, not P17 tunnel codes.
        p17_configured = (
            0
            if configured_device_code in _MODBUS_HINT_CODES
            else configured_device_code
        )
        p17_reported = 0 if reported_device_code == 1 else reported_device_code
        result = await discover_p17(
            send,
            collector_product_number=collector_product_number,
            configured_device_code=p17_configured,
            reported_device_code=p17_reported,
            max_address=max_address,
        )
        devices: list[LocalDevice] = []
        for inverter in result.inverters:
            model = str(inverter.metadata.get("GMN", "Local inverter"))
            rated_power = inverter.metadata.get("rated_output_power")
            rated_voltage = inverter.metadata.get("rated_battery_voltage")
            ratings = "/".join(
                part
                for part in (
                    f"{rated_power}W" if rated_power else "",
                    f"{rated_voltage:g}V" if rated_voltage else "",
                )
                if part
            )
            if ratings:
                model = f"{model} ({ratings})"
            device = LocalDevice(
                driver_key=self.key,
                transport_device_code=result.device_code,
                collector_address=inverter.address,
                device_address=inverter.address,
                entity_device_code=result.device_code,
                serial=inverter.serial,
                model=model,
                firmware=str(inverter.metadata.get("VFW", "")),
                metadata=dict(inverter.metadata),
            )
            device.values.update(await self.poll(send, device, cycle=0))
            devices.append(device)
        return tuple(devices)

    async def poll(
        self, send: SendCommand, device: LocalDevice, *, cycle: int
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        successful_primary = False
        commands = ["GS", "MOD"]
        if cycle and cycle % 6 == 0:
            commands.append("GS2")
        if cycle and cycle % 12 == 0:
            commands.append("ET")

        for command in commands:
            if command in device.disabled_queries:
                continue
            try:
                result = await query_p17(
                    send,
                    device.transport_device_code,
                    device.collector_address,
                    command,
                )
            except CommandNotSupported:
                device.disabled_queries.add(command)
                continue
            except (TimeoutError, ProtocolError):
                if command == "GS":
                    raise
                continue
            values.update(result)
            successful_primary |= command == "GS"
        if not successful_primary:
            raise ProtocolError("P17 primary status query did not succeed")
        return values


class SmgModbusDriver:
    """Read-only SMG Modbus RTU driver."""

    key = SMG_PROTOCOL

    async def discover(
        self,
        send: SendCommand,
        *,
        collector_product_number: str,
        configured_device_code: int,
        reported_device_code: int,
        max_address: int,
    ) -> tuple[LocalDevice, ...]:
        discovered = await discover_smg(
            send,
            collector_product_number=collector_product_number,
            configured_device_code=configured_device_code,
            reported_device_code=reported_device_code,
            max_address=max_address,
        )
        return tuple(
            LocalDevice(
                driver_key=self.key,
                transport_device_code=item.route.device_code,
                collector_address=item.route.collector_address,
                device_address=item.route.slave_address,
                entity_device_code=SMG_CLOUD_DEVICE_CODE,
                serial=item.serial,
                model=item.model,
                firmware=item.firmware,
                metadata=dict(item.metadata),
                values=dict(item.initial_values),
            )
            for item in discovered
        )

    async def poll(
        self, send: SendCommand, device: LocalDevice, *, cycle: int
    ) -> dict[str, Any]:
        return await poll_smg(
            send,
            SmgRoute(
                device.transport_device_code,
                device.collector_address,
                device.device_address,
            ),
            include_status=cycle % 6 == 0,
        )


def _modbus_route(device: LocalDevice) -> SmgRoute:
    return SmgRoute(
        device.transport_device_code, device.collector_address, device.device_address
    )


class SandiModbusDriver:
    """Driver for the 2024 Sandi/Anenji Modbus map (devcode 6544), with settings."""

    key = SANDI_PROTOCOL
    settings = SANDI_SETTINGS

    async def discover(
        self,
        send: SendCommand,
        *,
        collector_product_number: str,
        configured_device_code: int,
        reported_device_code: int,
        max_address: int,
    ) -> tuple[LocalDevice, ...]:
        discovered = await discover_sandi(
            send,
            collector_product_number=collector_product_number,
            configured_device_code=configured_device_code,
            reported_device_code=reported_device_code,
            max_address=max_address,
        )
        devices = []
        for item in discovered:
            device = LocalDevice(
                driver_key=self.key,
                transport_device_code=item.route.device_code,
                collector_address=item.route.collector_address,
                device_address=item.route.slave_address,
                entity_device_code=SANDI_CLOUD_DEVICE_CODE,
                serial=item.serial,
                model=f"Sandi / Modbus (protocol {item.layout_code})",
                firmware="",
                metadata={"protocol": self.key, "layout_code": item.layout_code},
            )
            device.values.update(await self.poll(send, device, cycle=0))
            devices.append(device)
        return tuple(devices)

    async def poll(
        self, send: SendCommand, device: LocalDevice, *, cycle: int
    ) -> dict[str, Any]:
        return await poll_sandi(
            send, _modbus_route(device), include_slow=cycle % 6 == 0
        )

    async def read_settings(
        self, send: SendCommand, device: LocalDevice
    ) -> dict[str, str]:
        return await read_settings(send, _modbus_route(device))

    async def read_setting(
        self, send: SendCommand, device: LocalDevice, key: str
    ) -> str:
        return await read_setting(send, _modbus_route(device), SANDI_SETTINGS[key])

    async def write_setting(
        self, send: SendCommand, device: LocalDevice, key: str, value: str
    ) -> str:
        return await write_setting(
            send, _modbus_route(device), SANDI_SETTINGS[key], value
        )


_MODBUS_HINT_CODES = (1, SMG_CLOUD_DEVICE_CODE, SANDI_CLOUD_DEVICE_CODE)

# Sandi must come before SMG: the SMG checks also pass on the Sandi map, but
# decode the wrong addresses. The Sandi driver gives up on any other map.
DRIVERS: tuple[ReadOnlyLocalDriver, ...] = (
    P17Driver(),
    SandiModbusDriver(),
    SmgModbusDriver(),
)


async def discover_supported_devices(
    send: SendCommand,
    *,
    collector_product_number: str,
    configured_device_code: int = 0,
    reported_device_code: int = 0,
    max_address: int = 16,
) -> tuple[ReadOnlyLocalDriver, tuple[LocalDevice, ...]]:
    """Try a bounded driver order and return the first verified protocol."""
    drivers = list(DRIVERS)
    if (
        configured_device_code in _MODBUS_HINT_CODES
        or reported_device_code in SMG_REPORTED_COLLECTOR_CODES
    ):
        drivers.append(drivers.pop(0))  # Modbus hint: try P17 last

    failures: list[str] = []
    for driver in drivers:
        try:
            devices = await driver.discover(
                send,
                collector_product_number=collector_product_number,
                configured_device_code=configured_device_code,
                reported_device_code=reported_device_code,
                max_address=max_address,
            )
        except (TimeoutError, ProtocolError, DiscoveryError) as err:
            failures.append(f"{driver.key}: {err}")
            continue
        if devices:
            return driver, devices
    raise DiscoveryError(
        "no supported read-only local protocol responded (" + "; ".join(failures) + ")"
    )
