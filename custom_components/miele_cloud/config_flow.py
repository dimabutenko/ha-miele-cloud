"""Config flow: the login of the Miele app, and the language option."""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_COUNTRY,
    CONF_LANGUAGE,
    CONF_MAPPI,
    CONF_REDIRECT_URL,
    DEFAULT_LANGUAGE,
    DOMAIN,
    LANGUAGES,
)
from .mappi_api import (
    MappiApi,
    MappiAuthError,
    MappiError,
    async_get_locale,
    async_request_token,
)
from .mappi_model import ApplianceList, PatchError, authorize_url, code_from_redirect


def _jwt_subject(token: str) -> str | None:
    """Read `sub` from the (unverified) access token to identify the account."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("sub")
    except (IndexError, ValueError, AttributeError):
        return None


class MieleCloudFlowHandler(ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._login: dict[str, Any] = {}
        self._state = ""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MieleOptionsFlow()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The country of the Miele account decides where to log in."""
        errors: dict[str, str] = {}
        country = ""
        if self.source == SOURCE_REAUTH:
            country = (self._get_reauth_entry().data.get(CONF_MAPPI) or {}).get("country") or ""
        country = country or self.hass.config.country or ""
        if user_input is not None:
            country = user_input[CONF_COUNTRY].strip().upper()
            try:
                if len(country) != 2 or not country.isalpha():
                    raise MappiError("not a country code")
                locale = await async_get_locale(async_get_clientsession(self.hass), country)
            except MappiError:
                errors["base"] = "unknown_country"
            else:
                self._login = {"country": country, **locale}
                self._state = secrets.token_hex(16)
                return await self.async_step_code()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_COUNTRY, default=country): TextSelector()}),
            errors=errors,
        )

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = code_from_redirect(user_input[CONF_REDIRECT_URL], self._state)
            if code is None:
                errors["base"] = "wrong_url"
            else:
                try:
                    login, serials = await self._log_in(code)
                except MappiAuthError:
                    errors["base"] = "login_rejected"
                except (MappiError, PatchError):
                    errors["base"] = "cannot_connect"
                else:
                    if not serials:
                        errors["base"] = "no_appliances"
                    elif self.source != SOURCE_REAUTH:
                        return await self._create(login, serials)
                    else:
                        entry = self._get_reauth_entry()
                        known = self._serials_of(entry)
                        if known and not known & serials:
                            errors["base"] = "wrong_account"
                        else:
                            return self.async_update_reload_and_abort(
                                entry, data_updates={CONF_MAPPI: login}
                            )
        return self.async_show_form(
            step_id="code",
            data_schema=vol.Schema({vol.Required(CONF_REDIRECT_URL): TextSelector()}),
            description_placeholders={
                "url": authorize_url(self._login["authorize_url"], self._state)
            },
            errors=errors,
        )

    async def _log_in(self, code: str) -> tuple[dict[str, Any], set[str]]:
        """The login to store, and the serial numbers of the account's appliances."""
        web = async_get_clientsession(self.hass)
        token = await async_request_token(
            web, self._login["token_url"], {"grant_type": "authorization_code", "code": code}
        )
        login = {**self._login, "token": token, "login_id": secrets.token_hex(8)}
        listing = ApplianceList()
        listing.handle("FULL", await MappiApi(web, login, DEFAULT_LANGUAGE).list_appliances())
        return login, set(listing.appliances())

    def _serials_of(self, entry: ConfigEntry) -> set[str]:
        """The appliances an entry has devices for."""
        devices = dr.async_entries_for_config_entry(dr.async_get(self.hass), entry.entry_id)
        return {ident for d in devices for domain, ident in d.identifiers if domain == DOMAIN}

    async def _create(self, login: dict[str, Any], serials: set[str]) -> ConfigFlowResult:
        await self.async_set_unique_id(_jwt_subject(login["token"]["access_token"]) or DOMAIN)
        self._abort_if_unique_id_configured()
        # An entry made with the 3rd party API has another id for the same account.
        if any(self._serials_of(e) & serials for e in self._async_current_entries()):
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(title="Miele", data={CONF_MAPPI: login})


class MieleOptionsFlow(OptionsFlow):
    """The language of names."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        current = self.config_entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LANGUAGE, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=LANGUAGES,
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_LANGUAGE,
                        )
                    )
                }
            ),
        )
