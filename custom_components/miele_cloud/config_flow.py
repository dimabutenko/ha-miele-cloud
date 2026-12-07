"""Config flow: OAuth2 authorization code grant against Miele."""

from __future__ import annotations

import base64
import json
import logging
import secrets
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import issue_registry as ir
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
    SCOPES,
)
from .mappi_api import (
    MappiApi,
    MappiAuthError,
    MappiError,
    async_get_locale,
    async_request_token,
)
from .mappi_model import authorize_url, code_from_redirect, match_appliances


def _jwt_subject(token: str) -> str | None:
    """Read `sub` from the (unverified) access token to identify the account."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("sub")
    except (IndexError, ValueError, AttributeError):
        return None


class MieleCloudFlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    DOMAIN = DOMAIN

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MieleOptionsFlow()

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(__name__)

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        return {"scope": " ".join(SCOPES)}

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        subject = _jwt_subject(data["token"]["access_token"]) or DOMAIN
        await self.async_set_unique_id(subject)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data_updates=data
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Miele", data=data)


class MieleOptionsFlow(OptionsFlow):
    """Options: the language of names, and the optional login of the Miele app API."""

    def __init__(self) -> None:
        self._login: dict[str, Any] = {}
        self._state = ""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = ["general", "app_login"]
        if CONF_MAPPI in self.config_entry.data:
            options.append("app_logout")
        return self.async_show_menu(step_id="init", menu_options=options)

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        current = self.config_entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
        return self.async_show_form(
            step_id="general",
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

    async def async_step_app_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The country of the Miele account decides where to log in."""
        errors: dict[str, str] = {}
        country = (self.config_entry.data.get(CONF_MAPPI) or {}).get("country")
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
                return await self.async_step_app_code()
        return self.async_show_form(
            step_id="app_login",
            data_schema=vol.Schema({vol.Required(CONF_COUNTRY, default=country): TextSelector()}),
            errors=errors,
        )

    async def async_step_app_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = code_from_redirect(user_input[CONF_REDIRECT_URL], self._state)
            if code is None:
                errors["base"] = "wrong_url"
            else:
                try:
                    await self._finish_login(code)
                except MappiAuthError:
                    errors["base"] = "login_rejected"
                except MappiError:
                    errors["base"] = "cannot_connect"
                except _NoAppliances:
                    errors["base"] = "no_appliances"
                else:
                    return self.async_create_entry(data=dict(self.config_entry.options))
        return self.async_show_form(
            step_id="app_code",
            data_schema=vol.Schema({vol.Required(CONF_REDIRECT_URL): TextSelector()}),
            description_placeholders={
                "url": authorize_url(self._login["authorize_url"], self._state)
            },
            errors=errors,
        )

    async def _finish_login(self, code: str) -> None:
        web = async_get_clientsession(self.hass)
        token = await async_request_token(
            web, self._login["token_url"], {"grant_type": "authorization_code", "code": code}
        )
        login = {**self._login, "token": token, "login_id": secrets.token_hex(8)}
        # The login is only useful for the account whose appliances the integration shows.
        listing = await MappiApi(web, login, DEFAULT_LANGUAGE).list_appliances()
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is not None and not match_appliances(listing, set(coordinator.devices)):
            raise _NoAppliances
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, CONF_MAPPI: login}
        )

    async def async_step_app_logout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="app_logout")
        data = {k: v for k, v in self.config_entry.data.items() if k != CONF_MAPPI}
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        ir.async_delete_issue(self.hass, DOMAIN, "mappi_login")
        return self.async_create_entry(data=dict(self.config_entry.options))


class _NoAppliances(Exception):
    """The logged in account does not have the appliances of this entry."""
