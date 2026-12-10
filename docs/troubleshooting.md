---
description: Diagnostics, debug logs and fixes for GBFS for Home Assistant, from setup errors to unavailable, unknown, missing or stale sensors.
---

# Troubleshooting

Diagnostic steps and solutions for common questions and issues.

## Diagnostics { #diagnostics }

Download integration diagnostic data for debugging or bug reports:

1. Go to **Settings** > **Devices & services** > **GBFS**.
2. Open the three-dots menu on the integration card and select **Download diagnostics**.

The downloaded JSON file contains:

- Config entry data and selected station IDs.
- Current polling interval and last update success state.
- Set of all field names published in the latest `station_status.json`.
- List of vehicle type IDs identified as e-bikes.
- Raw station metadata (`station_info`) and live status records (`station_status`). Non-finite numbers a feed sends (`NaN`, `Infinity`, `-Infinity`) appear as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`.

Feed data is public. Diagnostics show the configured URL without credentials (`user:password@`) or fragment, and with every query value replaced by `***` (`?key=abc&lang=en` shows as `?key=***&lang=***`; `;` separates pairs too). The path isn't redacted, so check it for a key before you share the file. A URL with `@` after the host shows as an invalid-URL placeholder.

## Debug logs { #debug-logs }

To enable live debug logging via the UI:

1. Go to **Settings** > **Devices & services** > **GBFS**.
2. Open the three-dots menu and select **Enable debug logging**.
3. Allow a few minutes for polling cycles to run, then open the three-dots menu and select **Disable debug logging** to download the log file.

To enable persistent debug logging across Home Assistant restarts, add this to `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.gbfs: debug
```

When enabled, logs record network response times (`Finished fetching gbfs data in 0.214 seconds`), TTL-based interval changes, and any HTTP or JSON parsing errors.

## Setup errors { #setup-errors }

| Error Message | Cause | What to Check |
|---|---|---|
| **Enter a full URL that starts with http:// or https://** | The text isn't a full URL with an `http://` or `https://` scheme and a host. Nothing is fetched. | Paste the complete `gbfs.json` URL, including the scheme. |
| **Failed to connect to the feed** | The server timed out (30 s limit) or returned an HTTP error (404, 500, 503). | Open the feed URL in a browser. Verify Home Assistant has internet access. If the operator's server is down, retry later. |
| **The URL does not point to a valid GBFS feed** | URL returned non-JSON data or a response larger than 32 MiB, is missing `station_information` or `station_status`, has zero stations, lists a `station_information` or `station_status` URL that isn't an absolute `http://` or `https://` URL with a host, or, when the discovery URL is public, lists `station_information` or `station_status` on an internal address (such as `localhost`, a private IP or a single-label name). | Ensure you entered the root `gbfs.json` URL (not a sub-feed like `station_status.json`). Verify the system has physical docking stations. If the feed lists internal addresses, report it to the operator. |
| **Unexpected error, check the Home Assistant logs** | An error the integration doesn't handle occurred during setup. The log records it with its traceback. | Open **Settings** > **System** > **Logs**, find the `gbfs` error and include it in a bug report. |
| **This GBFS feed is already configured** | A config entry for this feed already exists. | Use **Configure** on the existing entry to select additional stations. |

## Startup retries

If the initial connection to `gbfs.json` or `station_information.json` fails during startup, Home Assistant retries connection with exponential backoff. The entry initializes automatically once the feed responds. **Configure** still opens during retries, as long as the feed is reachable. If the operator moved the feed, change the URL with **Reconfigure** (see [Change the feed URL](configuration.md#reconfigure)).

Startup failures don't log `Error fetching gbfs data`. On Home Assistant 2026.9 and later, Home Assistant logs an INFO line with the cause, `Config entry '<title>' for gbfs integration not ready yet: <message>; Retrying in N seconds`, and the integration card shows the message as the retry reason. On 2026.3 to 2026.8, the log says only `not ready yet` and the card shows no reason.

## All entities are unavailable

Occurs when recent polling requests fail (server outage, network interruption, HTTP errors, invalid JSON, a response larger than 32 MiB, or a wrong feed structure). An invalid value inside a station record doesn't cause this; it only makes that sensor `unknown`:

- The integration continues polling at the normal interval and restores entities automatically once the feed responds.
- Check the logs for `Error fetching gbfs data`, which ends with the cause in English and, where there is one, the redacted feed URL, for example `Error fetching gbfs data: Failed to connect to the feed: Error querying https://gbfs.example.com/gbfs/en/station_status.json: 500 Internal Server Error`. When connection recovers, the log records `Fetching gbfs data recovered`.
- If the operator moved the feed and the old URL returns 404 or no longer connects, change the URL with **Reconfigure** (see [Change the feed URL](configuration.md#reconfigure)).

## One station is unavailable

The operator omitted this station from `station_status.json`, typically due to maintenance, seasonal closure, or relocation:

- The entities restore automatically once the operator includes the station in updates again.
- If the station was permanently decommissioned, remove it via **Configure** on the integration entry.

## Sensor displays unknown state

- **Occupancy:** Displays `unknown` when a station reports zero total capacity (0 available bikes and 0 docks, such as closed stations), or when the feed does not report dock counts.
- **Docks available:** Displays `unknown` if the operator does not report dock capacity (e.g., valet stations or virtual docks).
- **Last reported:** Displays `unknown` if a GBFS 3.0 timestamp lacks a required timezone offset, or if a timestamp is out of range (such as a millisecond epoch).
- **Invalid values:** A count that isn't a non-negative whole number, a renting or returning flag that isn't a boolean or `0`/`1`, or an invalid timestamp is treated as not reported, so that sensor shows `unknown`. The other sensors and stations keep updating.

## Sensor is missing

- **E-bikes available:** Only created if at least one station reports a valid e-bike count, either `num_ebikes_available` or a `vehicle_types_available` breakdown of the e-bike types defined in `vehicle_types.json`. If every station lists an e-bike type with an invalid count, the sensor appears after a reload that sees valid data.
- **Disabled counts:** `bikes_disabled` and `docks_disabled` are created only if at least one station reports a valid value; a field published only in an invalid form counts as not published.
- **E-bikes after a failed fetch:** `vehicle_types.json` is fetched once when the entry loads. If that fetch fails, the log shows the warning `Not counting e-bikes by vehicle type: <error>` and feeds that report e-bikes only through vehicle types get no **E-bikes available** sensor. Reload the entry after the feed recovers. Malformed entries inside `vehicle_types.json` are skipped and don't make setup retry.
- **Operator updates:** If an operator recently added new fields, reload the integration to discover them: open the three-dots menu on the integration card and select **Reload**.

## Stations missing from selection or renamed

**Configure** fetches the feed each time it opens, so added and renamed stations appear there without a reload: go to **Settings** > **Devices & services** > **GBFS** and select **Configure**. Names and locations on entities and devices load when the integration initializes, so a renamed station keeps its old name there until you reload: open the three-dots menu on the integration card and select **Reload**.

## Station missing on map card

Ensure you added the station's **Bikes available** (`_bikes_available`) entity to the map card. Coordinates are attached exclusively to this sensor so each station produces a single marker. A station has no map position if its `lat` and `lon` aren't numbers within -90..90 and -180..180.

## Stale or delayed values

Station sensor values reflect data published by the operator. If the **Last reported** timestamp is old, the operator backend is not updating. The integration checks for updates every 60 seconds (or the feed's TTL, if longer, up to 5 minutes).

## Removed station device still visible

When a station is unselected in **Configure**, Home Assistant retains its device in an unavailable state to preserve history and automations:

1. Select **Configure** on the integration card and save. A station the feed no longer publishes is dropped from the selection; otherwise, make sure it's unchecked.
2. Open the station's device page, open the three-dots menu, and select **Delete**.

## Reporting issues { #report-a-problem }

If you encounter an issue not resolved above, [open an issue on GitHub](https://github.com/blunan/gbfs-ha-integration/issues) with:

1. Home Assistant version and integration version.
2. The `gbfs.json` feed URL, with `user:password@` removed and query values replaced, or as the diagnostics file shows it. A key embedded in the path isn't redacted; remove it too.
3. The downloaded [Diagnostics](#diagnostics) file.
4. Relevant excerpts from the [Debug logs](#debug-logs).
5. Description of expected versus observed behavior.
