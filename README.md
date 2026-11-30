# MyTPU - Tacoma Public Utilities Integration

[![Test](https://github.com/thetic/hass-mytpu/actions/workflows/test.yml/badge.svg)](https://github.com/thetic/hass-mytpu/actions/workflows/test.yml)
[![codecov](https://codecov.io/gh/thetic/hass-mytpu/graph/badge.svg)](https://codecov.io/gh/thetic/hass-mytpu)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A Home Assistant custom component for tracking energy and water usage from [Tacoma Public Utilities](https://www.mytpu.org/).

> [!NOTE]
> This is an unofficial, community-developed integration and is not affiliated with, endorsed by, or supported by Tacoma Public Utilities (TPU). Use at your own risk.

## Features

- Track daily electricity consumption (kWh)
- Track daily water consumption (CCF)
- Optional hourly statistics built from MyTPU's interval readings (see [Record Hourly](#record-hourly))
- Compatible with Home Assistant's Energy Dashboard
- Automatic hourly updates

## Requirements

- Home Assistant 2025.12.0 or newer
- A MyTPU online account at [myaccount.mytpu.org](https://myaccount.mytpu.org)

## Installation

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=thetic&repository=hass-mytpu&category=integration)

1. Open HACS in Home Assistant
2. Search for "Tacoma Public Utilities"
3. Click "Download"
4. Restart Home Assistant

<details>
<summary><strong>Manual Installation</strong></summary>

1. Copy the `custom_components/mytpu` folder to your Home Assistant `config/custom_components/` directory
2. Restart Home Assistant
</details>

## Configuration

1. Go to **Settings** → **Devices & Services**
2. Click **Add Integration**
3. Search for "Tacoma Public Utilities"
4. Enter your MyTPU username and password
5. Select which meters to track (the integration will automatically discover all available meters on your account)

## Options

After setup, open **Settings** → **Devices & Services**, select the integration, and click **Configure**.

| Option                  | Default | Description                                                                                                |
| ----------------------- | ------- | ---------------------------------------------------------------------------------------------------------- |
| Update Interval (hours) | 1       | How often the integration checks MyTPU for new data.                                                       |
| Record Hourly           | Off     | Record hourly statistics from MyTPU's interval readings instead of one statistic per day.                  |
| Water Statistics Unit   | CCF     | The unit water statistics are recorded in (CCF, ft³, gal, L or m³). Shown only if a water meter is set up. |

Changing an option reloads the integration automatically.

### Water Statistics Unit

MyTPU reports water in CCF (hundred cubic feet), and the Energy dashboard shows water in the unit of the statistic. Choose another unit here to see gallons, for example. The default stays CCF, so nothing changes when you update.

When you change the unit, the water statistics already recorded are converted in one step, and the running totals carry on from the converted values, so nothing needs deleting. Changing it back converts again. The water sensor keeps reporting in CCF, and Home Assistant converts its display to your unit system.

> [!NOTE]
> If you entered a fixed water price in the Energy dashboard, it stays a price per the *old* unit. A price of 5.00 per CCF would then mean 5.00 per gallon. Update the price after you change the unit.

### Record Hourly

**Off (default).** The integration records one statistic per day. On the first run it looks back up to 90 days, and after that it picks up each new day as MyTPU publishes it.

**On.** The integration fetches MyTPU's interval readings (every 15 minutes for electricity, hourly for water) and records them as hourly statistics, so the Energy Dashboard can show usage by hour.

- MyTPU labels each reading with the _end_ of its interval. For electricity the first reading of a day is 00:15 and the last is the next day's 00:00, and readings are grouped by the interval they cover, so the 00:15, 00:30, 00:45, and 01:00 readings make up the 00:00–01:00 hour. Water readings are already hourly, so the 01:00 reading is the 00:00–01:00 hour.
- On the first run it backfills up to 7 days, fetching one day at a time. After that it fetches from the day of the most recent statistic through today.
- A long gap (for example after the integration was disabled for weeks) is caught up in the background, 5 days per refresh, with an INFO line in the log for each step. Setup only waits for the first step, about 30 seconds per meter, not for the rest. Until it finishes, the sensor shows the last reading of the most recent step, so its `last_reading_date` can be in the past.
- The most recent hour is re-recorded on every update. An hour recorded part-way through is completed on the next update instead of staying low.
- Home Assistant only accepts external statistics on the hour, which is why 15-minute readings are summed into hourly values rather than recorded individually.

> [!NOTE]
> Hourly recording uses the same endpoint for electricity and water, and has been checked with both. If a meter does not report interval data, leave Record Hourly off.

#### Switching modes

Both modes write to the same statistics, and you can switch at any time without deleting anything. The running totals carry on without a gap or a double count.

- **Daily → hourly:** the integration first catches up to today in hourly values. It then works back through the previous 90 days, newest first and a few days per update, replacing each daily statistic with that day's hourly values. A day is only replaced when its 15-minute readings add up to the stored daily total. A day that does not match stays a daily statistic. This happens on the day clocks go back in November, for example, when MyTPU returns a short day. Days older than 90 days stay daily. This runs in the background after setup, a few days per update.
- **Hourly → daily:** a day that was only part recorded hourly is finished as one daily statistic, using MyTPU's daily total once it is published (until then, no new daily statistics are added). Its other hourly values are set to zero at the same running total. Days recorded hourly stay hourly.

## Troubleshooting

**"Request blocked" or 403 errors in the log.** MyTPU sits behind a CDN that blocks clients sending too many requests, for example during a long backfill. The integration treats this as a temporary block, not a login problem: it stops making requests for 5 minutes, doubling up to an hour if the block continues, and then carries on where it left off. It does not ask you to sign in again.

## Sensors

This integration creates the following sensors:

| Sensor             | Description                | Unit | Device Class |
| ------------------ | -------------------------- | ---- | ------------ |
| Energy Consumption | Latest electricity reading | kWh  | energy       |
| Water Consumption  | Latest water reading       | CCF  | water        |

With Record Hourly off, a sensor shows the latest daily total. With it on, a sensor shows the latest interval reading (15 minutes for electricity, one hour for water), which is not a daily total. The `last_reading_date` attribute shows when that reading was taken.

Historical data and cumulative totals are tracked using Home Assistant's [statistics](https://www.home-assistant.io/integrations/statistics/) system for proper [Energy Dashboard](https://www.home-assistant.io/docs/energy/) integration.

## Energy Dashboard Setup

The Energy dashboard uses the integration's statistics, not its sensors. They are named "TPU Energy" and "TPU Water" followed by your meter number.

1. Go to **Settings** → **Dashboards** → **Energy**
2. Under "Electricity grid", click "Add consumption"
3. Select the "TPU Energy" statistic for your meter
4. Under "Water consumption", click "Add water source"
5. Select the "TPU Water" statistic for your meter

## Acknowledgments

This project was inspired by and builds upon the work of [ex-nerd/mytpu](https://github.com/ex-nerd/mytpu).
