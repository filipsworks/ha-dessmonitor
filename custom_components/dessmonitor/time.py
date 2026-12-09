"""Platform for DessMonitor time entities (output and charger priority timers)."""

from __future__ import annotations

import logging
from datetime import datetime, time
from typing import Any

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DessMonitorDataUpdateCoordinator
from .clock_control import DessMonitorClockControl, async_build_clock_entities
from .const import DOMAIN
from .entity_loader import async_setup_dynamic_entities, disable_replaced_entities
from .utils import TIME_FORMAT

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DessMonitor time entities based on a config entry."""
    coordinator: DessMonitorDataUpdateCoordinator = hass.data[DOMAIN][
        config_entry.entry_id
    ]
    known_entities: set[str] = set()

    async def _build() -> list[Entity]:
        entities = await async_build_clock_entities(
            coordinator, known_entities, "time", DessMonitorTime
        )
        # Older versions exposed these timers as numeric controls that could
        # never show or accept a "HH:MM" value.
        disable_replaced_entities(hass, config_entry, entities, "number")
        return entities

    await async_setup_dynamic_entities(
        hass,
        config_entry,
        coordinator,
        async_add_entities,
        _build,
        task_name="dessmonitor_time_discovery",
        # The API exposes control values one field at a time. Discover them in
        # the background so dozens of reads cannot delay integration startup.
        defer_initial=True,
    )


class DessMonitorTime(DessMonitorClockControl, TimeEntity):
    """A device timer expressed as a wall-clock ``HH:MM`` value."""

    def __init__(
        self,
        coordinator: DessMonitorDataUpdateCoordinator,
        device_sn: str,
        device_meta: dict[str, Any],
        collector_meta: dict[str, Any],
        name: str,
        param_id: str,
        initial_value: str | None,
    ) -> None:
        """Initialize the time entity."""
        super().__init__(
            coordinator, device_sn, device_meta, collector_meta, name, param_id
        )
        self._attr_native_value = _parse(initial_value)

    def _parse_value(self, raw: str) -> time | None:
        return _parse(raw)

    async def async_set_value(self, value: time) -> None:
        """Write the new time to the device."""
        wanted = value.replace(second=0, microsecond=0)
        parsed = _parse(
            await self._async_write(
                wanted.strftime(TIME_FORMAT),
                lambda shown: _parse(shown) == wanted,
                wanted,
            )
        )
        self._attr_native_value = value if parsed is None else parsed
        self.async_write_ha_state()


def _parse(raw: str | None) -> time | None:
    """Parse a ``HH:MM`` control value, or None when it is unusable."""
    if raw is None:
        return None
    try:
        return datetime.strptime(raw.strip(), TIME_FORMAT).time()
    except ValueError:
        _LOGGER.warning("Could not parse '%s' as a time value", raw)
        return None
