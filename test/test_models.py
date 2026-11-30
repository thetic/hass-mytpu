"""Tests for mytpu models."""

from datetime import UTC, datetime

from custom_components.mytpu.models import Service, ServiceType, UsageReading


class TestServiceType:
    """Test ServiceType enum."""

    def test_power_type(self):
        """Test POWER service type."""
        assert ServiceType.POWER.value == "P"

    def test_water_type(self):
        """Test WATER service type."""
        assert ServiceType.WATER.value == "W"

    def test_enum_from_value(self):
        """Test creating enum from value."""
        assert ServiceType("P") == ServiceType.POWER
        assert ServiceType("W") == ServiceType.WATER


class TestUsageReading:
    """Test UsageReading model."""

    def test_from_api_response_complete(self):
        """Test creating UsageReading from complete API response."""
        data = {
            "usageDate": "2026-01-15",
            "usageConsumptionValue": 25.5,
            "uom": "kWh",
            "usageHighTemp": 45.0,
            "usageLowTemp": 32.0,
            "demandPeakTime": "2026-01-15 14:30",
        }
        reading = UsageReading.from_api_response(data)

        assert reading.date == datetime(2026, 1, 15, 8, 0, tzinfo=UTC)
        assert reading.consumption == 25.5
        assert reading.unit == "kWh"
        assert reading.high_temp == 45.0
        assert reading.low_temp == 32.0
        assert reading.demand_peak_time == datetime(2026, 1, 15, 14, 30)

    def test_from_api_response_minimal(self):
        """Test creating UsageReading from minimal API response."""
        data = {
            "usageDate": "2026-01-15",
        }
        reading = UsageReading.from_api_response(data)

        assert reading.date == datetime(2026, 1, 15, 8, 0, tzinfo=UTC)
        assert reading.consumption == 0.0
        assert reading.unit == ""
        assert reading.high_temp is None
        assert reading.low_temp is None
        assert reading.demand_peak_time is None

    def test_from_api_response_invalid_peak_time(self):
        """Test handling invalid peak time gracefully."""
        data = {
            "usageDate": "2026-01-15",
            "demandPeakTime": "invalid-datetime",
        }
        reading = UsageReading.from_api_response(data)

        assert reading.demand_peak_time is None

    def test_from_api_response_no_peak_time(self):
        """Test handling missing peak time."""
        data = {
            "usageDate": "2026-01-15",
            "usageConsumptionValue": 30.0,
        }
        reading = UsageReading.from_api_response(data)

        assert reading.demand_peak_time is None

    def test_from_api_response_with_temps(self):
        """Test reading with temperature data."""
        data = {
            "usageDate": "2026-01-15",
            "usageConsumptionValue": 20.0,
            "uom": "kWh",
            "usageHighTemp": 55.5,
            "usageLowTemp": 28.3,
        }
        reading = UsageReading.from_api_response(data)

        assert reading.high_temp == 55.5
        assert reading.low_temp == 28.3

    def test_from_api_response_zero_consumption(self):
        """Test reading with zero consumption."""
        data = {
            "usageDate": "2026-01-15",
            "usageConsumptionValue": 0.0,
            "uom": "CCF",
        }
        reading = UsageReading.from_api_response(data)

        assert reading.consumption == 0.0
        assert reading.unit == "CCF"

    def test_date_pst_converts_to_utc(self):
        """Test that a date in PST (UTC-8) is stored as midnight+8h UTC."""
        data = {"usageDate": "2025-02-16"}  # February is PST (UTC-8)
        reading = UsageReading.from_api_response(data)
        assert reading.date == datetime(2025, 2, 16, 8, 0, tzinfo=UTC)

    def test_date_pdt_converts_to_utc(self):
        """Test that a date in PDT (UTC-7) is stored as midnight+7h UTC."""
        data = {"usageDate": "2025-07-15"}  # July is PDT (UTC-7)
        reading = UsageReading.from_api_response(data)
        assert reading.date == datetime(2025, 7, 15, 7, 0, tzinfo=UTC)


class TestUsageReadingIntervalResponse:
    """Tests for UsageReading.from_interval_response (15-min data)."""

    def test_from_interval_response_basic(self):
        """Parse a typical 15-minute interval entry."""
        data = {
            "usageDate": "2026-11-22 00:15",
            "usageConsumptionValue": 0.652,
            "uom": "KWH",
            "usageCategory": "D",
            "usageHighTemp": 39.0,
            "usageLowTemp": 39.0,
            "kVArh": "0.115",
            "intervalType": "15",
        }
        reading = UsageReading.from_interval_response(data)

        # 2026-11-22 00:15 PST (UTC-8) → 2026-11-22 08:15 UTC
        assert reading.date == datetime(2026, 11, 22, 8, 15, tzinfo=UTC)
        assert reading.consumption == 0.652
        assert reading.unit == "KWH"
        assert reading.high_temp == 39.0
        assert reading.low_temp == 39.0
        assert reading.kvarh == 0.115
        assert reading.interval_type == "15"

    def test_from_interval_response_summer(self):
        """Interval timestamp in PDT (UTC-7) is stored correctly."""
        data = {
            "usageDate": "2025-07-15 13:30",  # PDT
            "usageConsumptionValue": 0.3,
            "uom": "KWH",
        }
        reading = UsageReading.from_interval_response(data)
        # 13:30 PDT (UTC-7) → 20:30 UTC
        assert reading.date == datetime(2025, 7, 15, 20, 30, tzinfo=UTC)

    def test_from_interval_response_kvarh_zero_string(self):
        """kVArh of '0.0' is parsed as 0.0 float."""
        data = {
            "usageDate": "2026-11-22 02:00",
            "usageConsumptionValue": 0.159,
            "uom": "KWH",
            "kVArh": "0.0",
        }
        reading = UsageReading.from_interval_response(data)
        assert reading.kvarh == 0.0

    def test_from_interval_response_missing_kvarh(self):
        """kVArh is None when not present in the response."""
        data = {
            "usageDate": "2026-11-22 03:00",
            "usageConsumptionValue": 0.166,
            "uom": "KWH",
        }
        reading = UsageReading.from_interval_response(data)
        assert reading.kvarh is None

    def test_from_interval_response_demand_peak_time(self):
        """demandPeakTime is parsed when present."""
        data = {
            "usageDate": "2026-11-22 08:00",
            "usageConsumptionValue": 0.416,
            "uom": "KWH",
            "demandPeakTime": "2026-11-22 08:00",
        }
        reading = UsageReading.from_interval_response(data)
        assert reading.demand_peak_time == datetime(2026, 11, 22, 8, 0)

    def test_from_interval_response_no_interval_type(self):
        """interval_type is None when missing."""
        data = {
            "usageDate": "2026-11-22 01:00",
            "usageConsumptionValue": 0.2,
            "uom": "KWH",
        }
        reading = UsageReading.from_interval_response(data)
        assert reading.interval_type is None

    def test_from_interval_response_fall_back_dst_no_duplicate_hour(self):
        """MyTPU's interval labels do not repeat across the fall-back transition.

        Verified against a real API response for 2026-11-01 (the fall-back
        day): usageDate labels increase strictly through 01:00-02:00 with no
        repeated local time, so UTC timestamps come out strictly increasing
        with no fold handling required.
        """
        labels = [
            "2026-11-01 00:15",
            "2026-11-01 00:30",
            "2026-11-01 00:45",
            "2026-11-01 01:00",
            "2026-11-01 01:15",
            "2026-11-01 01:30",
            "2026-11-01 01:45",
            "2026-11-01 02:00",
            "2026-11-01 02:15",
            "2026-11-01 02:30",
        ]
        readings = [
            UsageReading.from_interval_response(
                {"usageDate": label, "usageConsumptionValue": 0.1, "uom": "KWH"}
            )
            for label in labels
        ]

        utc_times = [r.date for r in readings]
        assert utc_times == sorted(utc_times)
        assert len(set(utc_times)) == len(utc_times)


class TestService:
    """Test Service model."""

    def test_from_graph_response_power(self):
        """Test creating power Service from API response."""
        data = {
            "serviceId": "12345",
            "serviceNumber": "SVC001",
            "meterNumber": "MOCK_POWER_METER",
            "exportMeterNum": "MOCK_POWER_METER",
            "serviceType": "P",
            "latitude": "47.2529",
            "longitude": "-122.4443",
            "serviceContract": "CNT001",
            "totalizerMeter": "N",
        }
        service = Service.from_graph_response(data)

        assert service.service_id == "12345"
        assert service.service_number == "SVC001"
        assert service.meter_number == "MOCK_POWER_METER"
        assert service.display_meter_number == "MOCK_POWER_METER"
        assert service.service_type == ServiceType.POWER
        assert service.latitude == "47.2529"
        assert service.longitude == "-122.4443"
        assert service.contract_number == "CNT001"
        assert service.totalizer is False

    def test_from_graph_response_water_totalizer(self):
        """Test creating water Service with totalizer."""
        data = {
            "serviceId": "67890",
            "serviceNumber": "SVC002",
            "meterNumber": "MOCK_WATER_METER",
            "exportMeterNum": "MOCK_WATER_METER-DISPLAY",
            "serviceType": "W",
            "totalizerMeter": "Y",
        }
        service = Service.from_graph_response(data)

        assert service.service_type == ServiceType.WATER
        assert service.display_meter_number == "MOCK_WATER_METER-DISPLAY"
        assert service.totalizer is True
        assert service.latitude is None
        assert service.longitude is None

    def test_from_graph_response_minimal(self):
        """Test creating Service from minimal data."""
        data = {}
        service = Service.from_graph_response(data)

        assert service.service_id == ""
        assert service.service_number == ""
        assert service.meter_number == ""
        assert service.display_meter_number == ""
        assert service.service_type == ServiceType.POWER  # Default
        assert service.latitude is None
        assert service.longitude is None
        assert service.contract_number is None
        assert service.totalizer is False

    def test_from_graph_response_display_number_fallback(self):
        """Test display meter number falls back to meter number."""
        data = {
            "serviceId": "123",
            "serviceNumber": "SVC",
            "meterNumber": "MTR999",
            "serviceType": "P",
        }
        service = Service.from_graph_response(data)

        assert service.display_meter_number == "MTR999"

    def test_from_graph_response_totalizer_false(self):
        """Test totalizer is false when not Y."""
        data = {
            "serviceId": "123",
            "serviceNumber": "SVC",
            "meterNumber": "MTR",
            "serviceType": "P",
            "totalizerMeter": "N",
        }
        service = Service.from_graph_response(data)

        assert service.totalizer is False

    def test_from_graph_response_with_coordinates(self):
        """Test service with GPS coordinates."""
        data = {
            "serviceId": "123",
            "serviceNumber": "SVC",
            "meterNumber": "MTR",
            "serviceType": "W",
            "latitude": "47.2529",
            "longitude": "-122.4443",
        }
        service = Service.from_graph_response(data)

        assert service.latitude == "47.2529"
        assert service.longitude == "-122.4443"
