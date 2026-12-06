"""Tests for the Amazon Smart Thermostat climate entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amazon_smart_devices.api import THERMOSTAT_FEATURE
from custom_components.amazon_smart_devices.climate import (
    AmazonThermostat,
    _restore_remembered,
)

THERMO_ID = "amzn1.alexa.endpoint.11111111-2222-3333-4444-555555555555"
ENTITY_ID = "climate.hallway_thermostat"
SET_FEATURE = (
    "custom_components.amazon_smart_devices.api.AlexaSmartHomeClient.async_set_feature"
)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM  # Alexa reports Fahrenheit
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_state(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Mode, measured temperature and target come from the Alexa state."""
    await _setup(hass, config_entry)
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == HVACMode.HEAT
    assert state.attributes["current_temperature"] == 70
    assert state.attributes[ATTR_TEMPERATURE] == 68


async def test_set_temperature(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """The setpoint goes out in the unit Alexa reports and updates at once."""
    await _setup(hass, config_entry)
    with patch(SET_FEATURE, AsyncMock(return_value={})) as set_feature:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_TEMPERATURE: 72},
            blocking=True,
        )
    set_feature.assert_awaited_once_with(
        THERMO_ID,
        THERMOSTAT_FEATURE,
        "setTargetSetpoint",
        {"targetSetpoint": {"value": 72, "scale": "FAHRENHEIT"}},
    )
    assert hass.states.get(ENTITY_ID).attributes[ATTR_TEMPERATURE] == 72


async def test_set_hvac_mode(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """The mode goes out as setThermostatMode and updates at once."""
    await _setup(hass, config_entry)
    with patch(SET_FEATURE, AsyncMock(return_value={})) as set_feature:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_HVAC_MODE: HVACMode.COOL},
            blocking=True,
        )
    set_feature.assert_awaited_once_with(
        THERMO_ID, THERMOSTAT_FEATURE, "setThermostatMode", {"thermostatMode": "COOL"}
    )
    assert hass.states.get(ENTITY_ID).state == HVACMode.COOL


async def test_command_failure_raises(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """A rejected command surfaces as HomeAssistantError and keeps the state."""
    await _setup(hass, config_entry)
    with (
        patch(SET_FEATURE, AsyncMock(side_effect=ValueError("nope"))),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_TEMPERATURE: 72},
            blocking=True,
        )
    assert hass.states.get(ENTITY_ID).attributes[ATTR_TEMPERATURE] == 68


async def test_auto_mode_and_action_and_limits(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states: dict,
) -> None:
    """Auto maps to heat_cool; stages give the action; limits come from Alexa."""
    features = states[THERMO_ID]["features"]
    thermostat = next(f for f in features if f["name"] == "thermostat")
    next(p for p in thermostat["properties"] if p["name"] == "thermostatMode")[
        "thermostatModeValue"
    ] = "AUTO"
    thermostat["properties"].append(
        {
            "name": "allowedRange",
            "thermostatAllowedTemperatureRangeValue": {
                "heating": {
                    "minimum": {"value": 40, "scale": "FAHRENHEIT"},
                    "maximum": {"value": 87, "scale": "FAHRENHEIT"},
                },
                "cooling": {
                    "minimum": {"value": 55, "scale": "FAHRENHEIT"},
                    "maximum": {"value": 90, "scale": "FAHRENHEIT"},
                },
            },
        }
    )
    features.append(
        {
            "name": "hvac",
            "properties": [
                {"name": "coolerStage", "coolerStageValue": {"value": "OFF"}},
                {
                    "name": "primaryHeaterStage",
                    "primaryHeaterStageValue": {"value": "ON"},
                },
            ],
        }
    )
    thermostat["properties"] += [
        {
            "name": "lowerSetpoint",
            "value": {"value": 68, "scale": "FAHRENHEIT"},
        },
        {
            "name": "upperSetpoint",
            "value": {"value": 76, "scale": "FAHRENHEIT"},
        },
    ]
    await _setup(hass, config_entry)
    state = hass.states.get(ENTITY_ID)
    assert state.state == HVACMode.HEAT_COOL
    assert state.attributes["target_temp_low"] == 68
    assert state.attributes["target_temp_high"] == 76
    assert state.attributes["hvac_action"] == "heating"
    assert state.attributes["min_temp"] == 40
    assert state.attributes["max_temp"] == 87


async def test_fan_mode(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Fan modes go out as mode/setMode on instance 5 and update at once."""
    await _setup(hass, config_entry)
    with patch(SET_FEATURE, AsyncMock(return_value={})) as set_feature:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_FAN_MODE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_FAN_MODE: "circulate"},
            blocking=True,
        )
    set_feature.assert_awaited_once_with(
        THERMO_ID, "mode", "setMode", {"mode": "3"}, instance="5"
    )
    assert hass.states.get(ENTITY_ID).attributes[ATTR_FAN_MODE] == "circulate"


async def test_set_auto_setpoints(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Low/high go out together as lowerSetpoint/upperSetpoint."""
    await _setup(hass, config_entry)
    with patch(SET_FEATURE, AsyncMock(return_value={})) as set_feature:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: ENTITY_ID, "target_temp_low": 70, "target_temp_high": 77},
            blocking=True,
        )
    set_feature.assert_awaited_once_with(
        THERMO_ID,
        THERMOSTAT_FEATURE,
        "setTargetSetpoint",
        {
            "lowerSetpoint": {"value": 70, "scale": "FAHRENHEIT"},
            "upperSetpoint": {"value": 77, "scale": "FAHRENHEIT"},
        },
    )


async def test_mode_switch_restores_remembered_setpoint(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states: dict,
) -> None:
    """Heat and Cool each keep their own setpoint across mode switches."""
    await _setup(hass, config_entry)  # starts in Heat at 68
    with patch(SET_FEATURE, AsyncMock(return_value={})) as set_feature:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_HVAC_MODE: HVACMode.COOL},
            blocking=True,
        )
        # No cool value known yet: only the mode goes out.
        assert set_feature.await_count == 1
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_TEMPERATURE: 76},
            blocking=True,
        )
        set_feature.reset_mock()
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_HVAC_MODE: HVACMode.HEAT},
            blocking=True,
        )
    # Heat goes back to its own 68, not Cool's 76.
    set_feature.assert_awaited_with(
        THERMO_ID,
        THERMOSTAT_FEATURE,
        "setTargetSetpoint",
        {"targetSetpoint": {"value": 68.0, "scale": "FAHRENHEIT"}},
    )
    assert hass.states.get(ENTITY_ID).attributes[ATTR_TEMPERATURE] == 68


def test_restore_setpoint_schema() -> None:
    """Old ambiguous units and malformed values are not restored."""
    assert _restore_remembered({"heat": 68}) == {}
    assert _restore_remembered(None) == {}
    assert _restore_remembered({"setpoint_scale": "FAHRENHEIT", "heat": 68}) == {}
    assert (
        _restore_remembered({"setpoint_scale": "CELSIUS", "heat": True, "cool": "24"})
        == {}
    )
    assert (
        _restore_remembered(
            {"setpoint_scale": "CELSIUS", "heat": float("nan"), "cool": float("inf")}
        )
        == {}
    )
    assert _restore_remembered(
        {"setpoint_scale": "CELSIUS", "heat": 20, "cool": 24, "other": 123}
    ) == {"heat": 20.0, "cool": 24.0}


async def test_mixed_temperature_scales_and_limits(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states: dict,
) -> None:
    """Measured values and advertised limits use the setpoint's native unit."""
    features = states[THERMO_ID]["features"]
    features[1]["properties"][0]["value"] = {"value": 20, "scale": "CELSIUS"}
    features[0]["properties"].append(
        {
            "name": "allowedRange",
            "thermostatAllowedTemperatureRangeValue": {
                "heating": {
                    "minimum": {"value": 5, "scale": "CELSIUS"},
                    "maximum": {"value": 30, "scale": "CELSIUS"},
                },
            },
        }
    )
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    assert entity.native_temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert entity.native_current_temperature == 68
    assert entity.native_target_temperature == 68
    assert entity.min_temp == 41
    assert entity.max_temp == 86
    with patch(SET_FEATURE, AsyncMock(return_value={})) as command:
        await entity.async_set_temperature(temperature=75)
        command.assert_awaited_once_with(
            THERMO_ID,
            THERMOSTAT_FEATURE,
            "setTargetSetpoint",
            {"targetSetpoint": {"value": 75, "scale": "FAHRENHEIT"}},
        )
        command.reset_mock()
        with pytest.raises(HomeAssistantError):
            await entity.async_set_temperature(temperature=87)
        command.assert_not_awaited()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"temperature": float("nan")},
        {"temperature": float("inf")},
        {"temperature": True},
        {"temperature": "72"},
        {"temperature": 1000},
        {"temperature": -1000},
        {"target_temp_low": 72},
        {"target_temp_high": 77},
        {"target_temp_low": 77, "target_temp_high": 70},
        {"temperature": 72, "target_temp_low": 70, "target_temp_high": 77},
    ],
)
async def test_invalid_temperature_does_not_send(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    kwargs: dict,
) -> None:
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    before = entity.endpoint_state
    with (
        patch(SET_FEATURE, AsyncMock(return_value={})) as command,
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_set_temperature(**kwargs)
    command.assert_not_awaited()
    assert entity.endpoint_state is before


async def test_no_reported_scale_does_not_send_temperature(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    coordinator.data = {**coordinator.data, THERMO_ID: {"features": []}}
    entity = AmazonThermostat(coordinator, THERMO_ID)
    entity.hass = hass
    with (
        patch(SET_FEATURE, AsyncMock(return_value={})) as command,
        pytest.raises(HomeAssistantError),
    ):
        await entity.async_set_temperature(temperature=72)
    command.assert_not_awaited()


async def test_invalid_modes_and_unknown_stage(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states: dict,
) -> None:
    props = [
        {"name": "coolerStage", "coolerStageValue": {"value": "OFF"}},
        {
            "name": "primaryHeaterStage",
            "primaryHeaterStageValue": {"value": "UNRECOGNIZED"},
        },
    ]
    states[THERMO_ID]["features"].append({"name": "hvac", "properties": props})
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    assert entity.hvac_action is None
    props[0]["coolerStageValue"]["value"] = "ON"
    props[1]["primaryHeaterStageValue"]["value"] = "ON"
    assert entity.hvac_action is None
    props[0]["coolerStageValue"]["value"] = "OFF"
    assert entity.hvac_action == HVACAction.HEATING
    with patch(SET_FEATURE, AsyncMock(return_value={})) as command:
        with pytest.raises(HomeAssistantError):
            await entity.async_set_hvac_mode("invalid")
        with pytest.raises(HomeAssistantError):
            await entity.async_set_fan_mode("invalid")
        command.assert_not_awaited()


async def test_remembered_setpoint_survives_scale_change(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    states: dict,
) -> None:
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    entity._remember_current()
    assert entity.extra_restore_state_data.as_dict() == {
        "setpoint_scale": "CELSIUS",
        "heat": 20.0,
    }
    props = states[THERMO_ID]["features"][0]["properties"]
    props[0]["thermostatModeValue"] = "COOL"
    props[1]["value"] = {"value": 24, "scale": "CELSIUS"}
    with patch(SET_FEATURE, AsyncMock(return_value={})) as command:
        await entity.async_set_hvac_mode(HVACMode.HEAT)
    assert command.await_count == 2
    command.assert_awaited_with(
        THERMO_ID,
        THERMOSTAT_FEATURE,
        "setTargetSetpoint",
        {"targetSetpoint": {"value": 20.0, "scale": "CELSIUS"}},
    )
    assert entity.native_target_temperature == 20.0


@pytest.mark.parametrize("error_type", [ValueError, RuntimeError])
async def test_climate_command_error_is_sanitized(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    error_type: type[Exception],
) -> None:
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    before = entity.endpoint_state
    marker = "SYNTHETIC_CLIMATE_SECRET"
    with (
        patch(SET_FEATURE, AsyncMock(side_effect=error_type(marker))),
        pytest.raises(HomeAssistantError) as caught,
    ):
        await entity.async_set_temperature(temperature=72)
    error = caught.value
    assert marker not in str(error)
    assert marker not in repr(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert error.translation_placeholders == {"error": "Amazon command failed"}
    assert entity.endpoint_state is before
