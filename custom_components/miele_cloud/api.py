"""Thin async client for the Miele 3rd party API (v1.1)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import API_BASE, SSE_MAX_SECONDS

_LOGGER = logging.getLogger(__name__)


class MieleAuthError(Exception):
    """The token was rejected and cannot be refreshed."""


class MieleApiError(Exception):
    """The API answered with an error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class MieleApi:
    def __init__(
        self,
        hass: HomeAssistant,
        session: config_entry_oauth2_flow.OAuth2Session,
        language: str | None = None,
    ) -> None:
        self._oauth = session
        self._web = async_get_clientsession(hass)
        # The stream and the poll can both find the token expired at the same moment; two
        # simultaneous refreshes with one refresh token make the second one fail.
        self._refresh_lock = asyncio.Lock()
        # Program/phase names are localised by the `language` query parameter
        # (the Accept-Language header is ignored by the REST endpoints).
        self._language = language

    @property
    def _lang(self) -> dict[str, str] | None:
        return {"language": self._language} if self._language else None

    async def _headers(self, accept: str = "application/json") -> dict[str, str]:
        try:
            async with self._refresh_lock:
                await self._oauth.async_ensure_token_valid()
        except aiohttp.ClientResponseError as err:
            if err.status in (400, 401):
                raise MieleAuthError(str(err)) from err
            raise MieleApiError(err.status, err.message) from err
        return {
            "Authorization": f"Bearer {self._oauth.token['access_token']}",
            "Accept": accept,
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> Any:
        headers = await self._headers()
        async with self._web.request(
            method,
            f"{API_BASE}{path}",
            headers=headers,
            json=json_body,
            params=params,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status == 401:
                raise MieleAuthError("401 Unauthorized")
            if resp.status == 204:
                return None
            if resp.status >= 400:
                raise MieleApiError(resp.status, (await resp.text())[:300])
            return await resp.json(content_type=None)

    async def get_devices(self) -> dict[str, Any]:
        # The full list can take up to a minute when the cloud is slow.
        return await self._request("GET", "/devices", params=self._lang, timeout=60)

    async def get_state(self, device_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/devices/{device_id}/state", params=self._lang)

    async def get_actions(self, device_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/devices/{device_id}/actions")

    async def get_last_used(self, device_id: str) -> list[dict[str, Any]]:
        return await self._request(
            "GET", f"/devices/{device_id}/lastUsedPrograms", params=self._lang
        )

    async def probe(self, path: str) -> dict[str, Any]:
        """A raw GET for the diagnostics: the status and the body, errors included."""
        headers = await self._headers()
        try:
            async with self._web.get(
                f"{API_BASE}{path}", headers=headers, timeout=aiohttp.ClientTimeout(total=60)
            ) as resp:
                text = await resp.text()
                try:
                    body: Any = json.loads(text)
                except ValueError:
                    body = text[:500]
                return {"status": resp.status, "body": body}
        except (TimeoutError, aiohttp.ClientError) as err:
            return {"error": repr(err)}

    async def get_filling_levels(self, device_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/devices/{device_id}/fillingLevels")

    async def get_failure_details(self, device_id: str) -> Any:
        return await self._request("GET", f"/devices/{device_id}/failureDetails")

    async def get_programs(self, device_id: str) -> list[dict[str, Any]]:
        return await self._request("GET", f"/devices/{device_id}/programs")

    async def put_action(self, device_id: str, payload: dict[str, Any]) -> None:
        await self._request("PUT", f"/devices/{device_id}/actions", json_body=payload)

    async def put_program(self, device_id: str, payload: dict[str, Any]) -> None:
        await self._request("PUT", f"/devices/{device_id}/programs", json_body=payload)

    async def stream_events(
        self, max_seconds: int = SSE_MAX_SECONDS
    ) -> AsyncIterator[tuple[str, Any]]:
        """Yield (event, data) from the SSE stream; ends after `max_seconds`.

        Events seen in practice: `devices` ({fab: {ident, state}}), `actions`
        ({fab: actions}) and `ping`.
        """
        headers = await self._headers("text/event-stream")
        if self._language:
            headers["Accept-Language"] = self._language
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=120)
        loop = asyncio.get_running_loop()
        async with self._web.get(
            f"{API_BASE}/devices/all/events", headers=headers, timeout=timeout
        ) as resp:
            if resp.status == 401:
                raise MieleAuthError("401 Unauthorized (events)")
            if resp.status >= 400:
                raise MieleApiError(resp.status, (await resp.text())[:300])
            deadline = loop.time() + max_seconds
            event: str | None = None
            while loop.time() < deadline:
                line = await resp.content.readline()
                if not line:
                    return  # server closed the stream
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith("event:"):
                    event = text[6:].strip()
                elif text.startswith("data:"):
                    payload = text[5:].strip()
                    if event == "ping":
                        yield "ping", None  # heartbeat for the cycle tracker
                        continue
                    if not payload:
                        continue
                    try:
                        yield event or "message", json.loads(payload)
                    except json.JSONDecodeError:
                        _LOGGER.debug("Unparsable SSE payload for %s", event)
                elif text == "":
                    event = None
