"""Tests for mytpu integration setup and coordinator."""

import json
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from custom_components.mytpu import (
    BACKFILL_CATCH_UP_DELAY_SECONDS,
    BACKFILL_RETRY_DELAY_SECONDS,
    BLOCKED_BACKOFF_MAX_SECONDS,
    BLOCKED_BACKOFF_SECONDS,
    MAX_BACKFILL_DAYS_PER_REFRESH,
    TPUDataUpdateCoordinator,
    _service_from_config,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.mytpu.auth import AuthError, RequestBlockedError, ServerError
from custom_components.mytpu.client import MyTPUError
from custom_components.mytpu.const import (
    CONF_RECORD_HOURLY,
    CONF_TOKEN_DATA,
    CONF_WATER_UNIT,
    DOMAIN,
)
from custom_components.mytpu.models import Service, ServiceType, UsageReading


def _interval_reading(dt: datetime, kwh: float = 0.3) -> UsageReading:
    """Return a minimal 15-minute UsageReading."""
    return UsageReading(date=dt, consumption=kwh, unit="KWH", interval_type="15")


# ---------------------------------------------------------------------------
# Helper / setup tests
# ---------------------------------------------------------------------------


def test_service_from_config(mock_power_service):
    """Test reconstructing Service from JSON config."""
    service_json = json.dumps(
        {
            "service_id": mock_power_service.service_id,
            "service_number": mock_power_service.service_number,
            "meter_number": mock_power_service.meter_number,
            "display_meter_number": mock_power_service.display_meter_number,
            "service_type": mock_power_service.service_type.value,
            "latitude": mock_power_service.latitude,
            "longitude": mock_power_service.longitude,
            "contract_number": mock_power_service.contract_number,
            "totalizer": mock_power_service.totalizer,
        }
    )

    service = _service_from_config(service_json)

    assert service.service_id == mock_power_service.service_id
    assert service.service_number == mock_power_service.service_number
    assert service.meter_number == mock_power_service.meter_number
    assert service.service_type == ServiceType.POWER


def test_service_from_config_minimal():
    """Test reconstructing Service with minimal fields."""
    service_json = json.dumps(
        {
            "service_id": "123",
            "service_number": "SVC",
            "meter_number": "MTR",
            "display_meter_number": "MTR",
            "service_type": "W",
        }
    )

    service = _service_from_config(service_json)

    assert service.service_id == "123"
    assert service.service_type == ServiceType.WATER
    assert service.totalizer is False


async def test_async_setup_entry(hass: HomeAssistant, mock_config_entry):
    """Test successful setup of config entry."""
    mock_config_entry.add_to_hass(hass)

    with patch("custom_components.mytpu.MyTPUClient") as mock_client_class:
        mock_client = AsyncMock()
        mock_client_class.return_value = mock_client

        with (
            patch.object(
                TPUDataUpdateCoordinator, "async_config_entry_first_refresh"
            ) as mock_refresh,
            patch.object(
                hass.config_entries, "async_forward_entry_setups", return_value=None
            ) as mock_forward,
        ):
            result = await async_setup_entry(hass, mock_config_entry)

            assert result is True
            assert DOMAIN in hass.data
            assert mock_config_entry.entry_id in hass.data[DOMAIN]
            mock_refresh.assert_called_once()
            mock_forward.assert_called_once()
            # The options flow reloads the entry itself; a listener would also
            # reload it every time refreshed tokens are saved to the entry.
            assert mock_config_entry.update_listeners == []


async def test_async_unload_entry(hass: HomeAssistant, mock_config_entry):
    """Test unloading a config entry."""
    mock_coordinator = MagicMock()
    mock_coordinator.client.close = AsyncMock()

    hass.data[DOMAIN] = {mock_config_entry.entry_id: {"coordinator": mock_coordinator}}

    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=True
    ) as mock_unload:
        result = await async_unload_entry(hass, mock_config_entry)

        assert result is True
        mock_unload.assert_called_once()
        mock_coordinator.client.close.assert_called_once()
        assert mock_config_entry.entry_id not in hass.data[DOMAIN]


# ---------------------------------------------------------------------------
# Coordinator initialisation
# ---------------------------------------------------------------------------


class TestTPUDataUpdateCoordinator:
    """Test TPUDataUpdateCoordinator class."""

    def test_init_with_both_services(self, hass: HomeAssistant, mock_config_entry):
        """Coordinator parses both services from config."""
        coordinator = TPUDataUpdateCoordinator(hass, MagicMock(), mock_config_entry)

        assert coordinator.power_service is not None
        assert coordinator.power_service.meter_number == "MOCK_POWER_METER"
        assert coordinator.water_service is not None
        assert coordinator.water_service.meter_number == "MOCK_WATER_METER"

    def test_init_power_only(self, hass: HomeAssistant, make_config_entry):
        """Coordinator with power service only leaves water_service as None."""
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, MagicMock(), config_entry)

        assert coordinator.power_service is not None
        assert coordinator.water_service is None

    # -----------------------------------------------------------------------
    # _do_fetch / error handling
    # -----------------------------------------------------------------------

    async def test_async_update_data_error(
        self, hass: HomeAssistant, make_config_entry
    ):
        """Unexpected exception is wrapped in UpdateFailed."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(side_effect=Exception("API Error"))
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(UpdateFailed, match="API Error"):
            await coordinator._async_update_data()

    async def test_async_update_data_auth_error(
        self, hass: HomeAssistant, make_config_entry
    ):
        """AuthError raises ConfigEntryAuthFailed."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(side_effect=AuthError("Token expired"))
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(ConfigEntryAuthFailed, match="Authentication failed"):
            await coordinator._async_update_data()

    async def test_async_update_data_mytpu_error(
        self, hass: HomeAssistant, make_config_entry
    ):
        """MyTPUError raises UpdateFailed."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(
            side_effect=MyTPUError("API request failed")
        )
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(UpdateFailed, match="API request failed"):
            await coordinator._async_update_data()

    async def test_async_update_data_timeout(
        self, hass: HomeAssistant, make_config_entry
    ):
        """TimeoutError raises UpdateFailed."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(side_effect=TimeoutError)
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(UpdateFailed, match="timed out"):
            await coordinator._async_update_data()

    async def test_async_update_data_server_error_no_credentials(
        self, hass: HomeAssistant, make_config_entry
    ):
        """ServerError with no stored password triggers reauth immediately."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(
            side_effect=ServerError("MyTPU server error: 500")
        )
        config_entry = make_config_entry(include_power=True)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    async def test_async_update_data_server_error_relogin_success(
        self, hass: HomeAssistant, make_config_entry
    ):
        """ServerError triggers session recycle + re-login, then retries and succeeds."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(side_effect=[ServerError("500"), None])
        mock_client.get_token_data = MagicMock(return_value=None)
        mock_client.async_login = AsyncMock()
        mock_client.close = AsyncMock()
        config_entry = make_config_entry(
            include_power=True, include_stored_password=True
        )
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)
        coordinator.record_hourly = True

        with (
            patch("custom_components.mytpu.get_last_statistics", return_value={}),
            patch.object(
                coordinator,
                "_fetch_interval_statistics",
                new=AsyncMock(return_value=None),
            ),
        ):
            data = await coordinator._async_update_data()

        # Session must be recycled before re-login
        mock_client.close.assert_called_once()
        mock_client.async_login.assert_called_once_with("user", "testpass")
        assert data == {}

    async def test_async_update_data_server_error_relogin_fails(
        self, hass: HomeAssistant, make_config_entry
    ):
        """ServerError where re-login fails triggers reauth."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(
            side_effect=ServerError("MyTPU server error: 500")
        )
        mock_client.async_login = AsyncMock(side_effect=AuthError("Bad password"))
        config_entry = make_config_entry(
            include_power=True, include_stored_password=True
        )
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    async def test_async_update_data_server_error_retry_fails(
        self, hass: HomeAssistant, make_config_entry
    ):
        """ServerError even after successful re-login raises UpdateFailed."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock(
            side_effect=ServerError("MyTPU server error: 500")
        )
        mock_client.async_login = AsyncMock()
        mock_client.get_token_data = MagicMock(return_value=None)
        config_entry = make_config_entry(
            include_power=True, include_stored_password=True
        )
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with pytest.raises(UpdateFailed, match="after re-login"):
            await coordinator._async_update_data()

    # -----------------------------------------------------------------------
    # _fetch_interval_statistics
    # -----------------------------------------------------------------------

    async def test_fetch_interval_first_run_no_daily_data(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """First run with no daily rollup data returns None and imports nothing."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with patch("custom_components.mytpu.get_last_statistics", return_value={}):
            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        assert result is None
        mock_client.get_daily_usage.assert_not_called()

    async def test_earliest_available_date_capped_at_7_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """First-run lookback is capped at 7 days regardless of rollup history."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        await coordinator._earliest_available_date(mock_power_service)

        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert (datetime.now(UTC) - from_date).days <= 7

    async def test_fetch_interval_first_run_imports_all_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """First run fetches intervals for every day from the earliest available date."""
        # Daily rollup says earliest data is Jan 1
        daily_reading = UsageReading(
            date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC), consumption=20.0, unit="KWH"
        )
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[daily_reading])

        # Freeze "today" at 2026-01-03 in Pacific time
        fake_now = datetime(2026, 1, 3, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        interval_readings = [
            _interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC)),
            _interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC)),
        ]
        mock_client.get_daily_usage = AsyncMock(return_value=interval_readings)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch("custom_components.mytpu.get_last_statistics", return_value={}),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        # Should have fetched Jan 1, Jan 2, Jan 3 (3 days)
        assert mock_client.get_daily_usage.call_count == 3
        assert result is not None

    async def test_fetch_interval_subsequent_run_resumes_from_last(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Subsequent run re-fetches the same day as the last stat, plus any later days.

        This ensures intervals recorded after a mid-day restart are picked up.
        _import_statistics skips hour buckets at or before last_stat_time, so
        already-recorded hours are not double-counted.
        """
        mock_client = AsyncMock()
        # last_stat_time is top-of-hour (08:00 UTC = 00:00 PST) — only the
        # 00:xx hour of Jan 1 was recorded.
        last_interval_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        # API returns readings in the 09:00 bucket (not yet recorded)
        interval_readings = [
            _interval_reading(datetime(2026, 1, 1, 9, 15, tzinfo=UTC)),
            _interval_reading(datetime(2026, 1, 1, 9, 30, tzinfo=UTC)),
        ]
        mock_client.get_daily_usage = AsyncMock(return_value=interval_readings)

        # Today is still Jan 1 (only one day to fetch)
        fake_now = datetime(2026, 1, 1, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 50.0, "start": last_interval_ts}]},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        # Should not call get_usage (not a first run)
        mock_client.get_usage.assert_not_called()
        # Should re-fetch Jan 1 (same day as last stat) to pick up remaining intervals
        assert mock_client.get_daily_usage.call_count == 1
        assert result is not None
        # Result is the last reading from the new 09:xx bucket
        assert result.date == datetime(2026, 1, 1, 9, 30, tzinfo=UTC)

    async def test_fetch_interval_subsequent_run_spans_multiple_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Subsequent run fetches the last-stat day plus all later days through today."""
        mock_client = AsyncMock()
        # last_stat_time is top-of-hour on Jan 1
        last_interval_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        mock_client.get_daily_usage = AsyncMock(
            return_value=[_interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC))]
        )

        # Today is Jan 3 — should fetch Jan 1, Jan 2, Jan 3
        fake_now = datetime(2026, 1, 3, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 50.0, "start": last_interval_ts}]},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            await coordinator._fetch_interval_statistics(mock_power_service, "energy")

        # Jan 1 (resume day) + Jan 2 + Jan 3 = 3 fetches
        assert mock_client.get_daily_usage.call_count == 3

    async def test_fetch_interval_single_record_is_reimported(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """With only one existing record, its hour is re-imported too.

        There is nothing earlier to rebuild the running sum from, so the
        running sum restarts at zero and the existing record's own hour
        bucket is written again along with anything newer.
        """
        mock_client = AsyncMock()

        fake_now = datetime(2026, 1, 3, 15, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        # last_stat_time is a top-of-hour value (as stored by the recorder):
        # 22:00 UTC = 14:00 PST on Jan 3
        last_interval_ts = datetime(2026, 1, 3, 22, 0, tzinfo=UTC).timestamp()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        # API returns a reading in that same 22:00 bucket
        mock_client.get_daily_usage = AsyncMock(
            return_value=[_interval_reading(datetime(2026, 1, 3, 22, 15, tzinfo=UTC))]
        )

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={
                    statistic_id: [{"sum": 100.0, "start": last_interval_ts}]
                },
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        # Today's day was fetched to check for new intervals
        mock_client.get_daily_usage.assert_called_once()
        # The single existing record's hour is re-imported: running sum
        # restarts at zero, no baseline row, and the hour is written again.
        mock_add.assert_called_once()
        statistics = mock_add.call_args.args[2]
        assert len(statistics) == 1
        assert statistics[0]["start"] == datetime(2026, 1, 3, 22, 0, tzinfo=UTC)
        assert statistics[0]["sum"] == statistics[0]["state"]
        assert result is not None

    async def test_fetch_interval_resume_date_after_today_returns_none(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """If the newest record's day is already past today, nothing is fetched.

        This can happen right after a clock change or if the recorder has a
        future-dated statistic; there is nothing to resume, so the coordinator
        should not call the API at all.
        """
        mock_client = AsyncMock()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        # Newest record is on Jan 5; "now" is Jan 3 (before that day).
        newest_ts = datetime(2026, 1, 5, 8, 0, tzinfo=UTC).timestamp()
        fake_now = datetime(2026, 1, 3, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 10.0, "start": newest_ts}]},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        assert result is None
        mock_client.get_daily_usage.assert_not_called()

    async def test_fetch_interval_day_error_imports_prior_days_then_raises(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A MyTPUError for one day imports the days before it, then re-raises.

        The resume point for the next refresh is the day of the newest
        imported statistic, so days after a failed one must not be imported:
        that would move the resume point past the failed day and leave it
        permanently missing. The failure is surfaced so the refresh is
        retried instead of being treated as an empty day.
        """
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(
            return_value=[
                UsageReading(
                    date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
                    consumption=20.0,
                    unit="KWH",
                )
            ]
        )

        def daily_side_effect(service, day_dt):
            if day_dt.day == 2:
                raise MyTPUError("Server error")
            return [_interval_reading(datetime(2026, 1, day_dt.day, 8, 15, tzinfo=UTC))]

        mock_client.get_daily_usage = AsyncMock(side_effect=daily_side_effect)

        fake_now = datetime(2026, 1, 2, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch("custom_components.mytpu.get_last_statistics", return_value={}),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            with pytest.raises(MyTPUError, match="Server error"):
                await coordinator._fetch_interval_statistics(
                    mock_power_service, "energy"
                )

        # Jan 1 (before the failure) was still imported.
        statistics = mock_add.call_args.args[2]
        assert any(
            s["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC) for s in statistics
        )
        # Jan 2 never succeeded, and Jan 3 (after the failure) was never fetched.
        assert mock_client.get_daily_usage.call_count == 2

    # -----------------------------------------------------------------------
    # Chunked backfill
    # -----------------------------------------------------------------------

    async def _fetch_chunk(
        self,
        coordinator,
        service,
        *,
        today: datetime,
        records: list[dict],
        daily=None,
    ):
        """Run one _fetch_interval_statistics call; return (result, api days, add)."""
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        days: list[int] = []

        async def get_daily_usage(_service, day_dt):
            days.append(day_dt.day)
            if daily is not None:
                return daily
            return [_interval_reading(datetime(2026, 1, day_dt.day, 8, 15, tzinfo=UTC))]

        coordinator.client.get_daily_usage = AsyncMock(side_effect=get_daily_usage)

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: records},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            mock_dt.now.return_value = today
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(service, "energy")
        return result, days, mock_add

    async def test_fetch_interval_long_backlog_imports_one_chunk(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A long backlog is imported a chunk at a time, not all before returning."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        last_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()
        today = datetime(2026, 1, 20, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        result, days, mock_add = await self._fetch_chunk(
            coordinator,
            mock_power_service,
            today=today,
            records=[{"sum": 50.0, "start": last_ts}],
        )

        assert days == list(range(1, MAX_BACKFILL_DAYS_PER_REFRESH + 1))
        # The chunk's statistics are written before returning.
        mock_add.assert_called_once()
        assert result is not None
        assert statistic_id in coordinator._backlog
        assert coordinator._resume_from[statistic_id] == date(
            2026, 1, MAX_BACKFILL_DAYS_PER_REFRESH + 1
        )

    async def test_fetch_interval_next_chunk_continues_without_rewind(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """The next chunk starts after the previous one and keeps its running sum."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        coordinator._resume_from[statistic_id] = date(2026, 1, 6)
        coordinator._backlog.add(statistic_id)
        # Newest record is the last hour imported by the previous chunk.
        newest_ts = datetime(2026, 1, 5, 8, 0, tzinfo=UTC).timestamp()
        earlier_ts = datetime(2026, 1, 5, 7, 0, tzinfo=UTC).timestamp()
        today = datetime(2026, 1, 20, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        _, days, mock_add = await self._fetch_chunk(
            coordinator,
            mock_power_service,
            today=today,
            records=[
                {"sum": 90.0, "start": earlier_ts},
                {"sum": 100.0, "start": newest_ts},
            ],
        )

        assert days[0] == 6
        # The sum continues from the newest record (100.0), not the earlier one.
        first = mock_add.call_args.args[2][0]
        assert first["sum"] == pytest.approx(100.3)

    async def test_fetch_interval_empty_chunk_still_advances(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A chunk with no readings must not be fetched again on every refresh."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        last_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()
        today = datetime(2026, 1, 20, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        records = [{"sum": 50.0, "start": last_ts}]

        result, days, _ = await self._fetch_chunk(
            coordinator, mock_power_service, today=today, records=records, daily=[]
        )
        assert result is None
        assert days[0] == 1
        assert coordinator._resume_from[statistic_id] == date(
            2026, 1, MAX_BACKFILL_DAYS_PER_REFRESH + 1
        )

        # Same records (nothing was imported): the next call moves on.
        _, days, _ = await self._fetch_chunk(
            coordinator, mock_power_service, today=today, records=records, daily=[]
        )
        assert days[0] == MAX_BACKFILL_DAYS_PER_REFRESH + 1

    async def test_fetch_interval_backlog_cleared_when_caught_up(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Reaching today clears the backlog state."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        coordinator._resume_from[statistic_id] = date(2026, 1, 18)
        coordinator._backlog.add(statistic_id)
        newest_ts = datetime(2026, 1, 17, 8, 0, tzinfo=UTC).timestamp()
        today = datetime(2026, 1, 20, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        _, days, _ = await self._fetch_chunk(
            coordinator,
            mock_power_service,
            today=today,
            records=[{"sum": 10.0, "start": newest_ts}],
        )

        assert days == [18, 19, 20]
        assert statistic_id not in coordinator._backlog
        assert statistic_id not in coordinator._resume_from

    async def test_update_schedules_catch_up_while_backlog_remains(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A refresh that leaves a backlog schedules one follow-up refresh."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._backlog.add("mytpu:p_x_energy")
        cancel = MagicMock()

        with (
            patch.object(coordinator, "_do_fetch", AsyncMock(return_value={})),
            patch(
                "custom_components.mytpu.async_call_later", return_value=cancel
            ) as mock_later,
        ):
            await coordinator._async_update_data()
            await coordinator._async_update_data()

        # Already scheduled, so the second refresh doesn't add another.
        mock_later.assert_called_once()
        assert mock_later.call_args.args[:2] == (
            hass,
            BACKFILL_CATCH_UP_DELAY_SECONDS,
        )

        await coordinator.async_shutdown()
        cancel.assert_called_once()

    async def test_catch_up_callback_requests_refresh(
        self, hass: HomeAssistant, make_config_entry
    ):
        """The scheduled callback clears its handle and requests a refresh."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._backlog.add("mytpu:p_x_energy")

        with (
            patch.object(coordinator, "_do_fetch", AsyncMock(return_value={})),
            patch(
                "custom_components.mytpu.async_call_later", return_value=MagicMock()
            ) as mock_later,
            patch.object(
                coordinator, "async_request_refresh", AsyncMock()
            ) as mock_refresh,
        ):
            await coordinator._async_update_data()

            callback = mock_later.call_args.args[2]
            assert coordinator._cancel_catch_up is not None

            await callback(datetime.now(UTC))

        assert coordinator._cancel_catch_up is None
        mock_refresh.assert_awaited_once()

    async def test_update_schedules_retry_after_failed_refresh(
        self, hass: HomeAssistant, make_config_entry
    ):
        """A failed refresh with a backlog schedules a slower retry and re-raises."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._backlog.add("mytpu:p_x_energy")

        with (
            patch.object(
                coordinator,
                "_do_fetch",
                AsyncMock(side_effect=UpdateFailed("Request to MyTPU timed out")),
            ),
            patch(
                "custom_components.mytpu.async_call_later", return_value=MagicMock()
            ) as mock_later,
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        mock_later.assert_called_once()
        assert mock_later.call_args.args[:2] == (hass, BACKFILL_RETRY_DELAY_SECONDS)

    async def test_update_auth_failure_does_not_schedule_retry(
        self, hass: HomeAssistant, make_config_entry
    ):
        """Auth failures are not retried by the backlog catch-up."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._backlog.add("mytpu:p_x_energy")

        with (
            patch.object(
                coordinator,
                "_do_fetch",
                AsyncMock(side_effect=ConfigEntryAuthFailed("bad credentials")),
            ),
            patch("custom_components.mytpu.async_call_later") as mock_later,
            pytest.raises(ConfigEntryAuthFailed),
        ):
            await coordinator._async_update_data()

        mock_later.assert_not_called()

    async def test_update_does_not_schedule_catch_up_without_backlog(
        self, hass: HomeAssistant, make_config_entry
    ):
        """No backlog, no follow-up refresh."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        with (
            patch.object(coordinator, "_do_fetch", AsyncMock(return_value={})),
            patch("custom_components.mytpu.async_call_later") as mock_later,
        ):
            await coordinator._async_update_data()

        mock_later.assert_not_called()

    # -----------------------------------------------------------------------
    # Switching Record Hourly on and off without deleting statistics
    # -----------------------------------------------------------------------

    @staticmethod
    def _local(year, month, day, hour=0):
        return datetime(year, month, day, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    def _row(self, when: datetime, state: float, total: float) -> dict:
        return {"start": when.timestamp(), "state": state, "sum": total}

    @staticmethod
    def _clock(mock_dt, now: datetime) -> None:
        mock_dt.now.return_value = now
        mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

    def test_is_hourly_tail(self):
        """Hourly and daily newest statistics are told apart."""
        tail = TPUDataUpdateCoordinator._is_hourly_tail
        ts = lambda dt: dt.timestamp()  # noqa: E731

        # Daily rows: local midnight, a day apart (also across a DST change).
        assert not tail(ts(self._local(2026, 1, 2)), ts(self._local(2026, 1, 1)))
        assert not tail(ts(self._local(2026, 3, 9)), ts(self._local(2026, 3, 8)))
        # A single daily row.
        assert not tail(ts(self._local(2026, 1, 2)), None)
        # Hourly rows.
        assert tail(ts(self._local(2026, 1, 2, 16)), ts(self._local(2026, 1, 2, 15)))
        assert tail(ts(self._local(2026, 1, 2, 23)), None)
        # The first hour of a day, right after the last hour of the day before.
        assert tail(ts(self._local(2026, 1, 2)), ts(self._local(2026, 1, 1, 23)))
        # Old UTC-midnight daily rows are not hourly.
        utc = lambda d: datetime(2026, 1, d, tzinfo=UTC).timestamp()  # noqa: E731
        assert not tail(utc(2), utc(1))
        assert not tail(utc(2), None)
        # An hourly row that happens to fall on 00:00 UTC is.
        assert tail(utc(2), datetime(2026, 1, 1, 23, tzinfo=UTC).timestamp())

    async def test_daily_mode_collapses_part_recorded_hourly_day(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Hourly -> daily: the last part-recorded day becomes one daily row."""
        mock_client = AsyncMock()
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        day2 = self._local(2026, 1, 2)
        rows = [
            self._row(self._local(2026, 1, 1), 10.0, 100.0),
            self._row(day2, 0.5, 100.5),
            self._row(self._local(2026, 1, 2, 1), 0.5, 101.0),
            self._row(self._local(2026, 1, 2, 2), 0.5, 101.5),
        ]
        mock_client.get_usage = AsyncMock(
            return_value=[
                UsageReading(date=day2.astimezone(UTC), consumption=12.0, unit="KWH"),
                UsageReading(
                    date=self._local(2026, 1, 3).astimezone(UTC),
                    consumption=8.0,
                    unit="KWH",
                ),
            ]
        )

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: rows[::-1][:2]},
            ),
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ),
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        collapse = mock_add.call_args_list[0].args[2]
        # Midnight row carries the whole day; the later hours are flat at its sum.
        assert [(s["start"], s["state"], s["sum"]) for s in collapse] == [
            (day2.astimezone(UTC), 12.0, 112.0),
            (self._local(2026, 1, 2, 1).astimezone(UTC), 0.0, 112.0),
            (self._local(2026, 1, 2, 2).astimezone(UTC), 0.0, 112.0),
        ]
        # Daily import continues from there: only Jan 3 is added.
        daily = mock_add.call_args_list[1].args[2]
        assert [(s["start"], s["sum"]) for s in daily] == [
            (self._local(2026, 1, 3).astimezone(UTC), 120.0)
        ]

    async def test_collapse_hourly_tail_records_the_day_total_in_the_statistics_unit(
        self, hass: HomeAssistant, mock_water_service
    ):
        """Hourly -> daily with gallons: the CCF daily total is converted."""
        coordinator = self._water_coordinator(hass, "gal")
        statistic_id = coordinator._statistic_id(mock_water_service, "water")
        day2 = self._local(2026, 1, 2)
        rows = [
            self._row(self._local(2026, 1, 1), 7.0, 100.0),
            self._row(day2, 0.1, 100.1),
            self._row(self._local(2026, 1, 2, 1), 0.1, 100.2),
        ]
        coordinator.client.get_usage = AsyncMock(
            return_value=[
                UsageReading(date=day2.astimezone(UTC), consumption=0.01, unit="CCF")
            ]
        )
        expected = VolumeConverter.convert(0.01, "CCF", "gal")

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: rows[::-1][:2]},
            ),
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ),
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            await coordinator._fetch_daily_statistics(mock_water_service, "water")

        collapse = mock_add.call_args_list[0].args[2]
        assert collapse[0]["state"] == pytest.approx(expected, rel=1e-6)
        assert collapse[0]["sum"] == pytest.approx(100.0 + expected, rel=1e-6)
        assert collapse[1]["sum"] == pytest.approx(100.0 + expected, rel=1e-6)

    async def test_daily_mode_collapses_a_part_recorded_day_only_once(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Until the next day is published, the day isn't looked up again."""
        mock_client = AsyncMock()
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        day2 = self._local(2026, 1, 2)
        rows = [
            self._row(self._local(2026, 1, 1), 10.0, 100.0),
            self._row(day2, 0.5, 100.5),
            self._row(self._local(2026, 1, 2, 1), 0.5, 101.0),
        ]
        mock_client.get_usage = AsyncMock(
            return_value=[
                UsageReading(date=day2.astimezone(UTC), consumption=12.0, unit="KWH")
            ]
        )

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: rows[::-1][:2]},
            ),
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ) as read,
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")
            calls = mock_client.get_usage.call_count
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        # The first refresh looked the day up and then fetched what came after;
        # the second only fetched what came after.
        assert calls == 2
        assert mock_client.get_usage.call_count == 3
        read.assert_awaited_once()

    async def test_daily_mode_waits_for_unpublished_day_total(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """If the part-recorded day's total isn't published yet, nothing changes."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        records = [
            self._row(self._local(2026, 1, 2, 1), 0.5, 101.0),
            self._row(self._local(2026, 1, 2, 2), 0.5, 101.5),
        ]

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: records},
            ),
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            result = await coordinator._fetch_daily_statistics(
                mock_power_service, "energy"
            )

        assert result is None
        mock_add.assert_not_called()

    async def test_daily_mode_resumes_after_fully_recorded_hourly_day(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A day recorded hourly to 23:00 is kept; daily mode resumes the next day.

        The 23:00 local row falls on the next UTC day, so resuming from the UTC
        date would skip a whole local day.
        """
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        records = [
            self._row(self._local(2026, 1, 2, 22), 0.5, 150.0),
            self._row(self._local(2026, 1, 2, 23), 0.5, 150.5),
        ]

        with patch(
            "custom_components.mytpu.get_last_statistics",
            return_value={statistic_id: records},
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert from_date == datetime(2026, 1, 3, 0, 0, tzinfo=UTC)

    async def _convert(
        self, coordinator, service, rows, daily, now_day=20, stat_type="energy"
    ):
        """Run one history conversion pass and return the _import_statistics calls."""
        days: list[int] = []

        async def get_daily_usage(_service, day_dt):
            days.append(day_dt.day)
            result = daily(day_dt.day)
            if isinstance(result, Exception):
                raise result
            return result

        with (
            patch.object(
                coordinator.client,
                "get_daily_usage",
                AsyncMock(side_effect=get_daily_usage),
            ),
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            self._clock(mock_dt, self._local(2026, 1, now_day, 12))
            await coordinator._convert_daily_history(service, stat_type)
        return days, mock_add

    def _day_readings(self, day: int, total: float) -> list:
        midnight = self._local(2026, 1, day).astimezone(UTC)
        return [
            _interval_reading(midnight + timedelta(minutes=15), total / 2),
            _interval_reading(midnight + timedelta(minutes=30), total / 2),
        ]

    def _daily_history(self, days: list[int], per_day: float = 10.0) -> list[dict]:
        rows = [self._row(self._local(2026, 1, days[0] - 1), 0.0, 0.0)]
        total = 0.0
        for day in days:
            total += per_day
            rows.append(self._row(self._local(2026, 1, day), per_day, total))
        return rows

    async def test_convert_daily_history_walks_back_newest_first(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Each daily row becomes hourly rows, newest day first, sums unchanged."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10, 11, 12])

        days, mock_add = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 10.0),
        )

        assert days == [12, 11, 10]
        written = [
            [(s["start"], s["state"], s["sum"]) for s in call.args[2]]
            for call in mock_add.call_args_list
        ]
        # Day 12: the sum continues from day 11's end (20) and ends at 30.
        assert written[0] == [(self._local(2026, 1, 12).astimezone(UTC), 10.0, 30.0)]
        assert written[2] == [(self._local(2026, 1, 10).astimezone(UTC), 10.0, 10.0)]
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        assert statistic_id in coordinator._convert_done
        assert statistic_id not in coordinator._convert_pending

    async def test_convert_daily_history_compares_in_the_statistics_unit(
        self, hass: HomeAssistant, mock_water_service
    ):
        """Water recorded in gallons is compared with CCF readings in gallons."""
        coordinator = self._water_coordinator(hass, "gal")
        coordinator.data = {}
        per_day = VolumeConverter.convert(0.01, "CCF", "gal")  # 7.48052 gal
        rows = self._daily_history([10, 11], per_day=per_day)

        days, mock_add = await self._convert(
            coordinator,
            mock_water_service,
            rows,
            lambda day: self._day_readings(day, 0.01),  # CCF, as MyTPU reports
            stat_type="water",
        )

        assert days == [11, 10]
        assert mock_add.call_count == 2
        written = mock_add.call_args_list[0].args[2]
        assert written[0]["state"] == pytest.approx(per_day, rel=1e-6)
        assert written[0]["sum"] == pytest.approx(2 * per_day, rel=1e-6)
        assert mock_add.call_args_list[0].args[1]["unit_of_measurement"] == "gal"

    async def test_convert_daily_history_keeps_days_that_do_not_add_up(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A day whose readings differ from its daily total stays daily, once."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10, 11])

        # Day 11 comes back short (e.g. a DST day).
        days, mock_add = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 7.0 if day == 11 else 10.0),
        )

        assert days == [11, 10]
        assert mock_add.call_count == 1  # only day 10 converted
        assert (
            date(2026, 1, 11)
            in coordinator._convert_skip[f"{DOMAIN}:p_mock_power_meter_energy"]
        )

        # Neither the skipped day nor the converted one is fetched again.
        coordinator._convert_done.clear()
        days, _ = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 10.0),
        )
        assert days == []

    async def test_convert_daily_history_limits_chunk_and_stays_pending(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Only a chunk of days is converted per refresh; the rest stay pending."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history(list(range(5, 13)))  # 8 days
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        days, _ = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 10.0),
        )

        assert len(days) == MAX_BACKFILL_DAYS_PER_REFRESH
        assert days[0] == 12
        assert statistic_id in coordinator._convert_pending
        assert statistic_id not in coordinator._convert_done

    async def test_convert_daily_history_resumes_after_an_interruption(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A failure part-way leaves valid statistics, and a restart carries on.

        Nothing is remembered between runs: what is left is worked out from the
        recorded rows, so a new coordinator redoes no converted day and the
        running sum never moves.
        """
        rows = self._daily_history([10, 11, 12, 13, 14])
        original_end_sum = rows[-1]["sum"]

        def two_hours(day: int):
            midnight = self._local(2026, 1, day).astimezone(UTC)
            return [
                _interval_reading(midnight + timedelta(minutes=15), 5.0),
                _interval_reading(midnight + timedelta(minutes=75), 5.0),
            ]

        def apply(rows: list[dict], mock_add) -> list[dict]:
            """Apply what was written, the way the recorder upserts by start."""
            by_start = {r["start"]: dict(r) for r in rows}
            for call in mock_add.call_args_list:
                for stat in call.args[2]:
                    by_start[stat["start"].timestamp()] = {
                        "start": stat["start"].timestamp(),
                        "state": stat["state"],
                        "sum": stat["sum"],
                    }
            return sorted(by_start.values(), key=lambda r: r["start"])

        # First run: the fetch for day 12 fails, so 14 and 13 are done.
        first = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        first.data = {}
        days, mock_add = await self._convert(
            first,
            mock_power_service,
            rows,
            lambda day: MyTPUError("timed out") if day == 12 else two_hours(day),
        )
        assert days == [14, 13, 12]
        rows = apply(rows, mock_add)
        assert rows[-1]["sum"] == original_end_sum

        # New process: only the days still daily are fetched, nothing before.
        second = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        second.data = {}
        days, mock_add = await self._convert(
            second, mock_power_service, rows, two_hours
        )
        assert days == [12, 11, 10]
        rows = apply(rows, mock_add)

        # Every day is hourly now, with the same sums at each day's end.
        assert rows[-1]["sum"] == original_end_sum
        ends = [
            r["sum"]
            for r in rows
            if datetime.fromtimestamp(r["start"], tz=dt_util.DEFAULT_TIME_ZONE).hour
            == 1
        ]
        assert ends == [10.0, 20.0, 30.0, 40.0, 50.0]

        # A third run finds nothing left to do.
        third = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        third.data = {}
        days, _ = await self._convert(third, mock_power_service, rows, two_hours)
        assert days == []
        assert f"{DOMAIN}:p_mock_power_meter_energy" in third._convert_done

    async def test_convert_daily_history_is_done_once(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """After it has finished, later refreshes don't read the statistics."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        coordinator._convert_done.add(f"{DOMAIN}:p_mock_power_meter_energy")

        with patch.object(coordinator, "_read_statistics", new=AsyncMock()) as read:
            await coordinator._convert_daily_history(mock_power_service, "energy")

        read.assert_not_awaited()

    async def test_convert_daily_history_waits_for_the_forward_backlog(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """No conversion requests while any statistic is still catching up."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        # Its own backlog, and another statistic's (water, fetched in the same
        # refresh), both hold conversion back.
        for backlog in (statistic_id, f"{DOMAIN}:w_mock_water_meter_water"):
            coordinator._backlog = {backlog}
            coordinator._convert_pending.clear()
            with patch.object(coordinator, "_read_statistics", new=AsyncMock()) as read:
                await coordinator._convert_daily_history(mock_power_service, "energy")

            read.assert_not_awaited()
            assert statistic_id in coordinator._convert_pending

        coordinator._backlog = set()
        rows = self._daily_history([10])
        days, _ = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 10.0),
        )
        assert days == [10]

    async def test_convert_daily_history_gives_up_on_a_day_that_keeps_failing(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A day that errors twice is left daily, and the rest carry on."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10, 11, 12])
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        def daily(day: int):
            return MyTPUError("500") if day == 12 else self._day_readings(day, 10.0)

        days, _ = await self._convert(coordinator, mock_power_service, rows, daily)
        assert days == [12]
        assert statistic_id in coordinator._convert_retry

        days, mock_add = await self._convert(
            coordinator, mock_power_service, rows, daily
        )
        assert days == [12]  # the second failure
        assert date(2026, 1, 12) in coordinator._convert_skip[statistic_id]

        days, mock_add = await self._convert(
            coordinator, mock_power_service, rows, daily
        )
        assert days == [11, 10]
        assert mock_add.call_count == 2
        assert statistic_id not in coordinator._convert_retry
        assert statistic_id in coordinator._convert_done

    async def test_convert_daily_history_gives_up_on_a_day_that_times_out(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A day whose request always times out does not block the rest."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10, 11, 12])
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        def daily(day: int):
            return TimeoutError() if day == 12 else self._day_readings(day, 10.0)

        for _ in range(2):
            days, _ = await self._convert(coordinator, mock_power_service, rows, daily)
            assert days == [12]
        assert date(2026, 1, 12) in coordinator._convert_skip[statistic_id]

        days, mock_add = await self._convert(
            coordinator, mock_power_service, rows, daily
        )
        assert days == [11, 10]
        assert mock_add.call_count == 2
        assert statistic_id in coordinator._convert_done

    async def test_catch_up_waits_longer_after_a_conversion_error(
        self, hass: HomeAssistant, make_config_entry
    ):
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._convert_pending.add("mytpu:p_x_energy")

        for retry, expected in (
            (True, BACKFILL_RETRY_DELAY_SECONDS),
            (False, BACKFILL_CATCH_UP_DELAY_SECONDS),
        ):
            coordinator._cancel_catch_up = None
            coordinator._convert_retry = {"mytpu:p_x_energy"} if retry else set()
            with patch(
                "custom_components.mytpu.async_call_later", return_value=MagicMock()
            ) as mock_later:
                coordinator._schedule_catch_up()
            assert mock_later.call_args.args[1] == expected

    async def test_convert_daily_history_ends_each_day_on_the_original_sum(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A small difference in the day's total must not move the sums after it."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10])  # day total 10.0, ends on sum 10.0

        # The readings come to 10.004: inside the tolerance, not equal.
        _, mock_add = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 10.004),
        )

        written = mock_add.call_args.args[2]
        assert written[-1]["sum"] == 10.0

    async def test_convert_daily_history_reads_only_the_window(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Only the last 90 days are read; the first row's earlier sum is derived."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        # The row before this one is outside the window, so it isn't read.
        rows = [self._row(self._local(2026, 1, 10), 10.0, 30.0)]

        with (
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ) as read,
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
            patch.object(
                coordinator.client,
                "get_daily_usage",
                AsyncMock(return_value=self._day_readings(10, 10.0)),
            ),
        ):
            self._clock(mock_dt, self._local(2026, 1, 20, 12))
            await coordinator._convert_daily_history(mock_power_service, "energy")

        assert read.call_args.args[1] == self._local(2025, 10, 22)
        # The sum before the day was 30 - 10 = 20, so the day ends on 30.
        assert mock_add.call_args.args[2][0]["sum"] == 30.0

    async def test_convert_daily_history_ignores_rows_not_at_midnight(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A lone statistic part-way through a day is not a daily statistic."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = [self._row(self._local(2026, 1, 10, 5), 1.0, 1.0)]

        days, mock_add = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: self._day_readings(day, 1.0),
        )

        assert days == []
        mock_add.assert_not_called()

    async def test_convert_daily_history_only_converts_the_last_90_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Older days, hourly days, today and the zero baseline row are left alone."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        now = self._local(2026, 6, 1, 12)
        old = self._local(2026, 1, 1)  # more than 90 days before 2026-06-01
        recent = self._local(2026, 5, 31)
        rows = [
            self._row(self._local(2025, 12, 31), 0.0, 0.0),  # baseline
            self._row(old, 10.0, 10.0),
            self._row(self._local(2026, 5, 30), 1.0, 11.0),  # hourly day
            self._row(self._local(2026, 5, 30, 1), 1.0, 12.0),
            self._row(recent, 10.0, 22.0),
            self._row(self._local(2026, 6, 1), 10.0, 32.0),  # today
        ]
        fetched: list[int] = []

        async def get_daily_usage(_service, day_dt):
            fetched.append(day_dt.day)
            midnight = day_dt.astimezone(UTC)
            return [_interval_reading(midnight + timedelta(minutes=15), 10.0)]

        with (
            patch.object(
                coordinator.client,
                "get_daily_usage",
                AsyncMock(side_effect=get_daily_usage),
            ),
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows)
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            self._clock(mock_dt, now)
            await coordinator._convert_daily_history(mock_power_service, "energy")

        assert fetched == [31]

    async def test_convert_daily_history_api_error_retries_later(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A failed fetch does not fail the refresh; conversion is retried."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.data = {}
        rows = self._daily_history([10, 11])
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"

        _, mock_add = await self._convert(
            coordinator,
            mock_power_service,
            rows,
            lambda day: MyTPUError("timed out"),
        )

        mock_add.assert_not_called()
        assert statistic_id in coordinator._convert_pending
        assert statistic_id not in coordinator._convert_done

    async def test_convert_daily_history_waits_for_first_refresh(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Setup is not held up: the first refresh only schedules the conversion."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        assert coordinator.data is None

        with patch.object(coordinator, "_read_statistics", new=AsyncMock()) as read:
            await coordinator._convert_daily_history(mock_power_service, "energy")

        read.assert_not_awaited()
        assert f"{DOMAIN}:p_mock_power_meter_energy" in coordinator._convert_pending

    async def test_hourly_fetch_converts_history_and_schedules_catch_up(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Pending history conversion keeps the catch-up refresh going."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator.record_hourly = True
        converted = AsyncMock()

        with (
            patch.object(
                coordinator, "_fetch_interval_statistics", AsyncMock(return_value="x")
            ),
            patch.object(coordinator, "_convert_daily_history", converted),
        ):
            result = await coordinator._fetch_statistics(mock_power_service, "energy")

        assert result == "x"
        converted.assert_awaited_once_with(mock_power_service, "energy")

        coordinator._convert_pending.add("mytpu:p_x_energy")
        with (
            patch.object(coordinator, "_do_fetch", AsyncMock(return_value={})),
            patch(
                "custom_components.mytpu.async_call_later", return_value=MagicMock()
            ) as mock_later,
        ):
            await coordinator._async_update_data()
        mock_later.assert_called_once()

    # -----------------------------------------------------------------------
    # Water statistics unit option
    # -----------------------------------------------------------------------

    def _water_coordinator(self, hass: HomeAssistant, unit: str | None = None):
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_USERNAME: "user"},
            options={CONF_WATER_UNIT: unit} if unit else {},
            unique_id=f"water_unit_{unit}",
        )
        return TPUDataUpdateCoordinator(hass, AsyncMock(), entry)

    @staticmethod
    def _water_reading(consumption: float, minutes: int = 0) -> UsageReading:
        return UsageReading(
            date=datetime(2026, 1, 1, 8, minutes, tzinfo=UTC),
            consumption=consumption,
            unit="CCF",
            interval_type="15",
        )

    def test_water_unit_defaults_to_ccf(self, hass: HomeAssistant):
        """Without the option nothing changes: water is recorded in CCF."""
        coordinator = self._water_coordinator(hass)
        assert coordinator.water_unit == "CCF"
        assert coordinator._to_statistics_unit("water", 0.5) == 0.5

    def test_water_unit_read_from_options(self, hass: HomeAssistant):
        coordinator = self._water_coordinator(hass, "gal")
        assert coordinator.water_unit == "gal"

    async def test_default_water_statistics_are_unchanged(
        self, hass: HomeAssistant, mock_water_service
    ):
        """Existing installs keep recording the same values and metadata."""
        coordinator = self._water_coordinator(hass)

        with patch("custom_components.mytpu.async_add_external_statistics") as add:
            await coordinator._import_daily_statistics(
                mock_water_service,
                [self._water_reading(0.5)],
                "water",
                cumulative_sum=10.0,
            )

        metadata, statistics = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "CCF"
        assert metadata["unit_class"] == "volume"
        assert statistics[0]["state"] == 0.5
        assert statistics[0]["sum"] == 10.5

    async def test_daily_water_statistics_in_gallons(
        self, hass: HomeAssistant, mock_water_service
    ):
        coordinator = self._water_coordinator(hass, "gal")
        expected = VolumeConverter.convert(0.5, "CCF", "gal")

        with patch("custom_components.mytpu.async_add_external_statistics") as add:
            await coordinator._import_daily_statistics(
                mock_water_service,
                [self._water_reading(0.5)],
                "water",
                cumulative_sum=100.0,
            )

        metadata, statistics = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "gal"
        assert metadata["unit_class"] == "volume"
        assert statistics[0]["state"] == pytest.approx(expected)
        assert statistics[0]["sum"] == pytest.approx(100.0 + expected)
        assert expected == pytest.approx(374.026, abs=0.001)

    async def test_hourly_water_statistics_in_gallons(
        self, hass: HomeAssistant, mock_water_service
    ):
        """Interval readings are summed per hour, then converted."""
        coordinator = self._water_coordinator(hass, "gal")
        readings = [self._water_reading(0.1, 15), self._water_reading(0.1, 30)]

        with patch("custom_components.mytpu.async_add_external_statistics") as add:
            await coordinator._import_statistics(
                mock_water_service,
                readings,
                "water",
                cumulative_sum=5.0,
                write_baseline=False,
            )

        metadata, statistics = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "gal"
        assert statistics[0]["state"] == pytest.approx(0.2 * 748.052, rel=1e-4)
        assert statistics[0]["sum"] == pytest.approx(5.0 + 0.2 * 748.052, rel=1e-4)

    async def test_energy_statistics_ignore_water_unit(
        self, hass: HomeAssistant, mock_power_service
    ):
        coordinator = self._water_coordinator(hass, "gal")

        with patch("custom_components.mytpu.async_add_external_statistics") as add:
            await coordinator._import_daily_statistics(
                mock_power_service,
                [self._water_reading(2.0)],
                "energy",
                cumulative_sum=10.0,
            )

        metadata, statistics = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "kWh"
        assert statistics[0]["state"] == 2.0

    async def _ensure_unit(
        self, coordinator, service, stored_unit, rows=None, stat_type="water"
    ):
        """Run _ensure_statistics_unit against a statistic stored in stored_unit."""
        statistic_id = coordinator._statistic_id(service, stat_type)
        metadata = (
            {statistic_id: (1, {"unit_of_measurement": stored_unit})}
            if stored_unit
            else {}
        )
        instance = MagicMock()
        instance.async_block_till_done = AsyncMock()

        with (
            patch(
                "custom_components.mytpu.get_metadata", return_value=metadata
            ) as get_meta,
            patch.object(
                coordinator, "_read_statistics", new=AsyncMock(return_value=rows or [])
            ),
            patch("custom_components.mytpu.async_add_external_statistics") as add,
            patch("custom_components.mytpu.get_instance", return_value=instance),
        ):
            await coordinator._ensure_statistics_unit(service, stat_type)
        return get_meta, add, instance

    async def test_unit_change_converts_existing_statistics_in_one_import(
        self, hass: HomeAssistant, mock_water_service
    ):
        """History stored in CCF is re-imported in gallons with the new unit."""
        coordinator = self._water_coordinator(hass, "gal")
        rows = [
            {
                "start": datetime(2026, 1, 1, 8, tzinfo=UTC).timestamp(),
                "state": 0.0,
                "sum": 0.0,
            },
            {
                "start": datetime(2026, 1, 2, 8, tzinfo=UTC).timestamp(),
                "state": 0.01,
                "sum": 0.5,
            },
            {
                "start": datetime(2026, 1, 3, 8, tzinfo=UTC).timestamp(),
                "state": 0.02,
                "sum": 0.52,
            },
        ]

        get_meta, add, instance = await self._ensure_unit(
            coordinator, mock_water_service, "CCF", rows
        )

        # One import carries the new unit and every row, so the recorder applies
        # them together and the history is never part CCF, part gallons.
        add.assert_called_once()
        metadata, statistics = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "gal"
        assert [s["start"] for s in statistics] == [
            datetime(2026, 1, d, 8, tzinfo=UTC) for d in (1, 2, 3)
        ]
        assert [s["sum"] for s in statistics] == pytest.approx(
            [0.0, 0.5 * 748.052, 0.52 * 748.052], rel=1e-4
        )
        assert [s["state"] for s in statistics] == pytest.approx(
            [0.0, 0.01 * 748.052, 0.02 * 748.052], rel=1e-4
        )
        # Reads after this must see the converted rows.
        instance.async_block_till_done.assert_awaited_once()

        # Checked once per statistic, not on every refresh.
        await coordinator._ensure_statistics_unit(mock_water_service, "water")
        get_meta.assert_called_once()

    async def test_unit_change_back_restores_values(
        self, hass: HomeAssistant, mock_water_service
    ):
        coordinator = self._water_coordinator(hass)  # CCF
        rows = [
            {
                "start": datetime(2026, 1, 1, 8, tzinfo=UTC).timestamp(),
                "state": 748.052,
                "sum": 1496.104,
            },
        ]

        _, add, _ = await self._ensure_unit(
            coordinator, mock_water_service, "gal", rows
        )

        statistics = add.call_args.args[2]
        assert add.call_args.args[1]["unit_of_measurement"] == "CCF"
        assert statistics[0]["state"] == pytest.approx(1.0, rel=1e-4)
        assert statistics[0]["sum"] == pytest.approx(2.0, rel=1e-4)

    @pytest.mark.parametrize("stored", ["CCF", None])
    async def test_no_conversion_when_unit_matches_or_nothing_recorded(
        self, hass: HomeAssistant, mock_water_service, stored
    ):
        """The default case (and a new install) never rewrites anything."""
        coordinator = self._water_coordinator(hass)

        get_meta, add, instance = await self._ensure_unit(
            coordinator, mock_water_service, stored
        )

        get_meta.assert_called_once()
        add.assert_not_called()
        instance.async_block_till_done.assert_not_awaited()

    async def test_utc_migration_keeps_the_configured_water_unit(
        self, hass: HomeAssistant, mock_water_service
    ):
        """Re-timestamping old daily statistics must not reset the unit to CCF."""
        coordinator = self._water_coordinator(hass, "gal")
        statistic_id = coordinator._statistic_id(mock_water_service, "water")
        legacy = [
            {
                "start": datetime(2026, 1, d, tzinfo=UTC).timestamp(),
                "state": 1.0 * d,
                "sum": 10.0 * d,
            }
            for d in (1, 2)
        ]
        instance = MagicMock()

        with (
            patch(
                "custom_components.mytpu.statistics_during_period",
                return_value={statistic_id: legacy},
            ),
            patch("custom_components.mytpu.get_instance", return_value=instance),
            patch("custom_components.mytpu.async_add_external_statistics") as add,
        ):
            last_sum, last_time = await coordinator._migrate_statistics(
                statistic_id, mock_water_service, "water"
            )

        instance.async_clear_statistics.assert_called_once_with([statistic_id])
        metadata, rows = add.call_args.args[1], add.call_args.args[2]
        assert metadata["unit_of_measurement"] == "gal"
        assert metadata["unit_class"] == "volume"
        # Local midnight (08:00 UTC in January), values untouched.
        assert [r["start"] for r in rows] == [
            datetime(2026, 1, 1, 8, tzinfo=UTC),
            datetime(2026, 1, 2, 8, tzinfo=UTC),
        ]
        assert [r["sum"] for r in rows] == [10.0, 20.0]
        assert last_sum == 20.0
        assert last_time == datetime(2026, 1, 2, 8, tzinfo=UTC).timestamp()

    async def test_utc_migration_with_nothing_recorded(
        self, hass: HomeAssistant, mock_water_service
    ):
        coordinator = self._water_coordinator(hass)
        statistic_id = coordinator._statistic_id(mock_water_service, "water")

        with patch(
            "custom_components.mytpu.statistics_during_period",
            return_value={},
        ):
            result = await coordinator._migrate_statistics(
                statistic_id, mock_water_service, "water"
            )

        assert result == (0.0, None)

    async def test_daily_import_with_no_readings_writes_nothing(
        self, hass: HomeAssistant, mock_water_service
    ):
        coordinator = self._water_coordinator(hass)

        with patch("custom_components.mytpu.async_add_external_statistics") as add:
            await coordinator._import_daily_statistics(
                mock_water_service, [], "water", cumulative_sum=5.0
            )

        add.assert_not_called()

    async def test_energy_never_checks_unit(
        self, hass: HomeAssistant, mock_power_service
    ):
        coordinator = self._water_coordinator(hass, "gal")

        get_meta, add, _ = await self._ensure_unit(
            coordinator, mock_power_service, "kWh", stat_type="energy"
        )

        get_meta.assert_not_called()
        add.assert_not_called()

    async def test_unit_check_failure_is_harmless_with_default_unit(
        self, hass: HomeAssistant, mock_water_service
    ):
        """If the stored unit can't be read, an unchanged install carries on."""
        coordinator = self._water_coordinator(hass)

        with patch(
            "custom_components.mytpu.get_metadata", side_effect=RuntimeError("no db")
        ):
            await coordinator._ensure_statistics_unit(mock_water_service, "water")

    async def test_unit_check_failure_stops_import_with_changed_unit(
        self, hass: HomeAssistant, mock_water_service
    ):
        """With another unit chosen, importing blind could mix units, so it stops."""
        coordinator = self._water_coordinator(hass, "gal")

        with (
            patch(
                "custom_components.mytpu.get_metadata",
                side_effect=RuntimeError("no db"),
            ),
            pytest.raises(RuntimeError),
        ):
            await coordinator._ensure_statistics_unit(mock_water_service, "water")

    async def test_fetch_statistics_checks_unit_first(
        self, hass: HomeAssistant, mock_water_service
    ):
        coordinator = self._water_coordinator(hass)
        order: list[str] = []

        async def ensure(*_):
            order.append("ensure")

        async def daily(*_):
            order.append("daily")

        with (
            patch.object(coordinator, "_ensure_statistics_unit", new=ensure),
            patch.object(coordinator, "_fetch_daily_statistics", new=daily),
        ):
            await coordinator._fetch_statistics(mock_water_service, "water")

        assert order == ["ensure", "daily"]

    # -----------------------------------------------------------------------
    # CDN blocks (CloudFront 403 / 429)
    # -----------------------------------------------------------------------

    async def test_blocked_request_backs_off_instead_of_reauthenticating(
        self, hass: HomeAssistant, make_config_entry
    ):
        """A block fails the refresh with a long retry, never a reauth prompt."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        with (
            patch.object(
                coordinator,
                "_do_fetch",
                AsyncMock(side_effect=RequestBlockedError("blocked")),
            ),
            pytest.raises(UpdateFailed) as err,
        ):
            await coordinator._async_update_data()

        assert err.value.retry_after == BLOCKED_BACKOFF_SECONDS
        assert coordinator._blocked["until"] > time.monotonic()

    async def test_repeated_blocks_back_off_longer_up_to_a_limit(
        self, hass: HomeAssistant, make_config_entry
    ):
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        delays = []
        for _ in range(6):
            coordinator._blocked["until"] = 0.0  # the previous wait has passed
            delays.append(coordinator._note_blocked(RequestBlockedError("blocked")))

        assert delays[:3] == [300, 600, 1200]
        assert delays[-1] == BLOCKED_BACKOFF_MAX_SECONDS

    async def test_block_honors_a_longer_retry_after(
        self, hass: HomeAssistant, make_config_entry
    ):
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        err = RequestBlockedError("rate limited", retry_after=1800)
        assert coordinator._note_blocked(err) == 1800

    async def test_no_requests_are_sent_while_blocked(
        self, hass: HomeAssistant, make_config_entry
    ):
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._blocked["until"] = time.monotonic() + 600
        fetch = AsyncMock()

        with (
            patch.object(coordinator, "_do_fetch", fetch),
            pytest.raises(UpdateFailed) as err,
        ):
            await coordinator._async_update_data()

        fetch.assert_not_awaited()
        assert err.value.retry_after is not None
        assert 0 < err.value.retry_after <= 600

    async def test_requests_resume_after_the_block_and_reset_the_backoff(
        self, hass: HomeAssistant, make_config_entry
    ):
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._blocked.update(until=time.monotonic() - 1, count=3)

        with patch.object(coordinator, "_do_fetch", AsyncMock(return_value={})):
            await coordinator._async_update_data()

        assert coordinator._blocked["count"] == 0

    async def test_block_during_relogin_backs_off(
        self, hass: HomeAssistant, make_config_entry
    ):
        """A block hit while re-logging in is handled like any other."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        with (
            patch.object(
                coordinator, "_do_fetch", AsyncMock(side_effect=ServerError("500"))
            ),
            patch.object(
                coordinator,
                "_relogin_or_raise",
                AsyncMock(side_effect=RequestBlockedError("blocked")),
            ),
            pytest.raises(UpdateFailed) as err,
        ):
            await coordinator._async_update_data()

        assert err.value.retry_after == BLOCKED_BACKOFF_SECONDS

    async def test_block_state_survives_a_new_coordinator(
        self, hass: HomeAssistant, make_config_entry
    ):
        """A retried setup builds a new coordinator but must not skip the wait."""
        entry = make_config_entry()
        first = TPUDataUpdateCoordinator(hass, AsyncMock(), entry)
        first._note_blocked(RequestBlockedError("blocked"))

        second = TPUDataUpdateCoordinator(hass, AsyncMock(), entry)
        fetch = AsyncMock()
        with (
            patch.object(second, "_do_fetch", fetch),
            pytest.raises(UpdateFailed),
        ):
            await second._async_update_data()

        fetch.assert_not_awaited()

    async def test_block_waits_out_the_backoff_before_catching_up(
        self, hass: HomeAssistant, make_config_entry
    ):
        """With a backlog, the follow-up refresh waits for the whole backoff."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        coordinator._backlog.add("mytpu:p_x_energy")

        with (
            patch.object(
                coordinator,
                "_do_fetch",
                AsyncMock(side_effect=RequestBlockedError("blocked")),
            ),
            patch(
                "custom_components.mytpu.async_call_later", return_value=MagicMock()
            ) as mock_later,
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        assert mock_later.call_args.args[1] == BLOCKED_BACKOFF_SECONDS

    async def test_do_fetch_does_not_wrap_a_block(
        self, hass: HomeAssistant, make_config_entry
    ):
        """_do_fetch passes the block up rather than calling it a generic failure."""
        client = AsyncMock()
        client.get_account_info = AsyncMock(side_effect=RequestBlockedError("blocked"))
        coordinator = TPUDataUpdateCoordinator(hass, client, make_config_entry())

        with pytest.raises(RequestBlockedError):
            await coordinator._do_fetch()

    async def test_fetch_interval_block_imports_prior_days_then_raises(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A block mid-chunk keeps the days already fetched, then stops."""
        mock_client = AsyncMock()
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        last_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()

        async def get_daily_usage(_service, day_dt):
            if day_dt.day == 3:
                raise RequestBlockedError("blocked")
            return [_interval_reading(datetime(2026, 1, day_dt.day, 8, 15, tzinfo=UTC))]

        mock_client.get_daily_usage = AsyncMock(side_effect=get_daily_usage)
        fake_now = datetime(2026, 1, 5, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 50.0, "start": last_ts}]},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
            pytest.raises(RequestBlockedError),
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await coordinator._fetch_interval_statistics(mock_power_service, "energy")

        mock_add.assert_called_once()
        assert mock_client.get_daily_usage.call_count == 3

    async def test_fetch_interval_timeout_imports_prior_days_then_raises(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A timeout mid-chunk keeps the days already fetched, then stops."""
        mock_client = AsyncMock()
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        last_ts = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()

        async def get_daily_usage(_service, day_dt):
            if day_dt.day == 3:
                raise TimeoutError()
            return [_interval_reading(datetime(2026, 1, day_dt.day, 8, 15, tzinfo=UTC))]

        mock_client.get_daily_usage = AsyncMock(side_effect=get_daily_usage)
        fake_now = datetime(2026, 1, 5, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 50.0, "start": last_ts}]},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
            pytest.raises(TimeoutError),
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await coordinator._fetch_interval_statistics(mock_power_service, "energy")

        mock_add.assert_called_once()
        assert mock_client.get_daily_usage.call_count == 3

    # -----------------------------------------------------------------------
    # _do_fetch data surfacing
    # -----------------------------------------------------------------------

    async def test_do_fetch_surfaces_latest_reading(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """_do_fetch populates data dict from the latest interval reading."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock()
        mock_client.get_token_data = MagicMock(return_value=None)

        latest_power = _interval_reading(datetime(2026, 1, 2, 20, 45, tzinfo=UTC), 0.4)
        latest_water = _interval_reading(datetime(2026, 1, 2, 20, 45, tzinfo=UTC), 0.1)
        latest_water.unit = "CCF"

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, mock_config_entry)
        coordinator.record_hourly = True

        def fake_fetch(service, stat_type):
            if stat_type == "energy":
                return latest_power
            return latest_water

        with patch.object(
            coordinator,
            "_fetch_interval_statistics",
            new=AsyncMock(side_effect=fake_fetch),
        ):
            data = await coordinator._do_fetch()

        assert data["power"]["consumption"] == 0.4
        assert data["water"]["consumption"] == 0.1

    async def test_do_fetch_no_readings_returns_empty(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """_do_fetch returns an empty dict when no interval data is available."""
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock()
        mock_client.get_token_data = MagicMock(return_value=None)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, mock_config_entry)
        coordinator.record_hourly = True

        with patch.object(
            coordinator,
            "_fetch_interval_statistics",
            new=AsyncMock(return_value=None),
        ):
            data = await coordinator._do_fetch()

        assert data == {}

    async def test_do_fetch_keeps_last_known_value_when_nothing_new(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """A poll with nothing new to import keeps the previous reading.

        When _fetch_statistics returns None for a service (e.g. that service's
        hour bucket was already recorded this cycle), the sensor should not go
        unknown; it should keep showing the value from the previous refresh.
        """
        mock_client = AsyncMock()
        mock_client.get_account_info = AsyncMock()
        mock_client.get_token_data = MagicMock(return_value=None)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, mock_config_entry)
        coordinator.record_hourly = True
        # Simulate data left over from the previous successful refresh.
        coordinator.data = {
            "power": {"consumption": 0.4, "date": "2026-01-02", "unit": "KWH"}
        }

        with (
            patch.object(
                coordinator,
                "_fetch_interval_statistics",
                new=AsyncMock(return_value=None),
            ),
            patch.object(coordinator, "_convert_daily_history", new=AsyncMock()),
        ):
            data = await coordinator._do_fetch()

        assert data["power"]["consumption"] == 0.4

    # -----------------------------------------------------------------------
    # Recording mode (record_hourly option)
    # -----------------------------------------------------------------------

    def test_record_hourly_defaults_to_false(
        self, hass: HomeAssistant, mock_config_entry
    ):
        """Without the option set, the coordinator records daily totals."""
        coordinator = TPUDataUpdateCoordinator(hass, MagicMock(), mock_config_entry)
        assert coordinator.record_hourly is False

    def test_record_hourly_read_from_options(self, hass: HomeAssistant):
        """The record_hourly option enables hourly recording."""
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_USERNAME: "user"},
            options={CONF_RECORD_HOURLY: True},
            unique_id="test_record_hourly",
        )
        coordinator = TPUDataUpdateCoordinator(hass, MagicMock(), entry)
        assert coordinator.record_hourly is True

    async def test_fetch_statistics_dispatches_by_mode(
        self, hass: HomeAssistant, mock_power_service, mock_config_entry
    ):
        """_fetch_statistics routes to the hourly or daily path based on the flag."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), mock_config_entry)

        with (
            patch.object(
                coordinator, "_fetch_interval_statistics", new=AsyncMock()
            ) as mock_hourly,
            patch.object(
                coordinator, "_fetch_daily_statistics", new=AsyncMock()
            ) as mock_daily,
        ):
            coordinator.record_hourly = False
            await coordinator._fetch_statistics(mock_power_service, "energy")
            mock_daily.assert_awaited_once_with(mock_power_service, "energy")
            mock_hourly.assert_not_awaited()

            coordinator.record_hourly = True
            await coordinator._fetch_statistics(mock_power_service, "energy")
            mock_hourly.assert_awaited_once_with(mock_power_service, "energy")

    async def test_daily_mode_never_calls_interval_endpoint(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """With record_hourly off, only the daily rollup endpoint is used."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(
            return_value=[
                UsageReading(
                    date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
                    consumption=20.0,
                    unit="KWH",
                )
            ]
        )
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch("custom_components.mytpu.get_last_statistics", return_value={}),
            patch("custom_components.mytpu.async_add_external_statistics"),
        ):
            result = await coordinator._fetch_statistics(mock_power_service, "energy")

        mock_client.get_usage.assert_awaited_once()
        mock_client.get_daily_usage.assert_not_called()
        assert result is not None
        assert result.consumption == 20.0

    async def test_daily_mode_first_run_looks_back_90_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Daily mode keeps its original 90-day first-run lookback."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with patch("custom_components.mytpu.get_last_statistics", return_value={}):
            result = await coordinator._fetch_daily_statistics(
                mock_power_service, "energy"
            )

        assert result is None
        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert 89 <= (datetime.now(UTC) - from_date).days <= 90

    async def test_daily_mode_resumes_day_after_last_stat(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Daily mode requests data starting the day after the last statistic."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        # Local midnight Jan 15 PST = 08:00 UTC (new format, no migration)
        last_ts = datetime(2026, 1, 15, 8, 0, tzinfo=UTC).timestamp()

        with patch(
            "custom_components.mytpu.get_last_statistics",
            return_value={statistic_id: [{"sum": 100.0, "start": last_ts}]},
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert from_date == datetime(2026, 1, 16, 0, 0, tzinfo=UTC)

    async def test_daily_mode_runs_utc_migration(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Daily mode still migrates old UTC-midnight statistics."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        old_ts = datetime(2025, 1, 14, 0, 0, tzinfo=UTC).timestamp()

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: [{"sum": 100.0, "start": old_ts}]},
            ),
            patch.object(
                coordinator,
                "_migrate_statistics",
                new=AsyncMock(
                    return_value=(
                        100.0,
                        datetime(2025, 1, 14, 8, 0, tzinfo=UTC).timestamp(),
                    )
                ),
            ) as mock_migrate,
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        mock_migrate.assert_awaited_once()
        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert from_date == datetime(2025, 1, 15, 0, 0, tzinfo=UTC)

    async def test_import_daily_statistics_adds_day_baseline(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """First daily import adds a zero baseline one day before the first reading."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        readings = [
            UsageReading(
                date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
                consumption=25.5,
                unit="kWh",
            ),
            UsageReading(
                date=datetime(2026, 1, 2, 8, 0, tzinfo=UTC),
                consumption=28.3,
                unit="kWh",
            ),
        ]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_daily_statistics(
                mock_power_service, readings, "energy"
            )

        statistics = mock_add.call_args.args[2]
        assert len(statistics) == 3
        assert statistics[0]["start"] == datetime(2025, 12, 31, 8, 0, tzinfo=UTC)
        assert statistics[0]["sum"] == 0.0
        assert statistics[1]["state"] == 25.5
        assert statistics[2]["sum"] == pytest.approx(53.8)

    async def test_import_daily_statistics_skips_recorded_days(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Daily readings at or before last_stat_time are not re-imported."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        readings = [
            UsageReading(
                date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
                consumption=25.5,
                unit="kWh",
            ),
            UsageReading(
                date=datetime(2026, 1, 2, 8, 0, tzinfo=UTC),
                consumption=28.3,
                unit="kWh",
            ),
        ]
        last_ts = datetime(2026, 1, 2, 8, 0, tzinfo=UTC).timestamp()

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_daily_statistics(
                mock_power_service,
                readings,
                "energy",
                cumulative_sum=100.0,
                last_stat_time=last_ts,
            )

        mock_add.assert_not_called()

    # -----------------------------------------------------------------------
    # _import_statistics
    # -----------------------------------------------------------------------

    async def test_import_statistics_new_data(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """First import aggregates readings into hourly buckets with a baseline."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        # Two readings in the 08:00 hour and one in the 09:00 hour
        readings = [
            _interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 10.0),
            _interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC), 15.0),
            _interval_reading(datetime(2026, 1, 1, 9, 15, tzinfo=UTC), 20.0),
        ]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, readings, "energy", write_baseline=True
            )

            mock_add.assert_called_once()
            args = mock_add.call_args.args
            metadata = args[1]
            statistics = args[2]

            assert metadata["statistic_id"] == f"{DOMAIN}:p_mock_power_meter_energy"
            assert metadata["has_sum"] is True
            assert "TPU Energy" in metadata["name"]
            # baseline (07:00) + 08:00 bucket + 09:00 bucket
            assert len(statistics) == 3
            assert statistics[0]["sum"] == 0.0  # baseline at 07:00
            assert statistics[0]["start"] == datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
            assert statistics[1]["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
            assert statistics[1]["state"] == 25.0  # 10.0 + 15.0 aggregated
            assert statistics[1]["sum"] == 25.0
            assert statistics[2]["start"] == datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
            assert statistics[2]["state"] == 20.0
            assert statistics[2]["sum"] == 45.0  # 25.0 + 20.0

    async def test_import_statistics_buckets_by_interval_start(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Readings are labelled with the interval END, so :00 closes the hour.

        The four readings 08:15, 08:30, 08:45 and 09:00 cover 08:00-09:00 and
        must land in one bucket; 09:15 starts the next hour.
        """
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        readings = [
            _interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 1.0),
            _interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC), 2.0),
            _interval_reading(datetime(2026, 1, 1, 8, 45, tzinfo=UTC), 3.0),
            _interval_reading(datetime(2026, 1, 1, 9, 0, tzinfo=UTC), 4.0),
            _interval_reading(datetime(2026, 1, 1, 9, 15, tzinfo=UTC), 5.0),
        ]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, readings, "energy", write_baseline=True
            )

        statistics = mock_add.call_args.args[2]
        # baseline (07:00) + 08:00 bucket + 09:00 bucket
        assert len(statistics) == 3
        assert statistics[1]["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
        assert statistics[1]["state"] == 10.0  # 1 + 2 + 3 + 4
        assert statistics[2]["start"] == datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
        assert statistics[2]["state"] == 5.0

    async def test_import_statistics_midnight_reading_belongs_to_previous_day(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """The next day's 00:00 reading closes the previous day's last hour."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        # 2026-01-02 08:00 UTC is local midnight (PST); the previous local hour
        # is 07:00 UTC.
        readings = [
            _interval_reading(datetime(2026, 1, 2, 7, 45, tzinfo=UTC), 1.0),
            _interval_reading(datetime(2026, 1, 2, 8, 0, tzinfo=UTC), 2.0),
        ]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, readings, "energy", cumulative_sum=10.0
            )

        statistics = mock_add.call_args.args[2]
        assert len(statistics) == 1
        assert statistics[0]["start"] == datetime(2026, 1, 2, 7, 0, tzinfo=UTC)
        assert statistics[0]["state"] == 3.0
        assert statistics[0]["sum"] == 13.0

    async def test_import_statistics_uses_reported_interval_length(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A 60-minute interval reading at 09:00 covers 08:00-09:00."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        reading = UsageReading(
            date=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
            consumption=2.0,
            unit="KWH",
            interval_type="60",
        )

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, [reading], "energy", cumulative_sum=1.0
            )

        statistics = mock_add.call_args.args[2]
        assert statistics[0]["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)

    async def test_import_statistics_defaults_to_15_minute_interval(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """A missing or non-numeric interval type falls back to 15 minutes."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        readings = [
            UsageReading(
                date=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
                consumption=1.0,
                unit="KWH",
                interval_type=None,
            ),
            UsageReading(
                date=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
                consumption=1.0,
                unit="KWH",
                interval_type="D",
            ),
        ]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, readings, "energy", cumulative_sum=1.0
            )

        statistics = mock_add.call_args.args[2]
        assert [s["start"] for s in statistics] == [
            datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
            datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        ]

    async def test_import_statistics_with_previous_data(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Continuing import accumulates sum from previous total."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        # last_stat_time is 08:00 (top-of-hour, as stored by the recorder).
        # Reading at 09:15 belongs to the 09:00 bucket, which is after last_stat_time.
        readings = [
            _interval_reading(datetime(2026, 1, 1, 9, 15, tzinfo=UTC), 30.0),
        ]
        last_stat_time = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service,
                readings,
                "energy",
                cumulative_sum=100.0,
                last_stat_time=last_stat_time,
            )

            args = mock_add.call_args.args
            statistics = args[2]
            assert len(statistics) == 1
            assert statistics[0]["start"] == datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
            assert statistics[0]["state"] == 30.0
            assert statistics[0]["sum"] == 130.0

    async def test_import_statistics_skip_duplicates(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Hour buckets at or before last_stat_time are silently skipped."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        # Both readings fall in the 08:00 bucket.
        # last_stat_time is 08:00 — that bucket is already recorded.
        readings = [
            _interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 25.5),
            _interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC), 28.3),
        ]
        last_stat_time = datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp()

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service,
                readings,
                "energy",
                cumulative_sum=100.0,
                last_stat_time=last_stat_time,
            )
            mock_add.assert_not_called()

    async def test_import_statistics_water_metadata(
        self, hass: HomeAssistant, mock_water_service, make_config_entry
    ):
        """Water import uses volume metadata."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        readings = [_interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 1.5)]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(mock_water_service, readings, "water")

            args = mock_add.call_args.args
            metadata = args[1]
            assert metadata["statistic_id"] == f"{DOMAIN}:w_mock_water_meter_water"
            assert "TPU Water" in metadata["name"]
            assert metadata["unit_class"] == "volume"

    async def test_import_statistics_empty_readings(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Empty reading list returns immediately without touching the recorder."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        # Should not raise
        await coordinator._import_statistics(mock_power_service, [], "energy")

    async def test_import_statistics_zero_sum_baseline_offset(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Baseline entry is placed 1 hour before the first bucket's hour start."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        # Reading at 08:15 → first bucket is 08:00 → baseline at 07:00
        first_time = datetime(2026, 1, 1, 8, 15, tzinfo=UTC)
        readings = [_interval_reading(first_time, 25.5)]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(
                mock_power_service, readings, "energy", write_baseline=True
            )

            args = mock_add.call_args.args
            statistics = args[2]
            assert statistics[0]["start"] == datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
            assert statistics[0]["sum"] == 0.0
            assert statistics[1]["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)

    async def test_import_statistics_meter_id_sanitization(
        self, hass: HomeAssistant, make_config_entry
    ):
        """Meter IDs with hyphens are lowercased and hyphens replaced with underscores."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())

        service = Service(
            service_id="123",
            service_number="SVC",
            meter_number="MTR-123-ABC",
            display_meter_number="MTR-123-ABC",
            service_type=ServiceType.POWER,
        )

        readings = [_interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 10.0)]

        with patch("custom_components.mytpu.async_add_external_statistics") as mock_add:
            await coordinator._import_statistics(service, readings, "energy")

            args = mock_add.call_args.args
            metadata = args[1]
            assert metadata["statistic_id"] == f"{DOMAIN}:p_mtr_123_abc_energy"

    # -----------------------------------------------------------------------
    # Token save
    # -----------------------------------------------------------------------

    async def test_save_token_data(self, hass: HomeAssistant, mock_config_entry):
        """Changed token data is saved to the config entry."""
        import time

        mock_client = AsyncMock()
        token_data = {
            "access_token": "new_access",
            "refresh_token": "new_refresh",
            "expires_at": time.time() + 3600,
            "customer_id": "CUST123",
        }
        mock_client.get_token_data = MagicMock(return_value=token_data)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, mock_config_entry)

        with patch.object(
            hass.config_entries, "async_update_entry", new=MagicMock()
        ) as mock_update:
            await coordinator._save_token_data()

            mock_update.assert_called_once()
            call_args = mock_update.call_args
            assert call_args.args[0] == mock_config_entry
            assert CONF_TOKEN_DATA in call_args.kwargs["data"]
            assert call_args.kwargs["data"][CONF_TOKEN_DATA] == token_data

    async def test_save_token_data_no_change(
        self, hass: HomeAssistant, mock_token_data
    ):
        """Unchanged token data is not re-saved."""
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        config_entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            data={CONF_USERNAME: "user", CONF_TOKEN_DATA: mock_token_data},
            unique_id="test_no_change",
            title="Test",
        )

        mock_client = AsyncMock()
        mock_client.get_token_data = MagicMock(return_value=mock_token_data)

        coordinator = TPUDataUpdateCoordinator(hass, mock_client, config_entry)

        with patch.object(
            hass.config_entries, "async_update_entry", new=MagicMock()
        ) as mock_update:
            await coordinator._save_token_data()
            mock_update.assert_not_called()

    # -----------------------------------------------------------------------
    # _needs_utc_migration (utility helper, still present for existing installs)
    # -----------------------------------------------------------------------

    def test_needs_utc_migration_none(self):
        """No existing statistics never triggers migration."""
        assert TPUDataUpdateCoordinator._needs_utc_migration(None) is False

    def test_needs_utc_migration_old_format(self):
        """UTC-midnight stat with non-UTC timezone triggers migration."""
        midnight_utc = datetime(2025, 1, 15, 0, 0, tzinfo=UTC).timestamp()
        assert TPUDataUpdateCoordinator._needs_utc_migration(midnight_utc) is True

    def test_needs_utc_migration_new_format(self):
        """Local-midnight-in-UTC stat does not trigger migration."""
        # 08:00 UTC = midnight PST
        local_midnight_utc = datetime(2025, 1, 15, 8, 0, tzinfo=UTC).timestamp()
        assert (
            TPUDataUpdateCoordinator._needs_utc_migration(local_midnight_utc) is False
        )

    def test_needs_utc_migration_utc_timezone(self, utc_timezone):
        """UTC-midnight stat with UTC timezone does not trigger migration."""
        midnight_utc = datetime(2025, 1, 15, 0, 0, tzinfo=UTC).timestamp()
        assert TPUDataUpdateCoordinator._needs_utc_migration(midnight_utc) is False

    def test_needs_utc_migration_previous_also_midnight(self):
        """Two consecutive UTC-midnight records are old-format daily data."""
        last = datetime(2025, 1, 15, 0, 0, tzinfo=UTC).timestamp()
        previous = datetime(2025, 1, 14, 0, 0, tzinfo=UTC).timestamp()
        assert TPUDataUpdateCoordinator._needs_utc_migration(last, previous) is True

    def test_needs_utc_migration_hourly_record_at_midnight_utc(self):
        """An hourly record at 00:00 UTC (previous is 23:00) is not old-format."""
        last = datetime(2025, 1, 15, 0, 0, tzinfo=UTC).timestamp()
        previous = datetime(2025, 1, 14, 23, 0, tzinfo=UTC).timestamp()
        assert TPUDataUpdateCoordinator._needs_utc_migration(last, previous) is False

    async def test_daily_mode_does_not_migrate_hourly_records(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Switching hourly -> daily must not re-timestamp hourly statistics."""
        mock_client = AsyncMock()
        mock_client.get_usage = AsyncMock(return_value=[])
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        records = [
            {"start": datetime(2026, 1, 15, 0, 0, tzinfo=UTC).timestamp(), "sum": 60.0},
            {
                "start": datetime(2026, 1, 14, 23, 0, tzinfo=UTC).timestamp(),
                "sum": 50.0,
            },
        ]

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: records},
            ),
            patch.object(
                coordinator, "_migrate_statistics", new=AsyncMock()
            ) as mock_migrate,
        ):
            await coordinator._fetch_daily_statistics(mock_power_service, "energy")

        mock_migrate.assert_not_awaited()
        # The last hourly day (Jan 14 local) is part-recorded, so it is the one
        # whose daily total is looked up, not the day after it.
        from_date = mock_client.get_usage.call_args.kwargs["from_date"]
        assert from_date == datetime(2026, 1, 14, 8, 0, tzinfo=UTC)

    async def test_fetch_interval_switch_from_daily_overwrites_last_daily_record(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """Daily -> hourly: the last daily row is replaced by hourly rows.

        The Jan 2 daily row holds the whole day (sum 130 = 100 + 30). The sum is
        rebuilt from the Jan 1 row, and Jan 2's hours overwrite the daily row, so
        the day is counted once.
        """
        mock_client = AsyncMock()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        # Newest first, as the recorder returns them.
        records = [
            {"start": datetime(2026, 1, 2, 8, 0, tzinfo=UTC).timestamp(), "sum": 130.0},
            {"start": datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp(), "sum": 100.0},
        ]
        mock_client.get_daily_usage = AsyncMock(
            return_value=[
                _interval_reading(datetime(2026, 1, 2, 8, 15, tzinfo=UTC), 1.0),
                _interval_reading(datetime(2026, 1, 2, 8, 30, tzinfo=UTC), 2.0),
                _interval_reading(datetime(2026, 1, 2, 9, 15, tzinfo=UTC), 3.0),
            ]
        )
        fake_now = datetime(2026, 1, 2, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: records},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            result = await coordinator._fetch_interval_statistics(
                mock_power_service, "energy"
            )

        # Jan 1 is already fully recorded and must not be re-fetched.
        assert mock_client.get_daily_usage.call_count == 1
        assert mock_client.get_daily_usage.call_args.args[1].day == 2

        statistics = mock_add.call_args.args[2]
        assert len(statistics) == 2  # no baseline: running sum is not zero
        # The 00:00 local row (08:00 UTC) now holds the hourly value, not the day.
        assert statistics[0]["start"] == datetime(2026, 1, 2, 8, 0, tzinfo=UTC)
        assert statistics[0]["state"] == 3.0
        assert statistics[0]["sum"] == 103.0
        assert statistics[1]["start"] == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        assert statistics[1]["sum"] == 106.0
        assert result is not None
        assert result.date == datetime(2026, 1, 2, 9, 15, tzinfo=UTC)

    async def test_fetch_interval_completes_partial_last_hour(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """An hour recorded from partial data is overwritten once complete."""
        mock_client = AsyncMock()
        statistic_id = f"{DOMAIN}:p_mock_power_meter_energy"
        records = [
            {"start": datetime(2026, 1, 1, 8, 0, tzinfo=UTC).timestamp(), "sum": 60.0},
            {"start": datetime(2026, 1, 1, 7, 0, tzinfo=UTC).timestamp(), "sum": 50.0},
        ]
        # The 08:00 hour was first recorded with one reading (state 10); the
        # API now returns all three.
        mock_client.get_daily_usage = AsyncMock(
            return_value=[
                _interval_reading(datetime(2026, 1, 1, 8, 15, tzinfo=UTC), 5.0),
                _interval_reading(datetime(2026, 1, 1, 8, 30, tzinfo=UTC), 5.0),
                _interval_reading(datetime(2026, 1, 1, 8, 45, tzinfo=UTC), 5.0),
            ]
        )
        fake_now = datetime(2026, 1, 1, 12, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        coordinator = TPUDataUpdateCoordinator(hass, mock_client, make_config_entry())

        with (
            patch(
                "custom_components.mytpu.get_last_statistics",
                return_value={statistic_id: records},
            ),
            patch("custom_components.mytpu.datetime") as mock_dt,
            patch("custom_components.mytpu.async_add_external_statistics") as mock_add,
        ):
            mock_dt.now.return_value = fake_now
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

            await coordinator._fetch_interval_statistics(mock_power_service, "energy")

        statistics = mock_add.call_args.args[2]
        assert len(statistics) == 1
        assert statistics[0]["start"] == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
        assert statistics[0]["state"] == 15.0
        assert statistics[0]["sum"] == 65.0  # 50 (previous row) + 15

    async def test_migrate_statistics_empty(
        self, hass: HomeAssistant, mock_power_service, make_config_entry
    ):
        """_migrate_statistics returns zeros when no existing data is found."""
        coordinator = TPUDataUpdateCoordinator(hass, AsyncMock(), make_config_entry())
        with patch("custom_components.mytpu.statistics_during_period", return_value={}):
            result_sum, result_time = await coordinator._migrate_statistics(
                f"{DOMAIN}:p_mock_power_meter_energy", mock_power_service, "energy"
            )
        assert result_sum == 0.0
        assert result_time is None
