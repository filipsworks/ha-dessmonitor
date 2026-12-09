"""Tests for preferred-local data merging and cloud fallback."""

from __future__ import annotations

import asyncio
import copy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.dessmonitor import DessMonitorDataUpdateCoordinator
from custom_components.dessmonitor.api import (
    DessMonitorConnectionError,
    DessMonitorError,
)
from custom_components.dessmonitor.const import (
    CONF_LOCAL_COLLECTOR_IP,
    CONF_LOCAL_COLLECTOR_IPS,
    CONF_LOCAL_LISTEN_IP,
    CONF_LOCAL_TCP_PORT,
    CONF_LOCAL_UDP_PORT,
)
from custom_components.dessmonitor.local.hybrid import (
    DessMonitorHybridCoordinator,
    merge_cloud_and_local,
)
from custom_components.dessmonitor.local.modbus import ModbusExceptionResponse


def _cloud_payload() -> dict:
    return {
        "CLOUD-SERIAL": {
            "collector": {"pn": "COLLECTOR-1"},
            "device": {"devcode": 2452, "devaddr": 1, "alias": "Main"},
            "data": [
                {"title": "Grid voltage", "val": 228, "unit": "V"},
                {"title": "AC output active power", "val": 700, "unit": "W"},
                {"title": "Cloud only", "val": 123, "unit": ""},
            ],
        }
    }


def _local_payload() -> dict:
    return {
        "LOCAL-SERIAL": {
            "collector": {"pn": "COLLECTOR-1"},
            "device": {"devcode": 2452, "devaddr": 1},
            "data": [
                {"title": "Grid Voltage", "val": 231.2, "unit": "V"},
                {"title": "Output Active Power", "val": 900, "unit": "W"},
            ],
        }
    }


def test_healthy_local_values_overlay_matching_cloud_device() -> None:
    """The cloud entity identity is retained while local values win by title."""
    merged = merge_cloud_and_local(
        _cloud_payload(), _local_payload(), local_available=True
    )

    assert set(merged) == {"CLOUD-SERIAL"}
    points = {point["title"]: point["val"] for point in merged["CLOUD-SERIAL"]["data"]}
    assert points["Grid Voltage"] == 231.2
    assert points["Output Active Power"] == 900
    assert points["Cloud only"] == 123
    assert points["Data Source"] == "Local"


def test_local_outage_falls_back_to_cloud_values() -> None:
    """Unhealthy local state is never served as current telemetry."""
    merged = merge_cloud_and_local(
        _cloud_payload(), _local_payload(), local_available=False
    )
    points = {point["title"]: point["val"] for point in merged["CLOUD-SERIAL"]["data"]}
    assert points["Grid voltage"] == 228
    assert points["AC output active power"] == 700
    assert points["Data Source"] == "Cloud"


def test_unrelated_collector_is_not_overlaid() -> None:
    """An unrelated local device cannot create a second hybrid identity."""
    local = _local_payload()
    local["LOCAL-SERIAL"]["collector"]["pn"] = "OTHER-COLLECTOR"
    merged = merge_cloud_and_local(_cloud_payload(), local, local_available=True)

    assert set(merged) == {"CLOUD-SERIAL"}
    cloud_points = {
        point["title"]: point["val"] for point in merged["CLOUD-SERIAL"]["data"]
    }
    assert cloud_points["Grid voltage"] == 228
    assert cloud_points["Data Source"] == "Cloud"


def test_local_only_snapshot_waits_for_canonical_cloud_identity() -> None:
    """Hybrid never invents entity IDs before the API or cache can map them."""
    assert merge_cloud_and_local({}, _local_payload(), local_available=True) == {}


def test_merge_does_not_mutate_coordinator_snapshots() -> None:
    """Push updates can safely reuse source snapshots across refreshes."""
    cloud = _cloud_payload()
    local = _local_payload()
    original_cloud = copy.deepcopy(cloud)
    original_local = copy.deepcopy(local)

    merge_cloud_and_local(cloud, local, local_available=True)

    assert cloud == original_cloud
    assert local == original_local


def test_partial_local_availability_falls_back_per_collector() -> None:
    """One failed local route cannot demote healthy routes or lose cloud data."""
    cloud = _cloud_payload()
    cloud["SECOND-CLOUD-SERIAL"] = {
        "collector": {"pn": "COLLECTOR-2"},
        "device": {"devcode": 2452, "devaddr": 1, "alias": "Second"},
        "data": [{"title": "Grid voltage", "val": 229, "unit": "V"}],
    }

    merged = merge_cloud_and_local(cloud, _local_payload(), local_available=True)
    first = {
        point["title"]: point["val"]
        for point in merged["CLOUD-SERIAL"]["data"]
    }
    second = {
        point["title"]: point["val"]
        for point in merged["SECOND-CLOUD-SERIAL"]["data"]
    }

    assert first["Data Source"] == "Local"
    assert first["Grid Voltage"] == 231.2
    assert second["Data Source"] == "Cloud"
    assert second["Grid voltage"] == 229


def test_sandi_local_titles_replace_mapped_6544_cloud_points() -> None:
    """Local values take the place of the 6544 cloud points they map onto."""
    cloud = {
        "92B32602102734": {
            "collector": {"pn": "COLLECTOR-1"},
            "device": {"devcode": 6544, "devaddr": 1, "alias": "Inverter"},
            "data": [
                {"title": "INV Module Termperature", "val": 20, "unit": "°C"},
                {"title": "Total PV Charging Current", "val": 1.0, "unit": "A"},
                {"title": "Current charging priority", "val": "SOF", "unit": ""},
            ],
        }
    }
    local = {
        "92B32602102734": {
            "collector": {"pn": "COLLECTOR-1"},
            "device": {"devcode": 6544, "devaddr": 1},
            "data": [
                {"title": "Inverter Temperature", "val": 28, "unit": "°C"},
                {"title": "PV Charging Current", "val": 22.2, "unit": "A"},
                {"title": "Charger Source Priority", "val": "OSO", "unit": ""},
            ],
        }
    }

    merged = merge_cloud_and_local(cloud, local, local_available=True)
    points = merged["92B32602102734"]["data"]

    assert [point["val"] for point in points] == [28, 22.2, "OSO", "Local"]


def _hybrid_coordinator(hass: HomeAssistant) -> DessMonitorHybridCoordinator:
    """Create a hybrid coordinator without opening sockets."""
    api = MagicMock()
    api.token = "token"
    api.secret = "secret"
    api.close = AsyncMock()
    return DessMonitorHybridCoordinator(
        hass,
        api,
        300,
        {
            CONF_LOCAL_LISTEN_IP: "127.0.0.1",
            CONF_LOCAL_COLLECTOR_IP: "127.0.0.2",
            CONF_LOCAL_TCP_PORT: 0,
            CONF_LOCAL_UDP_PORT: 9,
        },
        "hybrid-test",
    )


async def test_cloud_outage_keeps_healthy_local_data(hass: HomeAssistant) -> None:
    """A cloud failure never makes fresh local telemetry unavailable."""
    coordinator = _hybrid_coordinator(hass)
    coordinator._cached_cloud_data = _cloud_payload()
    coordinator.local.async_set_updated_data(_local_payload())
    try:
        with patch.object(
            DessMonitorDataUpdateCoordinator,
            "_async_update_data",
            new=AsyncMock(side_effect=UpdateFailed("cloud unavailable")),
        ):
            result = await coordinator._async_update_data()
        points = {
            point["title"]: point["val"]
            for point in result["CLOUD-SERIAL"]["data"]
        }
        assert points["Output Active Power"] == 900
        assert points["Data Source"] == "Local"
    finally:
        await coordinator.async_shutdown()


async def test_local_data_arriving_during_cloud_timeout_is_used(
    hass: HomeAssistant,
) -> None:
    """A slow failed API request cannot hide a collector that connected meanwhile."""
    coordinator = _hybrid_coordinator(hass)
    coordinator._cached_cloud_data = _cloud_payload()

    async def _cloud_failure_after_local_arrives(*_args: object) -> dict:
        coordinator.local.async_set_updated_data(_local_payload())
        raise UpdateFailed("cloud unavailable")

    try:
        with patch.object(
            DessMonitorDataUpdateCoordinator,
            "_async_update_data",
            new=_cloud_failure_after_local_arrives,
        ):
            result = await coordinator._async_update_data()
        points = {
            point["title"]: point["val"]
            for point in result["CLOUD-SERIAL"]["data"]
        }
        assert points["Grid Voltage"] == 231.2
        assert points["Data Source"] == "Local"
    finally:
        await coordinator.async_shutdown()


async def test_both_outages_keep_last_cloud_snapshot(hass: HomeAssistant) -> None:
    """A transient double outage preserves history with an explicit stale source."""
    coordinator = _hybrid_coordinator(hass)
    coordinator._cached_cloud_data = _cloud_payload()
    coordinator.local.async_set_update_error(UpdateFailed("local unavailable"))
    try:
        with patch.object(
            DessMonitorDataUpdateCoordinator,
            "_async_update_data",
            new=AsyncMock(side_effect=UpdateFailed("cloud unavailable")),
        ):
            result = await coordinator._async_update_data()
        points = {
            point["title"]: point["val"]
            for point in result["CLOUD-SERIAL"]["data"]
        }
        assert points["Grid voltage"] == 228
        assert points["Data Source"] == "Cached Cloud"
    finally:
        await coordinator.async_shutdown()


async def test_cloud_outage_marks_each_unmatched_device_as_cached(
    hass: HomeAssistant,
) -> None:
    """A healthy local route cannot make another device's stale API data look live."""
    coordinator = _hybrid_coordinator(hass)
    cloud = _cloud_payload()
    cloud["SECOND-CLOUD-SERIAL"] = {
        "collector": {"pn": "COLLECTOR-2"},
        "device": {"devcode": 2452, "devaddr": 1},
        "data": [{"title": "Grid voltage", "val": 229, "unit": "V"}],
    }
    coordinator._cached_cloud_data = cloud
    coordinator.local.async_set_updated_data(_local_payload())
    try:
        with patch.object(
            DessMonitorDataUpdateCoordinator,
            "_async_update_data",
            new=AsyncMock(side_effect=UpdateFailed("cloud unavailable")),
        ):
            result = await coordinator._async_update_data()
        first = {
            point["title"]: point["val"]
            for point in result["CLOUD-SERIAL"]["data"]
        }
        second = {
            point["title"]: point["val"]
            for point in result["SECOND-CLOUD-SERIAL"]["data"]
        }
        assert first["Data Source"] == "Local"
        assert second["Data Source"] == "Cached Cloud"
    finally:
        await coordinator.async_shutdown()


async def test_hybrid_shutdown_is_idempotent(hass: HomeAssistant) -> None:
    """Reload cleanup closes each owned resource exactly once."""
    coordinator = _hybrid_coordinator(hass)
    coordinator.local.async_shutdown = AsyncMock()
    await coordinator.async_shutdown()
    await coordinator.async_shutdown()
    coordinator.local.async_shutdown.assert_awaited_once()
    coordinator.api.close.assert_awaited_once()


async def test_hybrid_coalesces_simultaneous_collector_pushes(
    hass: HomeAssistant,
) -> None:
    """Local pushes coalesce without postponing the cloud refresh timer."""
    coordinator = _hybrid_coordinator(hass)
    coordinator._initial_refresh_completed = True
    coordinator._cached_cloud_data = _cloud_payload()
    coordinator.local.async_set_updated_data(_local_payload())
    listener = MagicMock()
    remove_listener = coordinator.async_add_listener(listener)
    scheduled_cloud_refresh = coordinator._unsub_refresh
    assert scheduled_cloud_refresh is not None
    try:
        coordinator._handle_local_update()
        coordinator._handle_local_update()
        coordinator._handle_local_update()
        await asyncio.sleep(0.15)
        listener.assert_called_once()
        assert coordinator._unsub_refresh is scheduled_cloud_refresh
        assert coordinator.data is not None
        points = {
            point["title"]: point["val"]
            for point in coordinator.data["CLOUD-SERIAL"]["data"]
        }
        assert points["Data Source"] == "Local"
    finally:
        remove_listener()
        await coordinator.async_shutdown()


def test_hybrid_builds_one_local_route_per_collector(hass: HomeAssistant) -> None:
    """One cloud entry can prefer local telemetry for every configured collector."""
    api = MagicMock(token="token", secret="secret", close=AsyncMock())
    coordinator = DessMonitorHybridCoordinator(
        hass,
        api,
        300,
        {
            CONF_LOCAL_LISTEN_IP: "127.0.0.1",
            CONF_LOCAL_COLLECTOR_IPS: ["127.0.0.2", "127.0.0.3", "127.0.0.2"],
            CONF_LOCAL_TCP_PORT: 0,
            CONF_LOCAL_UDP_PORT: 9,
        },
        "multi-hybrid-test",
    )
    assert [local._server.allowed_peer_ip for local in coordinator.locals] == [
        "127.0.0.2",
        "127.0.0.3",
    ]


def test_hybrid_coordinator_is_attached_to_config_entry(
    hass: HomeAssistant,
) -> None:
    """HA first-refresh lifecycle requires the owning config entry."""
    api = MagicMock(token="token", secret="secret", close=AsyncMock())
    entry = MagicMock()
    coordinator = DessMonitorHybridCoordinator(
        hass,
        api,
        300,
        {
            CONF_LOCAL_LISTEN_IP: "127.0.0.1",
            CONF_LOCAL_COLLECTOR_IP: "127.0.0.2",
            CONF_LOCAL_TCP_PORT: 0,
            CONF_LOCAL_UDP_PORT: 9,
        },
        "attached-hybrid-test",
        config_entry=entry,
    )
    assert coordinator.config_entry is entry


class _FakeLocalRoute:
    """Local route holding the collector of one Sandi inverter."""

    def __init__(self, error: Exception | None = None) -> None:
        self.device = MagicMock(settings={"charger_source_priority": "OSO"})
        self.writes: list[tuple[str, str]] = []
        self.error = error

    def setting_device(self, serial, product_number, device_address):
        return self.device if serial == "SN-1" else None

    def supports_setting(self, key: str) -> bool:
        return key in ("charger_source_priority", "maximum_mains_charging_current")

    async def async_read_setting(self, device, key: str) -> str:
        return device.settings[key]

    async def async_write_setting(self, device, key: str, value: str) -> str:
        if self.error is not None:
            raise self.error
        self.writes.append((key, value))
        device.settings[key] = value
        return value


def _routed_hybrid(hass: HomeAssistant, local: _FakeLocalRoute):
    coordinator = _hybrid_coordinator(hass)
    coordinator.locals = (local,)
    coordinator.ctrl_field_cache["SN-1"] = {
        "Charger Source Priority": {
            "id": "bat_charger_priority",
            "type": "options",
            "options": {"1": "SOF", "3": "OSO"},
        },
        "Buzzer Mode": {"id": "sys_buzzer", "type": "options", "options": {}},
    }
    coordinator.data = {
        "SN-1": {"device": {"devcode": 6544, "devaddr": 1}, "collector": {"pn": "PN"}}
    }
    cloud = coordinator.api._api
    cloud.set_device_control_value = AsyncMock(return_value={"err": 0})
    cloud.get_device_control_value = AsyncMock(return_value={"val": "cloud"})
    return coordinator, cloud


async def test_settings_of_a_locally_held_inverter_are_written_locally(
    hass: HomeAssistant,
) -> None:
    """The cloud cannot reach the inverter, so mapped settings go local."""
    local = _FakeLocalRoute()
    coordinator, cloud = _routed_hybrid(hass, local)

    await coordinator.api.set_device_control_value(
        "PN", 6544, 1, "SN-1", "bat_charger_priority", "1"
    )
    read = await coordinator.api.get_device_control_value(
        "PN", 6544, 1, "SN-1", "bat_charger_priority"
    )

    assert local.writes == [("charger_source_priority", "SOF")]  # key -> label
    assert read == {"val": "SOF"}
    cloud.set_device_control_value.assert_not_awaited()
    cloud.get_device_control_value.assert_not_awaited()

    # A field the local driver does not know still goes to the cloud.
    await coordinator.api.set_device_control_value(
        "PN", 6544, 1, "SN-1", "sys_buzzer", "1"
    )
    cloud.set_device_control_value.assert_awaited_once()


async def test_local_write_errors_keep_the_write_helper_semantics(
    hass: HomeAssistant,
) -> None:
    """A rejection fails at once; a lost reply is settled by read-back."""
    coordinator, _ = _routed_hybrid(hass, _FakeLocalRoute(ModbusExceptionResponse(3)))
    with pytest.raises(DessMonitorError) as rejected:
        await coordinator.api.set_device_control_value(
            "PN", 6544, 1, "SN-1", "bat_charger_priority", "1"
        )
    assert not isinstance(rejected.value, DessMonitorConnectionError)

    coordinator, _ = _routed_hybrid(hass, _FakeLocalRoute(TimeoutError()))
    with pytest.raises(DessMonitorConnectionError):
        await coordinator.api.set_device_control_value(
            "PN", 6544, 1, "SN-1", "bat_charger_priority", "1"
        )


async def test_local_settings_refresh_the_control_cache(hass: HomeAssistant) -> None:
    """Values the cloud could not deliver appear and trigger entity discovery."""
    coordinator, _ = _routed_hybrid(hass, _FakeLocalRoute())
    revision = coordinator.cloud_revision

    coordinator._apply_local_settings(coordinator.data)

    assert coordinator.ctrl_value_cache["SN-1"] == {"bat_charger_priority": "OSO"}
    assert coordinator.cloud_revision == revision + 1
    coordinator._apply_local_settings(coordinator.data)
    assert coordinator.cloud_revision == revision + 1  # nothing new


async def test_local_settings_replace_the_frozen_cloud_copies(
    hass: HomeAssistant,
) -> None:
    """The cloud's copy of a setting stops at the last upload before local mode.

    A number entity reads data points before the control cache, so a frozen
    cloud copy (60 A) undid every local write once its stale-poll guard ran out.
    """
    local = _FakeLocalRoute()
    local.device.settings["maximum_mains_charging_current"] = "20.0"
    coordinator, _ = _routed_hybrid(hass, local)
    coordinator.ctrl_field_cache["SN-1"]["Maximum mains charging current"] = {
        "id": "bat_eybond_read_43995",
        "type": "value",
    }
    data = {
        "SN-1": {
            **coordinator.data["SN-1"],
            "data": [
                {"title": "Maximum mains charging current", "val": "60", "unit": "A"},
                {"title": "Charger Source Priority", "val": "SOF", "unit": ""},
            ],
        }
    }

    coordinator._apply_local_settings(data)

    points = {p["title"]: p["val"] for p in data["SN-1"]["data"]}
    assert points["Maximum mains charging current"] == "20.0"
    assert points["Charger Source Priority"] == "SOF"  # selects keep their source
    assert coordinator.ctrl_value_cache["SN-1"]["bat_eybond_read_43995"] == "20.0"
