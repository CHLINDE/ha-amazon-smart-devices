"""Thin Alexa Smart Home client for Amazon devices that only work via Alexa.

This module deliberately has NO Home Assistant imports so that:

* ``scripts/discover.py`` can load it standalone (Milestone 1), and
* it maps 1:1 onto a future ``aioamazondevices`` handler when this work is
  upstreamed (see README, "Upstreaming").

Authentication, cookies, CSRF and retries are all delegated to
``aioamazondevices.AmazonEchoApi``. ``aioamazondevices`` only builds devices for
Echo hardware (devices-v2 entries with a MICROPHONE capability, plus the AQM);
every other Alexa Smart Home endpoint -- including the Amazon Smart
Thermostat and Amazon Smart Plug -- is dropped in
``AmazonDeviceHandler.update_devices``. We
therefore issue our own GraphQL queries through the library's authenticated
HTTP wrapper.

The wrapper is a private attribute (``AmazonEchoApi._http_wrapper``). Its
shape has been stable across the 16.x series; all access to it is confined to
``_request`` below so a library change breaks exactly one function.
"""

from __future__ import annotations

import copy
from enum import StrEnum
from http import HTTPMethod
import json
import logging
import math
from typing import TYPE_CHECKING, Any

from aioamazondevices.const.http import REQUEST_AGENT, URI_NEXUS_GRAPHQL
from aioamazondevices.exceptions import CannotRetrieveData
from aioamazondevices.security import ALEXA_HOSTS, validate_https_url

if TYPE_CHECKING:
    from aioamazondevices.api import AmazonEchoApi

_LOGGER = logging.getLogger(__name__)

ENDPOINT_ID_PREFIX = "amzn1.alexa.endpoint."
THERMOSTAT_CATEGORY = "THERMOSTAT"
THERMOSTAT_FEATURE = "thermostat"
SMART_PLUG_CATEGORY = "SMARTPLUG"
POWER_FEATURE = "power"
MODE_FEATURE = "mode"
FAN_INSTANCE = "5"
AMAZON_MANUFACTURER = "amazon"


class DeviceKind(StrEnum):
    """Device types this integration supports."""

    THERMOSTAT = "thermostat"
    SMART_PLUG = "smart_plug"


# ---------------------------------------------------------------------------
# GraphQL documents
#
# Every field and fragment type below is already used in production either by
# aioamazondevices (listEndpoints, Reachability, TemperatureSensor,
# RangeValue, error/accuracy/timeOfSample) or by homebridge-alexa-smarthome /
# ha-alexa-smarthome (Setpoint, ThermostatMode, ToggleState, Power,
# operations, RangeConfiguration). An unknown fragment type makes the whole
# query fail, so nothing speculative goes in the rich query; ``__typename``
# on every property is what reveals anything we are not yet mapping.
# ---------------------------------------------------------------------------

QUERY_LIST_ENDPOINTS = """
query listAllEndpoints {
  listEndpoints(listEndpointsInput: { includeHouseholdDevices: true }) {
    endpoints {
      endpointId: id
      friendlyNameObject { value { text } }
      manufacturer { value { text } }
      model { value { text } }
      serialNumber { value { text } }
      softwareVersion { value { text } }
      enablement
      displayCategories {
        all { value }
        primary { value }
      }
      alexaEnabledMetadata { category capabilities }
      legacyIdentifiers {
        dmsIdentifier { deviceType { value { text } } }
        chrsIdentifier { entityId }
      }
      legacyAppliance { applianceId }
      features {
        name
        instance
        operations { name }
        properties { name type __typename }
      }
    }
  }
}
"""

_STATE_FEATURES_RICH = """
  features {
    name
    instance
    properties {
      name
      type
      accuracy
      error { type message }
      __typename
      ... on TemperatureSensor {
        value { value scale }
        timeOfSample
        timeOfLastChange
      }
      ... on Setpoint {
        value { value scale }
      }
      ... on ThermostatMode {
        thermostatModeValue
      }
      ... on ThermostatConfigurationAllowedTemperatureRange {
        thermostatAllowedTemperatureRangeValue {
          heating { minimum { value scale } maximum { value scale } }
          cooling { minimum { value scale } maximum { value scale } }
        }
      }
      ... on Mode {
        modeValue { value }
      }
      ... on HvacCoolerStage {
        coolerStageValue { value }
      }
      ... on HvacPrimaryHeaterStage {
        primaryHeaterStageValue { value }
      }
      ... on RangeValue {
        rangeValue { value }
        timeOfSample
        timeOfLastChange
      }
      ... on ToggleState {
        toggleStateValue
      }
      ... on Power {
        powerStateValue
      }
      ... on Reachability {
        reachabilityStatusValue
        timeOfSample
        timeOfLastChange
      }
    }
    configuration {
      ... on RangeConfiguration {
        friendlyName { value { text } }
      }
    }
  }
"""

_STATE_FEATURES_MINIMAL = """
  features {
    name
    instance
    properties { name type __typename error { type message } }
  }
"""

_QUERY_STATE_TEMPLATE = """
query getEndpointStates($endpointIds: [String]!) {
  listEndpoints(
    listEndpointsInput: {
      latencyTolerance: LOW,
      endpointIds: $endpointIds,
      includeHouseholdDevices: true
    }
  ) {
    endpoints {
      endpointId: id
      friendlyNameObject { value { text } }
      %s
    }
  }
}
"""

QUERY_STATE_RICH = _QUERY_STATE_TEMPLATE % _STATE_FEATURES_RICH
QUERY_STATE_MINIMAL = _QUERY_STATE_TEMPLATE % _STATE_FEATURES_MINIMAL

# Write path (used from Milestone 3). Same mutation the Alexa web app and
# ha-alexa-smarthome use.
MUTATION_SET_FEATURES = """
mutation setEndpointFeatures(
  $featureControlRequests: [FeatureControlRequest!]!
) {
  setEndpointFeatures(
    setEndpointFeaturesInput: { featureControlRequests: $featureControlRequests }
  ) {
    featureControlResponses {
      endpointId
      featureName
      instance
      featureOperationName
      code
    }
    errors { endpointId code }
  }
}
"""


_RICH_FRAGMENT_TYPES = frozenset(
    {
        "TemperatureSensor",
        "Setpoint",
        "ThermostatMode",
        "ThermostatConfigurationAllowedTemperatureRange",
        "Mode",
        "HvacCoolerStage",
        "HvacPrimaryHeaterStage",
        "RangeValue",
        "ToggleState",
        "Power",
        "Reachability",
        "RangeConfiguration",
    }
)

_RICH_SCHEMA_MESSAGES = frozenset(
    message
    for name in _RICH_FRAGMENT_TYPES
    for message in (
        f"Unknown type {name}",
        f"Unknown type '{name}'.",
        f'Unknown type "{name}".',
    )
)


def _is_rich_schema_error(error: Any) -> bool:
    """Recognize a narrowly defined rich-query schema rejection."""
    if not isinstance(error, dict) or error.get("path") is not None:
        return False

    message = error.get("message")

    if not isinstance(message, str) or message not in _RICH_SCHEMA_MESSAGES:
        return False

    extensions = error.get("extensions")

    return extensions is None or (
        isinstance(extensions, dict)
        and extensions.get("code") == "GRAPHQL_VALIDATION_FAILED"
    )


class AlexaGraphQLError(CannotRetrieveData):
    """GraphQL reported an operation error."""

    def __init__(self, errors: list[dict[str, Any]] | None = None) -> None:
        """Expose a bounded and controlled error description."""
        self.error_count = len(errors) if isinstance(errors, list) else 0
        self.schema_incompatible = (
            isinstance(errors, list)
            and bool(errors)
            and all(_is_rich_schema_error(error) for error in errors)
        )
        self.errors = (
            [{"message": "GraphQL operation failed"}] if self.error_count else []
        )
        super().__init__("GraphQL operation failed")


class AlexaGraphQLResponseError(CannotRetrieveData):
    """GraphQL returned an invalid or inconsistent response."""

    def __init__(self) -> None:
        """Expose a controlled structural error description."""
        super().__init__("Invalid GraphQL response")


# ---------------------------------------------------------------------------
# Pure helpers (unit tested, no I/O)
# ---------------------------------------------------------------------------


def _object(value: Any) -> dict[str, Any]:
    """Return a JSON object or an empty object for invalid input."""
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> list[dict[str, Any]]:
    """Return only object entries from a JSON array."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _text(value: Any) -> str | None:
    """Return a nonempty string without coercing other data types."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def _finite_number(value: Any) -> float | None:
    """Return a finite JSON number without coercing other data types."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None

    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None

    return number if math.isfinite(number) else None


def _upper_text(value: Any) -> str | None:
    """Return an uppercase string or None for invalid input."""
    text = _text(value)
    return text.upper() if text is not None else None


def _property_healthy(prop: dict[str, Any]) -> bool:
    """Accept only absent or explicitly null property errors."""
    return prop.get("error") is None


def endpoint_text(endpoint: dict[str, Any], key: str) -> str | None:
    """Return ``endpoint[key].value.text`` or None."""
    metadata = _object(_object(endpoint).get(key))
    return _text(_object(metadata.get("value")).get("text"))


def endpoint_categories(endpoint: dict[str, Any]) -> tuple[str | None, set[str]]:
    """Return (primary category, all categories) of an endpoint."""
    cats = _object(_object(endpoint).get("displayCategories"))
    primary = _text(_object(cats.get("primary")).get("value"))

    all_values = {
        value
        for category in _objects(cats.get("all"))
        if (value := _text(category.get("value"))) is not None
    }

    if primary is not None:
        all_values.add(primary)

    return primary, all_values


def is_thermostat(endpoint: dict[str, Any]) -> bool:
    """Return True if an endpoint looks like a thermostat.

    Checked in order of reliability: the display category Alexa uses to
    render the device, then the presence of a ``thermostat`` feature (covers
    endpoints whose primary category is something else, e.g. a combined
    thermostat/sensor endpoint).
    """
    _, categories = endpoint_categories(endpoint)
    if THERMOSTAT_CATEGORY in categories:
        return True
    return any(
        (f.get("name") or "") == THERMOSTAT_FEATURE
        for f in _objects(_object(endpoint).get("features"))
    )


def is_amazon_made(endpoint: dict[str, Any]) -> bool:
    """Return True if Alexa reports Amazon as the manufacturer."""
    manufacturer = endpoint_text(endpoint, "manufacturer") or ""
    return AMAZON_MANUFACTURER in manufacturer.lower()


def has_feature(endpoint: dict[str, Any], name: str) -> bool:
    """Return True if the endpoint exposes a feature with this name."""
    return any(
        _text(feature.get("name")) == name
        for feature in _objects(_object(endpoint).get("features"))
    )


def is_amazon_smart_plug(endpoint: dict[str, Any]) -> bool:
    """Return True for an Amazon-made smart plug.

    Third-party plugs (Kasa, Wemo, ...) are skipped on purpose: they have
    native Home Assistant integrations that are local and push-based.
    """
    _, categories = endpoint_categories(endpoint)
    return (
        SMART_PLUG_CATEGORY in categories
        and is_amazon_made(endpoint)
        and has_feature(endpoint, POWER_FEATURE)
    )


def device_kind(endpoint: dict[str, Any]) -> DeviceKind | None:
    """Return the supported device type of an endpoint, or None."""
    if is_thermostat(endpoint):
        return DeviceKind.THERMOSTAT
    if is_amazon_smart_plug(endpoint):
        return DeviceKind.SMART_PLUG
    return None


def _properties(state: dict[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    """Yield (feature name, property) pairs from a state endpoint."""
    out: list[tuple[str, dict[str, Any]]] = []

    for feature in _objects(_object(state).get("features")):
        name = _text(feature.get("name"))
        if name is None:
            continue

        for prop in _objects(feature.get("properties")):
            out.append((name, prop))

    return out


def _unique_healthy(properties: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Use a property only if exactly one healthy candidate exists."""
    if len(properties) == 1 and _property_healthy(properties[0]):
        return properties[0]
    return None


def power_state(state: dict[str, Any] | None) -> bool | None:
    """Return True/False for an unambiguous healthy power property."""
    prop = _unique_healthy(
        [
            prop
            for feature, prop in _properties(state)
            if feature == POWER_FEATURE and "powerStateValue" in prop
        ]
    )
    return {"ON": True, "OFF": False}.get(
        _upper_text(_object(prop).get("powerStateValue")) or ""
    )


def _thermostat_property(
    state: dict[str, Any] | None, feature_name: str, prop_name: str
) -> dict[str, Any] | None:
    """Return an unambiguous healthy property of a feature."""
    return _unique_healthy(
        [
            prop
            for feature, prop in _properties(state)
            if feature == feature_name and prop.get("name") == prop_name
        ]
    )


def _temperature(prop: dict[str, Any] | None) -> tuple[float, str] | None:
    """Return a finite temperature with a supported scale."""
    prop = _object(prop)

    if not _property_healthy(prop):
        return None

    value = _object(prop.get("value"))
    number = _finite_number(value.get("value"))
    scale = _upper_text(value.get("scale"))

    if number is None or scale not in ("CELSIUS", "FAHRENHEIT"):
        return None

    return number, scale


def current_temperature(state: dict[str, Any] | None) -> tuple[float, str] | None:
    """Return (value, scale) measured by the thermostat, None if unknown."""
    return _temperature(_thermostat_property(state, "temperatureSensor", "temperature"))


def target_setpoint(state: dict[str, Any] | None) -> tuple[float, str] | None:
    """Return (value, scale) of the single target setpoint, None if unknown."""
    return _temperature(
        _thermostat_property(state, THERMOSTAT_FEATURE, "targetSetpoint")
    )


def auto_setpoints(
    state: dict[str, Any] | None,
) -> tuple[tuple[float, str], tuple[float, str]] | None:
    """Return ((low, scale), (high, scale)) while in Auto mode, else None."""
    low = _temperature(_thermostat_property(state, THERMOSTAT_FEATURE, "lowerSetpoint"))
    high = _temperature(
        _thermostat_property(state, THERMOSTAT_FEATURE, "upperSetpoint")
    )
    if low is None or high is None:
        return None

    if low[1] != high[1] or low[0] > high[0]:
        return None

    return low, high


def thermostat_mode(state: dict[str, Any] | None) -> str | None:
    """Return the Alexa thermostat mode (HEAT, COOL, OFF ...), None if unknown."""
    prop = _thermostat_property(state, THERMOSTAT_FEATURE, "thermostatMode")
    mode = _upper_text(_object(prop).get("thermostatModeValue"))
    return mode if mode in ("HEAT", "COOL", "OFF", "AUTO") else None


def hvac_stage(state: dict[str, Any] | None, key: str) -> str | None:
    """Return an unambiguous healthy HVAC stage, if available."""
    field = f"{key}Value"
    prop = _unique_healthy(
        [
            prop
            for feature, prop in _properties(state)
            if feature == "hvac" and field in prop
        ]
    )
    return _upper_text(_object(_object(prop).get(field)).get("value"))


def allowed_range(
    state: dict[str, Any] | None, kind: str
) -> tuple[float, float] | None:
    """Return finite and consistently ordered temperature limits."""
    if kind not in ("heating", "cooling"):
        return None

    prop = _unique_healthy(
        [
            prop
            for feature, prop in _properties(state)
            if feature == THERMOSTAT_FEATURE
            and "thermostatAllowedTemperatureRangeValue" in prop
        ]
    )
    if prop is None:
        return None

    ranges = _object(prop.get("thermostatAllowedTemperatureRangeValue"))
    rng = _object(ranges.get(kind))
    minimum = _object(rng.get("minimum"))
    maximum = _object(rng.get("maximum"))

    low = _finite_number(minimum.get("value"))
    high = _finite_number(maximum.get("value"))

    if low is None or high is None or low > high:
        return None

    low_scale = _upper_text(minimum.get("scale"))
    high_scale = _upper_text(maximum.get("scale"))

    if ("scale" in minimum or "scale" in maximum) and (
        low_scale not in ("CELSIUS", "FAHRENHEIT") or low_scale != high_scale
    ):
        return None

    return low, high


def _with_property(
    state: dict[str, Any],
    feature_name: str,
    prop_name: str,
    fields: dict[str, Any],
    *,
    instance: str | None = None,
    value_key: str | None = None,
) -> dict[str, Any]:
    """Copy state and replace only the confirmed property, repairing its container."""
    new = copy.deepcopy(_object(state))
    features = _objects(new.get("features"))
    new["features"] = features
    matching = [
        feature
        for feature in features
        if feature.get("name") == feature_name
        and (instance is None or feature.get("instance") == instance)
    ]
    if not matching:
        feature: dict[str, Any] = {"name": feature_name, "properties": []}
        if instance is not None:
            feature["instance"] = instance
        features.append(feature)
        matching.append(feature)

    def matches_property(prop: dict[str, Any]) -> bool:
        return prop.get("name") == prop_name or (
            value_key is not None and value_key in prop
        )

    previous: list[dict[str, Any]] = []
    for feature in matching:
        properties = _objects(feature.get("properties"))
        previous.extend(prop for prop in properties if matches_property(prop))
        feature["properties"] = [
            prop for prop in properties if not matches_property(prop)
        ]

    prop = previous[0] if len(previous) == 1 else {}
    prop.update(fields, name=prop_name, error=None)
    matching[0]["properties"].append(prop)
    return new


def _set_thermostat_property(
    state: dict[str, Any], prop_name: str, **fields: Any
) -> dict[str, Any]:
    """Return a copy with one confirmed thermostat property."""
    return _with_property(state, THERMOSTAT_FEATURE, prop_name, fields)


def with_thermostat_mode(state: dict[str, Any], mode: str) -> dict[str, Any]:
    """Return a copy of ``state`` with the thermostat mode set (optimistic)."""
    return _set_thermostat_property(state, "thermostatMode", thermostatModeValue=mode)


def with_target_setpoint(
    state: dict[str, Any], value: float, scale: str
) -> dict[str, Any]:
    """Return a copy of ``state`` with the target setpoint set (optimistic)."""
    return _set_thermostat_property(
        state, "targetSetpoint", value={"value": value, "scale": scale}
    )


def with_auto_setpoints(
    state: dict[str, Any], low: float, high: float, scale: str
) -> dict[str, Any]:
    """Return a copy of ``state`` with the Auto low/high set (optimistic)."""
    new = _set_thermostat_property(
        state, "lowerSetpoint", value={"value": low, "scale": scale}
    )
    return _set_thermostat_property(
        new, "upperSetpoint", value={"value": high, "scale": scale}
    )


def fan_mode(state: dict[str, Any] | None) -> str | None:
    """Return an unambiguous supported Alexa fan identifier."""
    prop = _unique_healthy(
        [
            prop
            for feature in _objects(_object(state).get("features"))
            if feature.get("name") == MODE_FEATURE
            and feature.get("instance") == FAN_INSTANCE
            for prop in _objects(feature.get("properties"))
            if "modeValue" in prop
        ]
    )
    value = _text(_object(_object(prop).get("modeValue")).get("value"))
    return value if value in ("1", "2", "3") else None


def with_fan_mode(state: dict[str, Any], mode: str) -> dict[str, Any]:
    """Return a copy with the confirmed fan mode; retain unrelated properties."""
    return _with_property(
        state,
        MODE_FEATURE,
        "mode",
        {"__typename": "Mode", "modeValue": {"value": mode}},
        instance=FAN_INSTANCE,
        value_key="modeValue",
    )


def is_reachable(state: dict[str, Any] | None) -> bool | None:
    """Distinguish absent reachability from an invalid or negative status."""
    properties = [
        prop for _, prop in _properties(state) if "reachabilityStatusValue" in prop
    ]
    if not properties:
        return None
    prop = _unique_healthy(properties)
    return _upper_text(_object(prop).get("reachabilityStatusValue")) == "OK"


def with_power_state(state: dict[str, Any], on: bool) -> dict[str, Any]:
    """Return a copy with the confirmed power property."""
    return _with_property(
        state,
        POWER_FEATURE,
        "powerState",
        {"powerStateValue": "ON" if on else "OFF"},
        value_key="powerStateValue",
    )


_SUMMARY_CATEGORIES = frozenset({"LIGHT", "SMARTPLUG", "THERMOSTAT", "UNKNOWN"})


def summary_category(category: str | None) -> str:
    """Return a fixed label suitable for logs, dialogs and diagnostics."""
    if category is None:
        return "UNKNOWN"
    return category if category in _SUMMARY_CATEGORIES else "OTHER"


def summarize_endpoints(endpoints: list[dict[str, Any]]) -> dict[str, int]:
    """Count endpoints using only fixed, privacy-safe category labels."""
    summary: dict[str, int] = {}
    for endpoint in endpoints:
        primary, _ = endpoint_categories(endpoint)
        key = summary_category(primary)
        summary[key] = summary.get(key, 0) + 1
    return dict(sorted(summary.items()))


def _reject_json_constant(value: str) -> None:
    """Reject nonstandard JSON numeric constants."""
    raise ValueError("Invalid JSON numeric constant")


def parse_phoenix(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract valid appliance objects from the Phoenix response."""
    detail = _object(raw).get("networkDetail")

    if isinstance(detail, str):
        try:
            detail = json.loads(
                detail,
                parse_constant=_reject_json_constant,
            )
        except (ValueError, RecursionError):
            return []

    appliances: list[dict[str, Any]] = []

    locations = _object(_object(detail).get("locationDetails"))

    for location in locations.values():
        bridge_container = _object(_object(location).get("amazonBridgeDetails"))
        bridges = _object(bridge_container.get("amazonBridgeDetails"))

        for bridge in bridges.values():
            appliance_container = _object(_object(bridge).get("applianceDetails"))
            details = _object(appliance_container.get("applianceDetails"))

            appliances.extend(
                appliance
                for appliance in details.values()
                if isinstance(appliance, dict)
            )

    return appliances


def _phoenix_appliance_types(appliance: dict[str, Any]) -> set[str]:
    """Return only valid appliance category strings."""
    values = _object(appliance).get("applianceTypes")

    if not isinstance(values, list):
        return set()

    return {value for item in values if (value := _text(item)) is not None}


def phoenix_is_thermostat(appliance: dict[str, Any]) -> bool:
    """Return True if a Phoenix appliance is a thermostat."""
    if THERMOSTAT_CATEGORY in _phoenix_appliance_types(appliance):
        return True

    return any(
        "ThermostatController" in interface
        for capability in _objects(_object(appliance).get("capabilities"))
        if (interface := _text(capability.get("interfaceName"))) is not None
    )


def phoenix_is_supported(appliance: dict[str, Any]) -> bool:
    """Return True if a Phoenix appliance is a supported device type."""
    if phoenix_is_thermostat(appliance):
        return True

    manufacturer = _text(_object(appliance).get("manufacturerName"))

    return (
        SMART_PLUG_CATEGORY in _phoenix_appliance_types(appliance)
        and manufacturer is not None
        and AMAZON_MANUFACTURER in manufacturer.lower()
    )


def _graphql_response(
    response: dict[str, Any] | list[Any],
) -> dict[str, Any]:
    """Normalize exactly one GraphQL response."""
    if isinstance(response, dict) and "generatedArrayWrapper" in response:
        if len(response) != 1:
            raise AlexaGraphQLResponseError()
        response = response["generatedArrayWrapper"]
        if not isinstance(response, list):
            raise AlexaGraphQLResponseError()

    if isinstance(response, list):
        if len(response) != 1:
            raise AlexaGraphQLResponseError()
        response = response[0]

    if not isinstance(response, dict):
        raise AlexaGraphQLResponseError()

    return response


def _graphql_errors(response: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    response = _graphql_response(response)
    errors = response.get("errors", [])

    if not isinstance(errors, list) or not all(
        isinstance(error, dict) for error in errors
    ):
        raise AlexaGraphQLResponseError()

    return errors


def _graphql_endpoints(response: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    response = _graphql_response(response)
    data = response.get("data")

    if not isinstance(data, dict):
        raise AlexaGraphQLResponseError()

    result = data.get("listEndpoints")

    if not isinstance(result, dict):
        raise AlexaGraphQLResponseError()

    endpoints = result.get("endpoints")

    if not isinstance(endpoints, list):
        raise AlexaGraphQLResponseError()

    seen: set[str] = set()

    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            raise AlexaGraphQLResponseError()

        endpoint_id = endpoint.get("endpointId")

        if (
            not isinstance(endpoint_id, str)
            or not endpoint_id.strip()
            or endpoint_id in seen
        ):
            raise AlexaGraphQLResponseError()

        seen.add(endpoint_id)

    return endpoints


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class AlexaSmartHomeClient:
    """Reads and controls Alexa Smart Home endpoints."""

    def __init__(self, api: AmazonEchoApi) -> None:
        """Wrap an already-constructed AmazonEchoApi."""
        self._api = api

    @property
    def api(self) -> AmazonEchoApi:
        """Return the underlying AmazonEchoApi."""
        return self._api

    async def _request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        *,
        fail_fast: bool = False,
        follow_redirects: bool = True,
    ) -> dict[str, Any]:
        """Authenticated request to the Alexa website API, returns JSON.

        The ONLY place that touches aioamazondevices private attributes.
        """
        wrapper = self._api._http_wrapper  # noqa: SLF001
        state = self._api._session_state_data  # noqa: SLF001

        origin = validate_https_url(
            state.alexa_website_url,
            allowed_hosts=ALEXA_HOSTS,
            origin_only=True,
        )

        _, resp = await wrapper.session_request(
            method=method,
            url=origin.joinpath(path),
            input_data=payload,
            json_data=payload is not None,
            extended_headers={"User-Agent": REQUEST_AGENT["Amazon"]},
            fail_fast=fail_fast,
            follow_redirects=follow_redirects,
        )

        try:
            return await wrapper.response_to_json(resp, "")
        except ValueError:
            error = CannotRetrieveData("Invalid Amazon JSON response")

        raise error

    async def _graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        fail_fast: bool = False,
        follow_redirects: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        return await self._request(
            HTTPMethod.POST,
            URI_NEXUS_GRAPHQL,
            payload,
            fail_fast=fail_fast,
            follow_redirects=follow_redirects,
        )

    async def async_list_endpoints(self) -> list[dict[str, Any]]:
        """Return every Alexa endpoint on the account (raw GraphQL)."""
        response = await self._graphql(QUERY_LIST_ENDPOINTS)

        if errors := _graphql_errors(response):
            raise AlexaGraphQLError(errors)

        return _graphql_endpoints(response)

    async def async_get_states(
        self, endpoint_ids: list[str], *, rich: bool = True
    ) -> dict[str, dict[str, Any]]:
        """Return raw feature state keyed by endpoint id.

        With ``rich=True`` partial GraphQL errors (one property failing) are
        tolerated as long as endpoints come back; a response with no
        endpoints and errors raises AlexaGraphQLError.
        """
        if not endpoint_ids:
            return {}
        response = await self._graphql(
            QUERY_STATE_RICH if rich else QUERY_STATE_MINIMAL,
            {"endpointIds": endpoint_ids},
        )
        response = _graphql_response(response)
        errors = _graphql_errors(response)

        if errors and response.get("data") is None:
            raise AlexaGraphQLError(errors)

        endpoints = _graphql_endpoints(response)

        if not endpoints and errors:
            raise AlexaGraphQLError(errors)

        requested = set(endpoint_ids)

        if any(endpoint["endpointId"] not in requested for endpoint in endpoints):
            raise AlexaGraphQLResponseError()

        if errors:
            _LOGGER.debug("Partial GraphQL errors in state query")

        return {endpoint["endpointId"]: endpoint for endpoint in endpoints}

    async def async_get_phoenix(self) -> dict[str, Any]:
        """Return the legacy /api/phoenix appliance tree (diagnostics only).

        It carries capability *configuration* (supported modes, setpoint
        limits) that the GraphQL property query does not.
        """
        return await self._request(HTTPMethod.GET, "api/phoenix")

    async def async_set_feature(
        self,
        endpoint_id: str,
        feature_name: str,
        operation_name: str,
        payload: dict[str, Any] | None = None,
        instance: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a feature operation (e.g. thermostat/setThermostatMode)."""
        request: dict[str, Any] = {
            "endpointId": endpoint_id,
            "featureName": feature_name,
            "featureOperationName": operation_name,
        }
        if instance:
            request["instance"] = instance
        if payload:
            request["payload"] = payload
        response = await self._graphql(
            MUTATION_SET_FEATURES,
            {"featureControlRequests": [request]},
            fail_fast=True,
            follow_redirects=False,
        )
        response = _graphql_response(response)

        if errors := _graphql_errors(response):
            raise AlexaGraphQLError(errors)

        data = response.get("data")
        if not isinstance(data, dict):
            raise AlexaGraphQLResponseError()

        result = data.get("setEndpointFeatures")
        if not isinstance(result, dict):
            raise AlexaGraphQLResponseError()

        failures = result.get("errors")
        if not isinstance(failures, list) or not all(
            isinstance(failure, dict) for failure in failures
        ):
            raise AlexaGraphQLResponseError()

        if failures:
            raise AlexaGraphQLError(failures)

        responses = result.get("featureControlResponses")
        if not isinstance(responses, list) or len(responses) != 1:
            raise AlexaGraphQLResponseError()

        details = responses[0]
        if not isinstance(details, dict):
            raise AlexaGraphQLResponseError()

        expected = {
            "endpointId": endpoint_id,
            "featureName": feature_name,
            "instance": instance,
            "featureOperationName": operation_name,
            "code": "SUCCESS",
        }

        if any(
            key not in details or details[key] != value
            for key, value in expected.items()
        ):
            raise AlexaGraphQLResponseError()

        return result
