---
description: Find your bike-share system's GBFS feed URL, add the integration to Home Assistant, choose and manage the stations you track, and change the feed URL.
---

# Configuration

Find your system's feed URL, add the integration, manage the stations you track, and change the feed URL.

## Find your system's feed { #find-your-feed }

Every GBFS feed publishes an auto-discovery file named `gbfs.json` that lists all related endpoints. This single URL is all the integration needs to discover and configure your stations.

The integration supports **GBFS 1.x, 2.x, and 3.0** feeds automatically. Feeds must be **public** (no API keys, tokens, or logins) and **station-based** (dockless-only systems without physical stations are not supported).

To find your system's auto-discovery URL:

- **MobilityData's [systems.csv](https://github.com/MobilityData/gbfs/blob/master/systems.csv):** Official catalog of worldwide feeds. Look up your city and copy the value from the **Auto-Discovery URL** column. If **Authentication Type** is populated, the feed requires credentials and cannot be used.
- **[The Mobility Database](https://mobilitydatabase.org/feeds):** Searchable transit and micro-mobility catalog.
- **City or operator open-data portals:** Check developer pages for local transit authorities.

### Example feeds

| System | City | Version | Feed URL (`gbfs.json`) |
|---|---|---|---|
| Ecobici | Mexico City | 1.0 | `https://gbfs.mex.lyftbikes.com/gbfs/gbfs.json` |
| Citi Bike | New York | 2.3 | `https://gbfs.citibikenyc.com/gbfs/2.3/gbfs.json` |
| Divvy | Chicago | 2.3 | `https://gbfs.divvybikes.com/gbfs/2.3/gbfs.json` |
| Vélib' Métropole | Paris | 1.0 | `https://velib-metropole-opendata.smovengo.cloud/opendata/Velib_Metropole/gbfs.json` |
| Ecobici | Buenos Aires | 3.0 | `https://buenosaires.publicbikesystem.net/customer/gbfs/v3.0/gbfs.json` |

## Add the integration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=gbfs)

Or go to **Settings** > **Devices & services**, select **Add integration**, and search for **GBFS**.

### Step 1: feed URL

Enter your system's `gbfs.json` URL and select **Submit**.

The integration downloads the discovery file, locates the station information and status feeds, and fetches the system name. If the feed publishes multiple language options, the integration automatically matches your Home Assistant language.

#### Setup errors { #setup-errors }

If initial validation fails, the dialog displays one of the following errors:

| Error | Cause | Resolution |
|---|---|---|
| **Enter a full URL that starts with http:// or https://** | The text isn't a full URL with an `http://` or `https://` scheme and a host. Nothing is fetched. | Paste the complete `gbfs.json` URL, including the scheme. |
| **Failed to connect to the feed** | The server timed out (30 s) or returned an HTTP error (e.g., 404, 503). | Check the URL for typos, verify it opens in a browser, and ensure Home Assistant has internet access. |
| **The URL does not point to a valid GBFS feed** | The response is not valid JSON, is larger than 32 MiB, lacks required `station_information` or `station_status` endpoints, reports zero stations, lists `station_information` or `station_status` with a URL that isn't an absolute `http://` or `https://` URL with a host, or, when the discovery URL is public, lists one of them on an internal address (see [Feed discovery and resolution](architecture.md#feed-discovery-and-resolution)). | Ensure you entered the root `gbfs.json` discovery URL (not a sub-feed like `station_status.json`) and that the system has physical docking stations. If the operator's feed lists internal addresses, report it to them. |
| **Unexpected error, check the Home Assistant logs** | An error the integration doesn't handle occurred during setup. The log records it with its traceback. | Open **Settings** > **System** > **Logs**, find the `gbfs` error and include it in a bug report. |
| **This GBFS feed is already configured** | A config entry for this feed URL already exists. | Use **Configure** on the existing integration entry to select additional stations. |

### Step 2: station selection

Select one or more stations from the alphabetized multi-select list, then select **Submit**. An empty selection is rejected with **Select at least one station**. If another entry took the same feed while the feed loaded or the list was open, setup aborts with **This GBFS feed is already configured**.

!!! tip "Large systems"
    Major systems have hundreds or thousands of stations. Search by station name or code (e.g., *CE-003 Reforma - Insurgentes*) as shown in the operator's app.

## What gets created

Once configured, the integration creates:

- **One config entry** for the bike-share system, titled with the operator's system name.
- **One device per station selected**, named after the station.
- **Live entities per station:** Sensors for available bikes, e-bikes (if supported), free docks, occupancy percentage, and last report time, alongside renting and returning binary sensors.

Initial data updates immediately.

## Managing stations { #change-stations }

You can modify your tracked stations at any time without reinstalling:

1. Go to **Settings** > **Devices & services** > **GBFS**.
2. Select **Configure** on the integration entry.
3. Check or uncheck stations in the list, then select **Submit**.

**Configure** fetches the feed each time it opens:

- **Live list:** it fetches `gbfs.json` and `station_information.json`, so the list shows the stations the feed publishes now, with their current names, including stations added after setup.
- **Works before load:** it opens whether or not the entry is loaded, including while Home Assistant retries a failed setup.
- **Needs the feed:** if the feed can't be reached, the flow aborts with **Failed to connect to the feed**. If the feed is malformed or lists no stations, it aborts with **The URL does not point to a valid GBFS feed**. Any other error aborts with **Unexpected error, check the Home Assistant logs**, and the log records it with its traceback.
- **Empty selection:** it's rejected with **Select at least one station**.

When options are saved:

- **Applying the selection:** saving a changed selection reloads the entry. Saving the same stations doesn't, and neither does renaming the entry. The same stations in a different order count as a change. If the entry isn't loaded or is retrying setup, saving a changed selection loads it right away, so a fixed selection takes effect at once.
- **Retired stations:** a selected station that the feed no longer publishes isn't offered or preselected, so saving drops it from the selection and its device becomes removable.
- **Added stations** create their device and entities when the entry reloads or next loads, as described above.
- **Removed stations** stop updating and are marked unavailable. Their entity IDs and historical statistics are preserved in case you re-add them later.
- **Permanently deleting removed devices:** Open the unselected station's device page, open the three-dots menu, and select **Delete**. (Active stations cannot be deleted while selected; they would be recreated on reload).

## Change the feed URL { #reconfigure }

When the operator moves its feed, for example to a new domain or from a GBFS 2.x to a 3.0 URL, change the URL on the existing entry instead of deleting it. Deleting and re-adding the entry creates new devices, which breaks device triggers, conditions and actions, and loses custom entity IDs and names, areas, labels and disabled-entity settings.

1. Go to **Settings** > **Devices & services** > **GBFS**.
2. Open the three-dots menu on the integration entry and select **Reconfigure**.
3. Edit the URL, then select **Submit**.

The URL is validated and fetched as in [Step 1: feed URL](#step-1-feed-url), with the same [setup errors](#setup-errors), except duplicates (see below).

- **Same stations:** if every selected station is in the new feed, the entry switches to the new URL and reloads. Entity IDs, history, devices and automations stay, because they're keyed by the entry and the station IDs. The entry's title (you may have renamed it) and the selection don't change. Submitting the same URL reloads the entry and changes nothing.
- **Missing stations:** if the new feed lacks some selected stations, a second step names them, by the device names you see, including your renames. It lists the new feed's stations with the ones still present preselected. Select at least one station, then submit. The URL and the selection are saved together and the entry reloads.
- **Dropped stations:** their entities become unavailable, and you can delete their devices afterwards (see [Managing stations](#change-stations)).
- **Duplicates:** a URL that another entry already uses, including an ignored entry or one added while this form is open, aborts with **This GBFS feed is already configured**.
- **Failing entries:** **Reconfigure** works when the entry isn't loaded or is retrying setup, which is the usual case after a feed moves. Saving loads the entry from the new URL.

## Multiple systems

To track stations across different cities or networks, add the GBFS integration again with each system's `gbfs.json` URL. Each system creates an independent integration entry with its own devices and polling cycle.

## Updating station metadata

New and renamed stations show up in **Configure** without a reload. Station names and coordinates on entities and devices, and optional feature detection (such as e-bike counts), are loaded when the integration entry starts. If the operator renames or relocates stations, or starts publishing new fields, reload the entry: open the three-dots menu on the integration card and select **Reload**.
