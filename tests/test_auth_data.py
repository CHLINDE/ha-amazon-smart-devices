"""Tests for the persisted credential schema."""

from __future__ import annotations

from aioamazondevices.exceptions import (
    CannotAuthenticate,
    CannotConnect,
    CannotRetrieveData,
)
import pytest

from custom_components.amazon_smart_devices.auth_data import snapshot_login_data


def test_snapshot_contains_only_reviewed_fields() -> None:
    source = {
        "customer_info": {
            "user_id": "synthetic",
            "home_region": "NA",
            "password": "omit",
        },
        "device_info": {"device_serial_number": "synthetic", "extra": "omit"},
        "website_cookies": {"session": "synthetic"},
        "store_authentication_cookie": {"cookie": "synthetic", "extra": "omit"},
        "site": "https://www.amazon.com",
        "access_token": "synthetic",
        "refresh_token": "synthetic",
        "expires": 1234,
        "password": "omit",
        "otp": "omit",
    }
    snap = snapshot_login_data(source, expected_account="synthetic")
    assert "omit" not in repr(snap)
    assert snap["refresh_token"] == "synthetic"
    source["website_cookies"]["session"] = "changed"
    assert snap["website_cookies"]["session"] == "synthetic"


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"customer_info": {}},
        {"customer_info": {"user_id": " "}},
        {"customer_info": {"user_id": "u"}, "refresh_token": []},
        {"customer_info": {"user_id": "u"}, "website_cookies": {"x": []}},
        {"customer_info": {"user_id": "u"}, "expires": float("inf")},
        {"customer_info": {"user_id": "u"}, "device_info": {}},
    ],
)
def test_invalid_snapshot(data: object) -> None:
    with pytest.raises(CannotRetrieveData):
        snapshot_login_data(data)


def test_wrong_account() -> None:
    with pytest.raises(CannotAuthenticate):
        snapshot_login_data({"customer_info": {"user_id": "u"}}, expected_account="v")


def test_untrusted_site() -> None:
    with pytest.raises(CannotConnect):
        snapshot_login_data(
            {"customer_info": {"user_id": "u"}, "site": "https://example.invalid"}
        )


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"expires": True},
        {"expires": "1234"},
        {"expires": 10**400},
        {"device_info": []},
        {"store_authentication_cookie": "invalid"},
    ],
)
def test_qs01b_invalid_expiration_and_nested_fields(
    invalid_fields: dict[str, object],
) -> None:
    """Reject invalid credential metadata before a snapshot can be stored."""
    with pytest.raises(CannotRetrieveData, match="Invalid Amazon"):
        snapshot_login_data({"customer_info": {"user_id": "u"}, **invalid_fields})
