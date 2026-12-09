"""Regression tests for translated beta setup errors and localization."""

import json
from pathlib import Path
import re
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amazon_smart_devices import async_setup_entry
from custom_components.amazon_smart_devices.climate import _invalid_command
from custom_components.amazon_smart_devices.const import DOMAIN
from custom_components.amazon_smart_devices.library_identity import ReviewedLibraryError

from .conftest import TEST_USERNAME

CREDENTIALS = {CONF_USERNAME: TEST_USERNAME, CONF_PASSWORD: "pw"}


async def test_qs_setup_library_mismatch(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Reject the wrong library before creating an authenticated session."""
    with (
        patch(
            "custom_components.amazon_smart_devices.require_reviewed_library",
            side_effect=ReviewedLibraryError("synthetic-marker"),
        ),
        patch(
            "custom_components.amazon_smart_devices.aiohttp_client.async_create_clientsession"
        ) as create_session,
        pytest.raises(ConfigEntryError) as caught,
    ):
        await async_setup_entry(hass, config_entry)
    create_session.assert_not_called()
    assert caught.value.translation_key == "library_mismatch"
    assert "synthetic-marker" not in str(caught.value)


async def test_qs_flow_library_mismatch(hass: HomeAssistant) -> None:
    """Display an actionable form error without starting a login."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with (
        patch(
            "custom_components.amazon_smart_devices.config_flow.require_reviewed_library",
            side_effect=ReviewedLibraryError("synthetic-marker"),
        ),
        patch(
            "custom_components.amazon_smart_devices.config_flow.AmazonEchoApi"
        ) as api,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CREDENTIALS
        )
    api.assert_not_called()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "library_mismatch"}
    hass.config_entries.flow.async_abort(result["flow_id"])


def test_qs_invalid_thermostat_command() -> None:
    """Invalid input is a translated validation error."""
    error = _invalid_command()
    assert isinstance(error, ServiceValidationError)
    assert error.translation_key == "invalid_thermostat_command"


def test_qs_translation_keys_and_placeholders() -> None:
    """All locales retain the same keys and interpolation placeholders."""
    root = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN

    def leaves(data: dict, prefix: str = "") -> dict[str, set[str]]:
        result = {}
        for key, value in data.items():
            name = f"{prefix}.{key}"
            if isinstance(value, dict):
                result.update(leaves(value, name))
            else:
                assert isinstance(value, str) and value.strip()
                result[name] = set(re.findall(r"\{([a-z_]+)\}", value))
        return result

    strings = leaves(json.loads((root / "strings.json").read_text(encoding="utf-8")))
    for locale in ("en", "de"):
        translation = root / "translations" / f"{locale}.json"
        assert leaves(json.loads(translation.read_text(encoding="utf-8"))) == strings
