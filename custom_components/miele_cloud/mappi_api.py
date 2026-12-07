"""Client of the Miele app API: GET, POST only for tokens, PATCH only for what the user changes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp

from .mappi_model import CLIENT_ID, REDIRECT_URI, SECTIONS, SseParser, parse_locale

LOCALES_URL = "https://rest-eu.domestic.miele-iot.com/V3/Locales"
USER_AGENT = "Miele@mobile 4.20.0 Android"


class MappiError(Exception):
    """The API could not be reached or answered with an error."""


class MappiAuthError(MappiError):
    """The login of the Miele app API is no longer valid."""


async def async_get_locale(web: aiohttp.ClientSession, country: str) -> dict[str, str]:
    try:
        async with web.get(
            LOCALES_URL, params={"org": country.upper()}, timeout=aiohttp.ClientTimeout(total=20)
        ) as resp:
            if resp.status != 200:
                raise MappiError(f"locales: HTTP {resp.status}")
            locale = parse_locale(await resp.json(content_type=None))
    except (TimeoutError, aiohttp.ClientError, ValueError) as err:
        raise MappiError(f"locales: {type(err).__name__}") from err
    if locale is None:
        raise MappiError("locales: no login endpoints for this country")
    return locale


async def async_request_token(
    web: aiohttp.ClientSession, token_url: str, grant: dict[str, str]
) -> dict[str, Any]:
    data = {"client_id": CLIENT_ID, **grant}
    if grant["grant_type"] == "authorization_code":
        data["redirect_uri"] = REDIRECT_URI
    try:
        async with web.post(
            token_url, data=data, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=30)
        ) as resp:
            status = resp.status
            body = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError) as err:
        raise MappiError(f"token: {type(err).__name__}") from err
    if status in (400, 401):
        raise MappiAuthError(f"token: HTTP {status}")
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        raise MappiError(f"token: HTTP {status}")
    return {
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token") or grant.get("refresh_token"),
        "expires_at": time.time() + int(body.get("expires_in", 3600)),
    }


class MappiApi:
    """`login` holds the endpoints and the token; `save` is called with it after every refresh."""

    def __init__(
        self,
        web: aiohttp.ClientSession,
        login: dict[str, Any],
        language: str,
        save: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._web = web
        self._login = dict(login)
        self._language = f"{language}-{login.get('country', 'DE')}"
        self._save = save
        # Refresh tokens rotate: two streams must not refresh at the same time.
        self._lock = asyncio.Lock()

    async def _token(self) -> str:
        async with self._lock:
            token = self._login["token"]
            if token["expires_at"] - time.time() < 120:
                token = await async_request_token(
                    self._web,
                    self._login["token_url"],
                    {"grant_type": "refresh_token", "refresh_token": token["refresh_token"]},
                )
                self._login["token"] = token
                if self._save:
                    self._save(dict(self._login))
            return token["access_token"]

    async def _headers(self, accept: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {await self._token()}",
            "Accept": accept,
            "Accept-Language": self._language,
            "User-Agent": USER_AGENT,
        }

    @staticmethod
    def _check(resp: aiohttp.ClientResponse) -> None:
        # The path holds the appliance id, so it is never part of a message.
        if resp.status in (401, 403):
            raise MappiAuthError(f"HTTP {resp.status}")
        if resp.status != 200:
            raise MappiError(f"HTTP {resp.status}")

    async def stream(self, path: str, max_seconds: float) -> AsyncIterator[tuple[str, str]]:
        """Yield (event, data) until the server closes the stream or `max_seconds` have passed."""
        headers = await self._headers("text/event-stream")
        # The server sends a heartbeat about every 50 s.
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=180)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_seconds
        parser = SseParser()
        try:
            async with self._web.get(
                f"https://{self._login['rest_host']}{path}",
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                self._check(resp)
                async for chunk in resp.content.iter_any():
                    for event in parser.feed(chunk):
                        yield event
                    if loop.time() >= deadline:
                        return
        except (TimeoutError, aiohttp.ClientError) as err:
            raise MappiError(type(err).__name__) from err

    async def list_appliances(self) -> str:
        """The data of the first event of the appliance list."""
        stream = self.stream("/Appliances", 30)
        try:
            async with asyncio.timeout(40):
                async for event, data in stream:
                    if event == "FULL":
                        return data
        except TimeoutError as err:
            raise MappiError("no appliance list") from err
        finally:
            await stream.aclose()
        raise MappiError("no appliance list")

    def appliance_stream(
        self, appliance_id: str, max_seconds: float
    ) -> AsyncIterator[tuple[str, str]]:
        return self.stream(f"/Appliances/{appliance_id}?verbose={','.join(SECTIONS)}", max_seconds)

    async def write_setting(self, appliance_id: str, setting_id: int, value: Any) -> None:
        """Change one setting of the appliance (the same request the app sends)."""
        path = f"$[?(@.id=='{setting_id}')].value.value"
        await self._patch(f"/Appliances/{appliance_id}/Settings", "replace", path, value)

    async def write_control(
        self, appliance_id: str, control_id: int, path: str, value: Any
    ) -> None:
        """Select a program or one of its options, or run a user request."""
        await self._patch(f"/Appliances/{appliance_id}/Controls/{control_id}", "add", path, value)

    async def _patch(self, route: str, op: str, path: str, value: Any) -> None:
        headers = await self._headers("application/json")
        try:
            async with self._web.patch(
                f"https://{self._login['rest_host']}{route}",
                json=[{"op": op, "path": path, "value": value}],
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as resp:
                if resp.status in (200, 202, 204):
                    return
                # A refusal ("NOT_ADJUSTABLE") is HTTP 403 too, so it says nothing about the login.
                try:
                    reason = (await resp.json(content_type=None)).get("errorId")
                except (ValueError, AttributeError):
                    reason = None
                raise MappiError(f"HTTP {resp.status} {reason or ''}".strip())
        except (TimeoutError, aiohttp.ClientError) as err:
            raise MappiError(type(err).__name__) from err

    async def get_consumption(self, appliance_id: str) -> Any:
        headers = await self._headers("application/json")
        try:
            async with self._web.get(
                f"https://{self._login['rest_host']}/Appliances/{appliance_id}"
                "/AdditionalFeatures/ConsumptionStatistics",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as resp:
                self._check(resp)
                return await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise MappiError(type(err).__name__) from err
