"""Sandi inverter -> MQTT bridge through the built-in EyeBond Wi-Fi datalogger.

The datalogger has no MQTT option and no web UI, but it accepts the EyeBond UDP
callback (`set>server=IP:PORT;` on UDP 58899): it then dials this host on TCP
8899 and tunnels Modbus RTU to the inverter. This bridge reuses the
integration's collector server for that session, reads the 2024 Sandi/Anenji
register map (the one in tools/arduino/sandi_modbus_mqtt/sandi_map.h, DessMonitor
devcode 6544) and publishes it with Home Assistant MQTT discovery, the same way
the ESP32 sketch does. Read-only: the local package has no Modbus write path.

Configured from the environment; run.sh loads .env. See README.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

import paho.mqtt.client as mqtt

REPO = Path(__file__).resolve().parents[2]
MAP_H = REPO / "tools" / "arduino" / "sandi_modbus_mqtt" / "sandi_map.h"
sys.path.insert(0, str(REPO / "tools" / "cli"))
from local_probe import _load_local_module  # noqa: E402  loads local/ without HA

_LOGGER = logging.getLogger("sandi_bridge")

PROTOCOL_ADDR, SERIAL_ADDR, SERIAL_REGS = 184, 186, 12
SUPPORTED_PROTOCOLS = range(3, 7)  # register 184 values that use this map
MAX_FAILED_POLLS = 3


# ── register map (parsed from the sketch's header, one source of truth) ─────
@dataclass(frozen=True)
class Reg:
    key: str
    name: str
    addr: int
    fmt: str
    scale: float
    unit: str | None
    dclass: str | None
    kind: str
    options: tuple[str, ...] | None

    @property
    def words(self) -> int:
        return 2 if self.fmt == "kU32" else 1


@dataclass(frozen=True)
class Block:
    start: int
    count: int
    settings: bool


_STR = r'("[^"]*"|nullptr)'
_REG_ROW = re.compile(
    r'\{"(\w+)", "([^"]+)", (\d+), (k\w+), ([\d.]+)f?, '
    + _STR + ", " + _STR + r", (k\w+), [^,]+, [^,]+, [^,]+, " + _STR + r"\}"
)
_BLOCK_ROW = re.compile(r"\{(\d+), (\d+), (true|false)\}")


def _text(token: str) -> str | None:
    return None if token == "nullptr" else token.strip('"')


def load_map(source: str) -> tuple[list[Block], list[Reg]]:
    """Return polled blocks and every readable register from sandi_map.h."""
    for name, value in re.findall(r'#define (SANDI_\w+) ("[^"]*")', source):
        source = source.replace(f" {name}}}", f" {value}}}")
    blocks = [Block(int(s), int(c), f == "true") for s, c, f in _BLOCK_ROW.findall(source)]
    regs = []
    for key, name, addr, fmt, scale, unit, dclass, kind, options in _REG_ROW.findall(source):
        opts = _text(options)
        regs.append(
            Reg(key, name, int(addr), fmt, float(scale), _text(unit), _text(dclass),
                kind, tuple(opts.split(",")) if opts is not None else None)
        )
    if len(regs) != source.count('{"') or not blocks:
        raise ValueError(f"could not parse every register row in {MAP_H}")
    # Buttons are write-only: no block holds them, and this bridge never writes.
    return blocks, [r for r in regs if r.kind != "kButton" and block_of(r, blocks)]


def block_of(reg: Reg, blocks: list[Block]) -> Block | None:
    return next(
        (b for b in blocks if b.start <= reg.addr and reg.addr + reg.words <= b.start + b.count),
        None,
    )


def decode(reg: Reg, cache: dict[int, int]) -> float | int | str:
    """Mirror formatValue() in the sketch: labels for options, scaled numbers otherwise."""
    raw = cache[reg.addr]
    if reg.fmt == "kS16" and raw > 0x7FFF:
        raw -= 0x10000
    elif reg.fmt == "kU32":
        raw = (raw << 16) | cache[reg.addr + 1]
    if reg.options is not None:
        return reg.options[raw] if 0 <= raw < len(reg.options) and reg.options[raw] else str(raw)
    decimals = 2 if reg.scale < 0.05 else 1 if reg.scale < 0.5 else 0
    value = round(raw * reg.scale, decimals)
    return int(value) if decimals == 0 else value


# ── MQTT side ───────────────────────────────────────────────────────────────
class Publisher:
    """Discovery + one JSON state topic, like the sketch and meshtastic-ha-bridge."""

    def __init__(self, cfg: dict[str, str]) -> None:
        self.prefix = cfg["MQTT_PREFIX"].strip("/")
        self.discovery = cfg["MQTT_DISCOVERY_PREFIX"].strip("/")
        self.name = cfg["DEVICE_NAME"]
        self.state_topic = f"{self.prefix}/state"
        self.status_topic = f"{self.prefix}/status"
        self.online = False
        self.announced: set[str] = set()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{self.prefix}-bridge")
        if cfg.get("MQTT_USERNAME"):
            self.client.username_pw_set(cfg["MQTT_USERNAME"], cfg.get("MQTT_PASSWORD", ""))
        self.client.will_set(self.status_topic, "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = lambda *_: _LOGGER.warning("MQTT disconnected; reconnecting")
        self.client.connect_async(cfg["MQTT_HOST"], int(cfg["MQTT_PORT"]), keepalive=60)
        self.client.loop_start()

    def _on_connect(self, client, _userdata, _flags, reason_code, _props=None) -> None:
        if reason_code.is_failure:
            _LOGGER.error("MQTT connect refused: %s", reason_code)
            return
        _LOGGER.info("MQTT connected")
        self.announced.clear()  # broker may have lost retained configs
        client.publish(self.status_topic, "online" if self.online else "offline", qos=1, retain=True)

    def set_online(self, value: bool) -> None:
        if value != self.online:
            self.online = value
            self.client.publish(self.status_topic, "online" if value else "offline", qos=1, retain=True)

    def publish(self, values: dict, regs: dict[str, Reg], device: dict, settings_keys: set[str]) -> None:
        if not self.client.is_connected():
            return
        for key in values.keys() - self.announced:
            reg = regs[key]
            cfg = {
                "name": reg.name,
                "unique_id": f"{self.prefix}_{key}",
                "state_topic": self.state_topic,
                "value_template": f"{{{{ value_json.{key} }}}}",
                "availability_topic": self.status_topic,
                "device": device,
            }
            if reg.unit:
                cfg["unit_of_measurement"] = reg.unit
            if reg.dclass:
                cfg["device_class"] = reg.dclass
            if reg.kind == "kSensor" and reg.unit and key not in settings_keys:
                cfg["state_class"] = "total_increasing" if reg.dclass == "energy" else "measurement"
            if key in settings_keys:
                cfg["entity_category"] = "diagnostic"
            topic = f"{self.discovery}/sensor/{self.prefix}/{key}/config"
            self.client.publish(topic, json.dumps(cfg), qos=1, retain=True)
            self.announced.add(key)
        self.client.publish(self.state_topic, json.dumps(values), qos=0, retain=True)

    def stop(self) -> None:
        self.client.on_disconnect = None  # our own disconnect is not a fault
        with contextlib.suppress(RuntimeError, ValueError):  # broker unreachable at shutdown
            self.client.publish(self.status_topic, "offline", qos=1, retain=True).wait_for_publish(2)
        self.client.loop_stop()
        self.client.disconnect()


# ── collector side ──────────────────────────────────────────────────────────
def local_ip_towards(ip: str) -> str:
    """The LAN address this host uses to reach ip (UDP connect sends nothing)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((ip, 58899))
        return sock.getsockname()[0]


class Bridge:
    def __init__(self, cfg: dict[str, str]) -> None:
        self.cfg = cfg
        self.blocks, regs = load_map(MAP_H.read_text())
        self.regs = {r.key: r for r in regs}
        self.settings_keys = {r.key for r in regs if block_of(r, self.blocks).settings}
        self.poll_interval = float(cfg["POLL_INTERVAL"])
        self.settings_interval = float(cfg["SETTINGS_INTERVAL"])
        self.smg = _load_local_module("smg")
        self.route = self.smg.SmgRoute(
            device_code=int(cfg["SANDI_TUNNEL_CODE"]),
            collector_address=int(cfg["SANDI_COLLECTOR_ADDRESS"]),
            slave_address=int(cfg["SANDI_SLAVE"]),
        )
        collector_ip = cfg["COLLECTOR_IP"]
        listen_ip = cfg.get("BRIDGE_LISTEN_IP") or local_ip_towards(collector_ip)
        tcp_port = int(cfg["BRIDGE_TCP_PORT"])
        self.server = _load_local_module("server").CollectorServer(
            host=listen_ip,
            port=tcp_port,
            allowed_peer_ip=collector_ip,
            on_ready=self._on_ready,
            on_disconnect=self._on_disconnect,
        )
        self.announcer = _load_local_module("announcer").CollectorAnnouncer(
            server_ip=listen_ip,
            server_port=tcp_port,
            collector_ip=collector_ip,
            collector_udp_port=int(cfg["COLLECTOR_UDP_PORT"]),
        )
        self.publisher = Publisher(cfg)
        self.session: asyncio.Task | None = None
        _LOGGER.info("Asking collector %s to call back to %s:%d", collector_ip, listen_ip, tcp_port)

    async def run(self) -> None:
        await self.server.start()
        await self.announcer.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            await self._cancel_session()
            await self.announcer.stop()
            await self.server.stop()
            self.publisher.stop()

    async def _on_ready(self, identity) -> None:
        _LOGGER.info("Collector connected (reported device code %d)", identity.reported_device_code)
        await self._cancel_session()
        await self.announcer.stop()
        self.session = asyncio.create_task(self._run_session(identity))

    async def _on_disconnect(self) -> None:
        _LOGGER.warning("Collector disconnected; requesting a new callback")
        if self.session is not asyncio.current_task():
            await self._cancel_session()
        self.publisher.set_online(False)
        await self.announcer.start()

    async def _cancel_session(self) -> None:
        task, self.session = self.session, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _send(self, payload: bytes, device_code: int, address: int) -> bytes:
        return await self.server.send_command(payload, device_code=device_code, device_address=address)

    async def _read(self, start: int, count: int) -> tuple[int, ...]:
        return await self.smg.read_holding_registers(self._send, self.route, start, count)

    async def _run_session(self, identity) -> None:
        try:
            protocol = (await self._read(PROTOCOL_ADDR, 1))[0]
            if protocol not in SUPPORTED_PROTOCOLS:
                # Same guard as the sketch: another map would decode garbage.
                _LOGGER.error("Register 184 = %d: not the 2024 Sandi map, staying passive", protocol)
                return
            words = await self._read(SERIAL_ADDR, SERIAL_REGS)
            serial = bytes(b for w in words for b in (w >> 8, w & 0xFF) if b not in (0, 0xFF))
            device = {
                "identifiers": [self.publisher.prefix],
                "name": self.publisher.name,
                "manufacturer": "Sandi Solar",
                "model": f"Modbus protocol {protocol}",
                "serial_number": serial.decode("ascii", "replace").strip() or identity.product_number,
            }
            _LOGGER.info("Inverter protocol %d, serial %s", protocol, device["serial_number"])
            await self._poll_loop(device)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001  any failure: drop and let the collector redial
            _LOGGER.error("Session failed: %s", err)
            self.publisher.set_online(False)
            await self.server.disconnect()

    async def _poll_loop(self, device: dict) -> None:
        loop = asyncio.get_running_loop()
        cache: dict[int, int] = {}
        read_ok: set[Block] = set()
        last_settings = -self.settings_interval
        failures = 0
        while self.server.connected:
            started = loop.time()
            with_settings = started - last_settings >= self.settings_interval
            live_ok = False
            for block in self.blocks:
                if block.settings and not with_settings:
                    continue
                try:
                    words = await self._read(block.start, block.count)
                except (TimeoutError, self.smg.ProtocolError) as err:
                    _LOGGER.debug("Block %d+%d failed: %s", block.start, block.count, err)
                    continue
                cache.update(zip(range(block.start, block.start + block.count), words))
                read_ok.add(block)
                live_ok |= not block.settings
            if with_settings:
                last_settings = started

            if live_ok:
                failures = 0
                values = {
                    key: decode(reg, cache)
                    for key, reg in self.regs.items()
                    if block_of(reg, self.blocks) in read_ok
                }
                self.publisher.publish(values, self.regs, device, self.settings_keys)
                self.publisher.set_online(True)
            else:
                failures += 1
                if failures >= MAX_FAILED_POLLS:
                    raise ConnectionError(f"{failures} polls in a row failed")
            await asyncio.sleep(max(0.0, self.poll_interval - (loop.time() - started)))


DEFAULTS = {
    "COLLECTOR_UDP_PORT": "58899",
    "BRIDGE_TCP_PORT": "8899",
    "SANDI_TUNNEL_CODE": "1",
    "SANDI_COLLECTOR_ADDRESS": "255",
    "SANDI_SLAVE": "1",
    "POLL_INTERVAL": "10",
    "SETTINGS_INTERVAL": "60",
    "MQTT_PORT": "1883",
    "MQTT_PREFIX": "sandi",
    "MQTT_DISCOVERY_PREFIX": "homeassistant",
    "DEVICE_NAME": "Sandi Solar",
    "BRIDGE_LOG_LEVEL": "INFO",
}


def main() -> None:
    if sys.version_info < (3, 11):
        sys.exit("Python 3.11+ required (the collector server uses asyncio.timeout)")
    cfg = {**DEFAULTS, **{k: v for k, v in os.environ.items() if v}}
    logging.basicConfig(
        level=cfg["BRIDGE_LOG_LEVEL"].upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    missing = [k for k in ("COLLECTOR_IP", "MQTT_HOST") if not cfg.get(k)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} (see .env.example)")
    asyncio.run(Bridge(cfg).run())


if __name__ == "__main__":
    main()
