"""Constants for the GBFS integration."""

DOMAIN = "gbfs"

CONF_URL = "url"
CONF_STATIONS = "stations"

EXAMPLE_URL = "https://gbfs.mex.lyftbikes.com/gbfs/gbfs.json"

DEFAULT_SCAN_INTERVAL = 60
# GBFS says station_status should never be over 5 minutes old, so a longer (or bad) ttl is capped here
MAX_SCAN_INTERVAL = 300

# Feeds are untrusted: a broken or hostile one must not exhaust Home Assistant's
# memory. The largest real feeds are about 8 MB, so this leaves a wide margin.
MAX_FEED_MIB = 32
MAX_FEED_BYTES = MAX_FEED_MIB * 1024 * 1024

FEED_STATION_INFORMATION = "station_information"
FEED_STATION_STATUS = "station_status"
FEED_SYSTEM_INFORMATION = "system_information"
FEED_VEHICLE_TYPES = "vehicle_types"
# The only feeds the integration requests. Other names in a gbfs.json are
# ignored, so an untrusted name never reaches a log line
USED_FEEDS = (
    FEED_STATION_INFORMATION,
    FEED_STATION_STATUS,
    FEED_SYSTEM_INFORMATION,
    FEED_VEHICLE_TYPES,
)


class GbfsError(Exception):
    """Base error for the GBFS integration."""


class CannotConnect(GbfsError):
    """Could not connect to the GBFS feed."""


class InvalidFeed(GbfsError):
    """The GBFS feed does not have the expected structure."""
