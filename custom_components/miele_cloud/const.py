"""Constants for the Miele Cloud integration."""

from __future__ import annotations

DOMAIN = "miele_cloud"

# Fired once for a program or a program phase whose id is not in the lists below: somebody should go and
# look what it is on the appliance, then add it to names/*.json (the Grafana dashboard is generated from there).
EVENT_UNKNOWN_ID = "miele_cloud_unknown_id"

CONF_LANGUAGE = "language"
# The login of the Miele app: endpoints, token, country.
CONF_MAPPI = "mappi"
CONF_COUNTRY = "country"
CONF_REDIRECT_URL = "redirect_url"
DEFAULT_LANGUAGE = "en"
# Languages of names: en and ru come with the integration (names/), the others are Miele's.
LANGUAGES = ["en", "ru", "pl", "de", "da", "es", "fr", "it", "nb", "nl"]

# A stream is recycled before the 1 h access token runs out.
SSE_MAX_SECONDS = 50 * 60
# The consumption figures are stored server side a little after a cycle ends.
CONSUMPTION_DELAY_SECONDS = 45

# Device types (the codes of Miele's 3rd party API)
TYPE_WASHING_MACHINE = 1
TYPE_TUMBLE_DRYER = 2
TYPE_DISHWASHER = 7
TYPE_WASHER_DRYER = 24
CYCLE_TYPES = {TYPE_WASHING_MACHINE, TYPE_TUMBLE_DRYER, TYPE_DISHWASHER, TYPE_WASHER_DRYER}
SPIN_TYPES = {TYPE_WASHING_MACHINE, TYPE_WASHER_DRYER}
DRYING_TYPES = {TYPE_TUMBLE_DRYER, TYPE_WASHER_DRYER}
WATER_TYPES = {TYPE_WASHING_MACHINE, TYPE_DISHWASHER, TYPE_WASHER_DRYER}
