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
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amazon_smart_devices.api import THERMOSTAT_FEATURE
from custom_components.amazon_smart_devices.climate import (
    AmazonThermostat,
    _convert,
    _finite,
    _range_scale,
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


def test_qs01d_temperature_overflow_and_unknown_scale() -> None:
    """Reject non-representable numbers and unsupported temperature scales."""
    assert _finite(10**400) is None
    assert _convert(20, "KELVIN", "CELSIUS") is None
    assert _convert(20, "CELSIUS", "KELVIN") is None
    assert _convert(1e308, "CELSIUS", "FAHRENHEIT") is None


def test_qs01d_range_scale_defensive_schema() -> None:
    """Missing or malformed range metadata must not invent a temperature scale."""
    assert _range_scale(None, "heating") is None
    assert _range_scale({"features": {}}, "heating") is None
    invalid = {
        "features": [
            None,
            {"name": "temperatureSensor"},
            {"name": "thermostat", "properties": None},
            {
                "name": "thermostat",
                "properties": [None, {"name": "targetSetpoint"}],
            },
        ]
    }
    assert _range_scale(invalid, "heating") is None
    minimum = {"value": 5}
    valid = {
        "features": [
            {
                "name": "thermostat",
                "properties": [
                    {
                        "thermostatAllowedTemperatureRangeValue": {
                            "heating": {"minimum": minimum, "maximum": {"value": 30}}
                        }
                    }
                ],
            }
        ]
    }
    assert _range_scale(valid, "heating") is None
    minimum["scale"] = "celsius"
    assert _range_scale(valid, "heating") == "CELSIUS"


async def test_qs01d_restore_last_extra_data(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Restore the previous cooling setpoint from the explicit Celsius schema."""
    extra = RestoredExtraData({"setpoint_scale": "CELSIUS", "cool": 24.0})
    with patch.object(
        AmazonThermostat, "async_get_last_extra_data", AsyncMock(return_value=extra)
    ) as restore:
        await _setup(hass, config_entry)
    restore.assert_awaited_once()
    with patch(SET_FEATURE, AsyncMock(return_value={})) as command:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_HVAC_MODE: HVACMode.COOL},
            blocking=True,
        )
    assert command.await_count == 2
    command.assert_awaited_with(
        THERMO_ID,
        THERMOSTAT_FEATURE,
        "setTargetSetpoint",
        {"targetSetpoint": {"value": pytest.approx(75.2), "scale": "FAHRENHEIT"}},
    )


async def test_qs01d_remembered_values_survive_incomplete_state(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Missing and invalid setpoints do not overwrite known remembered values."""
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    entity = AmazonThermostat(coordinator, THERMO_ID)
    entity.hass = hass
    entity._remember_current()
    before = entity.extra_restore_state_data.as_dict()
    assert before == {"setpoint_scale": "CELSIUS", "heat": 20.0}
    mode = {"name": "thermostatMode", "thermostatModeValue": "HEAT"}
    props = [mode]
    state = {"features": [{"name": "thermostat", "properties": props}]}
    coordinator.data = {**coordinator.data, THERMO_ID: state}
    entity._remember_current()
    mode["thermostatModeValue"] = "AUTO"
    entity._remember_current()
    mode["thermostatModeValue"] = "OFF"
    entity._remember_current()
    entity._remember("heat", (20, "KELVIN"))
    assert entity.extra_restore_state_data.as_dict() == before
    props.extend(
        [
            {"name": "lowerSetpoint", "value": {"value": 20, "scale": "CELSIUS"}},
            {"name": "upperSetpoint", "value": {"value": 24, "scale": "CELSIUS"}},
        ]
    )
    # With no single target, an available pair supplies the reported scale.
    assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.native_target_temperature_low == 20
    assert entity.native_target_temperature_high == 24


async def test_qs01d_hvac_off_and_cooling(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Distinguish a switched-off thermostat from active cooling."""
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    entity = AmazonThermostat(coordinator, THERMO_ID)
    entity.hass = hass
    mode = {"name": "thermostatMode", "thermostatModeValue": "OFF"}
    coordinator.data = {
        **coordinator.data,
        THERMO_ID: {
            "features": [
                {"name": "thermostat", "properties": [mode]},
                {
                    "name": "hvac",
                    "properties": [
                        {"name": "coolerStage", "coolerStageValue": {"value": "ON"}},
                        {
                            "name": "primaryHeaterStage",
                            "primaryHeaterStageValue": {"value": "OFF"},
                        },
                    ],
                },
            ]
        },
    }
    assert entity.hvac_action is HVACAction.OFF
    mode["thermostatModeValue"] = "COOL"
    assert entity.hvac_action is HVACAction.COOLING


async def test_qs01d_overflowing_temperature_limits(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Finite Celsius metadata can still overflow when converted to Fahrenheit."""
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    entity = AmazonThermostat(coordinator, THERMO_ID)
    entity.hass = hass
    state = entity.endpoint_state
    assert state is not None
    state["features"][0]["properties"].append(
        {
            "name": "allowedRange",
            "thermostatAllowedTemperatureRangeValue": {
                "heating": {
                    "minimum": {"value": 5, "scale": "CELSIUS"},
                    "maximum": {"value": 1e308, "scale": "CELSIUS"},
                }
            },
        }
    )
    assert entity._limits("heating") is None
    assert entity.max_temp < 1000


async def test_qs01d_auto_mode_requests_refresh_and_empty_command_is_noop(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Auto needs a cloud refresh; an empty temperature request sends nothing."""
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    entity = AmazonThermostat(coordinator, THERMO_ID)
    entity.hass = hass
    with (
        patch(SET_FEATURE, AsyncMock(return_value={})) as command,
        patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh,
    ):
        await entity.async_set_temperature()
        command.assert_not_awaited()
        await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
        await hass.async_block_till_done()
        command.assert_awaited_once_with(
            THERMO_ID,
            THERMOSTAT_FEATURE,
            "setThermostatMode",
            {"thermostatMode": "AUTO"},
        )
        refresh.assert_awaited_once()
    assert not entity._switching


async def test_qs01d_skip_invalid_or_unchanged_remembered_setpoint(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    """Skip remembered targets outside limits or equal to the current target."""
    await _setup(hass, config_entry)
    entity = AmazonThermostat(config_entry.runtime_data, THERMO_ID)
    entity.hass = hass
    state = entity.endpoint_state
    assert state is not None
    assert entity.native_target_temperature == 68
    with patch(SET_FEATURE, AsyncMock(return_value={})) as command:
        entity._remembered["heat"] = 500.0
        await entity._async_restore_setpoint("HEAT", state)
        command.assert_not_awaited()
        entity._remembered["heat"] = 20.0
        await entity._async_restore_setpoint("HEAT", state)
        command.assert_not_awaited()
    assert entity.endpoint_state is state
