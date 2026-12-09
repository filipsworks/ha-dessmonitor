"""Platform for DessMonitor datetime entities (the inverter's own clock)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import DessMonitorDataUpdateCoordinator
from .clock_control import DessMonitorClockControl, async_build_clock_entities
from .const import DOMAIN
from .entity_loader import async_setup_dynamic_entities, disable_replaced_entities
from .utils import DATETIME_FORMAT

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DessMonitor datetime entities based on a config entry."""
    coordinator: DessMonitorDataUpdateCoordinator = hass.data[DOMAIN][
        config_entry.entry_id
    ]
    known_entities: set[str] = set()

    async def _build() -> list[Entity]:
        entities = await async_build_clock_entities(
            coordinator, known_entities, "datetime", DessMonitorDateTime
        )
        # Older versions exposed the clock as a numeric control that could
        # never show or accept a timestamp.
        disable_replaced_entities(hass, config_entry, entities, "number")
        return entities

    await async_setup_dynamic_entities(
        hass,
        config_entry,
        coordinator,
        async_add_entities,
        _build,
        task_name="dessmonitor_datetime_discovery",
        # The API exposes control values one field at a time. Discover them in
        # the background so dozens of reads cannot delay integration startup.
        defer_initial=True,
    )


class DessMonitorDateTime(DessMonitorClockControl, DateTimeEntity):
    """The inverter's real-time clock.

    The device reports and accepts a naive local timestamp, while Home
    Assistant requires an aware one and hands back UTC on write. Both
    directions are converted through Home Assistant's configured time zone,
    which assumes the inverter's clock is set to the same zone as the
    installation - the case when it was set from its own LCD.
    """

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
        """Initialize the datetime entity."""
        super().__init__(
            coordinator, device_sn, device_meta, collector_meta, name, param_id
        )
        self._attr_native_value = _parse(initial_value)

    def _parse_value(self, raw: str) -> datetime | None:
        return _parse(raw)

    async def async_set_value(self, value: datetime) -> None:
        """Write the new timestamp to the device."""
        local = dt_util.as_local(value)
        parsed = _parse(
            await self._async_write(
                local.strftime(DATETIME_FORMAT),
                lambda shown: _is_close(shown, local),
                local,
            )
        )
        self._attr_native_value = local if parsed is None else parsed
        self.async_write_ha_state()


# The inverter clock keeps running between the write and its read-back.
_CLOCK_TOLERANCE_SECONDS = 120


def _is_close(raw: str, target: datetime) -> bool:
    """Whether a read-back clock value is the one just written."""
    parsed = _parse(raw)
    return (
        parsed is not None
        and abs((parsed - target).total_seconds()) <= _CLOCK_TOLERANCE_SECONDS
    )


def _parse(raw: str | None) -> datetime | None:
    """Parse a naive local timestamp into an aware one, or None."""
    if raw is None:
        return None
    try:
        naive = datetime.strptime(raw.strip(), DATETIME_FORMAT)
    except ValueError:
        _LOGGER.warning("Could not parse '%s' as a datetime value", raw)
        return None
    return naive.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
