"""Constants for the Miele Cloud integration."""

from __future__ import annotations

DOMAIN = "miele_cloud"

# Fired once for a program or a program phase whose id is not in the lists below: somebody should go and
# look what it is on the appliance, then add it here and to the names of the Grafana dashboard.
EVENT_UNKNOWN_ID = "miele_cloud_unknown_id"
KNOWN_PROGRAM_IDS = frozenset({
    10001, 10007, 10016, 10031, 10068, 10040, 10038, 10022, 10075, 10048, 10049, 10052, 10056, 10029, 10050,
    10047, 10055, 10042, 10053, 10057, 10065, 10067, 10066, 10069, 10070, 13926, 10059, 10058, 10036, 13996,
    13997, 10061, 10062,
})
# 11012 is "Finish" (screen "Завершение" with the confirm check mark, status 7, after the crease guard).
# 11044 is "Start Automatically": a waiting state with a selected program (status 3), not a step of a cycle.
KNOWN_PHASE_IDS = frozenset({11047, 11004, 11005, 11010, 11029, 11018, 11054, 11055, 11050, 11044, 11012})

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
