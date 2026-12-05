"""Tests for setup, the coordinator and diagnostics."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import MagicMock, patch

from aioamazondevices.exceptions import (
    CannotAuthenticate,
    CannotConnect,
    CannotRetrieveData,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import aiohttp_client, device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.amazon_smart_devices import async_unload_entry
from custom_components.amazon_smart_devices.api import (
    AlexaGraphQLError,
    AlexaGraphQLResponseError,
    DeviceKind,
)
from custom_components.amazon_smart_devices.const import CONF_LOGIN_DATA, DOMAIN
from custom_components.amazon_smart_devices.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import LOGIN_DATA

THERMO_ID = "amzn1.alexa.endpoint.11111111-2222-3333-4444-555555555555"
PLUG_ID = "amzn1.alexa.endpoint.aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


async def test_setup_registers_device(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Setup logs in, discovers the thermostat, registers it and polls state."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.LOADED

    mock_echo_api.login.login_mode_stored_data.assert_awaited_once()
    device = dr.async_get(hass).async_get_device_by_identifier(
        identifier=(DOMAIN, THERMO_ID),
        config_entry_id=config_entry.entry_id,
    )
    assert device is not None
    assert device.name == "Hallway Thermostat"
    assert device.manufacturer == "Amazon"
    assert device.model == "Amazon Smart Thermostat"

    coordinator = config_entry.runtime_data
    assert coordinator.ids_of(DeviceKind.THERMOSTAT) == [THERMO_ID]
    assert coordinator.ids_of(DeviceKind.SMART_PLUG) == [PLUG_ID]
    assert THERMO_ID in coordinator.data
    mock_client.get.assert_awaited_with([THERMO_ID, PLUG_ID], rich=True)

    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_auth_failure_starts_reauth(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Rejected stored tokens put the entry into reauth."""
    mock_echo_api.login.login_mode_stored_data.side_effect = CannotAuthenticate("x")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_connection_failure_retries(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Network failure at setup -> setup retry."""
    mock_client.list.side_effect = CannotConnect("x")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_rich_query_fallback(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states,
) -> None:
    """A schema-rejected rich query falls back to the minimal one."""
    mock_client.get.side_effect = [
        AlexaGraphQLError([{"message": "Unknown type Setpoint"}]),
        states,
    ]
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coordinator = config_entry.runtime_data
    assert coordinator.rich_state_supported is False
    assert [call.kwargs for call in mock_client.get.await_args_list] == [
        {"rich": True},
        {"rich": False},
    ]

    mock_client.get.reset_mock()
    mock_client.get.side_effect = None
    mock_client.get.return_value = states

    assert await coordinator._async_update_data() == states
    assert mock_client.get.await_args.kwargs == {"rich": False}
    assert coordinator.rich_state_supported is False

    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_diagnostics_redacts(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Diagnostics expose only allowlisted aggregate values."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    text = str(diag)
    assert THERMO_ID not in text
    assert "G0000000000000AB" not in text
    assert PLUG_ID not in text
    assert "user@example.com" not in text
    assert "refresh_token" not in text
    assert diag["endpoint_summary"] == {"LIGHT": 1, "SMARTPLUG": 2, "THERMOSTAT": 1}
    assert diag["device_kinds"] == ["smart_plug", "thermostat"]
    assert diag["state_summary"] == {"reachable": 1, "unreachable": 0, "unknown": 1}
    assert "entry" not in diag
    assert "device_endpoints" not in diag
    assert "device_state" not in diag
    assert "phoenix_devices" not in diag
    assert "Hallway Thermostat" not in text
    assert "Coffee Maker" not in text


@pytest.mark.parametrize(
    "error",
    [
        AlexaGraphQLError([{"message": "Internal server error"}]),
        AlexaGraphQLResponseError(),
        CannotConnect("Synthetic connection failure"),
    ],
)
async def test_coordinator_rejects_non_schema_fallback(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    error: Exception,
) -> None:
    """Non-schema errors must never disable the rich query."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)

    coordinator = config_entry.runtime_data
    mock_client.get.reset_mock()
    mock_client.get.side_effect = error

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.rich_state_supported is True
    assert mock_client.get.await_count == 1
    assert mock_client.get.await_args.kwargs == {"rich": True}

    assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("error", "expected_error"),
    [
        (CannotConnect("Synthetic failure"), UpdateFailed),
        (CannotRetrieveData("Synthetic failure"), UpdateFailed),
        (AlexaGraphQLResponseError(), UpdateFailed),
        (CannotAuthenticate("Synthetic auth failure"), ConfigEntryAuthFailed),
        (
            AlexaGraphQLError([{"message": "Unknown type Setpoint"}]),
            UpdateFailed,
        ),
    ],
)
async def test_failed_fallback_preserves_rich_query(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states,
    error: Exception,
    expected_error: type[Exception],
) -> None:
    """A failed fallback must not persist a query downgrade."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)

    coordinator = config_entry.runtime_data

    mock_client.get.reset_mock()
    mock_client.get.side_effect = [
        AlexaGraphQLError([{"message": "Unknown type Setpoint"}]),
        error,
    ]

    with pytest.raises(expected_error):
        await coordinator._async_update_data()

    assert coordinator.rich_state_supported is True
    assert [call.kwargs for call in mock_client.get.await_args_list] == [
        {"rich": True},
        {"rich": False},
    ]

    mock_client.get.reset_mock()
    mock_client.get.side_effect = None
    mock_client.get.return_value = states

    assert await coordinator._async_update_data() == states
    assert mock_client.get.await_count == 1
    assert mock_client.get.await_args.kwargs == {"rich": True}

    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_refreshed_tokens_persist_as_detached_snapshot(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Persist updated login tokens without retaining unexpected fields or aliases."""
    refreshed = deepcopy(LOGIN_DATA)
    refreshed["access_token"] = "synthetic-refreshed"
    refreshed["password"] = "synthetic-never-persist"
    refreshed["customer_info"]["unexpected"] = "synthetic-never-persist"
    mock_echo_api.login.login_mode_stored_data.return_value = refreshed
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    saved = config_entry.data[CONF_LOGIN_DATA]
    assert saved["access_token"] == "synthetic-refreshed"
    assert "password" not in saved
    assert "unexpected" not in saved["customer_info"]
    refreshed["access_token"] = "synthetic-later"
    refreshed["customer_info"]["user_id"] = "different"
    assert saved["access_token"] == "synthetic-refreshed"
    assert saved["customer_info"] == LOGIN_DATA["customer_info"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_stored_login_wrong_account_does_not_replace_tokens(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """A returned different account cannot overwrite the configured account."""
    mock_echo_api.login.login_mode_stored_data.return_value = {
        "customer_info": {"user_id": "different"},
        "access_token": "synthetic",
    }
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert config_entry.data[CONF_LOGIN_DATA] == LOGIN_DATA
    mock_client.list.assert_not_awaited()


async def test_coordinator_does_not_log_raw_errors(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The caller receives a fixed message without a sensitive exception chain."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    marker = "SYNTHETIC_TOKEN_MARKER"
    mock_client.get.side_effect = CannotConnect(marker)
    with pytest.raises(UpdateFailed) as caught:
        await config_entry.runtime_data._async_update_data()
    assert marker not in str(caught.value)
    assert marker not in caplog.text
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_entry_session_closed_on_unload(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """An unloaded entry does not retain its dedicated HTTP session."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    session = config_entry.runtime_data._session
    assert not session.closed
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert session.closed


async def test_entry_session_closed_on_failed_setup(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """A rejected login cannot leak the session opened for entry setup."""
    mock_echo_api.login.login_mode_stored_data.side_effect = CannotAuthenticate(
        "synthetic"
    )
    session = aiohttp_client.async_create_clientsession(hass)
    connector = session.connector
    assert connector is not None
    session.cookie_jar.update_cookies({"synthetic": "marker"})
    with patch(
        "custom_components.amazon_smart_devices.aiohttp_client.async_create_clientsession",
        return_value=session,
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert session.closed
    assert not connector.closed
    assert len(session.cookie_jar) == 0


async def test_stale_setup_does_not_overwrite_newer_tokens(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    newer = deepcopy(LOGIN_DATA) | {"refresh_token": "newer"}

    async def login_result():
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, CONF_LOGIN_DATA: newer}
        )
        return deepcopy(LOGIN_DATA) | {"refresh_token": "older"}

    mock_echo_api.login.login_mode_stored_data.side_effect = login_result
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.data[CONF_LOGIN_DATA] == newer
    mock_client.list.assert_not_awaited()


async def test_unsuccessful_unload_keeps_entry_session(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    session = config_entry.runtime_data._session
    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ):
        assert not await async_unload_entry(hass, config_entry)
        assert not session.closed
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert session.closed


async def test_diagnostics_uses_only_allowed_cached_data(hass: HomeAssistant) -> None:
    """Unknown keys, identifiers, and arbitrary remote values never enter exports."""
    marker = "SYNTHETIC_DIAGNOSTICS_SECRET"
    entry = MagicMock()
    coordinator = entry.runtime_data
    coordinator.rich_state_supported = True
    coordinator.last_update_success = False
    coordinator.endpoint_summary = {"SMARTPLUG": 1, marker: 2, "THERMOSTAT": True}
    coordinator.kinds = {marker: DeviceKind.SMART_PLUG, "other": marker}
    coordinator.data = {marker: {"unknown": {"secret": marker}}}
    coordinator.devices = {marker: {"friendlyName": marker}}
    entry.as_dict.return_value = {"secret": marker}
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert marker not in str(result)
    assert result["endpoint_summary"] == {"SMARTPLUG": 1, "OTHER": 2}
    assert result["device_kinds"] == ["smart_plug"]
    assert result["state_summary"] == {"reachable": 0, "unreachable": 0, "unknown": 1}
    assert result["rich_state_supported"] is True
    assert result["last_update_success"] is False
    entry.as_dict.assert_not_called()
    coordinator.client.async_get_phoenix.assert_not_called()
