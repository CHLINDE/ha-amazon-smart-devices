"""Tests for the two-screen config flow."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aioamazondevices.exceptions import CannotAuthenticate, CannotConnect
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_CODE, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amazon_smart_devices.const import CONF_LOGIN_DATA, DOMAIN
from custom_components.amazon_smart_devices.login import (
    CaptchaRequired,
    InvalidCredentials,
    InvalidOtp,
    OneShotLogin,
    OtpPageMissing,
)

from .conftest import LOGIN_DATA, TEST_USER_ID, TEST_USERNAME

CREDENTIALS = {CONF_USERNAME: TEST_USERNAME, CONF_PASSWORD: "pw"}
CODE = {CONF_CODE: "123456"}


@pytest.fixture(autouse=True)
def no_setup() -> Generator[None]:
    """Don't run entry setup after the flow creates an entry."""
    with patch(
        "custom_components.amazon_smart_devices.async_setup_entry",
        return_value=True,
    ):
        yield


@pytest.fixture
def mock_login() -> Generator[MagicMock]:
    """Patch the two-step login used by the flow."""
    login = MagicMock(supported=True)
    login.async_submit_credentials = AsyncMock()
    login.async_submit_otp = AsyncMock(return_value=LOGIN_DATA)
    with patch(
        "custom_components.amazon_smart_devices.config_flow.create_login",
        return_value=login,
    ):
        yield login


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert set(result["data_schema"].schema) == {CONF_USERNAME, CONF_PASSWORD}
    return result


async def test_two_screen_success(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """Password screen, then code screen, then an entry without the password."""
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    # Password went to Amazon; no code has been asked for or sent yet.
    mock_login.async_submit_credentials.assert_awaited_once()
    mock_login.async_submit_otp.assert_not_called()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "otp"
    assert result["description_placeholders"] == {CONF_USERNAME: TEST_USERNAME}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    mock_login.async_submit_otp.assert_awaited_once_with("123456")
    mock_login.discard.assert_called_once()
    mock_echo_api._session_state_data.clear_login_password.assert_called_once()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == TEST_USERNAME
    assert result["result"].unique_id == TEST_USER_ID
    assert result["data"] == {CONF_USERNAME: TEST_USERNAME, CONF_LOGIN_DATA: LOGIN_DATA}


@pytest.mark.parametrize(
    ("side_effect", "error"),
    [
        (InvalidCredentials("x"), "invalid_auth"),
        (CaptchaRequired("x"), "captcha_required"),
        (OtpPageMissing("x"), "otp_page_missing"),
        (CannotConnect("x"), "cannot_connect"),
        (RuntimeError("x"), "unknown"),
    ],
)
async def test_credentials_errors_stay_on_first_screen(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    side_effect: Exception,
    error: str,
) -> None:
    """Credential problems are reported before any code is requested."""
    mock_login.async_submit_credentials.side_effect = side_effect
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}
    mock_login.discard.assert_called_once()
    mock_login.async_submit_otp.assert_not_called()

    mock_login.async_submit_credentials.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_wrong_code_retry(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A rejected code keeps the user on the code screen for the next code."""
    mock_login.async_submit_otp.side_effect = [InvalidOtp("x"), LOGIN_DATA]
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["step_id"] == "otp"
    assert result["errors"] == {"base": "invalid_otp"}
    mock_login.discard.assert_not_called()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CODE: "654321"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_login.async_submit_credentials.assert_awaited_once()  # not re-sent


async def test_one_shot_fallback_bad_password_returns_to_first_screen(
    hass: HomeAssistant, mock_echo_api: MagicMock, mock_client: MagicMock
) -> None:
    """Fallback mode checks the password with the code; route errors back."""
    mock_echo_api.login.login_mode_interactive.side_effect = CannotAuthenticate("x")
    with patch(
        "custom_components.amazon_smart_devices.config_flow.create_login",
        side_effect=OneShotLogin,
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        assert result["step_id"] == "otp"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "invalid_auth"}

        mock_echo_api.login.login_mode_interactive.side_effect = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("unknown_category", [False, True])
async def test_no_supported_device(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    endpoints: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    unknown_category: bool,
) -> None:
    """Unsupported endpoints abort without exposing arbitrary category strings."""
    marker = "synthetic private category\nsynthetic log line"
    discovered = endpoints[1:3]
    if unknown_category:
        discovered = [
            *discovered,
            {
                "endpointId": "synthetic-extra-endpoint",
                "displayCategories": {"primary": {"value": marker}},
            },
        ]
    mock_client.list.return_value = discovered
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_supported_devices"
    summary = (
        "LIGHT (1), OTHER (1), SMARTPLUG (1)"
        if unknown_category
        else "LIGHT (1), SMARTPLUG (1)"
    )
    assert result["description_placeholders"] == {"summary": summary}
    assert marker not in str(result["description_placeholders"])
    assert marker not in caplog.text
    assert "synthetic private category" not in caplog.text


async def test_already_configured(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Same Amazon account twice aborts."""
    config_entry.add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_two_screens(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Reauth: password screen, then code screen, then fresh tokens."""
    config_entry.add_to_hass(hass)
    new_login = LOGIN_DATA | {"refresh_token": "new"}
    mock_login.async_submit_otp.return_value = new_login

    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert set(result["data_schema"].schema) == {CONF_PASSWORD}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "pw"}
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_LOGIN_DATA] == new_login


async def test_reauth_wrong_account(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Reauth with another account is refused and tokens are kept."""
    config_entry.add_to_hass(hass)
    mock_login.async_submit_otp.return_value = {
        "customer_info": {"user_id": "someone-else"}
    }
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "pw"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert config_entry.data[CONF_LOGIN_DATA] == LOGIN_DATA


async def test_otp_transport_failure_restarts_login(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A failed transport must not reuse a possibly consumed challenge."""
    mock_login.async_submit_otp.side_effect = CannotConnect("synthetic")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}
    mock_login.discard.assert_called_once()
    mock_client.list.assert_not_awaited()


async def test_discovery_failure_does_not_repeat_registration(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A completed OTP cannot be replayed after discovery fails."""
    mock_client.list.side_effect = CannotConnect("synthetic")
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["step_id"] == "user"
    mock_login.discard.assert_called_once()
    mock_login.async_submit_otp.assert_awaited_once()


async def test_unknown_login_error_does_not_log_secret(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown exception messages must not reach logs."""
    marker = "SYNTHETIC_CREDENTIAL_MARKER"
    mock_login.async_submit_credentials.side_effect = RuntimeError(marker)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    assert result["errors"] == {"base": "unknown"}
    assert marker not in caplog.text
    mock_login.discard.assert_called_once()


async def test_invalid_account_id_restarts_flow(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A malformed account identifier must not be persisted."""
    mock_login.async_submit_otp.return_value = {"customer_info": {"user_id": " "}}
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_retrieve_data"}
    mock_client.list.assert_not_awaited()
    mock_login.discard.assert_called_once()


@pytest.mark.parametrize("retry", [False, True])
async def test_owned_login_session_lifetime(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    *,
    retry: bool,
) -> None:
    """Keep the dedicated session only until the OTP attempt is terminal."""
    session = MagicMock()
    session.close = AsyncMock()
    if retry:
        mock_login.async_submit_otp.side_effect = [InvalidOtp("synthetic"), LOGIN_DATA]
    with patch(
        "custom_components.amazon_smart_devices.config_flow.aiohttp_client.async_create_clientsession",
        return_value=session,
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        session.detach.assert_not_called()
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
        if retry:
            assert result["step_id"] == "otp"
            session.detach.assert_not_called()
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], CODE
            )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    session.detach.assert_called_once()
    session.cookie_jar.clear.assert_called_once()
    session.close.assert_not_awaited()


async def test_abandoned_challenge_expires(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """Expiration releases the password reference and closes the flow session."""
    session = MagicMock()
    session.close = AsyncMock()
    with (
        patch(
            "custom_components.amazon_smart_devices.config_flow.aiohttp_client.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.amazon_smart_devices.config_flow.async_call_later",
        ) as schedule,
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        assert result["step_id"] == "otp"
        schedule.assert_called_once()
        assert schedule.call_args.args[1].total_seconds() == 300
        callback = schedule.call_args.args[2]
        await callback(None)
        mock_login.discard.assert_called_once()
        mock_echo_api._session_state_data.clear_login_password.assert_called_once()
        session.detach.assert_called_once()
        session.cookie_jar.clear.assert_called_once()
        session.close.assert_not_awaited()
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
        assert result["step_id"] == "user"
        mock_login.async_submit_otp.assert_not_awaited()


async def test_reauth_credentials_failure_recovers(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Rejected reauth credentials leave existing tokens intact and allow retry."""
    config_entry.add_to_hass(hass)
    mock_login.async_submit_credentials.side_effect = InvalidCredentials("synthetic")
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
    assert config_entry.data[CONF_LOGIN_DATA] == LOGIN_DATA
    mock_login.discard.assert_called_once()
    mock_login.async_submit_otp.assert_not_awaited()
    mock_client.list.assert_not_awaited()

    mock_login.async_submit_credentials.side_effect = None
    renewed = LOGIN_DATA | {"access_token": "synthetic-renewed"}
    mock_login.async_submit_otp.return_value = renewed
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "pw"}
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_LOGIN_DATA] == renewed
    assert CONF_PASSWORD not in config_entry.data


async def test_unsupported_otp_retry_restarts_credentials(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A login without reusable OTP challenge must restart authentication."""
    mock_login.supported = False
    mock_login.async_submit_otp.side_effect = InvalidOtp("synthetic")
    session = MagicMock()
    with patch(
        "custom_components.amazon_smart_devices.config_flow.aiohttp_client.async_create_clientsession",
        return_value=session,
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        assert result["step_id"] == "otp"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "invalid_otp"}
        mock_login.discard.assert_called_once()
        session.cookie_jar.clear.assert_called_once()
        session.detach.assert_called_once()
        mock_client.list.assert_not_awaited()

    mock_login.async_submit_otp.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS
    )
    assert result["step_id"] == "otp"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_USERNAME: TEST_USERNAME, CONF_LOGIN_DATA: LOGIN_DATA}


async def test_stale_expiry_callback_preserves_new_challenge(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    mock_login: MagicMock,
) -> None:
    """A superseded timer cannot discard the current OTP challenge."""
    mock_login.async_submit_otp.side_effect = [InvalidOtp("synthetic"), LOGIN_DATA]
    session = MagicMock()
    with (
        patch(
            "custom_components.amazon_smart_devices.config_flow.aiohttp_client.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.amazon_smart_devices.config_flow.async_call_later",
        ) as schedule,
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
        old_callback = schedule.call_args.args[2]
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CODE)
        assert result["step_id"] == "otp"
        assert result["errors"] == {"base": "invalid_otp"}
        assert schedule.call_count == 2
        assert schedule.call_args.args[2] is not old_callback

        await old_callback(None)
        mock_login.discard.assert_not_called()
        session.detach.assert_not_called()
        session.cookie_jar.clear.assert_not_called()
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CODE: "654321"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        mock_login.async_submit_credentials.assert_awaited_once()
        mock_login.discard.assert_called_once()
        session.detach.assert_called_once()
