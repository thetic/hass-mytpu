"""Tests for the diagnostics platform."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from custom_components.mytpu import TPUDataUpdateCoordinator
from custom_components.mytpu.const import DOMAIN
from custom_components.mytpu.diagnostics import async_get_config_entry_diagnostics

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry


async def test_diagnostics_redacts_credentials(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Credentials, tokens and service details never appear in diagnostics."""
    mock_config_entry.add_to_hass(hass)

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    dumped = json.dumps(result)
    for secret in ("testpassword123", "test@example.com", "MOCK_POWER_METER"):
        assert secret not in dumped
    for value in mock_config_entry.data["token_data"].values():
        if isinstance(value, str):
            assert value not in dumped
    assert result["entry"]["data"]["password"] == "**REDACTED**"
    assert result["coordinator"] is None


async def test_diagnostics_includes_coordinator_state(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """A loaded entry reports its coordinator state."""
    mock_config_entry.add_to_hass(hass)

    coordinator = TPUDataUpdateCoordinator(hass, MagicMock(), mock_config_entry)
    coordinator._backlog = {"b", "a"}
    coordinator._convert_pending = {"c"}
    coordinator._blocked["count"] = 2
    coordinator.water_unit = "gal"
    coordinator.record_hourly = True

    hass.data.setdefault(DOMAIN, {})[mock_config_entry.entry_id] = {
        "coordinator": coordinator
    }

    result = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert result["coordinator"] == {
        "record_hourly": True,
        "water_unit": "gal",
        "last_update_success": coordinator.last_update_success,
        "backlog": ["a", "b"],
        "convert_pending": ["c"],
        "blocked_count": 2,
    }
