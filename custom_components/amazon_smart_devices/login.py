"""Two-step Amazon login: credentials first, one-time code second.

``aioamazondevices`` exposes a single ``login_mode_interactive(otp_code)``
call that posts the password and the code back to back, so the code has to be
typed before Amazon has even looked at the password. Amazon's own sign-in
works the other way round: password, then a code page. This module splits the
library's login at that seam so the config flow can do the same.

It adapts the library's reviewed private login steps (see
``login_mode_interactive`` and ``_login_mode_interactive_oauth`` in
``aioamazondevices/login.py``). To make that safe, it only runs when the
library's login code is exactly the reviewed code: a source
fingerprint of the reviewed library login module is compared at runtime. On any mismatch
``supported`` is False and callers use ``OneShotLogin``, which defers to the
library's public API and only differs in that the password is checked
together with the code instead of before it.

No Home Assistant imports here, so ``scripts/discover.py`` can use it too.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
from typing import TYPE_CHECKING, Any

from aioamazondevices.exceptions import CannotAuthenticate, CannotConnect
from aioamazondevices.security import RETAIL_HOSTS, validate_https_url

if TYPE_CHECKING:
    from aioamazondevices.api import AmazonEchoApi
    from bs4 import BeautifulSoup
    from yarl import URL

_LOGGER = logging.getLogger(__name__)

# SHA-256 of the reviewed hardened library login module (normalized LF).
MIRRORED_LOGIN_FINGERPRINT = (
    "15c350e0f541aab76b906e0ab681a5fd4bbb6c4a24d909b796ce75ad83aca3c1"
)
_REQUIRED_PRIVATE = (
    "_create_code_verifier",
    "_oauth_login",
    "_get_request_from_soup",
    "_get_inputs_from_soup",
    "_extract_code_from_url",
    "_register_device",
    "_domain_refresh_auth_cookies",
    "_register_device_capabilities",
    "obtain_account_customer_id",
)

OTP_INPUT_ID = "auth-mfa-otpcode"
CAPTCHA_FORM_IDS = ("cvf-aamation-challenge-form", "auth-captcha-image-container")


class InvalidCredentials(CannotAuthenticate):
    """Amazon rejected the email or password."""


class InvalidOtp(CannotAuthenticate):
    """Amazon rejected the one-time code; a new one may be entered."""


class CaptchaRequired(CannotAuthenticate):
    """Amazon answered with a captcha instead of the code page."""


class OtpPageMissing(CannotAuthenticate):
    """Password accepted but no code page (2-Step Verification off, or an
    unsupported challenge such as approve-on-phone)."""


def login_fingerprint() -> str | None:
    """Return a source digest independent of Python AST version."""
    try:
        from aioamazondevices import login as lib_login  # noqa: PLC0415

        source = inspect.getsource(lib_login)
    except (ImportError, OSError, TypeError):
        return None
    return hashlib.sha256(source.replace("\r\n", "\n").encode()).hexdigest()


def two_step_supported() -> bool:
    """Return True if the installed library matches the mirrored login code."""
    return login_fingerprint() == MIRRORED_LOGIN_FINGERPRINT


class TwoStepLogin:
    """Password first, code second, on one AmazonEchoApi instance.

    The instance (and its aiohttp session cookies) must live from
    ``async_submit_credentials`` until ``async_submit_otp`` returns.
    """

    supported = True

    def __init__(self, api: AmazonEchoApi) -> None:
        """Wrap an AmazonEchoApi built with the user's email and password."""
        self._api = api
        self._verifier: bytes | None = None
        self._otp_page: BeautifulSoup | None = None
        self._otp_url: URL | None = None
        self._started = False

    def discard(self) -> None:
        """Release credentials and transient challenge references."""
        self._api._session_state_data.clear_login_password()  # noqa: SLF001
        self._otp_page = None
        self._otp_url = None
        self._verifier = None
        self._started = True

    def _remember_challenge(self, soup: BeautifulSoup, url: URL) -> None:
        """Validate the actual OTP form and its response URL."""
        try:
            trusted = validate_https_url(url, allowed_hosts=RETAIL_HOSTS)
        except CannotConnect:
            raise CannotAuthenticate("Untrusted Amazon OTP page") from None
        page = _classify_after_password(soup)
        self._api.login._get_request_from_soup(page, trusted)  # noqa: SLF001
        self._otp_page = page
        self._otp_url = trusted

    async def async_submit_credentials(self) -> None:
        """Post credentials once, clearing the password on every exit."""
        if self._started:
            raise CannotAuthenticate("Start a new Amazon login")
        self._started = True
        login = self._api.login
        try:
            self._verifier = login._create_code_verifier()  # noqa: SLF001
            url, soup = await login._oauth_login(self._verifier)  # noqa: SLF001
            if soup.find("form", id="cvf-aamation-challenge-form"):
                _LOGGER.debug("Captcha challenge found, retrying with Japanese")
                url, soup = await login._oauth_login(  # noqa: SLF001
                    self._verifier, registration_language="ja_JP"
                )
            self._remember_challenge(soup, url)
        finally:
            self._api._session_state_data.clear_login_password()  # noqa: SLF001
            if self._otp_page is None:
                self.discard()

    async def async_submit_otp(self, otp_code: str) -> dict[str, Any]:
        """Submit a code once; only a validated new challenge permits retry."""
        if self._otp_page is None or self._otp_url is None or self._verifier is None:
            raise CannotAuthenticate("Credentials step has not completed")
        if not otp_code.strip():
            raise InvalidOtp("Amazon one-time code is required")

        login = self._api.login
        wrapper = self._api._http_wrapper  # noqa: SLF001
        state = self._api._session_state_data  # noqa: SLF001
        retry = False
        try:
            method, url = login._get_request_from_soup(  # noqa: SLF001
                self._otp_page, self._otp_url
            )
            inputs = login._get_inputs_from_soup(self._otp_page)  # noqa: SLF001
            inputs["otpCode"] = otp_code.strip()
            inputs["mfaSubmit"] = "Submit"
            inputs["rememberDevice"] = "false"
            try:
                soup, resp = await wrapper.session_request(
                    method=method, url=url, input_data=inputs, fail_fast=True
                )
            finally:
                del inputs, otp_code

            # A malformed or off-origin callback containing a code is terminal.
            if "openid.oa2.authorization_code" not in resp.url.query and soup.find(
                "input", id=OTP_INPUT_ID
            ):
                self._remember_challenge(soup, resp.url)
                retry = True
                raise InvalidOtp("Amazon rejected the one-time code")
            auth_code = login._extract_code_from_url(resp.url)  # noqa: SLF001
            registration = {
                "authorization_code": auth_code,
                "code_verifier": self._verifier,
                "domain": state.domain,
            }
            self.discard()
            try:
                login_data = await login._register_device(registration)  # noqa: SLF001
            finally:
                del registration, auth_code
            state.login_stored_data = login_data
            await login._domain_refresh_auth_cookies()  # noqa: SLF001
            await login._register_device_capabilities()  # noqa: SLF001
            await login.obtain_account_customer_id()
            state.login_stored_data.update(
                {"site": state.retail_site_url.human_repr().rstrip("/")}
            )
            return state.login_stored_data
        finally:
            if not retry:
                self.discard()


class OneShotLogin:
    """Fallback with the same two-call shape over the library's public API.

    The password is held until the code arrives and both go to Amazon
    together, so a wrong password is only reported after the code step.
    """

    supported = False

    def __init__(self, api: AmazonEchoApi) -> None:
        """Wrap an AmazonEchoApi built with the user's email and password."""
        self._api = api
        self._used = False

    def discard(self) -> None:
        """Release the password and prevent reuse."""
        self._api._session_state_data.clear_login_password()  # noqa: SLF001
        self._used = True

    async def async_submit_credentials(self) -> None:
        """Nothing to send yet."""
        if self._used:
            raise CannotAuthenticate("Start a new Amazon login")

    async def async_submit_otp(self, otp_code: str) -> dict[str, Any]:
        """Run the library's single-call interactive login."""
        if self._used:
            raise CannotAuthenticate("Start a new Amazon login")
        self._used = True
        try:
            return await self._api.login.login_mode_interactive(otp_code.strip())
        finally:
            self.discard()


def create_login(api: AmazonEchoApi) -> TwoStepLogin | OneShotLogin:
    """Return the two-step login if the library matches, else the fallback."""
    if two_step_supported() and all(
        hasattr(api.login, name) for name in _REQUIRED_PRIVATE
    ):
        return TwoStepLogin(api)
    _LOGGER.warning(
        "Installed aioamazondevices login code differs from the version this "
        "integration mirrors (fingerprint %s); using one-shot login",
        login_fingerprint(),
    )
    return OneShotLogin(api)


def _classify_after_password(soup: BeautifulSoup) -> BeautifulSoup:
    """Return the code page, or raise the reason Amazon did not show it."""
    form = soup.find("form", {"name": "signIn"}) or soup.find("form")
    if form is not None and form.find("input", id=OTP_INPUT_ID):
        return soup
    if any(soup.find(id=form_id) for form_id in CAPTCHA_FORM_IDS):
        raise CaptchaRequired("Amazon requested a captcha")
    if soup.find(id="auth-error-message-box") or soup.find(
        "input", {"name": "password"}
    ):
        raise InvalidCredentials("Amazon rejected the email or password")
    raise OtpPageMissing("Amazon did not show a one-time code page")
