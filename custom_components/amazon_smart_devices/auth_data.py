"""Explicit schema for login snapshots owned by Home Assistant.

These values are bearer credentials. They remain sensitive in config entries
and backups; this module does not claim encryption or physical erasure.
"""

from __future__ import annotations

import math
from typing import Any

from aioamazondevices.exceptions import CannotAuthenticate, CannotRetrieveData
from aioamazondevices.security import RETAIL_HOSTS, validate_https_url


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CannotRetrieveData("Invalid Amazon login data")
    return value


def snapshot_login_data(  # noqa: PLR0912
    value: object, *, expected_account: str | None = None
) -> dict[str, Any]:
    """Copy only the fields used by the reviewed library, never the password."""
    if not isinstance(value, dict):
        raise CannotRetrieveData("Invalid Amazon login data")
    customer = value.get("customer_info")
    if not isinstance(customer, dict):
        raise CannotRetrieveData("Invalid Amazon account identifier")
    account = _text(customer.get("user_id"))
    if expected_account is not None and account != expected_account:
        raise CannotAuthenticate("Amazon account identifier mismatch")
    snapshot: dict[str, Any] = {"customer_info": {"user_id": account}}
    if "home_region" in customer:
        snapshot["customer_info"]["home_region"] = _text(customer["home_region"])
    for key in (
        "adp_token",
        "device_private_key",
        "access_token",
        "refresh_token",
        "account_customer_id",
    ):
        if key in value:
            snapshot[key] = _text(value[key])
    if "site" in value:
        site = _text(value["site"])
        validate_https_url(site, allowed_hosts=RETAIL_HOSTS, origin_only=True)
        snapshot["site"] = site
    if "expires" in value:
        expires = value["expires"]
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            raise CannotRetrieveData("Invalid Amazon token expiration")
        try:
            valid = math.isfinite(expires) and expires > 0
        except OverflowError:
            valid = False
        if not valid:
            raise CannotRetrieveData("Invalid Amazon token expiration")
        snapshot["expires"] = expires
    for key, field in (
        ("device_info", "device_serial_number"),
        ("store_authentication_cookie", "cookie"),
    ):
        if key in value:
            nested = value[key]
            if not isinstance(nested, dict):
                raise CannotRetrieveData("Invalid Amazon login data")
            snapshot[key] = {field: _text(nested.get(field))}
    if "website_cookies" in value:
        cookies = value["website_cookies"]
        if not isinstance(cookies, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) for k, v in cookies.items()
        ):
            raise CannotRetrieveData("Invalid Amazon cookie data")
        snapshot["website_cookies"] = dict(cookies)
    return snapshot
