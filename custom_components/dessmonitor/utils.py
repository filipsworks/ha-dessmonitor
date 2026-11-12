"""Utility functions for DessMonitor integration."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo

from .api import DessMonitorConnectionError, DessMonitorError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def create_device_info(
    device_sn: str,
    device_meta: dict[str, Any],
    collector_meta: dict[str, Any],
) -> DeviceInfo:
    """Create device info dictionary for a DessMonitor device.

    Args:
        device_sn: The device serial number
        device_meta: Device metadata from API
        collector_meta: Collector metadata from API

    Returns:
        DeviceInfo dictionary for Home Assistant
    """
    collector_pn = collector_meta.get("pn", "Unknown")
    device_alias = device_meta.get("alias")
    firmware = device_meta.get("firmware") or collector_meta.get("fireware", "Unknown")
    is_local = device_meta.get("connection_type") == "local"

    if not device_alias:
        device_name = f"Inverter {collector_pn}"
    else:
        device_name = f"{device_alias} ({collector_pn})"

    return DeviceInfo(
        identifiers={(DOMAIN, device_sn)},
        name=device_name,
        manufacturer="Local inverter" if is_local else "DessMonitor",
        model=device_meta.get("model", "Energy Storage Inverter"),
        sw_version=firmware,
        serial_number=device_sn,
    )


# Control fields carrying a clock value are reported by the API exactly like a
# numeric setting: no unit and no options. They are told apart by the shape of
# the value itself rather than by a list of field ids, so a firmware that adds
# another timer is picked up without a code change.
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATETIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T]([01]\d|2[0-3]):([0-5]\d):([0-5]\d)$"
)

TIME_FORMAT = "%H:%M"
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def control_value_kind(value: Any) -> str | None:
    """Classify a unitless control value as ``"time"``, ``"datetime"``, or None.

    ``None`` means the value is not a clock value and belongs to the numeric
    ``number`` platform.
    """
    if not isinstance(value, str):
        return None

    text = value.strip()
    if _TIME_RE.match(text):
        return "time"
    if _DATETIME_RE.match(text):
        return "datetime"
    return None


@contextmanager
def optimistic_state(entity: Any, attr: str, value: Any) -> Iterator[None]:
    """Show ``value`` at once and put the old one back if the write fails.

    A write can take half a minute on a lossy route. Until the state changes,
    the frontend snaps the control back to its old value.
    """
    previous = getattr(entity, attr, None)
    setattr(entity, attr, value)
    entity.async_write_ha_state()
    try:
        yield
    except Exception:
        setattr(entity, attr, previous)
        entity.async_write_ha_state()
        raise


# A lost reply is settled by reading the value back. A read gets this long, and
# a hung read is retried on a fresh request.
_READ_BACK_TIMEOUT_SECONDS = 5
_READ_BACK_ATTEMPTS = 2


async def async_write_setting(
    api: Any, matches: Callable[[str], bool], **request: Any
) -> str:
    """Write one setting, confirm it, and return the value to show.

    ``request`` takes the keyword arguments of ``set_device_control_value``;
    ``matches`` tells whether a read-back value is the one requested.

    Writing and confirming are one routine, so a lost reply never aborts an
    automation. An acknowledged write is confirmed as is. When the outcome is
    unknown (timeout, dropped connection, cloud-side timeout) the value is read
    back instead:

    * it matches - confirmed;
    * it still holds another value - the command never landed, so it is sent
      once more, which is harmless for a setting;
    * no answer at all - the requested value is shown as unconfirmed.

    Only a device that still reports another value after the resend is a
    failure. Definite rejections from the API (e.g. a malformed request or an
    offline collector) are raised immediately, as before.

    Settings only: one-shot actions can neither be read back nor repeated.
    """
    requested = request["value"]
    readback: str | None = None
    for attempt in range(2):
        try:
            await api.set_device_control_value(**request)
            return requested
        except DessMonitorConnectionError as err:
            _LOGGER.warning(
                "No usable reply to writing %s=%s (%s); verifying by read-back",
                request["param_id"],
                requested,
                err,
            )

        readback = await _async_read_back(api, request)
        if readback is None:
            _LOGGER.warning(
                "Could not read back %s; showing the requested value %s as "
                "unconfirmed",
                request["param_id"],
                requested,
            )
            return requested
        if matches(readback):
            return readback
        if attempt == 0:
            _LOGGER.warning(
                "%s still reports %s instead of %s; sending the write once more",
                request["param_id"],
                readback,
                requested,
            )

    raise HomeAssistantError(
        f"{request['param_id']} still reports {readback} after sending "
        f"{requested} twice"
    )


async def _async_read_back(api: Any, request: dict[str, Any]) -> str | None:
    """Read one control value, retrying a hung request, or return None."""
    for _ in range(_READ_BACK_ATTEMPTS):
        try:
            dat = await api.get_device_control_value(
                request["pn"],
                request["devcode"],
                request["devaddr"],
                request["sn"],
                request["param_id"],
                timeout=_READ_BACK_TIMEOUT_SECONDS,
            )
        except DessMonitorError as err:
            _LOGGER.debug("Read-back of %s failed: %s", request["param_id"], err)
            continue
        value = dat.get("val")
        return None if value in (None, "", "--") else str(value)
    return None
