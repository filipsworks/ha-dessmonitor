"""Hybrid cloud coordinator with preferred local telemetry and cloud fallback."""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Container
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .. import DessMonitorDataUpdateCoordinator
from ..api import DessMonitorAPI, DessMonitorConnectionError, DessMonitorError
from ..const import CONF_LOCAL_COLLECTOR_IP, CONF_LOCAL_COLLECTOR_IPS
from ..data_sources import with_data_source
from ..device_support import map_sensor_title
from ..device_support.device_registry import map_control_field
from .coordinator import DessMonitorLocalCoordinator
from .drivers import LocalDevice
from .modbus import ModbusExceptionResponse
from .protocol import ProtocolError

_LOGGER = logging.getLogger(__name__)


class DessMonitorHybridCoordinator(DessMonitorDataUpdateCoordinator):
    """Combine fresh local readings with cloud metadata, controls, and fallback."""

    is_hybrid = True

    def __init__(
        self,
        hass: HomeAssistant,
        api: DessMonitorAPI,
        update_interval: int,
        local_config: dict[str, Any],
        entry_id: str,
        *,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        # Hybrid owns per-device local/cloud arbitration below, so the base
        # API coordinator must surface failures instead of consuming them as
        # an API-only cached fallback.
        super().__init__(
            hass,
            api,
            update_interval,
            entry_id=entry_id,
            allow_cached_fallback=False,
            config_entry=config_entry,
        )
        collector_ips = _configured_collector_ips(local_config)
        self.locals = tuple(
            DessMonitorLocalCoordinator(
                hass, {**local_config, CONF_LOCAL_COLLECTOR_IP: collector_ip}
            )
            for collector_ip in collector_ips
        )
        # Kept as a small compatibility surface for entity/tests that inspect
        # the first configured local transport.
        self.local = self.locals[0]
        # Holding the collector locally cuts the cloud off from the inverter, so
        # control reads and writes for settings the local driver knows go local.
        self.api = LocalSettingsRouter(api, self)  # type: ignore[assignment]
        self._initial_refresh_completed = False
        self._remove_local_listeners = tuple(
            local.async_add_listener(self._handle_local_update) for local in self.locals
        )
        self.local_setup_errors: list[str] = []
        self._shutdown = False
        self._cloud_stale = False
        self._local_push_handle: asyncio.TimerHandle | None = None

    async def async_setup_local(self) -> None:
        """Start optional local services without weakening cloud availability."""
        # API-only and hybrid modes deliberately share the same snapshot store
        # so enabling or disabling preferred-local mode never loses fallback
        # metadata or canonical device identities.
        await self.async_setup_cloud_cache()
        for local in self.locals:
            try:
                await local.async_setup()
            except OSError as err:
                self.local_setup_errors.append(str(err))
                await local.async_shutdown()
                _LOGGER.error(
                    "One local telemetry route could not start; using cloud fallback: %s",
                    err,
                )

    async def async_shutdown(self) -> None:
        """Stop local services and close the inherited cloud API client."""
        if self._shutdown:
            return
        self._shutdown = True
        if self._local_push_handle is not None:
            self._local_push_handle.cancel()
            self._local_push_handle = None
        for remove_listener in self._remove_local_listeners:
            remove_listener()
        results = await asyncio.gather(
            *(local.async_shutdown() for local in self.locals),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.warning("Local telemetry shutdown failed: %s", result)
        await super().async_shutdown()

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh cloud state, then overlay healthy local measurements and settings."""
        data = await self._async_merged_data()
        self._apply_local_settings(data)
        return data

    async def _async_merged_data(self) -> dict[str, Any]:
        """Refresh cloud state, then overlay healthy local measurements."""
        local_data = self._current_local_data()
        local_available = bool(local_data)
        try:
            if not self.api.token or not self.api.secret:
                if not await self.api.load_saved_token():
                    await self.api.authenticate()
            cloud_data = await super()._async_update_data()
        except Exception as err:  # pylint: disable=broad-except
            self._cloud_stale = True
            self.stale_cloud_serials = frozenset(self._cached_cloud_data)
            # A collector may finish its callback/discovery while a slow cloud
            # request is in flight. Re-read here so that failure handling uses
            # the freshest local state instead of the pre-request snapshot.
            local_data = self._current_local_data()
            local_available = bool(local_data)
            if local_available:
                _LOGGER.warning(
                    "DessMonitor cloud refresh failed; continuing with local telemetry: %s",
                    err,
                )
                self._initial_refresh_completed = True
                return merge_cloud_and_local(
                    self._cached_cloud_data,
                    local_data,
                    local_available=True,
                    cloud_source="Cached Cloud",
                )
            if self._cached_cloud_data:
                _LOGGER.warning(
                    "Both live transports are unavailable; retaining the last cloud snapshot"
                )
                self._initial_refresh_completed = True
                return merge_cloud_and_local(
                    self._cached_cloud_data,
                    local_data,
                    local_available=False,
                    cloud_source="Cached Cloud",
                )
            if not self._initial_refresh_completed:
                _LOGGER.warning(
                    "Cloud is unavailable during hybrid startup; waiting for local telemetry"
                )
                self._initial_refresh_completed = True
                return merge_cloud_and_local(
                    self._cached_cloud_data,
                    local_data,
                    local_available=local_available,
                )
            raise

        self._cloud_stale = False
        self._initial_refresh_completed = True
        return merge_cloud_and_local(
            cloud_data,
            local_data,
            local_available=local_available,
            stale_serials=self.stale_cloud_serials,
        )

    def _handle_local_update(self) -> None:
        """Coalesce near-simultaneous collector polls into one HA update."""
        if (
            not self._initial_refresh_completed
            or self._shutdown
            or self._local_push_handle is not None
        ):
            return
        self._local_push_handle = asyncio.get_running_loop().call_later(
            0.1, self._publish_local_update
        )

    def _publish_local_update(self) -> None:
        """Publish local data without postponing the independent cloud refresh."""
        self._local_push_handle = None
        if self._shutdown:
            return
        local_data = self._current_local_data()
        self.data = merge_cloud_and_local(
            self._cached_cloud_data,
            local_data,
            local_available=bool(local_data),
            cloud_source="Cached Cloud" if self._cloud_stale else "Cloud",
            stale_serials=self.stale_cloud_serials,
        )
        self.last_exception = None
        self.last_update_success = True
        self._apply_local_settings(self.data)
        # DataUpdateCoordinator.async_set_updated_data() resets its refresh
        # timer. Local pushes arrive much faster than the API interval, so using
        # it here would postpone cloud refreshes forever. Notify listeners
        # directly and leave the existing cloud schedule untouched.
        self.async_update_listeners()

    def local_setting(
        self, pn: str | None, devcode: Any, devaddr: Any, sn: str, field_id: str
    ) -> tuple[DessMonitorLocalCoordinator, LocalDevice, str, dict[str, str]] | None:
        """Return the local route serving this control field, if any.

        The result is the route, its inverter, the driver's setting key and the
        cloud option map (key to label) for translating select values.
        """
        for name, config in self.ctrl_field_cache.get(sn, {}).items():
            if config.get("id") == field_id:
                break
        else:
            return None
        key = control_key(devcode, name)
        for local in self.locals:
            device = local.setting_device(sn, pn, devaddr)
            if device is not None and local.supports_setting(key):
                return local, device, key, config.get("options", {})
        return None

    def _apply_local_settings(self, data: dict[str, Any]) -> None:
        """Make settings read from locally held inverters win over cloud copies.

        They go to the control cache the entities read. The cloud's data points
        for them are overwritten as well: the cloud keeps the values uploaded
        before local mode took the collector, so those copies never change
        again, and number entities read data points before the cache.
        """
        discovered = False
        for sn, fields in self.ctrl_field_cache.items():
            payload = data.get(sn, {})
            device = self._local_settings_device(sn, payload)
            if device is None:
                continue
            devcode = payload.get("device", {}).get("devcode")
            values = self.ctrl_value_cache.setdefault(sn, {})
            by_title: dict[str, str] = {}
            for name, config in fields.items():
                field_id = config.get("id")
                value = device.settings.get(control_key(devcode, name))
                if not field_id or value is None:
                    continue
                discovered |= field_id not in values
                values[field_id] = value
                # Only free values: select labels may differ from how the
                # cloud data shows the same setting (230V against 230.0).
                if config.get("type") == "value":
                    for title in (name, map_control_field(devcode, name)):
                        by_title[title.strip().casefold()] = value
            for point in payload.get("data", []):
                title = point.get("title")
                if isinstance(title, str) and title.strip().casefold() in by_title:
                    point["val"] = by_title[title.strip().casefold()]
        if discovered:
            # Clock controls are only created once their value is known. Let the
            # entity loaders run again for values the cloud could not deliver.
            self.cloud_revision += 1

    def _local_settings_device(
        self, sn: str, payload: dict[str, Any]
    ) -> LocalDevice | None:
        """Return the locally held inverter with settings read for this device."""
        device_meta = payload.get("device", {})
        pn = payload.get("collector", {}).get("pn")
        for local in self.locals:
            device = local.setting_device(sn, pn, device_meta.get("devaddr"))
            if device is not None and device.settings:
                return device
        return None

    def _current_local_data(self) -> dict[str, Any]:
        """Combine only healthy local snapshots without losing duplicate serials."""
        combined: dict[str, Any] = {}
        for local in self.locals:
            if not local.last_update_success or not isinstance(local.data, dict):
                continue
            for serial, payload in local.data.items():
                key = serial
                if key in combined:
                    collector_pn = str(payload.get("collector", {}).get("pn", "local"))
                    key = f"{serial}@{collector_pn}"
                combined[key] = payload
        return combined


def control_key(devcode: Any, name: str) -> str:
    """Key of a control field, as its entity's unique ID suffix spells it."""
    return map_control_field(devcode, name).lower().replace(" ", "_").replace("-", "_")


class LocalSettingsRouter:
    """The cloud API, with settings of a locally held inverter served locally."""

    def __init__(
        self, api: DessMonitorAPI, hybrid: DessMonitorHybridCoordinator
    ) -> None:
        self._api = api
        self._hybrid = hybrid

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)

    async def get_device_control_value(
        self,
        pn: str,
        devcode: int,
        devaddr: int,
        sn: str,
        field_id: str,
        timeout: float = 30,
    ) -> dict[str, Any]:
        """Read a control value locally when the local route serves it."""
        target = self._hybrid.local_setting(pn, devcode, devaddr, sn, field_id)
        if target is None:
            return await self._api.get_device_control_value(
                pn, devcode, devaddr, sn, field_id, timeout=timeout
            )
        local, device, key, _options = target
        try:
            return {"val": await local.async_read_setting(device, key)}
        except (TimeoutError, ProtocolError, ConnectionError) as err:
            raise DessMonitorConnectionError(
                f"local read of {key} failed: {err}"
            ) from err

    async def set_device_control_value(
        self,
        pn: str,
        devcode: int,
        devaddr: int,
        sn: str,
        param_id: str,
        value: str,
    ) -> dict[str, Any]:
        """Write a control value locally when the local route serves it."""
        target = self._hybrid.local_setting(pn, devcode, devaddr, sn, param_id)
        if target is None:
            return await self._api.set_device_control_value(
                pn, devcode, devaddr, sn, param_id, value
            )
        local, device, key, options = target
        text = options.get(str(value), str(value))  # cloud option key -> label
        try:
            shown = await local.async_write_setting(device, key, text)
        except ModbusExceptionResponse as err:
            raise DessMonitorError(f"inverter rejected {key}={text}: {err}") from err
        except (TimeoutError, ProtocolError, ConnectionError) as err:
            raise DessMonitorConnectionError(
                f"local write of {key} failed: {err}"
            ) from err
        except ValueError as err:
            raise DessMonitorError(f"cannot write {key}={text}: {err}") from err
        _LOGGER.info("Wrote %s=%s locally; inverter reports %s", key, text, shown)
        return {"err": 0, "dat": {"val": shown}}


def _configured_collector_ips(local_config: dict[str, Any]) -> tuple[str, ...]:
    """Read the multi-collector option with legacy single-IP compatibility."""
    configured = local_config.get(CONF_LOCAL_COLLECTOR_IPS)
    if isinstance(configured, list):
        values = configured
    elif isinstance(configured, str):
        values = configured.replace("\n", ",").split(",")
    else:
        values = [local_config.get(CONF_LOCAL_COLLECTOR_IP, "")]
    result = tuple(
        dict.fromkeys(str(value).strip() for value in values if str(value).strip())
    )
    if not result:
        raise ValueError("hybrid mode requires at least one collector IP")
    return result


def merge_cloud_and_local(
    cloud_data: dict[str, Any] | None,
    local_data: dict[str, Any] | None,
    *,
    local_available: bool,
    cloud_source: str = "Cloud",
    stale_serials: Container[str] = (),
) -> dict[str, Any]:
    """Overlay local values onto the matching cloud device without mutating inputs.

    ``stale_serials`` names the devices whose cloud payload the coordinator
    retained from an earlier cycle. A local overlay still makes such a device
    live, but without one it keeps the cached label rather than claiming the
    cloud answered for it.
    """
    merged = copy.deepcopy(cloud_data or {})
    local_devices = local_data or {}
    matched_local: set[str] = set()

    def source_for(cloud_serial: str) -> str:
        return "Cached Cloud" if cloud_serial in stale_serials else cloud_source

    if local_available:
        for cloud_serial, cloud_payload in merged.items():
            local_match = _find_local_match(
                cloud_serial, cloud_payload, local_devices, matched_local
            )
            if local_match is None:
                cloud_payload["data"] = with_data_source(
                    cloud_payload.get("data", []), source_for(cloud_serial)
                )
                continue
            local_serial, local_payload = local_match
            matched_local.add(local_serial)
            cloud_payload["data"] = _merge_data_points(
                cloud_payload.get("data", []),
                local_payload.get("data", []),
                cloud_payload.get("device", {}).get("devcode"),
            )

    else:
        for cloud_serial, cloud_payload in merged.items():
            cloud_payload["data"] = with_data_source(
                cloud_payload.get("data", []), source_for(cloud_serial)
            )

    return merged


def _find_local_match(
    cloud_serial: str,
    cloud_payload: dict[str, Any],
    local_devices: dict[str, Any],
    already_matched: set[str],
) -> tuple[str, dict[str, Any]] | None:
    """Match by stable serial first, then collector PN plus RS485 address."""
    if cloud_serial in local_devices and cloud_serial not in already_matched:
        return cloud_serial, local_devices[cloud_serial]

    cloud_collector = str(cloud_payload.get("collector", {}).get("pn", ""))
    cloud_address = cloud_payload.get("device", {}).get("devaddr")
    for local_serial, local_payload in local_devices.items():
        if local_serial in already_matched:
            continue
        local_collector = str(local_payload.get("collector", {}).get("pn", ""))
        local_address = local_payload.get("device", {}).get("devaddr")
        if (
            cloud_collector
            and cloud_collector == local_collector
            and cloud_address is not None
            and cloud_address == local_address
        ):
            return local_serial, local_payload
    return None


def _merge_data_points(
    cloud_points: list[dict[str, Any]],
    local_points: list[dict[str, Any]],
    raw_device_code: Any,
) -> list[dict[str, Any]]:
    """Prefer normalized local values while retaining cloud-only measurements."""
    try:
        device_code = int(raw_device_code)
    except (TypeError, ValueError):
        device_code = 0

    indexed: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for point in cloud_points:
        raw_title = str(point.get("title", "")).strip()
        if not raw_title:
            continue
        title = map_sensor_title(device_code, raw_title) if device_code else raw_title
        if title not in indexed:
            order.append(title)
        indexed[title] = copy.deepcopy(point)

    for point in local_points:
        title = str(point.get("title", "")).strip()
        if not title or title == "Data Source":
            continue
        if title not in indexed:
            order.append(title)
        indexed[title] = copy.deepcopy(point)

    order = [title for title in order if title != "Data Source"]
    return [indexed[title] for title in order] + [
        {"title": "Data Source", "val": "Local", "unit": ""}
    ]
