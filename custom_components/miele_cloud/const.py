"""Constants for the Miele Cloud integration."""

from __future__ import annotations

DOMAIN = "miele_cloud"

# Fired when a field of the API that was always empty carries data for the first time.
EVENT_NEW_DATA = "miele_cloud_new_data"

API_BASE = "https://api.mcs3.miele.com/v1"
OAUTH2_AUTHORIZE = "https://auth.domestic.miele-iot.com/partner/realms/mcs/protocol/openid-connect/auth"
OAUTH2_TOKEN = "https://auth.domestic.miele-iot.com/partner/realms/mcs/protocol/openid-connect/token"
SCOPES = ["openid", "mcs_thirdparty_read", "mcs_thirdparty_write"]

CONF_LANGUAGE = "language"
DEFAULT_LANGUAGE = "en"
# Languages the API localises program names for (pl works although the spec does not list it).
LANGUAGES = ["en", "pl", "de", "da", "es", "fr", "it", "nb", "nl"]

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
