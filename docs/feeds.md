---
description: GBFS feed requirements and versions, language handling, the endpoints and fields the integration reads, e-bike detection and polling traffic.
---

# Supported feeds

Technical reference for General Bikeshare Feed Specification ([GBFS](https://gbfs.org/)) compatibility and data mapping.

## Feed requirements

A bike-share feed is compatible if it provides:

1. A publicly accessible `gbfs.json` auto-discovery URL that does not require authentication, API keys, or custom headers.
2. Both `station_information` and `station_status` feeds listed in its discovery file.
3. At least one physical docking station defined in `station_information.json`.

Optional feeds:
- `system_information.json`: Used to title the integration entry. If it's omitted or unusable, or has no non-blank name, the hostname is used.
- `vehicle_types.json`: Used to identify e-bike vehicle types (GBFS 2.1+).

## GBFS versions

The integration normalizes differences between GBFS versions automatically without version-specific user settings:

| Feature | GBFS 1.x & 2.x | GBFS 3.0 |
|---|---|---|
| **Discovery structure** | Feeds nested under language keys: `data.<lang>.feeds` | Single unified list: `data.feeds` |
| **String localization** | Separate files per language | Inline translation lists `[{"text": "...", "language": "..."}]` |
| **Timestamps** | POSIX epoch seconds | ISO 8601 / RFC 3339 strings with timezone offset |
| **Bike counts** | `num_bikes_available`, `num_bikes_disabled` | `num_vehicles_available`, `num_vehicles_disabled` |
| **Status flags** | `0`/`1` (1.x) or `true`/`false` (2.x) | `true`/`false` |
| **E-bike counts** | Custom `num_ebikes_available` or `vehicle_types_available` | `vehicle_types_available` |

## Language handling { #languages }

Home Assistant's language is matched in this order:

1. Exact match, case-insensitive (e.g., `pt-BR` picks `pt-BR` over `pt-PT`, and `zh-Hans` picks `zh-Hans` over `zh-Hant`).
2. Primary subtag match (e.g., `es` matches `es-MX`).
3. The first listed language.

- **GBFS 1.x / 2.x:** Applies to the feed sets.
- **GBFS 3.0:** Applies to localized strings.

This determines the station names and entry title displayed in Home Assistant.

## Processed endpoints and fields

The integration reads only the fields required for station monitoring:

| Feed | Fields Read | Purpose |
|---|---|---|
| `gbfs.json` | `name`, `url` | Locates sub-feeds |
| `system_information.json` | `name` | Integration entry title |
| `station_information.json` | `station_id`, `name`, `lat`, `lon` | Station metadata and coordinates |
| `station_status.json` | `ttl`, `station_id`, `num_bikes_available`, `num_vehicles_available`, `num_bikes_disabled`, `num_vehicles_disabled`, `num_docks_available`, `num_docks_disabled`, `num_ebikes_available`, `vehicle_types_available`, `is_renting`, `is_returning`, `last_reported` | Live station metrics and availability |
| `vehicle_types.json` | `vehicle_type_id`, `form_factor`, `propulsion_type` | Identifies which vehicle types represent electric bicycles |

Where GBFS has two names for one count, the integration reads the first, and an invalid value there falls back to a valid value in the second: `num_bikes_available` or `num_vehicles_available`, and `num_bikes_disabled` or `num_vehicles_disabled`. A value published in an invalid form counts as not reported; see [entity states](entities.md#entity-state-behavior).

Unused feeds (such as `free_bike_status.json`, `geofencing_zones.json`, and `system_pricing_plans.json`) are ignored to minimize bandwidth.

## E-bike detection logic { #e-bikes }

The **E-bikes available** entity is created at setup only if at least one station in the feed reports a valid e-bike count, using either:

1. **Direct counts:** The station record contains a valid `num_ebikes_available` (standard in systems operated by Lyft/Motivate, such as Citi Bike and Divvy). A valid direct count wins; if it's invalid, the count from `vehicle_types_available` applies.
2. **Vehicle type breakdown (GBFS 2.1+):** The station record includes `vehicle_types_available`, and `vehicle_types.json` defines types where:
    - `form_factor` is `bicycle` or `cargo_bicycle`
    - `propulsion_type` is `electric_assist` or `electric`

If a listed e-bike type has an invalid count, the sensor is unknown instead of a partial sum. Counts for non-bicycle vehicles (scooters, mopeds, cars) are excluded. If a feed provides neither mechanism, the e-bike entity is not created.

## Unsupported feed types

- **Dockless-only systems:** Systems with free-floating vehicles and no docking stations (`free_bike_status.json` or `vehicle_status.json` only).
- **Authenticated feeds:** Feeds requiring API keys, tokens, or basic authentication.
- **Non-station metrics:** System alerts, pricing plans, and individual vehicle battery levels.

## Server polling and traffic

- **Routine updates:** Fetches `station_status.json` at most once every 60 seconds, or at the feed's reported `ttl` if longer, up to 5 minutes.
- **Startup:** Fetches `gbfs.json`, `station_information.json`, and optionally `system_information.json` and `vehicle_types.json`.
- A single request updates all stations tracked from that feed.
