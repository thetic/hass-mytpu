"""Tests that run the statistics code against a real recorder database."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant

from custom_components.mytpu import TPUDataUpdateCoordinator
from custom_components.mytpu.const import CONF_WATER_UNIT, DOMAIN
from custom_components.mytpu.models import UsageReading


async def test_unit_change_against_a_real_recorder(
    recorder_mock, hass: HomeAssistant, mock_water_service
):
    """Existing CCF history is converted, not reinterpreted, in a real recorder.

    The statistic is recorded in CCF, the option is switched to gallons, and the
    next refresh imports a new day. Metadata and every row must be in gallons,
    with the sum continuing from the converted history.
    """
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import (
        get_metadata,
        statistics_during_period,
    )
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    def entry(unit):
        return MockConfigEntry(
            domain=DOMAIN,
            data={CONF_USERNAME: "user"},
            options={CONF_WATER_UNIT: unit},
            unique_id=f"real_recorder_{unit}",
        )

    def read():
        stats = statistics_during_period(
            hass,
            datetime(2020, 1, 1, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return stats[statistic_id]

    def reading(day: int, ccf: float) -> UsageReading:
        return UsageReading(
            date=datetime(2026, 1, day, 8, tzinfo=UTC), consumption=ccf, unit="CCF"
        )

    ccf = TPUDataUpdateCoordinator(hass, AsyncMock(), entry("CCF"))
    statistic_id = ccf._statistic_id(mock_water_service, "water")

    # Two days recorded the way an existing install has them.
    await ccf._ensure_statistics_unit(mock_water_service, "water")
    await ccf._import_daily_statistics(
        mock_water_service, [reading(1, 0.5), reading(2, 0.25)], "water"
    )
    await async_wait_recording_done(hass)
    before = await get_instance(hass).async_add_executor_job(read)
    assert [round(r["sum"], 3) for r in before][-2:] == [0.5, 0.75]

    # Same install, still the default: a restart leaves everything as it was.
    again = TPUDataUpdateCoordinator(hass, AsyncMock(), entry("CCF"))
    await again._ensure_statistics_unit(mock_water_service, "water")
    await async_wait_recording_done(hass)
    assert await get_instance(hass).async_add_executor_job(read) == before

    # The option is switched to gallons and a new day arrives.
    gallons = TPUDataUpdateCoordinator(hass, AsyncMock(), entry("gal"))
    await gallons._ensure_statistics_unit(mock_water_service, "water")
    await async_wait_recording_done(hass)
    last = (await gallons._get_last_records(statistic_id))[-1]
    await gallons._import_daily_statistics(
        mock_water_service,
        [reading(3, 0.1)],
        "water",
        cumulative_sum=float(last["sum"]),
        last_stat_time=last["start"],
    )
    await async_wait_recording_done(hass)

    metadata = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={statistic_id})
    )
    assert metadata[statistic_id][1]["unit_of_measurement"] == "gal"
    rows = await get_instance(hass).async_add_executor_job(read)
    sums = [r["sum"] for r in rows]
    assert sums[-3:] == pytest.approx(
        [0.5 * 748.052, 0.75 * 748.052, 0.85 * 748.052], rel=1e-4
    )
    assert [r["state"] for r in rows][-1] == pytest.approx(0.1 * 748.052, rel=1e-4)
