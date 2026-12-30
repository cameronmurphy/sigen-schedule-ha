"""Signing in with an emailed code, and staying signed in afterwards."""

import asyncio
import time
from urllib.parse import parse_qs

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.sigen_schedule.api import SigenClient
from custom_components.sigen_schedule.const import DOMAIN

BASE = "https://api-aus.sigencloud.com/"
ACCOUNT = {"username": "me@example.com", "password": "pw", "region": "aus"}
PERIOD = {
    "startTime": "00:00",
    "endTime": "24:00",
    "dischargeType": 0,
    "maxChargePower": 5,
}


class FakeCloud:
    """Enough of the mySigen cloud: sign-in, renewal and the read endpoints."""

    def __init__(self, mock):
        self.mfa = True
        self.grants: list[dict[str, str]] = []
        self.live_tokens: set[str] = set()
        self.refresh_token = None
        self.challenges = 0
        self.code_result = None
        self.login_result = None
        self.refresh_down = False
        self.station_id = 42
        self.issued = 0
        mock.post(BASE + "auth/oauth/token", side_effect=self.token)
        for path, reply in {
            "device/owner/station/home": lambda: {
                "stationId": self.station_id,
                "stationName": "Home",
            },
            "device/dischargesetting/42": lambda: [PERIOD],
            "device/energy-profile/mode/all/42": lambda: {
                "defaultWorkingModes": [{"label": "TOU", "value": 2}]
            },
            "device/energy-profile/mode/current/42": lambda: {
                "currentMode": 2,
                "currentProfileId": -1,
            },
        }.items():
            mock.get(BASE + path, side_effect=self.reader(reply))

    def reply(self, method, url, body, status=200):
        return AiohttpClientMockResponse(method, url, status=status, json=body)

    def issue(self):
        self.issued += 1
        self.refresh_token = f"refresh-{self.issued}"
        self.live_tokens = {f"access-{self.issued}"}
        return {
            "code": 0,
            "data": {
                "access_token": f"access-{self.issued}",
                "refresh_token": self.refresh_token,
                "expires_in": 43199,
            },
        }

    async def token(self, method, url, data):
        form = dict(data) if not isinstance(data, str) else {
            k: v[0] for k, v in parse_qs(data).items()
        }
        self.grants.append(form)
        await asyncio.sleep(0)
        grant = form["grant_type"]
        if grant == "refresh_token":
            if self.refresh_down:
                return self.reply(method, url, {"code": 500, "msg": "oops"}, 503)
            ok = form["refresh_token"] == self.refresh_token
            body = self.issue() if ok else {"code": 11004, "msg": "invalid", "data": None}
        elif grant == "login_mfa":
            body = self.code_result or self.issue()
        elif self.login_result:
            body = self.login_result
        elif self.mfa:
            self.challenges += 1
            body = {
                "code": 11005,
                "msg": "mfa required",
                "data": {
                    "challenge_id": f"challenge-{self.challenges}",
                    "masked_target": "m***@example.com",
                    "registration_nonce": "n",
                },
            }
        else:
            body = self.issue()
        return self.reply(method, url, body)

    def reader(self, reply):
        async def read(method, url, data):
            headers = self.last_headers()
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            if token not in self.live_tokens:
                return self.reply(method, url, {"code": 401, "msg": "expired"}, 401)
            return self.reply(method, url, {"code": 0, "data": reply()})

        return read

    def kinds(self):
        return [g["grant_type"] for g in self.grants]


@pytest.fixture
def cloud(aioclient_mock):
    fake = FakeCloud(aioclient_mock)
    fake.last_headers = lambda: aioclient_mock.mock_calls[-1][3]
    return fake


def saved_entry(cloud, **extra):
    """An entry that signed in with a code earlier."""
    cloud.issue()
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="42",
        data={
            **ACCOUNT,
            "station_id": 42,
            "user_device_id": "123",
            "mfa": True,
            "tokens": {
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_at": time.time() + 3600,
            },
            **extra,
        },
    )


async def start(hass):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(flow["flow_id"], ACCOUNT)


async def enter(hass, flow, **data):
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
    await hass.async_block_till_done()
    return result


async def test_new_account_with_code(hass, cloud):
    flow = await start(hass)
    assert (flow["type"], flow["step_id"]) == (FlowResultType.FORM, "code")
    assert flow["description_placeholders"]["target"] == "m***@example.com"

    result = await enter(hass, flow, code=" 123 456 ")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    password, code = cloud.grants[:2]
    assert code["challenge_id"] == "challenge-1"
    assert code["verification_code"] == "123456"
    assert code["user_device_id"] == password["user_device_id"]
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["mfa"] is True
    assert entry.data["user_device_id"] == password["user_device_id"]
    # Setup used the saved sign-in rather than asking for another code.
    assert cloud.kinds() == ["password", "login_mfa"]


async def test_account_without_mfa_skips_the_code(hass, cloud):
    cloud.mfa = False
    result = await start(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["mfa"] is False


async def test_wrong_code_can_be_retried(hass, cloud):
    flow = await start(hass)
    cloud.code_result = {"code": 2003, "msg": "wrong", "data": None}
    flow = await enter(hass, flow, code="000000")
    assert flow["errors"] == {"base": "invalid_code"}
    cloud.code_result = None
    result = await enter(hass, flow, code="123456")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert cloud.grants[-1]["challenge_id"] == "challenge-1"


async def test_malformed_code_is_not_sent(hass, cloud):
    flow = await start(hass)
    flow = await enter(hass, flow, code="12ab")
    assert flow["errors"] == {"base": "invalid_code"}
    assert cloud.kinds() == ["password"]


async def test_expired_code_gets_a_new_challenge(hass, cloud):
    flow = await start(hass)
    cloud.code_result = {"code": 2002, "msg": "expired", "data": None}
    flow = await enter(hass, flow, code="123456")
    assert flow["errors"] == {"base": "code_expired"}
    cloud.code_result = None
    await enter(hass, flow, code="654321")
    assert cloud.grants[-1]["challenge_id"] == "challenge-2"


async def test_resend(hass, cloud):
    flow = await start(hass)
    flow = await enter(hass, flow, resend=True)
    assert flow["errors"] == {"base": "code_sent"}
    cloud.login_result = {"code": 2005, "msg": "slow down", "data": None}
    flow = await enter(hass, flow, resend=True)
    assert flow["errors"] == {"base": "rate_limited"}
    # The last challenge that was issued is still the one in use.
    await enter(hass, flow, code="123456")
    assert cloud.grants[-1]["challenge_id"] == "challenge-2"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"code": 1, "msg": "authentication failed", "data": None}, "invalid_auth"),
        ({"code": 2017, "msg": "unsupported", "data": None}, "cannot_connect"),
        ({"code": 11005, "msg": "mfa required", "data": None}, "cannot_connect"),
    ],
)
async def test_refused_password(hass, cloud, body, error):
    cloud.login_result = body
    flow = await start(hass)
    assert (flow["step_id"], flow["errors"]) == ("user", {"base": error})


async def test_restart_reuses_saved_sign_in(hass, cloud):
    entry = saved_entry(cloud)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert cloud.grants == []


async def test_restart_renews_and_saves_the_new_tokens(hass, cloud):
    entry = saved_entry(cloud)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "tokens": {**entry.data["tokens"], "expires_at": 0}},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert cloud.kinds() == ["refresh_token"]
    assert entry.data["tokens"]["refresh_token"] == "refresh-2"
    assert entry.data["tokens"]["expires_at"] > time.time()


async def test_revoked_access_token_is_renewed_once(hass, cloud):
    entry = saved_entry(cloud)
    cloud.live_tokens = set()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert cloud.kinds() == ["refresh_token"]


async def test_outage_during_renewal_retries_without_a_prompt(hass, cloud):
    entry = saved_entry(cloud)
    cloud.live_tokens = set()
    cloud.refresh_down = True
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()
    assert entry.data["tokens"]["refresh_token"] == "refresh-1"


async def test_network_error_retries(hass, aioclient_mock):
    aioclient_mock.post(BASE + "auth/oauth/token", exc=aiohttp.ClientError("down"))
    entry = MockConfigEntry(domain=DOMAIN, data={**ACCOUNT, "station_id": 42})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_expired_sign_in_prompts_without_emailing_a_code(hass, cloud):
    entry = saved_entry(cloud)
    cloud.live_tokens = set()
    cloud.refresh_token = "something else"
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert cloud.kinds() == ["refresh_token"]
    [flow] = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"


async def test_old_entry_prompts_then_signs_in_with_a_code(hass, cloud):
    """What the 0.2.0 entry goes through after updating."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="42", data={**ACCOUNT, "station_id": 42}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # A second restart before signing in must not email another code.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert cloud.kinds() == ["password"]

    [flow] = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH
    flow = await enter(hass, flow, password="pw")
    assert flow["step_id"] == "code"
    result = await enter(hass, flow, code="123456")
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["mfa"] is True
    assert len({g["user_device_id"] for g in cloud.grants}) == 1


async def test_reauth_with_another_station_is_refused(hass, cloud):
    entry = saved_entry(cloud)
    entry.add_to_hass(hass)
    flow = await entry.start_reauth_flow(hass)
    flow = await enter(hass, flow, password="pw")
    cloud.station_id = 99
    result = await enter(hass, flow, code="123456")
    assert result["reason"] == "wrong_account"
    assert entry.data["tokens"]["refresh_token"] == "refresh-1"


async def test_expiry_while_running_starts_a_prompt(hass, cloud):
    entry = saved_entry(cloud)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    cloud.live_tokens = set()
    cloud.refresh_token = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    [flow] = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"


async def test_simultaneous_requests_renew_only_once(hass, cloud):
    cloud.issue()
    saved = []
    client = SigenClient(
        async_get_clientsession(hass),
        "me@example.com",
        "pw",
        "aus",
        tokens={"access_token": "old", "refresh_token": "refresh-1", "expires_at": 0},
        password_login=False,
        on_tokens=saved.append,
    )
    await asyncio.gather(*(client._ensure_token() for _ in range(3)))
    assert cloud.kinds() == ["refresh_token"]
    assert len(saved) == 1
