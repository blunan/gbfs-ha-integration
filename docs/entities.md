---
description: The device, sensors and binary sensors each bike-share station gets in Home Assistant, with occupancy, location, history and polling details.
---

# Entities

Each selected bike-share station becomes a device in Home Assistant equipped with availability sensors and status flags.

## Station device

| Attribute | Value |
|---|---|
| **Name** | Station name from `station_information.json` (localized to Home Assistant's language if available), or `Station <ID>` |
| **Manufacturer** | GBFS |
| **Model** | Bike share station |

## Sensors

| Entity | Entity ID Suffix | Type | Published Field | Description & Behavior |
|---|---|---|---|---|
| **Bikes available** | `_bikes_available` | Count | `num_bikes_available` (3.0: `num_vehicles_available`) | Total rentable bikes at the station. Carries station `latitude` and `longitude` attributes for map cards. |
| **E-bikes available** | `_e_bikes_available` | Count | `num_ebikes_available` or `vehicle_types_available` | Rentable electric bikes. Created only if at least one station reports a valid e-bike count, directly or through its vehicle types. |
| **Bikes disabled** | `_bikes_disabled` | Count | `num_bikes_disabled` (3.0: `num_vehicles_disabled`) | Bikes at the station needing repair or unavailable for rent. Created only if published by the feed. |
| **Docks available** | `_docks_available` | Count | `num_docks_available` | Empty, functioning docks ready for bike returns. |
| **Docks disabled** | `_docks_disabled` | Count | `num_docks_disabled` | Out-of-service docks. Created only if published by the feed. |
| **Occupancy** | `_occupancy` | Percentage | Calculated | Station fullness percentage: `bikes / (bikes + docks) * 100`. |
| **Last reported** | `_last_reported` | Timestamp | `last_reported` | Diagnostic timestamp showing when the station last reported to the operator. |

## Binary sensors

| Entity | Entity ID Suffix | Condition When On | GBFS Field |
|---|---|---|---|
| **Renting** | `_renting` | Station is actively renting bikes | `is_renting` |
| **Returning** | `_returning` | Station is actively accepting bike returns | `is_returning` |

Both binary sensors handle 1.x integer flags (`0`/`1`) and 2.x/3.0 boolean values (`true`/`false`). An operator may permit returns while disabling rentals (e.g., during maintenance or rebalancing).

## Icons { #icons }

Every entity has a default icon, which you can override in its settings:

| Entity | Icon |
|---|---|
| **Bikes available** | `mdi:bicycle` |
| **E-bikes available** | `mdi:bicycle-electric` |
| **Bikes disabled** | `mdi:wrench` |
| **Docks available** | `mdi:parking` |
| **Docks disabled** | `mdi:cancel` |
| **Occupancy** | `mdi:gauge` |
| **Last reported** | `mdi:clock-outline` |
| **Renting** | `mdi:bike-fast` when on, `mdi:close-circle-outline` when off |
| **Returning** | `mdi:map-marker-check-outline` when on, `mdi:map-marker-remove-outline` when off |

The two binary sensors show their default icons, `mdi:bicycle` (**Renting**) and `mdi:parking` (**Returning**), only while the state is unknown or unavailable: the frontend uses the state icon whenever one matches.

## Occupancy calculation { #occupancy }

Occupancy indicates how full a station is, rounded to one decimal place:

```text
Occupancy = Bikes available / (Bikes available + Docks available) * 100
```

The sensor displays one decimal by default; you can change the display precision in the entity's settings.

- **0%**: No bikes available to rent.
- **100%**: No free docks available for returns.
- **Unknown state**: Set to `unknown` if a station has zero total capacity (e.g., closed stations reporting 0 bikes and 0 docks), or if the feed omits dock counts (such as valet stations or floating zones). Out-of-service bikes and docks are excluded from the calculation.

## Diagnostic timestamp: last reported { #last-reported }

The **Last reported** sensor displays the timestamp of the station's last communication with the bike-share operator. If a station loses network connectivity, its counts may become stale while the operator continues serving the last known data.

- **Timestamp formats:** Automatically parses POSIX epoch timestamps (GBFS 1.x/2.x) and RFC 3339 datetime strings (GBFS 3.0).
- **Timezone requirement:** GBFS 3.0 timestamps without a timezone offset are ambiguous and display as `unknown`.
- **Invalid values:** Out-of-range values (such as a millisecond epoch) and impossible dates (such as February 30) display as `unknown`.
- **Diagnostic category:** Categorized as a diagnostic entity, keeping auto-generated dashboards clean.

## Map location attributes { #location }

The **Bikes available** sensor includes `latitude` and `longitude` attributes populated from `station_information.json`. Adding this entity to a Home Assistant Map card places a marker at the station's physical coordinates displaying its current bike count.

The attributes are set only when `lat` and `lon` are numbers within -90..90 and -180..180; otherwise the station has no map position.

Other station entities omit coordinates so each station generates a single marker on map cards.

## Long-term statistics and history

All count sensors and the occupancy sensor use `state_class: measurement`. Home Assistant automatically records long-term hourly statistics (mean, minimum, maximum), which persist after raw state history is purged. These sensors work with Statistics Graph cards and database exports like InfluxDB.

## Entity state behavior

| Entity State | Cause |
|---|---|
| **Numeric or On/Off** | Feed update succeeded and included status for the station. |
| **Unknown** | Station is present in update, but the field is omitted, has an invalid value, or cannot be computed (e.g., occupancy with 0 total capacity). Other sensors and stations keep updating. |
| **Unavailable** *(single station)* | Station is omitted from the operator's latest `station_status.json` (e.g., undergoing station maintenance or temporary closure). |
| **Unavailable** *(all stations)* | Polling request failed (network timeout, HTTP error, invalid JSON, a response larger than 32 MiB, or a wrong feed structure). An invalid value inside a station record doesn't fail the poll; it only makes that sensor `unknown`. Entities restore automatically on the next successful update. |

## Polling interval and data freshness

The integration polls `station_status.json` every **60 seconds**, or at the feed's specified `ttl` (cache duration) if longer, up to **5 minutes**, the GBFS limit for how out-of-date station status may be. A `ttl` below 60 seconds still gives 60, and a `ttl` that isn't a non-negative whole number is ignored. A single request updates all configured stations for that feed simultaneously. An entity's state is written only when the data of your selected stations changed, so an unchanged poll writes nothing. To check how fresh a station's data is, use its **Last reported** sensor, not the time its state was last updated.

## Names and entity IDs { #names-and-entity-ids }

- **Display Names:** Combine the station name and entity name (e.g., *CE-003 Reforma - Insurgentes Bikes available*). Station names match your Home Assistant language when the feed publishes translations; otherwise, the operator's default name is used.
- **Entity IDs:** Generated upon initial discovery from the station and entity names (e.g., `sensor.ce_003_reforma_insurgentes_bikes_available`). Once created, entity IDs remain stable even if station names are updated later.
- **Finding Entities:** View all entities for a station on its device page under **Settings** > **Devices & services** > **Entities**.
