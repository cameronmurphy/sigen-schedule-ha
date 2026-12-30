"""Config flow: email, password, region, and an emailed code if the account needs one."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    MfaChallenge,
    SigenApiError,
    SigenAuthError,
    SigenChallengeExpired,
    SigenClient,
    SigenMfaRequired,
    SigenRateLimited,
    SigenWrongCode,
)
from .const import (
    CONF_MFA,
    CONF_REGION,
    CONF_STATION_ID,
    CONF_TOKENS,
    CONF_USER_DEVICE_ID,
    DOMAIN,
    REGION_LABELS,
)

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
CONF_RESEND = "resend"
CODE_LENGTH = 6

REGION_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[
            SelectOptionDict(value=value, label=label)
            for value, label in REGION_LABELS.items()
        ],
        mode=SelectSelectorMode.DROPDOWN,
    )
)
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Required(CONF_REGION, default="aus"): REGION_SELECTOR,
    }
)
STEP_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR})
STEP_CODE_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_CODE, default=""): str,
        vol.Optional(CONF_RESEND, default=False): bool,
    }
)


class SigenScheduleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setting up, or signing back in to, a Sigenergy account."""

    VERSION = 1

    _client: SigenClient
    _account: dict[str, Any]
    _challenge: MfaChallenge
    _used_code = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_sign_in(user_input, None, errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, _without_password(user_input)
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            account = {
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_REGION: entry.data[CONF_REGION],
            }
            result = await self._async_sign_in(
                account, entry.data.get(CONF_USER_DEVICE_ID), errors
            )
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = "".join(user_input.get(CONF_CODE, "").split())
            if user_input.get(CONF_RESEND):
                result = await self._async_new_code(errors, "code_sent")
                if result is not None:
                    return result
            elif len(code) != CODE_LENGTH or not code.isdecimal():
                errors["base"] = "invalid_code"
            else:
                try:
                    await self._client.async_submit_code(self._challenge, code)
                except SigenWrongCode:
                    errors["base"] = "invalid_code"
                except SigenChallengeExpired:
                    result = await self._async_new_code(errors, "code_expired")
                    if result is not None:
                        return result
                except Exception as err:  # noqa: BLE001
                    errors["base"] = _error_key(err)
                else:
                    self._used_code = True
                    result = await self._async_finish(errors)
                    if result is not None:
                        return result

        return self._show_code_form(errors)

    # ----------------------------------------------------------------- helpers

    def _show_code_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="code",
            data_schema=STEP_CODE_SCHEMA,
            description_placeholders={
                "target": self._challenge.masked_target or "your email address"
            },
            errors=errors or {},
        )

    async def _async_sign_in(
        self,
        account: dict[str, Any],
        user_device_id: str | None,
        errors: dict[str, str],
    ) -> ConfigFlowResult | None:
        """Try the password. None means show the form again with `errors`."""
        self._account = account
        self._used_code = False
        self._client = SigenClient(
            async_get_clientsession(self.hass),
            account[CONF_USERNAME],
            account[CONF_PASSWORD],
            account[CONF_REGION],
            user_device_id=user_device_id,
        )
        try:
            await self._client.async_login()
        except SigenMfaRequired as err:
            self._challenge = err.challenge
            return self._show_code_form()
        except Exception as err:  # noqa: BLE001
            errors["base"] = _error_key(err)
            return None
        return await self._async_finish(errors)

    async def _async_new_code(
        self, errors: dict[str, str], notice: str
    ) -> ConfigFlowResult | None:
        """Signing in again is what makes the cloud email another code."""
        try:
            await self._client.async_login()
        except SigenMfaRequired as err:
            self._challenge = err.challenge
            errors["base"] = notice
            return None
        except Exception as err:  # noqa: BLE001
            errors["base"] = _error_key(err)
            return None
        return await self._async_finish(errors)

    async def _async_finish(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Signed in: find the station and save everything."""
        client = self._client
        try:
            await client.async_fetch_station()
        except Exception as err:  # noqa: BLE001
            errors["base"] = _error_key(err)
            return None

        data = {
            **self._account,
            CONF_STATION_ID: client.station_id,
            CONF_USER_DEVICE_ID: client.user_device_id,
            CONF_TOKENS: client.tokens,
            CONF_MFA: self._used_code,
        }
        await self.async_set_unique_id(str(client.station_id))
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data_updates=data
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=client.station_name or "Sigenergy", data=data
        )


def _without_password(user_input: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (user_input or {}).items() if k != CONF_PASSWORD}


def _error_key(err: Exception) -> str:
    if isinstance(err, SigenAuthError):
        # Nearly always either a typo or the wrong region - ANZ accounts live on
        # `aus`, which is a different shard from `apac`.
        _LOGGER.warning("Sigenergy sign-in refused: %s", err)
        return "invalid_auth"
    if isinstance(err, SigenRateLimited):
        return "rate_limited"
    if isinstance(err, SigenApiError):
        _LOGGER.warning("Sigenergy request failed: %s", err)
    else:
        _LOGGER.error("unexpected error connecting to Sigenergy", exc_info=err)
    return "cannot_connect"
