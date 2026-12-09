"""Sandi inverter -> MQTT bridge through the built-in EyeBond Wi-Fi datalogger.

The datalogger has no MQTT option and no web UI, but it accepts the EyeBond UDP
callback (`set>server=IP:PORT;` on UDP 58899): it then dials this host on TCP
8899 and tunnels Modbus RTU to the inverter. This bridge reuses the
integration's collector server for that session, reads the 2024 Sandi/Anenji
register map (the one in tools/arduino/sandi_modbus_mqtt/sandi_map.h, DessMonitor
devcode 6544) and publishes it with Home Assistant MQTT discovery, the same way
the ESP32 sketch does, including its whitelisted, range-checked setters. The
Modbus write frame lives here, not in the integration's local package, which
stays read-only.

Configured from the environment; run.sh loads .env. See README.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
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

modbus = _load_local_module("modbus")

_LOGGER = logging.getLogger("sandi_bridge")

PROTOCOL_ADDR, SERIAL_ADDR, SERIAL_REGS = 184, 186, 12
SUPPORTED_PROTOCOLS = range(3, 7)  # register 184 values that use this map
MAX_FAILED_POLLS = 3
OFFLINE_RESTART_AFTER = 300.0  # with COLLECTOR_MAC: seconds offline before run.sh looks it up again
COMPONENTS = {"kSensor": "sensor", "kNumber": "number", "kSelect": "select", "kButton": "button"}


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
    min: float  # kNumber: lowest value in unit; kSelect: lowest raw value; kButton: raw value written
    max: float
    step: float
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
    + _STR + ", " + _STR + r", (k\w+), ([\d.]+)f?, ([\d.]+)f?, ([\d.]+)f?, " + _STR + r"\}"
)
_BLOCK_ROW = re.compile(r"\{(\d+), (\d+), (true|false)\}")


def _text(token: str) -> str | None:
    return None if token == "nullptr" else token.strip('"')


def load_map(source: str) -> tuple[list[Block], list[Reg]]:
    """Return polled blocks and every register (readable ones and buttons) from sandi_map.h."""
    for name, value in re.findall(r'#define (SANDI_\w+) ("[^"]*")', source):
        source = source.replace(f" {name}}}", f" {value}}}")
    blocks = [Block(int(s), int(c), f == "true") for s, c, f in _BLOCK_ROW.findall(source)]
    regs = []
    for key, name, addr, fmt, scale, unit, dclass, kind, lo, hi, step, options in _REG_ROW.findall(source):
        opts = _text(options)
        regs.append(
            Reg(key, name, int(addr), fmt, float(scale), _text(unit), _text(dclass), kind,
                float(lo), float(hi), float(step), tuple(opts.split(",")) if opts is not None else None)
        )
    if len(regs) != source.count('{"') or not blocks:
        raise ValueError(f"could not parse every register row in {MAP_H}")
    # Buttons are write-only, so no block holds them; everything else must be polled.
    return blocks, [r for r in regs if r.kind == "kButton" or block_of(r, blocks)]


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


def _lround(value: float) -> int:
    return math.floor(value + 0.5)  # C lround for the non-negative ranges in the map


def encode(reg: Reg, text: str) -> int | None:
    """Mirror encode() in sandi_map.h: the raw register value for a command, or None."""
    if reg.kind == "kButton":
        return int(reg.min) if text == "PRESS" else None
    if reg.kind == "kSelect":
        labels = reg.options or ()
        return next(
            (raw for raw in range(int(reg.min), int(reg.max) + 1)
             if raw < len(labels) and labels[raw] and labels[raw] == text),
            None,
        )
    if reg.kind != "kNumber":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    raw = _lround(value / reg.scale)
    if not _lround(reg.min / reg.scale) <= raw <= _lround(reg.max / reg.scale):
        return None
    if reg.fmt == "kHhmm" and raw % 100 > 59:
        return None
    return raw


class WriteRejected(Exception):
    """The inverter answered a write with a Modbus exception."""


def _seal(frame: bytes) -> bytes:
    return frame + modbus.crc16_modbus(frame).to_bytes(2, "little")


def build_write(slave: int, addr: int, raw: int) -> bytes:
    """Function 0x10 for one register, as mb::buildWrite in the sketch."""
    return _seal(bytes((slave, 0x10, addr >> 8, addr & 0xFF, 0, 1, 2, raw >> 8, raw & 0xFF)))


def check_write_response(frame: bytes, request: bytes) -> None:
    """Accept only the exact echo of address and count; raise otherwise."""
    if len(frame) == 5 and frame[:2] == bytes((request[0], 0x90)) and frame == _seal(frame[:3]):
        # 01: read-only, 03: out of range, 07: not allowed in this working mode
        raise WriteRejected(f"Modbus exception {frame[2]}")
    if frame != _seal(request[:6]):
        raise modbus.ModbusError(f"unexpected write response {frame.hex()}")


# ── MQTT side ───────────────────────────────────────────────────────────────
class Publisher:
    """Discovery + one JSON state topic, like the sketch and meshtastic-ha-bridge."""

    def __init__(self, cfg: dict[str, str]) -> None:
        self.prefix = cfg["MQTT_PREFIX"].strip("/")
        self.discovery = cfg["MQTT_DISCOVERY_PREFIX"].strip("/")
        self.name = cfg["DEVICE_NAME"]
        self.state_topic = f"{self.prefix}/state"
        self.status_topic = f"{self.prefix}/status"
        self.set_prefix = f"{self.prefix}/set/"
        self.online = False
        self.announced: set[str] = set()
        self.on_command = None  # Bridge sets it: called from paho's thread with (key, payload)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{self.prefix}-bridge")
        if cfg.get("MQTT_USERNAME"):
            self.client.username_pw_set(cfg["MQTT_USERNAME"], cfg.get("MQTT_PASSWORD", ""))
        self.client.will_set(self.status_topic, "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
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
        client.subscribe(f"{self.set_prefix}+", qos=1)

    def _on_message(self, _client, _userdata, msg) -> None:
        if self.on_command is not None and not msg.retain:  # never replay a stale retained command
            self.on_command(msg.topic[len(self.set_prefix):], msg.payload.decode("utf-8", "replace"))

    def set_online(self, value: bool) -> None:
        if value != self.online:
            self.online = value
            self.client.publish(self.status_topic, "online" if value else "offline", qos=1, retain=True)

    def publish(self, values: dict, regs: dict[str, Reg], device: dict, settings_keys: set[str]) -> None:
        if not self.client.is_connected():
            return
        buttons = {k for k, r in regs.items() if r.kind == "kButton"}
        for key in (values.keys() | buttons) - self.announced:
            reg = regs[key]
            component = COMPONENTS[reg.kind]
            cfg = {
                "name": reg.name,
                "unique_id": f"{self.prefix}_{key}",
                "availability_topic": self.status_topic,
                "device": device,
            }
            if reg.kind != "kButton":
                cfg["state_topic"] = self.state_topic
                cfg["value_template"] = f"{{{{ value_json.{key} }}}}"
            if reg.kind != "kSensor":
                cfg["command_topic"] = f"{self.set_prefix}{key}"
                cfg["entity_category"] = "config"
            elif key in settings_keys:
                cfg["entity_category"] = "diagnostic"
            if reg.unit:
                cfg["unit_of_measurement"] = reg.unit
            if reg.dclass:
                cfg["device_class"] = reg.dclass
            if reg.kind == "kSensor" and reg.unit and key not in settings_keys:
                cfg["state_class"] = "total_increasing" if reg.dclass == "energy" else "measurement"
            if reg.kind == "kNumber":
                cfg.update(min=reg.min, max=reg.max, step=reg.step, mode="box")
            if reg.kind == "kSelect":
                cfg["options"] = [
                    label for raw in range(int(reg.min), int(reg.max) + 1)
                    if raw < len(reg.options) and (label := reg.options[raw])
                ]
            if reg.kind == "kButton":
                cfg["payload_press"] = "PRESS"
            topic = f"{self.discovery}/{component}/{self.prefix}/{key}/config"
            self.client.publish(topic, json.dumps(cfg), qos=1, retain=True)
            if component != "sensor":
                # The first version announced settings as read-only sensors: remove those.
                self.client.publish(f"{self.discovery}/sensor/{self.prefix}/{key}/config", "", qos=1, retain=True)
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
        self.settings_keys = {r.key for r in regs if (b := block_of(r, self.blocks)) and b.settings}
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
        self.commands: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self.cache: dict[int, int] = {}
        self.read_ok: set[Block] = set()
        self.device: dict = {}
        self.offline_since = 0.0
        _LOGGER.info("Asking collector %s to call back to %s:%d", collector_ip, listen_ip, tcp_port)

    async def run(self) -> None:
        await self.server.start()
        await self.announcer.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        self.publisher.on_command = lambda key, text: loop.call_soon_threadsafe(
            self.commands.put_nowait, (key, text)
        )
        self.offline_since = loop.time()
        lease = asyncio.create_task(self._follow_lease(stop)) if self.cfg.get("COLLECTOR_MAC") else None
        try:
            await stop.wait()
        finally:
            if lease is not None:
                lease.cancel()
            await self._cancel_session()
            await self.announcer.stop()
            await self.server.stop()
            self.publisher.stop()

    async def _follow_lease(self, stop: asyncio.Event) -> None:
        """Exit when the collector stays away, so run.sh resolves COLLECTOR_MAC to its new lease.

        run.sh does the ARP lookup because macOS hides the ARP table from Homebrew Python.
        """
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(30)
            if not self.server.connected and loop.time() - self.offline_since > OFFLINE_RESTART_AFTER:
                _LOGGER.warning("Collector offline for %d s; restarting to look up its MAC again",
                                OFFLINE_RESTART_AFTER)
                stop.set()
                return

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
        self.offline_since = asyncio.get_running_loop().time()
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
            self.device = {
                "identifiers": [self.publisher.prefix],
                "name": self.publisher.name,
                "manufacturer": "Sandi Solar",
                "model": f"Modbus protocol {protocol}",
                "serial_number": serial.decode("ascii", "replace").strip() or identity.product_number,
            }
            _LOGGER.info("Inverter protocol %d, serial %s", protocol, self.device["serial_number"])
            await self._poll_loop()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001  any failure: drop and let the collector redial
            _LOGGER.error("Session failed: %s", err)
            self.publisher.set_online(False)
            await self.server.disconnect()

    async def _poll_loop(self) -> None:
        loop = asyncio.get_running_loop()
        self.cache.clear()
        self.read_ok.clear()
        while not self.commands.empty():  # sent while offline: too stale to apply now
            self.commands.get_nowait()
        last_settings = -math.inf
        failures = 0
        while self.server.connected:
            started = loop.time()
            with_settings = started - last_settings >= self.settings_interval
            live_ok = False
            for block in self.blocks:
                if block.settings and not with_settings:
                    continue
                live_ok |= await self._read_block(block) and not block.settings
            if with_settings:
                last_settings = started

            if live_ok:
                failures = 0
                self._publish()
                self.publisher.set_online(True)
            else:
                failures += 1
                if failures >= MAX_FAILED_POLLS:
                    raise ConnectionError(f"{failures} polls in a row failed")
            await self._handle_commands(until=started + self.poll_interval)

    async def _read_block(self, block: Block) -> bool:
        try:
            words = await self._read(block.start, block.count)
        except (TimeoutError, self.smg.ProtocolError) as err:
            _LOGGER.debug("Block %d+%d failed: %s", block.start, block.count, err)
            return False
        self.cache.update(zip(range(block.start, block.start + block.count), words))
        self.read_ok.add(block)
        return True

    def _publish(self) -> None:
        values = {
            key: decode(reg, self.cache)
            for key, reg in self.regs.items()
            if block_of(reg, self.blocks) in self.read_ok
        }
        self.publisher.publish(values, self.regs, self.device, self.settings_keys)

    async def _handle_commands(self, until: float) -> None:
        """Run MQTT commands as they arrive until the next poll is due."""
        loop = asyncio.get_running_loop()
        while (remaining := until - loop.time()) > 0:
            try:
                key, text = await asyncio.wait_for(self.commands.get(), remaining)
            except TimeoutError:
                return
            await self._write(key, text)

    async def _write(self, key: str, text: str) -> None:
        reg = self.regs.get(key)
        raw = encode(reg, text) if reg else None
        if raw is None:
            _LOGGER.warning("Rejected command %s=%r (unknown key, read-only or out of range)", key, text)
            return
        block = block_of(reg, self.blocks)
        if block is not None:
            if block not in self.read_ok:
                _LOGGER.warning("Not writing %s before its current value has been read", key)
                return
            if self.cache[reg.addr] == raw:
                _LOGGER.info("%s is already %s", key, text)  # a rewrite would only wear the EEPROM
                return
        _LOGGER.info("Writing %s=%s (register %d = %d)", key, text, reg.addr, raw)
        request = build_write(self.route.slave_address, reg.addr, raw)
        try:
            response = await self._send(request, self.route.device_code, self.route.collector_address)
            check_write_response(response, request)
        except WriteRejected as err:
            _LOGGER.error("Inverter rejected %s=%s: %s", key, text, err)
        except (TimeoutError, self.smg.ProtocolError) as err:
            _LOGGER.error("Write %s=%s failed: %s", key, text, err)
        # Read back even after an error: a timed-out write may still have landed.
        if block is not None and await self._read_block(block):
            self._publish()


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
        sys.exit(f"Set {', '.join(missing)} (run.sh fills COLLECTOR_IP from COLLECTOR_MAC)")
    asyncio.run(Bridge(cfg).run())


if __name__ == "__main__":
    main()
