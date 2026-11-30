"""Diagnostics support for Tacoma Public Utilities."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from .const import CONF_POWER_SERVICE, CONF_TOKEN_DATA, CONF_WATER_SERVICE, DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

# The service entries carry meter numbers and the service location.
TO_REDACT = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_TOKEN_DATA,
    CONF_POWER_SERVICE,
    CONF_WATER_SERVICE,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, without credentials or tokens."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("coordinator")
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "options": dict(entry.options)}, TO_REDACT
        ),
        "coordinator": None
        if coordinator is None
        else {
            "record_hourly": coordinator.record_hourly,
            "water_unit": coordinator.water_unit,
            "last_update_success": coordinator.last_update_success,
            "backlog": sorted(coordinator._backlog),
            "convert_pending": sorted(coordinator._convert_pending),
            "blocked_count": coordinator._blocked["count"],
        },
    }
