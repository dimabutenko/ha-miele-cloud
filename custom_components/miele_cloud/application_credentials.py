"""Application credentials platform: Miele's own OAuth2 provider."""

from homeassistant.components.application_credentials import AuthorizationServer
from homeassistant.core import HomeAssistant

from .const import OAUTH2_AUTHORIZE, OAUTH2_TOKEN


async def async_get_authorization_server(hass: HomeAssistant) -> AuthorizationServer:
    """Return the authorization server (the new Miele provider, not the legacy one)."""
    return AuthorizationServer(authorize_url=OAUTH2_AUTHORIZE, token_url=OAUTH2_TOKEN)


async def async_get_description_placeholders(hass: HomeAssistant) -> dict[str, str]:
    return {
        "developer_url": "https://www.miele.com/developer/get-involved",
        "more_info_url": "https://github.com/dimabutenko/ha-miele-cloud#setup",
    }
