"""Shared plumbing for clock-shaped controls (output timers and the RTC).

The API describes these exactly like a numeric setting - no unit, no options -
so they used to land on the ``number`` platform, where a value such as
``"00:00"`` cannot be parsed and the entity stays blank. They are recognised by
the shape of their value instead (see ``utils.control_value_kind``) and split
across the ``time`` and ``datetime`` platforms, which share everything here
except how a value is parsed and formatted.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DessMonitorDataUpdateCoordinator
from .device_support.device_registry import map_control_field
from .utils import (
    async_write_setting,
    control_value_kind,
    create_device_info,
    optimistic_state,
)

_LOGGER = logging.getLogger(__name__)

ClockEntityFactory = Callable[..., Entity]


async def async_build_clock_entities(
    coordinator: DessMonitorDataUpdateCoordinator,
    known_entities: set[str],
    kind: str,
    factory: ClockEntityFactory,
) -> list[Entity]:
    """Build the controls whose current value has the given clock shape."""

    if not coordinator.data:
        return []

    coordinator_data = cast(dict[str, dict[str, Any]], coordinator.data)
    entities: list[Entity] = []

    for device_sn, raw_device_info in coordinator_data.items():
        device_info = cast(dict[str, Any], raw_device_info)
        device_meta = device_info.get("device", {})
        collector_meta = device_info.get("collector", {})
        pn = collector_meta.get("pn")
        devcode = device_meta.get("devcode")
        devaddr = device_meta.get("devaddr")

        if not pn or devcode is None or devaddr is None:
            continue

        controls, current_values = await coordinator.async_get_controls_with_values(
            pn, devcode, devaddr, device_sn
        )

        for name, config in controls.items():
            if config.get("type") != "value":
                continue

            param_id = config.get("id")
            if not param_id:
                continue

            raw_value = current_values.get(param_id)
            if control_value_kind(raw_value) != kind:
                continue

            entity_key = f"{device_sn}:{param_id}"
            if entity_key in known_entities:
                continue

            entities.append(
                factory(
                    coordinator,
                    device_sn,
                    device_meta,
                    collector_meta,
                    map_control_field(devcode, name),
                    param_id,
                    raw_value,
                )
            )
            known_entities.add(entity_key)

    if entities:
        _LOGGER.info("Adding %d %s entities", len(entities), kind)
    return entities


class DessMonitorClockControl(CoordinatorEntity):
    """Common identity and write path for a clock-valued control."""

    def __init__(
        self,
        coordinator: DessMonitorDataUpdateCoordinator,
        device_sn: str,
        device_meta: dict[str, Any],
        collector_meta: dict[str, Any],
        name: str,
        param_id: str,
    ) -> None:
        """Initialize the shared entity identity."""
        super().__init__(coordinator)
        self._device_sn = device_sn
        self._param_id = param_id

        device_alias = device_meta.get("alias", "DessMonitor")
        self._attr_name = f"{device_alias} {name}"
        unique_suffix = name.lower().replace(" ", "_").replace("-", "_")
        self._attr_unique_id = f"{device_sn}_{unique_suffix}"
        self._attr_device_info = create_device_info(
            device_sn, device_meta, collector_meta
        )
        self._attr_entity_category = EntityCategory.CONFIG
        # The cache value last applied; only a change in it updates the state,
        # so a cached old value cannot undo a write still in flight.
        self._cache_seen: str | None = (
            cast(DessMonitorDataUpdateCoordinator, coordinator)
            .ctrl_value_cache.get(device_sn, {})
            .get(param_id)
        )

    def _parse_value(self, raw: str) -> Any:
        """Parse a cached control value; each platform supplies its format."""
        raise NotImplementedError

    @callback
    def _handle_coordinator_update(self) -> None:
        """Show a value refreshed in the control cache (local settings, writes)."""
        coordinator = cast(DessMonitorDataUpdateCoordinator, self.coordinator)
        raw = coordinator.ctrl_value_cache.get(self._device_sn, {}).get(self._param_id)
        if raw is not None and raw != self._cache_seen:
            self._cache_seen = raw
            parsed = self._parse_value(raw)
            if parsed is not None:
                self._attr_native_value = parsed
        super()._handle_coordinator_update()

    async def _async_write(
        self, raw: str, matches: Callable[[str], bool], shown: Any
    ) -> str:
        """Send a preformatted value to the device and cache it.

        ``shown`` is the parsed value, displayed while the write is in flight.

        Returns the value to show: the requested one, or what the device
        reports on read-back when the reply to the write was lost.
        """
        coordinator = cast(DessMonitorDataUpdateCoordinator, self.coordinator)
        device = coordinator.data.get(self._device_sn, {}).get("device", {})
        collector = coordinator.data.get(self._device_sn, {}).get("collector", {})

        _LOGGER.debug("Setting %s to %s", self._attr_unique_id, raw)

        try:
            with optimistic_state(self, "_attr_native_value", shown):
                raw = await async_write_setting(
                    coordinator.api,
                    matches,
                    pn=collector.get("pn"),
                    devcode=device.get("devcode"),
                    devaddr=device.get("devaddr"),
                    sn=self._device_sn,
                    param_id=self._param_id,
                    value=raw,
                )
        except Exception as err:
            _LOGGER.error("Failed to set value for %s: %s", self._attr_unique_id, err)
            raise

        if self._device_sn in coordinator.ctrl_value_cache:
            coordinator.ctrl_value_cache[self._device_sn][self._param_id] = raw
        return raw
