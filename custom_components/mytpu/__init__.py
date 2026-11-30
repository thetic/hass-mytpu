"""Tacoma Public Utilities integration for Home Assistant."""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
    UnitOfEnergy,
    UnitOfVolume,
)
from homeassistant.core import CALLBACK_TYPE
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .auth import AuthError, MyTPUAuth, RequestBlockedError, ServerError
from .client import MyTPUClient, MyTPUError
from .const import (
    CONF_POWER_SERVICE,
    CONF_RECORD_HOURLY,
    CONF_TOKEN_DATA,
    CONF_UPDATE_INTERVAL_HOURS,
    CONF_WATER_SERVICE,
    CONF_WATER_UNIT,
    DEFAULT_RECORD_HOURLY,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DEFAULT_WATER_UNIT,
    DOMAIN,
)
from .models import Service, ServiceType

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


DEFAULT_INTERVAL_MINUTES = 15

# Each day of interval data is one HTTP request (several seconds each), so a
# long backlog is imported in chunks of this many days per refresh. Setup then
# only waits for the first chunk, and each chunk's statistics are written
# before the next one is fetched.
MAX_BACKFILL_DAYS_PER_REFRESH = 5
# Pause between catch-up refreshes while a backlog remains.
BACKFILL_CATCH_UP_DELAY_SECONDS = 30
# Longer pause before retrying after a failed refresh, so a struggling server
# is not hammered while the backlog is still being worked through.
BACKFILL_RETRY_DELAY_SECONDS = 60
# When Record Hourly is on, daily statistics from this many days back are
# converted to hourly ones (a few days per refresh, newest first).
HISTORY_CONVERT_DAYS = 90
# A day's daily statistic is only replaced by hourly ones when its 15-minute
# readings add up to it, so the running sum after that day does not move.
HISTORY_CONVERT_REL_TOL = 1e-3
HISTORY_CONVERT_ABS_TOL = 0.0015
# A day whose interval data can't be fetched is left daily after this many
# failed attempts, so one bad day doesn't hold up the rest.
HISTORY_CONVERT_MAX_FAILURES = 2
# MyTPU's CDN blocks clients that send too many requests. After a block, stop
# for this long, doubling on each further block up to the maximum.
BLOCKED_BACKOFF_SECONDS = 300
BLOCKED_BACKOFF_MAX_SECONDS = 3600


def _interval_minutes(reading: Any) -> int:
    """Return the length in minutes of the interval a reading covers.

    Taken from the API's ``intervalType`` (e.g. ``"15"``); falls back to 15
    minutes when it is missing or not numeric.
    """
    try:
        minutes = int(reading.interval_type)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES
    return minutes if minutes > 0 else DEFAULT_INTERVAL_MINUTES


def _service_from_config(config_json: str) -> Service:
    """Reconstruct a Service object from stored JSON config."""
    data = json.loads(config_json)
    return Service(
        service_id=data["service_id"],
        service_number=data["service_number"],
        meter_number=data["meter_number"],
        display_meter_number=data["display_meter_number"],
        service_type=ServiceType(data["service_type"]),
        latitude=data.get("latitude"),
        longitude=data.get("longitude"),
        contract_number=data.get("contract_number"),
        totalizer=data.get("totalizer", False),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tacoma Public Utilities from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    auth = MyTPUAuth(entry.data.get(CONF_TOKEN_DATA))
    client = MyTPUClient(auth)

    coordinator = TPUDataUpdateCoordinator(hass, client, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await client.close()
        raise

    hass.data[DOMAIN][entry.entry_id] = {"coordinator": coordinator}

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # No update listener: the options flow reloads the entry itself
    # (OptionsFlowWithReload), so saving refreshed tokens to the entry does not
    # trigger a reload.
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        entry_data = hass.data[DOMAIN].pop(entry.entry_id)
        await entry_data["coordinator"].client.close()

    return unload_ok


class TPUDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching TPU data."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: MyTPUClient,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        update_interval_hours = config_entry.options.get(
            CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=update_interval_hours),
        )
        self.client = client
        self.config_entry = config_entry
        # Changing options reloads the entry (TPUOptionsFlow), so this is read
        # once per coordinator lifetime.
        self.record_hourly: bool = config_entry.options.get(
            CONF_RECORD_HOURLY, DEFAULT_RECORD_HOURLY
        )

        # The unit water statistics are recorded in (MyTPU reports CCF).
        self.water_unit: str = config_entry.options.get(
            CONF_WATER_UNIT, DEFAULT_WATER_UNIT
        )
        # Statistics whose stored unit has been checked against water_unit.
        self._unit_checked: set[str] = set()

        # Shared by every coordinator an entry gets (a failed setup is retried
        # with a new one), so a retry does not walk straight into the block.
        self._blocked: dict[str, float] = hass.data.setdefault(
            f"{DOMAIN}_blocked", {}
        ).setdefault(config_entry.entry_id, {"until": 0.0, "count": 0})

        # Interval-mode backlog state. ``_resume_from`` records the first day
        # still to fetch for a statistic once a chunk has been imported, so an
        # empty chunk is not fetched again forever; it is in-memory only and a
        # restart simply rescans from the newest recorded statistic.
        self._resume_from: dict[str, date] = {}
        self._backlog: set[str] = set()
        # Daily-to-hourly history conversion: statistics still to convert,
        # ones fully handled, and days whose readings did not match the stored
        # daily total (left as daily). In memory only; a restart re-checks.
        self._convert_pending: set[str] = set()
        self._convert_done: set[str] = set()
        self._convert_skip: dict[str, set[date]] = {}
        self._convert_failures: dict[tuple[str, date], int] = {}
        # Statistics whose last conversion pass hit an error: the catch-up
        # refresh waits longer before trying again.
        self._convert_retry: set[str] = set()
        # Hourly -> daily: the result of finishing a part-recorded hourly day,
        # keyed by the last statistic it was worked out from.
        self._collapsed: dict[str, tuple[float, tuple[float, float]]] = {}
        self._cancel_catch_up: CALLBACK_TYPE | None = None

        # Parse service configs from JSON
        self.power_service: Service | None = None
        self.water_service: Service | None = None
        if config_entry.data.get(CONF_POWER_SERVICE):
            self.power_service = _service_from_config(
                config_entry.data[CONF_POWER_SERVICE]
            )
        if config_entry.data.get(CONF_WATER_SERVICE):
            self.water_service = _service_from_config(
                config_entry.data[CONF_WATER_SERVICE]
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data, re-logging in automatically if token refresh fails."""
        if (wait := self._blocked["until"] - time.monotonic()) > 0:
            self._schedule_catch_up(wait)
            raise UpdateFailed(
                f"MyTPU is blocking requests; waiting {wait / 60:.0f} more minutes",
                retry_after=wait,
            )
        try:
            try:
                data = await self._do_fetch()
            except ServerError as err:
                await self._relogin_or_raise(err)
                # Re-login succeeded — retry once with the fresh token
                try:
                    data = await self._do_fetch()
                except ServerError as retry_err:
                    raise UpdateFailed(
                        f"MyTPU server error after re-login: {retry_err}"
                    ) from retry_err
        except RequestBlockedError as err:
            delay = self._note_blocked(err)
            self._schedule_catch_up(delay)
            raise UpdateFailed(
                f"{err}; backing off for {delay / 60:.0f} minutes", retry_after=delay
            ) from err
        except UpdateFailed:
            # A failed chunk (for example one slow day timing out) must not
            # leave the backlog waiting for the next regular poll.
            self._schedule_catch_up(BACKFILL_RETRY_DELAY_SECONDS)
            raise
        self._blocked["count"] = 0
        self._schedule_catch_up()
        return data

    def _note_blocked(self, err: RequestBlockedError) -> float:
        """Record a block and return how many seconds to stay away."""
        self._blocked["count"] += 1
        delay = min(
            BLOCKED_BACKOFF_SECONDS * 2 ** (self._blocked["count"] - 1),
            BLOCKED_BACKOFF_MAX_SECONDS,
        )
        if err.retry_after:
            delay = max(delay, min(err.retry_after, BLOCKED_BACKOFF_MAX_SECONDS))
        self._blocked["until"] = time.monotonic() + delay
        _LOGGER.warning(
            "MyTPU blocked a request (%s); making no requests for %.0f minutes",
            err,
            delay / 60,
        )
        return delay

    def _schedule_catch_up(self, delay: float | None = None) -> None:
        """Refresh again soon while an interval backlog remains."""
        if not (self._backlog or self._convert_pending):
            return
        if self._cancel_catch_up is not None:
            return
        if delay is None:
            delay = (
                BACKFILL_RETRY_DELAY_SECONDS
                if self._convert_retry
                else BACKFILL_CATCH_UP_DELAY_SECONDS
            )

        async def _catch_up(_now: datetime) -> None:
            self._cancel_catch_up = None
            await self.async_request_refresh()

        self._cancel_catch_up = async_call_later(self.hass, delay, _catch_up)

    @property
    def diagnostics_state(self) -> dict[str, Any]:
        """Return state for the diagnostics download (no credentials)."""
        return {
            "record_hourly": self.record_hourly,
            "water_unit": self.water_unit,
            "last_update_success": self.last_update_success,
            "backlog": sorted(self._backlog),
            "convert_pending": sorted(self._convert_pending),
            "blocked_count": self._blocked["count"],
        }

    async def async_shutdown(self) -> None:
        """Cancel any pending catch-up refresh."""
        if self._cancel_catch_up is not None:
            self._cancel_catch_up()
            self._cancel_catch_up = None
        await super().async_shutdown()

    async def _do_fetch(self) -> dict[str, Any]:
        """Fetch data from TPU. Raises ServerError on token refresh failure."""
        try:
            # Ensure we have account context
            await self.client.get_account_info()

            # Save updated token data to config entry if changed
            await self._save_token_data()

            # Start from the previous refresh's data so a service that has
            # nothing new to import this cycle keeps showing its last known
            # value instead of going unknown.
            data: dict[str, Any] = dict(self.data) if self.data else {}

            if self.power_service:
                latest = await self._fetch_statistics(self.power_service, "energy")
                if latest:
                    data["power"] = {
                        "consumption": latest.consumption,
                        "date": latest.date,
                        "unit": latest.unit,
                    }

            if self.water_service:
                latest = await self._fetch_statistics(self.water_service, "water")
                if latest:
                    data["water"] = {
                        "consumption": latest.consumption,
                        "date": latest.date,
                        "unit": latest.unit,
                    }

            # Save token data again in case it was refreshed during usage fetching
            await self._save_token_data()

            return data

        except AuthError as err:
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except (ServerError, RequestBlockedError):
            raise  # handled in _async_update_data
        except MyTPUError as err:
            raise UpdateFailed(f"API request failed: {err}") from err
        except TimeoutError as err:
            raise UpdateFailed("Request to MyTPU timed out") from err
        except Exception as err:
            _LOGGER.exception("Unexpected error communicating with TPU")
            raise UpdateFailed(
                f"Unexpected error communicating with TPU: {err}"
            ) from err

    async def _fetch_statistics(self, service: Service, stat_type: str) -> Any | None:
        """Fetch and import statistics using the configured recording mode."""
        await self._ensure_statistics_unit(service, stat_type)
        if self.record_hourly:
            latest = await self._fetch_interval_statistics(service, stat_type)
            await self._convert_daily_history(service, stat_type)
            return latest
        return await self._fetch_daily_statistics(service, stat_type)

    async def _read_statistics(
        self, statistic_id: str, start: datetime | None = None
    ) -> list[Any]:
        """Return recorded statistic rows (oldest first) with state and sum.

        All of them, or those from ``start`` on.
        """
        stats = await self.hass.async_add_executor_job(
            statistics_during_period,
            self.hass,
            start or datetime(1970, 1, 1, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return sorted(stats.get(statistic_id, []), key=lambda s: s["start"])

    async def _get_last_records(self, statistic_id: str, count: int = 2) -> list[Any]:
        """Return the last ``count`` recorded statistics, oldest first.

        Each item is a recorder ``StatisticsRow`` (a dict with ``start`` and
        ``sum`` keys).
        """
        stats = await self.hass.async_add_executor_job(
            get_last_statistics, self.hass, count, statistic_id, True, {"sum"}
        )
        return sorted(stats.get(statistic_id, []), key=lambda s: s["start"])

    async def _fetch_daily_statistics(
        self, service: Service, stat_type: str
    ) -> Any | None:
        """Fetch and import one statistic per day (the non-hourly mode).

        Resumes from the day after the last recorded statistic, or looks back
        90 days when nothing has been recorded yet. Returns the latest daily
        UsageReading fetched, or None if the API returned nothing.
        """
        statistic_id = self._statistic_id(service, stat_type)

        records = await self._get_last_records(statistic_id)
        last_stat_time: float | None = None
        previous_stat_time: float | None = None
        last_sum = 0.0
        if records:
            last_stat_time = records[-1].get("start")
            last_sum = float(records[-1].get("sum") or 0.0)
            if len(records) > 1:
                previous_stat_time = records[-2].get("start")

        if last_stat_time and self._is_hourly_tail(last_stat_time, previous_stat_time):
            # Recorded in hourly mode: finish its last day as a daily statistic.
            # Finishing the day is done once; until the next day is published
            # the newest rows are still those of that day.
            memo = self._collapsed.get(statistic_id)
            if memo is not None and memo[0] == last_stat_time:
                collapsed = memo[1]
            else:
                collapsed = await self._collapse_hourly_tail(
                    service, stat_type, statistic_id, last_stat_time, last_sum
                )
                if collapsed is None:
                    return None
                self._collapsed[statistic_id] = (last_stat_time, collapsed)
            last_sum, last_stat_time = collapsed
        elif self._needs_utc_migration(last_stat_time, previous_stat_time):
            _LOGGER.info("Migrating %s statistics to local-time timestamps", stat_type)
            last_sum, last_stat_time = await self._migrate_statistics(
                statistic_id, service, stat_type
            )

        if last_stat_time:
            # Resume on the local day after the last statistic. Hourly
            # statistics can end late in the day, so this is not simply the
            # next UTC day.
            last_day = datetime.fromtimestamp(
                last_stat_time, tz=dt_util.DEFAULT_TIME_ZONE
            ).date() + timedelta(days=1)
            from_date = datetime(
                last_day.year, last_day.month, last_day.day, tzinfo=UTC
            )
        else:
            from_date = datetime.now(UTC) - timedelta(days=90)

        readings = await self.client.get_usage(service, from_date=from_date)
        if not readings:
            return None

        await self._import_daily_statistics(
            service,
            readings,
            stat_type,
            cumulative_sum=last_sum,
            last_stat_time=last_stat_time,
        )
        return readings[-1]

    async def _fetch_interval_statistics(
        self, service: Service, stat_type: str
    ) -> Any | None:
        """Fetch and import 15-minute interval statistics for a service.

        On the first run (no stored statistics) this uses the daily rollup
        endpoint to discover the earliest available date, then fetches
        15-minute intervals day-by-day from that date through today.

        On subsequent runs it resumes from the day of the newest recorded
        statistic, fetching each day through today. The newest record is
        deliberately re-imported (overwritten) rather than skipped: the running
        sum is rebuilt from the record before it. That does two things:

        * The newest hour may have been written from a partial hour of
          readings; re-importing completes it.
        * If the newest record is a daily total written in daily mode, it is
          replaced by its hourly value and the rest of that day's hours follow,
          so the day is not counted twice after switching to hourly mode.

        At most MAX_BACKFILL_DAYS_PER_REFRESH days are fetched and imported per
        call. While days remain, a catch-up refresh is scheduled and the next
        call continues from the day after the last one covered, so a long
        backlog is imported in steps and never blocks setup.

        With only one record there is nothing earlier to rebuild the sum from,
        so that record is re-imported too, with the running sum restarted at
        zero.

        Returns the most recent UsageReading imported, or None if nothing new
        was imported. If a day cannot be fetched, the days before it are
        imported and the MyTPUError is then re-raised.
        """
        statistic_id = self._statistic_id(service, stat_type)

        # Look up the last two recorded statistics (oldest first).
        records = await self._get_last_records(statistic_id)
        # Used to choose which day to resume from.
        newest_stat_time: float | None = None
        # Used as the "already recorded" cutoff and the running sum.
        last_stat_time: float | None = None
        cumulative_sum = 0.0
        # Only true when there is no existing data at all — controls whether
        # _import_statistics writes a zero-sum baseline row.
        write_baseline = not records
        if records:
            newest_stat_time = records[-1].get("start")
            if len(records) > 1:
                # Rewind one record so the newest one is overwritten.
                last_stat_time = records[-2].get("start")
                cumulative_sum = float(records[-2].get("sum") or 0.0)
            else:
                # Only one record: there is nothing earlier to rebuild the sum
                # from, so start the running sum at zero and re-import that
                # record's hour along with everything after it. This is not a
                # first import, so no baseline row is written.
                last_stat_time = None
                cumulative_sum = 0.0

        # Determine the first local calendar date we need to fetch.
        today_local: date = datetime.now(dt_util.DEFAULT_TIME_ZONE).date()

        if newest_stat_time is None:
            # First run: use the daily rollup to find the earliest date available.
            start_date = await self._earliest_available_date(service)
            if start_date is None:
                # No data at all yet — nothing to import.
                return None
            _LOGGER.info(
                "First interval import for %s: fetching from %s",
                statistic_id,
                start_date,
            )
        else:
            # Resume from the day of the newest record, not the rewound one:
            # the previous record's own day is already fully recorded.
            # _import_statistics skips anything at or before last_stat_time.
            start_date = datetime.fromtimestamp(
                newest_stat_time, tz=dt_util.DEFAULT_TIME_ZONE
            ).date()

        # A previous chunk already covered everything before ``skip_to``, so
        # continue from there. Nothing is rewound: the newest record is the end
        # of that chunk and its sum is the one to carry on from.
        skip_to = self._resume_from.get(statistic_id)
        if skip_to is not None and skip_to > start_date:
            start_date = skip_to
            if records:
                last_stat_time = newest_stat_time
                cumulative_sum = float(records[-1].get("sum") or 0.0)

        if start_date > today_local:
            # Already up to date; nothing to do.
            self._resume_from.pop(statistic_id, None)
            self._backlog.discard(statistic_id)
            return None

        # Import at most one chunk per refresh so a long backlog neither blocks
        # setup nor holds statistics back until the whole range is fetched.
        end_date = min(
            today_local, start_date + timedelta(days=MAX_BACKFILL_DAYS_PER_REFRESH - 1)
        )

        # Fetch intervals day-by-day from start_date through end_date (inclusive).
        # Stop at the first day that fails. The next refresh resumes from the
        # day of the newest recorded statistic, so importing days after a failed
        # one would move that point past it and leave the failed day missing
        # for good.
        all_readings = []
        fetch_error: MyTPUError | RequestBlockedError | TimeoutError | None = None
        current = start_date
        while current <= end_date:
            day_dt = datetime(
                current.year,
                current.month,
                current.day,
                tzinfo=dt_util.DEFAULT_TIME_ZONE,
            )
            try:
                readings = await self.client.get_daily_usage(service, day_dt)
            except (MyTPUError, RequestBlockedError, TimeoutError) as err:
                _LOGGER.warning(
                    "Could not fetch interval data for %s on %s: %s",
                    statistic_id,
                    current,
                    err,
                )
                fetch_error = err
                break

            all_readings.extend(readings)
            current += timedelta(days=1)

        last_imported = None
        if all_readings:
            # Keep the days fetched before any failure.
            last_imported = await self._import_statistics(
                service,
                all_readings,
                stat_type,
                cumulative_sum=cumulative_sum,
                last_stat_time=last_stat_time,
                write_baseline=write_baseline,
            )

        if fetch_error is not None:
            # Report the failure like any other API error so the refresh is
            # retried, rather than treating the failed day as empty.
            raise fetch_error

        if end_date < today_local:
            remaining = (today_local - end_date).days
            _LOGGER.info(
                "Imported interval statistics for %s through %s; %d more day(s) to go",
                statistic_id,
                end_date,
                remaining,
            )
            self._resume_from[statistic_id] = end_date + timedelta(days=1)
            self._backlog.add(statistic_id)
        else:
            self._resume_from.pop(statistic_id, None)
            self._backlog.discard(statistic_id)

        return last_imported

    @staticmethod
    def _is_hourly_tail(
        last_stat_time: float, previous_stat_time: float | None
    ) -> bool:
        """Return True if the newest statistic was recorded in hourly mode.

        Daily statistics sit at local midnight, a day apart. A newest statistic
        at any other time of day, or one an hour after the one before it, is
        hourly.
        """
        last_local = datetime.fromtimestamp(
            last_stat_time, tz=dt_util.DEFAULT_TIME_ZONE
        )
        if (last_local.hour, last_local.minute) != (0, 0):
            # Hourly, unless this is the old UTC-midnight format.
            last_utc = datetime.fromtimestamp(last_stat_time, tz=UTC)
            return not (
                last_utc.hour == 0
                and last_utc.minute == 0
                and (
                    previous_stat_time is None
                    or datetime.fromtimestamp(previous_stat_time, tz=UTC).hour == 0
                )
            )
        return (
            previous_stat_time is not None
            and last_stat_time - previous_stat_time == 3600
        )

    async def _collapse_hourly_tail(
        self,
        service: Service,
        stat_type: str,
        statistic_id: str,
        last_stat_time: float,
        last_sum: float,
    ) -> tuple[float, float] | None:
        """Turn a part-recorded last hourly day into one daily statistic.

        Daily mode would otherwise resume on the next day and leave the rest of
        that day uncounted. The day's total comes from the daily rollup; it is
        written at local midnight like any daily statistic, and the day's other
        hourly rows are set to zero at the same running sum, so the sum never
        goes backwards.

        Returns (sum, time) to resume from, or None if the day's total is not
        published yet. A day that was fully recorded hourly is left as is.
        """
        tz = dt_util.DEFAULT_TIME_ZONE
        last_local = datetime.fromtimestamp(last_stat_time, tz=tz)
        day = last_local.date()
        if (last_local + timedelta(hours=1)).date() != day:
            return last_sum, last_stat_time

        midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
        readings = await self.client.get_usage(
            service, from_date=midnight.astimezone(UTC)
        )
        total_reading = next(
            (r for r in readings if r.date.astimezone(tz).date() == day), None
        )
        if total_reading is None:
            _LOGGER.debug(
                "Daily total for %s on %s is not published yet; waiting",
                statistic_id,
                day,
            )
            return None

        rows = await self._read_statistics(statistic_id)
        midnight_ts = midnight.timestamp()
        previous_sum = 0.0
        day_starts: list[float] = []
        for row in rows:
            if row["start"] < midnight_ts:
                previous_sum = float(row.get("sum") or 0.0)
            elif datetime.fromtimestamp(row["start"], tz=tz).date() == day:
                day_starts.append(row["start"])

        day_total = self._to_statistics_unit(stat_type, total_reading.consumption)
        new_sum = previous_sum + day_total
        statistics = [
            StatisticData(
                start=dt_util.as_utc(midnight),
                state=day_total,
                sum=new_sum,
            )
        ]
        statistics.extend(
            StatisticData(
                start=datetime.fromtimestamp(start, tz=UTC), state=0.0, sum=new_sum
            )
            for start in sorted(day_starts)
            if start != midnight_ts
        )
        _LOGGER.info(
            "Switching %s from hourly to daily: recorded %s as one daily statistic",
            statistic_id,
            day,
        )
        async_add_external_statistics(
            self.hass,
            self._build_metadata(service, stat_type, statistic_id),
            statistics,
        )
        return new_sum, midnight_ts

    async def _convert_daily_history(self, service: Service, stat_type: str) -> None:
        """Convert earlier daily statistics to hourly, walking back 90 days.

        Switching Record Hourly on leaves the earlier history as one statistic
        per day. This replaces those days with hourly statistics, newest first
        and a few days per refresh, so history does not have to be deleted. A
        day is only converted when its 15-minute readings add up to the stored
        daily total; otherwise (a DST day, say, where MyTPU returns a short
        day) it stays daily, so the running sum after it is unchanged.
        """
        statistic_id = self._statistic_id(service, stat_type)
        if statistic_id in self._convert_done:
            return
        if self.data is None or self._backlog:
            # First refresh, or any statistic still catching up to today:
            # convert afterwards, so the two do not each send requests at the
            # same time (power and water are fetched in the same refresh).
            self._convert_pending.add(statistic_id)
            return

        tz = dt_util.DEFAULT_TIME_ZONE
        today_local = datetime.now(tz).date()
        oldest = today_local - timedelta(days=HISTORY_CONVERT_DAYS)
        skip = self._convert_skip.setdefault(statistic_id, set())

        rows = await self._read_statistics(
            statistic_id, datetime(oldest.year, oldest.month, oldest.day, tzinfo=tz)
        )
        by_day: dict[date, list[Any]] = {}
        previous_sum: dict[float, float] = {}
        running: float | None = None
        for row in rows:
            this_sum = float(row.get("sum") or 0.0)
            # A daily row's sum is the one before it plus its own value, which
            # gives the sum before the first row read.
            previous_sum[row["start"]] = (
                running
                if running is not None
                else this_sum - float(row.get("state") or 0.0)
            )
            running = this_sum
            by_day.setdefault(
                datetime.fromtimestamp(row["start"], tz=tz).date(), []
            ).append(row)

        candidates: list[date] = []
        for day, day_rows in by_day.items():
            if not oldest <= day < today_local or day in skip or len(day_rows) != 1:
                continue
            row = day_rows[0]
            local = datetime.fromtimestamp(row["start"], tz=tz)
            if (local.hour, local.minute) != (0, 0):
                continue
            if not (row.get("state") or row.get("sum")):
                continue  # the zero baseline row written before the first day
            candidates.append(day)
        candidates.sort(reverse=True)

        failed = False
        for day in candidates[:MAX_BACKFILL_DAYS_PER_REFRESH]:
            row = by_day[day][0]
            midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
            try:
                readings = await self.client.get_daily_usage(service, midnight)
            except (MyTPUError, TimeoutError) as err:
                # A timeout is not a MyTPUError, but it has to be counted like
                # one: otherwise a day whose request always hangs fails every
                # refresh on the same day and the conversion never moves on.
                _LOGGER.warning(
                    "Could not fetch interval data to convert %s on %s: %s",
                    statistic_id,
                    day,
                    err,
                )
                failed = True
                attempts = self._convert_failures.get((statistic_id, day), 0) + 1
                self._convert_failures[(statistic_id, day)] = attempts
                if attempts >= HISTORY_CONVERT_MAX_FAILURES:
                    _LOGGER.warning(
                        "Leaving %s on %s as a daily statistic after %d failures",
                        statistic_id,
                        day,
                        attempts,
                    )
                    skip.add(day)
                break
            total = self._to_statistics_unit(
                stat_type, sum(r.consumption for r in readings)
            )
            if not readings or not math.isclose(
                total,
                float(row.get("state") or 0.0),
                rel_tol=HISTORY_CONVERT_REL_TOL,
                abs_tol=HISTORY_CONVERT_ABS_TOL,
            ):
                _LOGGER.info(
                    "Leaving %s on %s as a daily statistic: readings add up to "
                    "%s, not %s",
                    statistic_id,
                    day,
                    total,
                    row.get("state"),
                )
                skip.add(day)
                continue
            await self._import_statistics(
                service,
                readings,
                stat_type,
                cumulative_sum=previous_sum[row["start"]],
                last_stat_time=None,
                # End the day on the sum the daily statistic had, exactly, so
                # nothing after it changes.
                end_sum=float(row.get("sum") or 0.0),
            )
            skip.add(day)  # handled; don't pick it up again this run

        if failed:
            self._convert_retry.add(statistic_id)
        else:
            self._convert_retry.discard(statistic_id)
        remaining = len(candidates) > MAX_BACKFILL_DAYS_PER_REFRESH
        if remaining or failed:
            self._convert_pending.add(statistic_id)
            if remaining:
                _LOGGER.info(
                    "Converted daily history for %s to hourly back to %s; more to go",
                    statistic_id,
                    day,
                )
        else:
            self._convert_pending.discard(statistic_id)
            self._convert_done.add(statistic_id)

    async def _earliest_available_date(self, service: Service) -> date | None:
        """Return the earliest calendar date available for interval import.

        Caps the first-run lookback to 7 days — interval data older than that
        is unlikely to be available from the MyTPU API, and a longer window
        would issue one HTTP request per day in the fetch loop.  Returns None
        if no readings are available. API errors are not swallowed: they reach
        the same handling as every other request.
        """
        from_date = datetime.now(UTC) - timedelta(days=7)
        readings = await self.client.get_usage(service, from_date=from_date)

        if not readings:
            return None

        # readings[0].date is UTC-aware; convert to local calendar date.
        return readings[0].date.astimezone(dt_util.DEFAULT_TIME_ZONE).date()

    @staticmethod
    def _statistic_id(service: Service, stat_type: str) -> str:
        """Return the statistic_id for a service and type."""
        meter_id = f"{service.service_type.value}_{service.meter_number}".replace(
            "-", "_"
        ).lower()
        return f"{DOMAIN}:{meter_id}_{stat_type}"

    async def _relogin_or_raise(self, original_err: Exception) -> None:
        """Re-login using stored credentials, or raise ConfigEntryAuthFailed.

        The client session may be in an unusable state after a server error
        during token refresh, so we close and reopen it before attempting a
        full login with username/password.
        """
        username = self.config_entry.data.get(CONF_USERNAME)
        password = self.config_entry.data.get(CONF_PASSWORD)
        if not username or not password:
            _LOGGER.warning(
                "Token refresh failed and no stored password — requesting reauth"
            )
            raise ConfigEntryAuthFailed(
                "Token expired — please re-authenticate"
            ) from original_err
        _LOGGER.info("Token refresh failed (server error), attempting re-login")
        try:
            # Recycle the HTTP session so we start with a clean connection.
            await self.client.close()
            await self.client.async_login(username, password)
            await self._save_token_data()
            _LOGGER.info("Re-login successful")
        except AuthError as err:
            _LOGGER.error("Re-login failed: %s", err)
            raise ConfigEntryAuthFailed(f"Re-login failed: {err}") from err

    async def _save_token_data(self) -> None:
        """Save updated token data to config entry if changed."""
        token_data = self.client.get_token_data()
        if token_data and token_data != self.config_entry.data.get(CONF_TOKEN_DATA):
            _LOGGER.debug("Token data changed, saving to config entry")
            new_data = {**self.config_entry.data, CONF_TOKEN_DATA: token_data}
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=new_data
            )
            _LOGGER.info("Token data saved successfully")
        else:
            _LOGGER.debug("Token data unchanged, no save needed")

    @staticmethod
    def _needs_utc_migration(
        last_stat_time: float | None, previous_stat_time: float | None = None
    ) -> bool:
        """Return True if the recorded statistics use the old UTC-midnight format.

        Old code stored every reading at 00:00 UTC. New code stores at local
        midnight converted to UTC (e.g. 08:00 UTC for PST). If the last
        recorded statistic is at exactly 00:00 UTC and the local timezone has
        a non-zero UTC offset, the data may have been written by the old code.

        An hourly statistic can also land on 00:00 UTC, so when the record
        before the last one is known it must be at 00:00 UTC too. Old-format
        data has every record there; hourly data always has a record an hour
        earlier.
        """
        if last_stat_time is None:
            return False
        last_utc = datetime.fromtimestamp(last_stat_time, tz=UTC)
        local_offset = last_utc.astimezone(dt_util.DEFAULT_TIME_ZONE).utcoffset()
        if not (
            local_offset is not None
            and local_offset != timedelta(0)
            and last_utc.hour == 0
            and last_utc.minute == 0
        ):
            return False
        if previous_stat_time is None:
            return True
        previous_utc = datetime.fromtimestamp(previous_stat_time, tz=UTC)
        return previous_utc.hour == 0 and previous_utc.minute == 0

    async def _migrate_statistics(
        self,
        statistic_id: str,
        service: Service,
        stat_type: str,
    ) -> tuple[float, float | None]:
        """Re-timestamp existing statistics from UTC midnight to local-midnight UTC.

        Returns (last_cumulative_sum, last_stat_time) so the caller can compute
        an incremental from_date without re-querying TPU for historical data.
        """
        all_stats = await self.hass.async_add_executor_job(
            statistics_during_period,
            self.hass,
            datetime(1970, 1, 1, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        existing = all_stats.get(statistic_id, [])
        if not existing:
            return 0.0, None

        corrected = [
            StatisticData(
                start=dt_util.as_utc(
                    datetime(
                        (old_utc := datetime.fromtimestamp(stat["start"], tz=UTC)).year,
                        old_utc.month,
                        old_utc.day,
                        tzinfo=dt_util.DEFAULT_TIME_ZONE,
                    )
                ),
                state=float(stat.get("state") or 0.0),
                sum=float(stat.get("sum") or 0.0),
            )
            for stat in existing
        ]

        get_instance(self.hass).async_clear_statistics([statistic_id])

        metadata = self._build_metadata(service, stat_type, statistic_id)

        async_add_external_statistics(self.hass, metadata, corrected)

        last = corrected[-1]
        return float(last["sum"] or 0.0), last["start"].timestamp()

    def _build_metadata(
        self, service: Service, stat_type: str, statistic_id: str
    ) -> StatisticMetaData:
        """Return recorder metadata for an energy or water statistic."""
        if stat_type == "energy":
            return StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=f"TPU Energy {service.display_meter_number}",
                source=DOMAIN,
                statistic_id=statistic_id,
                unit_class="energy",
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            )
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"TPU Water {service.display_meter_number}",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class="volume",
            unit_of_measurement=self.water_unit,
        )

    def _to_statistics_unit(self, stat_type: str, value: float) -> float:
        """Convert a reading (kWh, or CCF for water) to the statistics unit."""
        if stat_type != "water" or self.water_unit == UnitOfVolume.CENTUM_CUBIC_FEET:
            return value
        return VolumeConverter.convert(
            value, UnitOfVolume.CENTUM_CUBIC_FEET, self.water_unit
        )

    async def _ensure_statistics_unit(self, service: Service, stat_type: str) -> None:
        """Convert stored water statistics when the configured unit changes.

        Importing statistics in a different unit only rewrites the statistic's
        stored unit; the rows already recorded keep their numbers and would be
        read in the new unit. Home Assistant's own unit change does not work
        for external statistics, so the recorded rows are re-imported here in
        the new unit, together with the new metadata, in a single import. The
        running sums are scaled the same way, so they stay continuous.
        """
        if stat_type != "water":
            return
        statistic_id = self._statistic_id(service, stat_type)
        if statistic_id in self._unit_checked:
            return

        try:
            stored = await self.hass.async_add_executor_job(
                partial(get_metadata, self.hass, statistic_ids={statistic_id})
            )
        except Exception:
            if self.water_unit == DEFAULT_WATER_UNIT:
                # Statistics only ever differ from the default unit if the
                # option was changed, so carry on as before.
                _LOGGER.warning(
                    "Could not read the stored unit of %s", statistic_id, exc_info=True
                )
                return
            raise
        stored_unit = (
            stored[statistic_id][1]["unit_of_measurement"]
            if statistic_id in stored
            else None
        )
        if stored_unit is not None and stored_unit != self.water_unit:
            rows = await self._read_statistics(statistic_id)
            _LOGGER.info(
                "Converting %d %s statistics from %s to %s",
                len(rows),
                statistic_id,
                stored_unit,
                self.water_unit,
            )
            converted = [
                StatisticData(
                    start=datetime.fromtimestamp(row["start"], tz=UTC),
                    state=VolumeConverter.convert(
                        float(row.get("state") or 0.0), stored_unit, self.water_unit
                    ),
                    sum=VolumeConverter.convert(
                        float(row.get("sum") or 0.0), stored_unit, self.water_unit
                    ),
                )
                for row in rows
            ]
            async_add_external_statistics(
                self.hass,
                self._build_metadata(service, stat_type, statistic_id),
                converted,
            )
            # Later reads of the last statistics must see the converted rows.
            await get_instance(self.hass).async_block_till_done()
        self._unit_checked.add(statistic_id)

    async def _import_daily_statistics(
        self,
        service: Service,
        readings: list,
        stat_type: str,
        *,
        cumulative_sum: float = 0.0,
        last_stat_time: float | None = None,
    ) -> None:
        """Import daily usage readings as one statistic per day."""
        if not readings:
            return

        metadata = self._build_metadata(
            service, stat_type, self._statistic_id(service, stat_type)
        )
        statistics: list[StatisticData] = []

        # On the first import add a zero-sum baseline one day before the first
        # reading so the Energy Dashboard shows the first day's consumption
        # instead of the cumulative total.
        if cumulative_sum == 0.0:
            statistics.append(
                StatisticData(
                    start=readings[0].date - timedelta(days=1),
                    state=0.0,
                    sum=0.0,
                )
            )

        for reading in readings:
            # reading.date is already UTC-aware (local midnight) from models.py
            if last_stat_time and reading.date.timestamp() <= last_stat_time:
                continue
            consumption = self._to_statistics_unit(stat_type, reading.consumption)
            cumulative_sum += consumption
            statistics.append(
                StatisticData(
                    start=reading.date,
                    state=consumption,
                    sum=cumulative_sum,
                )
            )

        if statistics:
            async_add_external_statistics(self.hass, metadata, statistics)

    async def _import_statistics(
        self,
        service: Service,
        readings: list,
        stat_type: str,
        *,
        cumulative_sum: float = 0.0,
        last_stat_time: float | None = None,
        write_baseline: bool = False,
        end_sum: float | None = None,
    ) -> Any | None:
        """Import 15-minute readings as hourly long-term statistics.

        ``end_sum``, if given, is the running sum the last hour ends on, in
        place of the one worked out from the readings.

        ``write_baseline`` should be True only for a true first import (no
        existing statistics at all); it adds a zero-sum row before the first
        bucket so the Energy Dashboard shows consumption instead of a
        cumulative total. It is independent of ``cumulative_sum``, which may
        also be 0.0 when resuming from a single existing record that is being
        re-imported.

        Returns the last UsageReading that was actually written, or None if
        all readings were already recorded (all skipped by the duplicate guard).
        """
        if not readings:
            return None

        metadata = self._build_metadata(
            service, stat_type, self._statistic_id(service, stat_type)
        )

        statistics: list[StatisticData] = []
        last_written_reading = None

        # Aggregate 15-minute readings into hourly buckets.
        # async_add_external_statistics requires timestamps at the top of the
        # hour (minutes and seconds = 0); sub-hourly timestamps raise
        # HomeAssistantError.
        hourly_buckets: dict[datetime, tuple[float, Any]] = {}
        for reading in readings:
            # MyTPU labels each reading with the END of its interval (the first
            # reading of a day is 00:15, the last is the next day's 00:00), so
            # step back one interval to find the hour the usage belongs to.
            interval_start = reading.date - timedelta(
                minutes=_interval_minutes(reading)
            )
            hour_start = interval_start.replace(minute=0, second=0, microsecond=0)
            # Skip readings whose hour bucket was already recorded.
            if last_stat_time and hour_start.timestamp() <= last_stat_time:
                continue
            existing_kwh, _ = hourly_buckets.get(hour_start, (0.0, None))
            hourly_buckets[hour_start] = (existing_kwh + reading.consumption, reading)

        if not hourly_buckets:
            return None

        # On the very first import add a zero-sum baseline at the hour before
        # the first bucket so the Energy Dashboard shows consumption correctly.
        first_hour = min(hourly_buckets)
        if write_baseline:
            baseline_time = first_hour - timedelta(hours=1)
            statistics.append(
                StatisticData(
                    start=baseline_time,
                    state=0.0,
                    sum=0.0,
                )
            )

        for hour_start in sorted(hourly_buckets):
            hour_kwh, last_reading = hourly_buckets[hour_start]
            hour_kwh = self._to_statistics_unit(stat_type, hour_kwh)
            cumulative_sum += hour_kwh
            statistics.append(
                StatisticData(
                    start=hour_start,
                    state=hour_kwh,
                    sum=cumulative_sum,
                )
            )
            last_written_reading = last_reading

        if end_sum is not None and statistics:
            statistics[-1]["sum"] = end_sum

        if statistics:
            async_add_external_statistics(self.hass, metadata, statistics)

        return last_written_reading
