"""Thin async client for the mySigen cloud API.

Only covers what this integration needs: authenticate, find the station,
read/write the time-of-use schedule, and read/set the operating mode.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    EP_MODE_ALL,
    EP_MODE_CURRENT,
    EP_MODE_SET,
    EP_SCHEDULE_GET,
    EP_SCHEDULE_SAVE,
    EP_STATION_HOME,
    PERIOD_FIELDS,
    REGION_BASE_URLS,
    TOKEN_ACCESS,
    TOKEN_EXPIRES_AT,
    TOKEN_REFRESH,
)

_LOGGER = logging.getLogger(__name__)

# Mirrors the mySigen web app build. If auth starts failing wholesale, refresh
# these from a capture of the current web app.
WEB_APP_VERSION = "4.5.0"
WEB_APP_BUILD = "1"
WEB_APP_PACKAGE = "sigen_app"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:152.0) "
    "Gecko/20100101 Firefox/152.0"
)

# Static AES key/IV the web app uses to obscure the password before posting it.
# Hardcoded in the app bundle - obfuscation, not security.
_PASSWORD_KEY = b"sigensigensigenp"

# How this client is described when signing in.
DEVICE_TYPE = "web"
DEVICE_NAME = "Home Assistant"

# `code` values from auth/oauth/token, as the web app (4.5.0) interprets them.
CODES_MFA_REQUIRED = {2001, 11005}
CODES_WRONG_CODE = {2003, 11006}
CODES_CHALLENGE_DEAD = {2002, 2004, 2010, 2012, 11007}
CODE_RATE_LIMITED = 2005
# Email delivery failed, MFA service unavailable, app version unsupported. None
# of these mean the credentials are wrong.
CODES_NOT_CREDENTIALS = {2006, 2009, 2017}
# An API call was refused because the access token is no longer accepted.
CODES_TOKEN_REJECTED = {401, 424, 11004}


class SigenAuthError(Exception):
    """Credentials (or region) were rejected."""


class SigenApiError(Exception):
    """The API returned something we could not use."""


class SigenRateLimited(SigenApiError):
    """Too many verification codes requested."""


@dataclass(frozen=True)
class MfaChallenge:
    """A pending emailed-code check."""

    challenge_id: str
    masked_target: str


class SigenMfaRequired(SigenAuthError):
    """The password was accepted, but an emailed code is needed too."""

    def __init__(self, challenge: MfaChallenge) -> None:
        super().__init__("a verification code is required")
        self.challenge = challenge


class SigenWrongCode(SigenAuthError):
    """The verification code was wrong; the challenge can be retried."""


class SigenChallengeExpired(SigenAuthError):
    """The challenge is used up or expired; a new code is needed."""


def new_user_device_id() -> str:
    """An id in the web app's format. Keep it: it identifies this install."""
    return str(int(time.time() * 1000))


def encrypt_password(password: str) -> str:
    """AES-128-CBC with key and IV both 'sigensigensigenp', base64 encoded."""
    padder = sym_padding.PKCS7(128).padder()
    data = padder.update(password.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(_PASSWORD_KEY), modes.CBC(_PASSWORD_KEY)
    ).encryptor()
    return base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode()


class SigenClient:
    """Talks to one Sigenergy cloud region on behalf of one account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        region: str,
        *,
        user_device_id: str | None = None,
        tokens: dict[str, Any] | None = None,
        password_login: bool = True,
        on_tokens: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """`tokens` restores a saved sign-in, and `on_tokens` is called whenever
        it changes. Set `password_login` False for accounts that need an emailed
        code: a background password sign-in can't finish and would only send
        a code nobody can enter."""
        if region not in REGION_BASE_URLS:
            raise ValueError(f"unknown region {region!r}")
        self._session = session
        self._username = username
        self._password = encrypt_password(password)
        self._region = region
        self._base = REGION_BASE_URLS[region]
        self.user_device_id = user_device_id or new_user_device_id()
        self._password_login = password_login
        self._on_tokens = on_tokens
        self._session_id = str(uuid.uuid4())
        tokens = tokens or {}
        self._access_token: str | None = tokens.get(TOKEN_ACCESS)
        self._refresh_token: str | None = tokens.get(TOKEN_REFRESH)
        self._expires_at: float = float(tokens.get(TOKEN_EXPIRES_AT) or 0)
        # Refresh tokens can be single use, so only one renewal may run at once.
        self._auth_lock = asyncio.Lock()
        self.station_id: int | None = None
        self.station_name: str | None = None

    # ---------------------------------------------------------------- headers

    def _headers(
        self, content_type: str, path: str, *, authenticated: bool = True
    ) -> dict[str, str]:
        origin = self._base.rstrip("/").replace("https://api-", "https://app-", 1)
        # The web app sends Date.now() * 1000 - microseconds, not milliseconds.
        ts = str(int(time.time() * 1000) * 1000)
        headers = {
            "Accept": "*/*",
            "Content-Type": content_type,
            "User-Agent": USER_AGENT,
            "Origin": origin,
            "Referer": f"{origin}/",
            "lang": "en_US",
            "client-server": self._region,
            "AUTH-CLIENT-ID": "sigen",
            "VERSION": "RELEASE",
            "sg-app-version": WEB_APP_VERSION,
            "sg-v": WEB_APP_VERSION,
            "sg-bui": WEB_APP_BUILD,
            "sg-env": "1",
            "sg-platform": "web",
            "sg-source": "flutterweb",
            "sg-pkg": WEB_APP_PACKAGE,
            "sg-ts": ts,
            "sg-log-id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{path}{ts}")),
            "sg-session": self._session_id,
        }
        if authenticated and self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    # ------------------------------------------------------------------- auth

    @property
    def tokens(self) -> dict[str, Any]:
        """The current sign-in, in the shape `tokens` accepts."""
        return {
            TOKEN_ACCESS: self._access_token,
            TOKEN_REFRESH: self._refresh_token,
            TOKEN_EXPIRES_AT: self._expires_at,
        }

    def _device_fields(self) -> dict[str, str]:
        fingerprint = f"{DEVICE_TYPE}|{self.user_device_id}".encode()
        return {
            "user_device_id": self.user_device_id,
            "device_type": DEVICE_TYPE,
            "device_name": DEVICE_NAME,
            "device_fingerprint": hashlib.sha256(fingerprint).hexdigest(),
        }

    async def async_login(self) -> None:
        """Sign in with the password.

        Raises SigenMfaRequired if the account needs an emailed code; the cloud
        sends the code as part of this request.
        """
        await self._token_request(
            {
                "scope": "server",
                "grant_type": "password",
                **self._device_fields(),
                "username": self._username,
                "password": self._password,
            }
        )

    async def async_submit_code(self, challenge: MfaChallenge, code: str) -> None:
        """Finish a sign-in that raised SigenMfaRequired."""
        await self._token_request(
            {
                "scope": "server",
                "grant_type": "login_mfa",
                **self._device_fields(),
                "challenge_id": challenge.challenge_id,
                "verification_code": code,
            }
        )

    async def _async_renew(self) -> None:
        """Get a new access token without anyone present."""
        if self._refresh_token:
            try:
                await self._token_request(
                    {
                        "scope": "server",
                        "grant_type": "refresh_token",
                        "refresh_token": self._refresh_token,
                    }
                )
                return
            except SigenAuthError as err:
                # Refresh tokens expire too.
                _LOGGER.debug("saved sign-in was not accepted: %s", err)
        if not self._password_login:
            raise SigenAuthError("the saved sign-in has expired; sign in again")
        try:
            await self.async_login()
        except SigenMfaRequired:
            # That just emailed a code nobody is here to enter. Don't repeat it.
            self._password_login = False
            raise

    async def _token_request(self, data: dict[str, str]) -> None:
        path = "auth/oauth/token"
        status, body = await self._fetch(
            "POST",
            path,
            data=data,
            headers=self._headers(
                "application/x-www-form-urlencoded", path, authenticated=False
            ),
            auth=aiohttp.BasicAuth("sigen", "sigen"),
        )
        if not isinstance(body, dict):
            raise SigenApiError(f"sign-in: unexpected response (HTTP {status})")

        payload = body.get("data")
        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise _sign_in_error(status, body)

        self._access_token = payload["access_token"]
        self._refresh_token = payload.get("refresh_token") or self._refresh_token
        # Renew a minute early so a long poll can't straddle expiry.
        self._expires_at = time.time() + float(payload.get("expires_in") or 3600) - 60
        if self._on_tokens:
            self._on_tokens(self.tokens)

    async def _ensure_token(self, rejected: str | None = None) -> None:
        """Make sure there is a usable access token. `rejected` is one the API
        has just refused, whatever its expiry says."""
        async with self._auth_lock:
            if (
                not self._access_token
                or self._access_token == rejected
                or time.time() >= self._expires_at
            ):
                await self._async_renew()

    # ---------------------------------------------------------------- request

    async def _fetch(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        """One HTTP round trip, with every transport problem as SigenApiError."""
        try:
            async with self._session.request(
                method, self._base + path, **kwargs
            ) as resp:
                return resp.status, await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise SigenApiError(
                f"{method} {path}: {type(err).__name__}: {err}"
            ) from err

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        await self._ensure_token()
        for attempt in range(2):
            token = self._access_token
            status, body = await self._fetch(
                method,
                path,
                headers=self._headers("application/json", path),
                params=params,
                json=json_body,
            )
            code = _as_int(body.get("code")) if isinstance(body, dict) else None
            if attempt or not (status == 401 or code in CODES_TOKEN_REJECTED):
                break
            # The token was revoked before it expired. Renew it and try once more.
            await self._ensure_token(rejected=token)

        if not isinstance(body, dict):
            raise SigenApiError(f"{method} {path}: unexpected response {body!r}")
        code = body.get("code")
        if code != 0:
            raise SigenApiError(
                f"{method} {path}: code={code} msg={body.get('msg')!r}"
            )
        return body.get("data")

    # ------------------------------------------------------------------- API

    async def async_fetch_station(self) -> dict[str, Any]:
        data = await self._request("GET", EP_STATION_HOME) or {}
        self.station_id = data.get("stationId")
        self.station_name = data.get("stationShowName") or data.get("stationName")
        if self.station_id is None:
            raise SigenApiError("station/home returned no stationId")
        return data

    async def async_get_schedule(self) -> list[dict[str, Any]]:
        if self.station_id is None:
            await self.async_fetch_station()
        path = EP_SCHEDULE_GET.format(station_id=self.station_id)
        periods = await self._request("GET", path)
        if not isinstance(periods, list):
            raise SigenApiError(f"expected a list of periods, got {type(periods)}")
        return periods

    async def async_save_schedule(self, periods: list[dict[str, Any]]) -> None:
        """POST the whole schedule. This replaces every period - there is no
        partial update."""
        await self._request(
            "POST", EP_SCHEDULE_SAVE, json_body=self.normalise(periods)
        )

    async def async_get_modes(self) -> dict[str, Any]:
        """Every selectable mode: `defaultWorkingModes` ({label, value}) and
        `energyProfileItems` ({name, profileId}, the user's custom profiles)."""
        if self.station_id is None:
            await self.async_fetch_station()
        data = await self._request(
            "GET", EP_MODE_ALL.format(station_id=self.station_id)
        )
        if not isinstance(data, dict):
            raise SigenApiError(f"expected a dict of modes, got {type(data)}")
        return data

    async def async_get_current_mode(self) -> dict[str, Any]:
        """{currentMode: int, currentProfileId: int}."""
        if self.station_id is None:
            await self.async_fetch_station()
        data = await self._request(
            "GET", EP_MODE_CURRENT.format(station_id=self.station_id)
        )
        if not isinstance(data, dict) or "currentMode" not in data:
            raise SigenApiError(f"unexpected current mode {data!r}")
        return data

    async def async_set_mode(self, mode: int, profile_id: int = -1) -> None:
        await self._request(
            "PUT",
            EP_MODE_SET,
            json_body={
                "stationId": self.station_id,
                "operationMode": mode,
                "profileId": profile_id,
            },
        )

    # ----------------------------------------------------------------- helpers

    def normalise(self, periods: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Coerce read-back periods into exactly the shape batch/save expects."""
        out = []
        for period in periods:
            row = {key: period.get(key) for key in PERIOD_FIELDS}
            row["stationId"] = self.station_id
            row["currType"] = period.get("currType") or 1
            out.append(row)
        return out


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sign_in_error(status: int, body: dict[str, Any]) -> Exception:
    """Turn a refused auth/oauth/token response into the right exception."""
    code = _as_int(body.get("code"))
    msg = f"{body.get('msg') or 'no token in response'} (code {code}, HTTP {status})"
    data = body.get("data")

    if isinstance(data, dict) and data.get("challenge_id"):
        target = data.get("masked_target") or data.get("masked_email") or ""
        return SigenMfaRequired(MfaChallenge(str(data["challenge_id"]), str(target)))
    if code in CODES_MFA_REQUIRED:
        # Log the shape, never the values: this is a sign-in response.
        shape = sorted(data) if isinstance(data, dict) else type(data).__name__
        _LOGGER.error("a code is required, but the challenge was unreadable: %s", shape)
        return SigenApiError(f"sign-in: unreadable verification challenge: {msg}")
    if code in CODES_WRONG_CODE:
        return SigenWrongCode(msg)
    if code in CODES_CHALLENGE_DEAD:
        return SigenChallengeExpired(msg)
    if code == CODE_RATE_LIMITED or status == 429:
        return SigenRateLimited(f"sign-in: {msg}")
    if code in CODES_NOT_CREDENTIALS or status >= 500:
        return SigenApiError(f"sign-in: {msg}")
    return SigenAuthError(f"login failed: {msg}")


def validate_schedule(periods: list[dict[str, Any]]) -> list[str]:
    """The backend expects the periods to tile the whole day, in order.

    Returns a list of problems; empty means it is safe to send.
    """
    if not periods:
        return ["schedule is empty"]

    errors: list[str] = []
    ordered = sorted(periods, key=lambda p: p.get("startTime") or "")

    if ordered[0].get("startTime") != "00:00":
        errors.append(f"day must start at 00:00, got {ordered[0].get('startTime')}")
    if ordered[-1].get("endTime") != "24:00":
        errors.append(f"day must end at 24:00, got {ordered[-1].get('endTime')}")
    for current, nxt in zip(ordered, ordered[1:]):
        if current.get("endTime") != nxt.get("startTime"):
            errors.append(
                f"gap or overlap between {current.get('endTime')} "
                f"and {nxt.get('startTime')}"
            )
    if len(periods) > 24:
        errors.append(f"{len(periods)} periods exceeds the 24 period limit")
    return errors
