"""Data models for MyTPU API responses."""

import contextlib
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from homeassistant.util import dt as dt_util


class ServiceType(Enum):
    """Type of utility service."""

    POWER = "P"
    WATER = "W"


@dataclass
class UsageReading:
    """A single usage reading from the meter.

    For daily (monthly-rollup) readings, ``date`` is set to local midnight
    converted to UTC, matching the Energy Dashboard's expectations.

    For interval (15-minute) readings, ``date`` is the exact interval
    timestamp in UTC.
    """

    date: datetime
    consumption: float
    unit: str
    high_temp: float | None = None
    low_temp: float | None = None
    demand_peak_time: datetime | None = None
    # Interval-reading extras (None for daily readings)
    kvarh: float | None = None
    interval_type: str | None = None

    @classmethod
    def from_api_response(cls, data: dict) -> "UsageReading":
        """Create a UsageReading from a daily (monthly-rollup) API response.

        Expects ``usageDate`` in ``"YYYY-MM-DD"`` format.
        """
        peak_time = None
        if data.get("demandPeakTime"):
            with contextlib.suppress(ValueError, TypeError):
                peak_time = datetime.strptime(data["demandPeakTime"], "%Y-%m-%d %H:%M")

        # Parse usageDate as midnight in HA's local timezone, then convert to UTC.
        # The API returns local (Pacific) calendar dates; storing as UTC midnight
        # would cause the Energy Dashboard to display readings shifted by UTC offset.
        local_midnight = datetime.strptime(data["usageDate"], "%Y-%m-%d").replace(
            tzinfo=dt_util.DEFAULT_TIME_ZONE
        )
        utc_date = dt_util.as_utc(local_midnight)

        return cls(
            date=utc_date,
            consumption=data.get("usageConsumptionValue", 0.0),
            unit=data.get("uom", ""),
            high_temp=data.get("usageHighTemp"),
            low_temp=data.get("usageLowTemp"),
            demand_peak_time=peak_time,
        )

    @classmethod
    def from_interval_response(cls, data: dict) -> "UsageReading":
        """Create a UsageReading from a 15-minute interval API response.

        Expects ``usageDate`` in ``"YYYY-MM-DD HH:MM"`` format (local time).
        The timestamp is treated as local (Pacific) and converted to UTC.

        Checked against real API responses for the fall-back DST transition
        in both 2025 and 2026: ``usageDate`` increases strictly through the
        transition with no repeated local label (the API appears to label
        intervals by elapsed count rather than by wall-clock time), so there
        is no ambiguous local time to resolve with ``fold`` here.
        """
        peak_time = None
        if data.get("demandPeakTime"):
            with contextlib.suppress(ValueError, TypeError):
                peak_time = datetime.strptime(data["demandPeakTime"], "%Y-%m-%d %H:%M")

        # usageDate for interval readings includes the time component.
        local_dt = datetime.strptime(data["usageDate"], "%Y-%m-%d %H:%M").replace(
            tzinfo=dt_util.DEFAULT_TIME_ZONE
        )
        utc_dt = dt_util.as_utc(local_dt)

        kvarh: float | None = None
        raw_kvarh = data.get("kVArh")
        if raw_kvarh is not None:
            with contextlib.suppress(ValueError, TypeError):
                kvarh = float(raw_kvarh)

        return cls(
            date=utc_dt,
            consumption=data.get("usageConsumptionValue", 0.0),
            unit=data.get("uom", ""),
            high_temp=data.get("usageHighTemp"),
            low_temp=data.get("usageLowTemp"),
            demand_peak_time=peak_time,
            kvarh=kvarh,
            interval_type=data.get("intervalType"),
        )


@dataclass
class Service:
    """A utility service (meter) on the account."""

    service_id: str
    service_number: str
    meter_number: str
    display_meter_number: str
    service_type: ServiceType
    latitude: str | None = None
    longitude: str | None = None
    contract_number: str | None = None
    totalizer: bool = False

    @classmethod
    def from_graph_response(cls, data: dict) -> "Service":
        """Create a Service from servicesForGraph API response data."""
        return cls(
            service_id=data.get("serviceId", ""),
            service_number=data.get("serviceNumber", ""),
            meter_number=data.get("meterNumber", ""),
            display_meter_number=data.get(
                "exportMeterNum", data.get("meterNumber", "")
            ),
            service_type=ServiceType(data.get("serviceType", "P")),
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            contract_number=data.get("serviceContract"),
            totalizer=data.get("totalizerMeter") == "Y",
        )
