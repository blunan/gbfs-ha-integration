---
description: How GBFS for Home Assistant works inside, from feed discovery and multi-version normalization to its update coordinator and entity design.
---

# How it works

Technical overview of integration architecture, feed normalization, coordinator lifecycle, and entity design.

## Code map

Integration source files live in `custom_components/gbfs/`:

| File | Purpose |
|---|---|
| `manifest.json` | Integration metadata, IoT class (`cloud_polling`), and platforms |
| `__init__.py` | Entry setup and unloading, platform forwarding, and device cleanup validation |
| `config_flow.py` | Feed discovery UI, station picker, reconfigure and options flows |
| `coordinator.py` | Data fetching, feed resolution, version normalization, and polling logic |
| `entity.py` | `GbfsEntity` base class: device registration, unique IDs, and availability |
| `sensor.py` | Sensor entity descriptions and value extractors |
| `binary_sensor.py` | Binary sensor descriptions for station rental and return flags |
| `diagnostics.py` | Diagnostic payload generator for config entries |
| `const.py` | Integration constants and exception hierarchy |
| `icons.json` | Default icons for every entity, including the state icons of the binary sensors |
| `strings.json`, `translations/` | UI, entity and update-error strings in English, Spanish and Latin American Spanish (`es-419`) |
| `brand/` | Integration icon and branding assets |

## Lifecycle overview

```text
Config Flow (Setup)
  1. You enter the feed URL -> fetch gbfs.json -> resolve_feeds()
  2. Fetch station_information.json (station list) & system_information.json (title)
  3. You select stations -> check the other entries again -> create config entry

Config Flow (Reconfigure)
  1. You enter the new feed URL -> check it against the other entries -> fetch gbfs.json and station_information.json
     -> check again
  2. Every selected station is in the new feed -> update the URL and unique ID, reload
  3. Otherwise you choose the stations again (at least one) -> update the URL, unique ID
     and stations together, reload

Entry Startup (Boot, Reload, or Options Change)
  1. GbfsCoordinator._async_setup():
     - Resolve feeds and fetch station_information.json
     - Fetch vehicle_types.json (if present, to identify e-bike types)
  2. GbfsCoordinator._async_update_data():
     - Fetch station_status.json (first refresh)
  3. Platform Setup:
     - Instantiate entities for selected stations matching the fields the whole feed reports

Periodic Polling (Every 60s, or feed TTL up to 5 min)
  1. GbfsCoordinator._async_update_data():
     - Fetch station_status.json
     - Parse only the selected stations into typed StationStatus dataclasses
     - Dynamically adjust update interval if feed TTL exceeds 60 seconds (capped at 300)
  2. Entities write state only if the selected stations' data changed
```

## Feed discovery and resolution

`resolve_feeds(discovery, language)` processes `gbfs.json` into a `{feed_name: url}` dictionary:

- **GBFS 3.0:** Reads `data.feeds` directly.
- **GBFS 1.x & 2.x:** Iterates `data.<lang>.feeds` dictionaries, matching Home Assistant's language: the exact tag (case-insensitive), then the primary subtag (e.g., `es` matches `es-MX`), then the first listed language.
- Validates that required endpoints (`station_information` and `station_status`) are present, raising `InvalidFeed` if either is missing.
- **Feeds read:** only `station_information`, `station_status`, `system_information` and `vehicle_types`. The other feeds in `gbfs.json` are ignored, with no check and no log line. The last two are optional.
- **URL checks:** every feed URL read must be an absolute `http://` or `https://` URL with a host.
  - An invalid required URL raises `InvalidFeed`; an invalid optional feed is skipped.
  - `http://` feeds in an `https://` discovery file are allowed, because several real systems do this.
- **Internal-address guard:** when the discovery URL's host is public, a feed on an internal address raises `InvalidFeed` if required and is skipped with a log warning if optional. It stops a feed on the internet from making Home Assistant fetch from your local network or from Home Assistant itself. Internal addresses are:
  - Any IP literal that isn't globally routable: loopback, private, link-local (such as `169.254.169.254`), CGNAT, documentation, multicast, IPv6 site-local and unspecified.
  - An IPv6 literal with a zone (`fe80::1%eth0`, written `%25eth0` in a URL), global or not: the zone names a local interface, and `ipaddress` ignores it.
  - An IPv4 address embedded in an IPv6 form (IPv4-mapped, IPv4-compatible, SIIT, NAT64) that fails any of the IPv4 checks above, multicast included (`64:ff9b::e000:1` embeds `224.0.0.1`), and every 6to4 and Teredo address.
  - Numeric shorthand that resolvers read as IPv4, such as `127.1` or `2130706433`: a host whose last label is all digits or starts with `0x`.
  - A host with an empty label.
  - `localhost` and names ending in `.localhost`.
  - Single-label names, such as `supervisor` or `homeassistant`.
  - Names ending in `.local`, `.internal`, `.lan`, `.home.arpa`, `.localdomain` or `.home`.
- **LAN exception:** if the discovery URL itself is on an internal address, its feeds may be internal too.
- **Limits:**
  - The guard only reads the host as written in `gbfs.json` and doesn't resolve DNS. Any name its rules don't cover that resolves to an internal address isn't caught, whether the name comes from public DNS (including wildcard DNS services that map a name to any IP), the host's `/etc/hosts` or the router's DNS.
  - It doesn't check redirect targets. Home Assistant's shared HTTP session blocks only redirects to loopback or unspecified addresses, from an origin that isn't loopback; a redirect to another private address such as `10.0.0.1` or `169.254.169.254` isn't blocked.
- **Redaction:** `sanitize_url` strips credentials and the fragment and replaces every query value with `***`, keeping the keys. It splits query pairs on `&` and `;`, keeping each separator (`?token;k=v` shows as `?***;k=***`). It keeps the path, so a key embedded in a path segment isn't redacted, but a URL with `@` after the host shows as the invalid-URL placeholder, since it usually means a password with an unencoded `/`, `?` or `#`. Error messages, log lines and diagnostics use it, and diagnostics show the configured URL the same way.

## Network requests

`async_fetch_json(session, url)` handles HTTP requests using Home Assistant's shared aiohttp client session:

- Configured with a 30-second timeout.
- Parses the body with Python's standard `json` module instead of Home Assistant's default parser (orjson). On adversarial input it's much cheaper (a 32 MiB body of empty objects measured 850 MB and 2 s, against 1,208 MB and 10 s), and no feed in the MobilityData catalog parses differently. A feed containing `NaN`, `Infinity` or integers beyond 64 bits therefore loads; before, `NaN` made the feed invalid and large integers were rounded. Sensors treat such values as invalid (unknown), and the diagnostics file writes non-finite numbers (`NaN`, `Infinity`, `-Infinity`, or a number too large for a float such as `1e400`) as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`, so it stays valid JSON.
- Decodes the body in its charset as received, then parses it; the parser skips whitespace around the JSON. Stripping bytes before decoding would break UTF-16 and UTF-32 feeds. A body that is empty or only whitespace is an unexpected response, and one padded with a form feed or vertical tab is invalid JSON, since JSON doesn't allow them as whitespace.
- Ignores the content type when parsing JSON, accommodating operators that return JSON payloads with `text/plain` headers.
- Honors the response's charset only if it's a known text charset (the UTF family, ASCII, Latin-1 and ISO-8859, Windows code pages 874 and 1250-1258, KOI8, Thai TIS-620, DOS 866 and the common Chinese, Japanese and Korean encodings). Anything else falls back to UTF-8, because some decoders, such as punycode, take quadratic time and a feed could stall Home Assistant.
- Treats JSON nested too deeply as an invalid feed, not a crash.
- Caps every response at 32 MiB of decompressed bytes (`MAX_FEED_BYTES`, from `MAX_FEED_MIB`). A `Content-Length` over the cap is rejected without reading the body; otherwise the body is read in chunks and rejected once it passes the cap. Without a cap, a broken or hostile feed could exhaust Home Assistant's memory. The largest known feed is about 8.4 MB (HELLO CYCLING's `station_information.json`), so the cap leaves about four times that. The cap limits downloaded (decompressed) bytes, not memory after parsing: a body built to be expensive can still take several hundred MB while it's parsed. Real feeds parse to a small multiple of their size.
- Network and HTTP errors raise `CannotConnect`; malformed or unexpected JSON, or an oversized response, raises `InvalidFeed` (the message names the redacted URL). Both inherit from `GbfsError`.

## Multi-version data normalization

The integration normalizes variations across GBFS specifications into a consistent internal model:

| Helper Function | Normalization Handled |
|---|---|
| `localized_text(value, language)` | Resolves plain strings (1.x/2.x) and localized object lists (3.0) against current language |
| `parse_timestamp(value)` | Converts POSIX epoch seconds (1.x/2.x) and RFC 3339 datetime strings (3.0 with offset) to UTC datetimes |
| `ebike_type_ids(vehicle_types)` | Extracts IDs for vehicle types where `form_factor` is `bicycle`/`cargo_bicycle` and `propulsion_type` is `electric_assist`/`electric` |
| `StationStatus.from_feed(record, ebike_types)` | Maps raw station records to typed `StationStatus` instances |

### StationStatus dataclass

`StationStatus` is a frozen dataclass representing the normalized state of a single station:

- Evaluates renamed fields (`num_bikes_available` vs. 3.0 `num_vehicles_available`).
- Converts `0`/`1` and boolean values into native Python booleans.
- Treats an invalid value (a count that isn't a whole number from 0 to 2^53, non-boolean flag, out-of-range or non-RFC 3339 timestamp) as not reported instead of failing the poll. For renamed count fields, an invalid first name falls back to a valid second.
- Resolves e-bikes from a valid `num_ebikes_available` first; if absent or invalid, aggregates counts from `vehicle_types_available` matching identified e-bike types. If that breakdown lists an e-bike type with an invalid count, or the total exceeds 2^53, the value is unknown rather than a partial sum; a breakdown listing only other vehicle types gives 0.

## DataUpdateCoordinator implementation

`GbfsCoordinator` coordinates polling of `station_status.json`:

- **Single Polling Request:** One HTTP GET retrieves status for all stations in the system, eliminating per-station overhead. Only the selected stations are parsed into `StationStatus`.
- **Station Metadata Caching:** Station names, coordinates, and e-bike definitions are loaded during `_async_setup` and cached for the duration of the entry.
- **Dynamic Polling Interval:** Defaults to 60 seconds. If `station_status.json` includes a valid `ttl` (a whole number, read like a count) greater than 60 seconds, the coordinator extends its interval to match, capped at 300 seconds (5 minutes), the GBFS limit for how out-of-date station status may be. A `ttl` below 60 still gives 60; a `ttl` that isn't a valid count is ignored. The interval changes even on a poll that notifies no entity.
- **Diagnostics Snapshot:** `raw_status` retains the raw, unparsed records of every station in the feed, and the `published_fields` function computes the observed field names from it. Diagnostics cover the whole system, not only the selected stations. A report reads every coordinator value on the event loop before it copies the feeds in a worker thread, so it comes from one poll even if another finishes meanwhile.
- **Translated Update Errors:** Every `UpdateFailed` carries a translation key (`cannot_connect`, `invalid_feed` or `malformed_status`) from the `exceptions` section of `strings.json` and the translation files, with an `{error}` placeholder for the detail, which includes the redacted URL. The log text is always English.
- **Selected-Station Data:** `coordinator.data` holds only the selected stations that are present in the feed.
- **Write Only On Change:** The coordinator uses `always_update=False`, so entities are written only when a selected station's status changes or when a poll's success flips (failure or recovery). This depends on `data` holding only the selected stations: in a large system some station changes on almost every poll, so with the whole feed in `data` every entity would be written every poll. The granularity is the whole selection: a change at one selected station writes the entities of all selected stations.

## Entity design

Entities inherit from `GbfsEntity`, which extends Home Assistant's `CoordinatorEntity`:

- **Device Linking:** Groups all entities for a station into a single Home Assistant device using the identifier `("gbfs", f"{entry_id}_{station_id}")`. Scoping with `entry_id` prevents ID collisions across independent bike-share operators.
- **Availability:** An entity is `available` only when the coordinator's last update succeeded and the station is present in `coordinator.data`. A selected station the feed omits is absent from it, so its entities are unavailable.
- **Feed-Aware Instantiation:** Entity descriptions include an `optional` attribute. Optional entities (such as e-bikes or disabled equipment counts) are only instantiated if at least one station in the feed, selected or not, reports data for that field during initial setup. `feed_statuses()` parses every station once for this check; it's for setup only, never per poll.
- **Parallel Updates:** Both platforms set `PARALLEL_UPDATES = 0`, since the entities do no I/O and the coordinator does the fetching.
- **Map Positioning:** Only `bikes_available` sets `has_location=True`, adding `latitude` and `longitude` attributes from cached station metadata so map cards display exactly one marker per station.

## Reconfigure

`async_step_reconfigure` and `async_step_reconfigure_stations` change an entry's feed URL:

- **Duplicate check:** `_configured_by_another_entry` compares the new unique ID with every other entry, ignored entries included, and with the unique ID that each entry's stored URL gives, which covers legacy IDs with userinfo. The entry itself is skipped, since `_abort_if_unique_id_configured` would match its own ID. It runs before the fetch, again after it, and when the second step is submitted, since another flow can take the feed meanwhile. First setup checks again after it fetches the feed, so a feed another flow took meanwhile skips the station form, and again when the stations are submitted, for the same reason: Home Assistant doesn't refuse a new entry whose unique ID is taken, it replaces the existing entry and removes its devices.
- **Title:** it's never fetched or changed, because you may have renamed the entry.
- **Update:** the URL, the unique ID and, when the second step ran, the options change in one call, then the entry reloads. Stored data keeps the same shape, so no migration is needed.
- **Missing stations:** the second step names them from the device registry, so renames show and it works while the entry isn't loaded.

## Options reload

The options flow extends `OptionsFlowWithReload`, so Home Assistant reloads the entry when the saved options changed. There's no update listener: Home Assistant raises `ValueError` if both are used. Saving the same stations or renaming the entry doesn't reload; the same stations in a different order do. Saving a changed selection reloads the entry, and loads it right away if it isn't loaded or is retrying setup.

## Device cleanup validation

`async_remove_config_entry_device` in `__init__.py` lets you remove station devices from the UI once you unselect them in options:

- Deleting an active, currently selected station device is rejected (`False`) because reload would recreate it.
- If the station is unselected in `entry.options["stations"]`, the integration returns `True`, removing the device and its entities from the registry.

## Architectural principles

- **Single Request per Poll:** Download `station_status.json` once per bike-share system, regardless of the number of selected stations.
- **Zero Configuration Versioning:** Ingest GBFS 1.x, 2.x, and 3.0 feeds without requiring version flags from the user.
- **Clean Registry Footprint:** Avoid cluttering entities with permanent `unknown` states by checking feed capabilities before instantiating optional sensors.
- **Network Resilience:** Handle HTTP transients with coordinator retry backoff without losing historical device associations.
