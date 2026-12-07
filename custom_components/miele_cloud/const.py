"""Constants for the Miele Cloud integration."""

from __future__ import annotations

DOMAIN = "miele_cloud"

# Fired when a field of the API that was always empty carries data for the first time.
EVENT_NEW_DATA = "miele_cloud_new_data"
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

API_BASE = "https://api.mcs3.miele.com/v1"
OAUTH2_AUTHORIZE = "https://auth.domestic.miele-iot.com/partner/realms/mcs/protocol/openid-connect/auth"
OAUTH2_TOKEN = "https://auth.domestic.miele-iot.com/partner/realms/mcs/protocol/openid-connect/token"
SCOPES = ["openid", "mcs_thirdparty_read", "mcs_thirdparty_write"]

CONF_LANGUAGE = "language"
# Login of the Miele app API (optional second source), kept apart from the public API token.
CONF_MAPPI = "mappi"
CONF_COUNTRY = "country"
CONF_REDIRECT_URL = "redirect_url"
DEFAULT_LANGUAGE = "en"
# Languages the integration has its own names for (names/<language>.json).
CATALOG_LANGUAGES = ("en", "ru")
# Languages the API localises program names for (pl works although the spec does not list it).
LANGUAGES = ["en", "ru", "pl", "de", "da", "es", "fr", "it", "nb", "nl"]

# Fallback poll; the SSE stream is the primary source of updates.
POLL_INTERVAL_MINUTES = 5
# A failed poll (the Miele cloud answers 502 or times out now and then) keeps the last values for
# this long before the entities turn unavailable; the SSE stream usually keeps them fresh anyway.
POLL_GRACE_MINUTES = 15
# The SSE connection is recycled before the 1 h access token runs out.
SSE_MAX_SECONDS = 50 * 60
# `lastUsedPrograms` is persisted server side a little after the cycle ends.
LAST_USED_DELAY_SECONDS = 45
LAST_USED_REFRESH_MINUTES = 30

# Device types (ident.type.value_raw)
TYPE_WASHING_MACHINE = 1
TYPE_TUMBLE_DRYER = 2
TYPE_DISHWASHER = 7
TYPE_WASHER_DRYER = 24
LAST_USED_TYPES = {TYPE_WASHING_MACHINE, TYPE_TUMBLE_DRYER, TYPE_DISHWASHER, TYPE_WASHER_DRYER}
SPIN_TYPES = {TYPE_WASHING_MACHINE, TYPE_WASHER_DRYER}
DRYING_TYPES = {TYPE_TUMBLE_DRYER, TYPE_WASHER_DRYER}
WATER_TYPES = {TYPE_WASHING_MACHINE, TYPE_DISHWASHER, TYPE_WASHER_DRYER}

# processAction values of PUT /devices/{id}/actions
ACTION_START = 1
ACTION_STOP = 2
ACTION_PAUSE = 3
