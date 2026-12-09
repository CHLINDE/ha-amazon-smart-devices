"""Tests for the two-step login split."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aioamazondevices.exceptions import CannotAuthenticate
from bs4 import BeautifulSoup
import pytest
from yarl import URL

from custom_components.amazon_smart_devices import login as login_mod
from custom_components.amazon_smart_devices.login import (
    MIRRORED_LOGIN_FINGERPRINT,
    CaptchaRequired,
    InvalidCredentials,
    InvalidOtp,
    OneShotLogin,
    OtpPageMissing,
    TwoStepLogin,
    _classify_after_password,
    create_login,
    login_fingerprint,
)

OTP_PAGE = """<form name="signIn" method="post" action="https://www.amazon.com/ap/signin">
<input type="hidden" name="appActionToken" value="tok">
<input id="auth-mfa-otpcode" name="otpCode"></form>"""
PASSWORD_PAGE = """<div id="auth-error-message-box">Your password is incorrect</div>
<form name="signIn"><input name="email"><input name="password" type="password"></form>"""
CAPTCHA_PAGE = '<form id="cvf-aamation-challenge-form"></form>'
APPROVE_PAGE = "<div>Approve the notification sent to your phone</div>"


def soup(html: str) -> BeautifulSoup:
    """Parse HTML the way aioamazondevices does."""
    return BeautifulSoup(html, "html.parser")


def test_fingerprint_matches_installed_library() -> None:
    """Drift guard: fails when the reviewed library login source changes.

    If this fails after a library upgrade, diff aioamazondevices/login.py
    against login.py here, re-sync, then update MIRRORED_LOGIN_FINGERPRINT.
    Until then the integration safely uses the one-shot fallback.
    """
    assert login_fingerprint() == MIRRORED_LOGIN_FINGERPRINT


@pytest.mark.parametrize(
    ("html", "error"),
    [
        (PASSWORD_PAGE, InvalidCredentials),
        (CAPTCHA_PAGE, CaptchaRequired),
        (APPROVE_PAGE, OtpPageMissing),
    ],
)
def test_classify_after_password_errors(html: str, error: type[Exception]) -> None:
    """Each non-code page maps to a distinct, user-actionable error."""
    with pytest.raises(error):
        _classify_after_password(soup(html))


def test_classify_after_password_otp_page() -> None:
    """The code page is returned for the next step."""
    page = soup(OTP_PAGE)
    assert _classify_after_password(page) is page


def _api(responses: list[tuple[BeautifulSoup, Any]]) -> MagicMock:
    """Build an AmazonEchoApi double whose login helpers are the real ones."""
    from aioamazondevices.login import AmazonLogin  # noqa: PLC0415

    api = MagicMock()
    real = AmazonLogin.__new__(AmazonLogin)
    login = api.login
    login._create_code_verifier = MagicMock(return_value=b"verifier")
    login._get_request_from_soup = real._get_request_from_soup
    login._get_inputs_from_soup = real._get_inputs_from_soup
    login._extract_code_from_url = real._extract_code_from_url
    login._register_device = AsyncMock(return_value={"customer_info": {"user_id": "u"}})
    login._domain_refresh_auth_cookies = AsyncMock()
    login._register_device_capabilities = AsyncMock()
    login.obtain_account_customer_id = AsyncMock()
    api._http_wrapper.session_request = AsyncMock(side_effect=responses)
    api._session_state_data = SimpleNamespace(
        domain="com",
        retail_site_url=URL("https://www.amazon.com/"),
        login_stored_data={},
        clear_login_password=MagicMock(),
    )
    return api


def _resp(url: str) -> SimpleNamespace:
    return SimpleNamespace(url=URL(url))


async def test_two_step_happy_path() -> None:
    """Credentials, then code, then the library's registration sequence."""
    landing = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=AUTH"
    api = _api([(soup(""), _resp(landing))])
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://www.amazon.com/ap/signin"), soup(OTP_PAGE))
    )
    two_step = TwoStepLogin(api)

    await two_step.async_submit_credentials()
    api._http_wrapper.session_request.assert_not_called()  # no code sent yet
    api._session_state_data.clear_login_password.assert_called()

    data = await two_step.async_submit_otp(" 123456 ")
    sent = api._http_wrapper.session_request.call_args.kwargs
    assert sent["fail_fast"] is True
    assert sent["method"] == "post"
    assert sent["url"] == URL("https://www.amazon.com/ap/signin")
    assert sent["input_data"] == {
        "appActionToken": "tok",
        "otpCode": "123456",
        "mfaSubmit": "Submit",
        "rememberDevice": "false",
    }
    api.login._register_device.assert_awaited_once_with(
        {"authorization_code": "AUTH", "code_verifier": b"verifier", "domain": "com"}
    )
    api.login._domain_refresh_auth_cookies.assert_awaited_once()
    api.login._register_device_capabilities.assert_awaited_once()
    api.login.obtain_account_customer_id.assert_awaited_once()
    assert data == {"customer_info": {"user_id": "u"}, "site": "https://www.amazon.com"}
    assert two_step._verifier is None
    assert two_step._otp_page is None
    assert two_step._otp_url is None
    with pytest.raises(CannotAuthenticate):
        await two_step.async_submit_otp("123456")


async def test_two_step_captcha_retries_in_japanese_then_succeeds() -> None:
    """Mirror the library: captcha -> retry with ja_JP once."""
    api = _api([])
    api.login._oauth_login = AsyncMock(
        side_effect=[
            (URL("https://www.amazon.com/ap/signin"), soup(CAPTCHA_PAGE)),
            (URL("https://www.amazon.com/ap/signin"), soup(OTP_PAGE)),
        ]
    )
    await TwoStepLogin(api).async_submit_credentials()
    assert api.login._oauth_login.await_args_list[1].kwargs == {
        "registration_language": "ja_JP"
    }


async def test_two_step_wrong_code_then_retry() -> None:
    """A rejected code keeps the new code page so the next code can be tried."""
    retry_page = OTP_PAGE.replace('value="tok"', 'value="tok2"')
    landing = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=AUTH"
    api = _api(
        [
            (soup(retry_page), _resp("https://www.amazon.com/ap/mfa")),
            (soup(""), _resp(landing)),
        ]
    )
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://www.amazon.com/ap/signin"), soup(OTP_PAGE))
    )
    two_step = TwoStepLogin(api)
    await two_step.async_submit_credentials()

    with pytest.raises(InvalidOtp):
        await two_step.async_submit_otp("000000")
    api.login._register_device.assert_not_called()

    await two_step.async_submit_otp("123456")
    second = api._http_wrapper.session_request.call_args.kwargs["input_data"]
    assert second["appActionToken"] == "tok2"


async def test_otp_before_credentials_is_refused() -> None:
    """Calling the steps out of order is an error, not a half login."""
    with pytest.raises(CannotAuthenticate):
        await TwoStepLogin(MagicMock()).async_submit_otp("1")


async def test_create_login_falls_back_on_drift() -> None:
    """Any library drift selects the public one-shot login."""
    api = MagicMock()
    assert isinstance(create_login(api), TwoStepLogin)
    with patch.object(login_mod, "MIRRORED_LOGIN_FINGERPRINT", "different"):
        fallback = create_login(api)
    assert isinstance(fallback, OneShotLogin)

    api.login.login_mode_interactive = AsyncMock(return_value={"ok": 1})
    await fallback.async_submit_credentials()
    api.login.login_mode_interactive.assert_not_called()
    assert await fallback.async_submit_otp(" 42 ") == {"ok": 1}
    api.login.login_mode_interactive.assert_awaited_once_with("42")


@pytest.mark.parametrize(
    "error", [CannotAuthenticate("synthetic"), asyncio.CancelledError()]
)
async def test_credentials_failure_discards_password_and_challenge(
    error: BaseException,
) -> None:
    """An interrupted credentials step cannot be resumed."""
    api = _api([])
    api.login._oauth_login = AsyncMock(side_effect=error)
    login = TwoStepLogin(api)
    with pytest.raises(type(error)):
        await login.async_submit_credentials()
    api._session_state_data.clear_login_password.assert_called()
    assert login._verifier is None
    assert login._otp_page is None
    with pytest.raises(CannotAuthenticate):
        await login.async_submit_credentials()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/ap/maplanding?openid.oa2.authorization_code=AUTH",
        "https://www.amazon.com/ap/signin?openid.oa2.authorization_code=AUTH",
        "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=AUTH&openid.oa2.authorization_code=OTHER",
    ],
)
async def test_invalid_callback_discards_attempt(url: str) -> None:
    """Do not register against a malformed callback."""
    api = _api([(soup(OTP_PAGE), _resp(url))])
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://www.amazon.com/ap/signin"), soup(OTP_PAGE))
    )
    login = TwoStepLogin(api)
    await login.async_submit_credentials()
    with pytest.raises(CannotAuthenticate):
        await login.async_submit_otp("123456")
    api.login._register_device.assert_not_called()
    assert login._verifier is None
    assert login._otp_page is None


async def test_relative_otp_form_uses_response_url() -> None:
    """Resolve relative form actions against the actual OTP response URL."""
    page = OTP_PAGE.replace("https://www.amazon.com/ap/signin", "submit")
    api = _api(
        [
            (
                soup(""),
                _resp(
                    "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=AUTH"
                ),
            )
        ]
    )
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://www.amazon.com/ap/mfa/challenge"), soup(page))
    )
    login = TwoStepLogin(api)
    await login.async_submit_credentials()
    await login.async_submit_otp("123456")
    assert api._http_wrapper.session_request.await_args.kwargs["url"] == URL(
        "https://www.amazon.com/ap/mfa/submit"
    )


async def test_invalid_otp_form_origin_is_rejected() -> None:
    """An attacker-controlled form action cannot receive the code."""
    api = _api([])
    api.login._oauth_login = AsyncMock(
        return_value=(
            URL("https://www.amazon.com/ap/signin"),
            soup(OTP_PAGE.replace("www.amazon.com", "example.invalid")),
        )
    )
    login = TwoStepLogin(api)
    with pytest.raises(CannotAuthenticate):
        await login.async_submit_credentials()
    assert login._verifier is None
    api._http_wrapper.session_request.assert_not_called()


async def test_one_shot_failure_requires_new_instance() -> None:
    """The library clears credentials even when the public login fails."""
    api = _api([])
    api.login.login_mode_interactive = AsyncMock(
        side_effect=CannotAuthenticate("synthetic")
    )
    login = OneShotLogin(api)
    await login.async_submit_credentials()
    with pytest.raises(CannotAuthenticate):
        await login.async_submit_otp("123456")
    api._session_state_data.clear_login_password.assert_called()
    with pytest.raises(CannotAuthenticate):
        await login.async_submit_otp("654321")
    api.login.login_mode_interactive.assert_awaited_once()


@pytest.mark.parametrize("error", [OSError, ImportError, TypeError])
def test_qs01b_unavailable_fingerprint_disables_mirrored_login(
    error: type[Exception],
) -> None:
    """Unavailable source cannot authorize use of the mirrored login."""
    with patch.object(login_mod.inspect, "getsource", side_effect=error("synthetic")):
        assert login_fingerprint() is None
        assert isinstance(create_login(MagicMock()), OneShotLogin)


async def test_qs01b_untrusted_otp_response_url() -> None:
    """An off-origin OTP response cannot receive credentials or an OTP."""
    api = _api([])
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://example.invalid/ap/signin"), soup(OTP_PAGE))
    )
    login = TwoStepLogin(api)
    with pytest.raises(CannotAuthenticate, match="Untrusted Amazon OTP page"):
        await login.async_submit_credentials()
    api._session_state_data.clear_login_password.assert_called()
    api._http_wrapper.session_request.assert_not_called()
    assert login._verifier is None
    assert login._otp_page is None
    assert login._otp_url is None


async def test_qs01b_blank_otp_is_rejected_before_request() -> None:
    """An empty code is rejected without consuming a valid challenge."""
    api = _api([])
    api.login._oauth_login = AsyncMock(
        return_value=(URL("https://www.amazon.com/ap/signin"), soup(OTP_PAGE))
    )
    login = TwoStepLogin(api)
    await login.async_submit_credentials()
    try:
        with pytest.raises(InvalidOtp, match="Amazon one-time code is required"):
            await login.async_submit_otp("   ")
        api._http_wrapper.session_request.assert_not_called()
        assert login._otp_page is not None
        assert login._verifier is not None
    finally:
        login.discard()


async def test_qs01b_discarded_one_shot_cannot_restart() -> None:
    """A discarded one-shot instance must never restart authentication."""
    api = _api([])
    login = OneShotLogin(api)
    login.discard()
    with pytest.raises(CannotAuthenticate, match="Start a new Amazon login"):
        await login.async_submit_credentials()
    api.login.login_mode_interactive.assert_not_called()
    api._session_state_data.clear_login_password.assert_called_once()
