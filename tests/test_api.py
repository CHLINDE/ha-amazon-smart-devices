"""Tests for the HA-free Alexa thermostat client."""

from __future__ import annotations

import copy
from http.cookies import SimpleCookie
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aioamazondevices.exceptions import (
    CannotAuthenticate,
    CannotConnect,
    CannotRetrieveData,
)
from aioamazondevices.http_wrapper import (
    AmazonHttpWrapper,
    AmazonSessionStateData,
)
from aioamazondevices.structures import AmazonSaveDataConfig
from aiohttp import CookieJar
import pytest
from yarl import URL

from custom_components.amazon_smart_devices.api import (
    QUERY_STATE_MINIMAL,
    QUERY_STATE_RICH,
    AlexaGraphQLError,
    AlexaGraphQLResponseError,
    AlexaSmartHomeClient,
    DeviceKind,
    _temperature,
    allowed_range,
    auto_setpoints,
    current_temperature,
    device_kind,
    endpoint_categories,
    endpoint_text,
    fan_mode,
    hvac_stage,
    is_amazon_smart_plug,
    is_reachable,
    is_thermostat,
    parse_phoenix,
    phoenix_is_supported,
    phoenix_is_thermostat,
    power_state,
    summarize_endpoints,
    target_setpoint,
    thermostat_mode,
    with_auto_setpoints,
    with_fan_mode,
    with_power_state,
    with_target_setpoint,
    with_thermostat_mode,
)

from .conftest import load_fixture


def test_device_kind(endpoints: list[dict[str, Any]]) -> None:
    """Thermostat and Amazon plug are supported; light and Kasa plug are not."""
    assert [device_kind(e) for e in endpoints] == [
        DeviceKind.THERMOSTAT,
        None,
        None,
        DeviceKind.SMART_PLUG,
    ]


def test_amazon_plug_needs_amazon_manufacturer_and_power() -> None:
    """Category alone is not enough for a plug."""
    plug = {
        "displayCategories": {"primary": {"value": "SMARTPLUG"}},
        "manufacturer": {"value": {"text": "Amazon"}},
        "features": [{"name": "power"}],
    }
    assert is_amazon_smart_plug(plug)
    assert not is_amazon_smart_plug({**plug, "manufacturer": None})
    assert not is_amazon_smart_plug({**plug, "features": []})
    assert is_amazon_smart_plug(
        {**plug, "manufacturer": {"value": {"text": "Amazon Basics"}}}
    )


def test_power_and_reachability(states: dict[str, dict[str, Any]]) -> None:
    """Power and reachability are read from any feature carrying them."""
    plug = states["amzn1.alexa.endpoint.aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]
    assert power_state(plug) is True
    assert is_reachable(plug) is True
    off = with_power_state(plug, on=False)
    assert power_state(off) is False
    assert power_state(plug) is True  # original untouched

    prop = plug["features"][0]["properties"][0]
    assert (
        power_state(
            {
                "features": [
                    {
                        "name": "power",
                        "properties": [{**prop, "powerStateValue": "WEIRD"}],
                    }
                ]
            }
        )
        is None
    )
    assert (
        power_state(
            {
                "features": [
                    {"name": "power", "properties": [{**prop, "error": {"type": "X"}}]}
                ]
            }
        )
        is None
    )
    assert power_state(None) is None
    assert is_reachable({"features": []}) is None
    assert power_state(with_power_state({}, on=True)) is True


def test_is_thermostat_by_feature_only() -> None:
    """A thermostat feature is enough even with an unexpected category."""
    endpoint = {
        "displayCategories": {"primary": {"value": "OTHER"}},
        "features": [{"name": "thermostat"}],
    }
    assert is_thermostat(endpoint)
    assert not is_thermostat({"displayCategories": None, "features": None})


def test_categories_and_summary(endpoints: list[dict[str, Any]]) -> None:
    """Summary counts primary categories."""
    primary, all_cats = endpoint_categories(endpoints[0])
    assert primary == "THERMOSTAT"
    assert all_cats == {"THERMOSTAT", "TEMPERATURE_SENSOR"}
    assert summarize_endpoints([*endpoints, {}]) == {
        "LIGHT": 1,
        "SMARTPLUG": 2,
        "THERMOSTAT": 1,
        "UNKNOWN": 1,
    }


def test_summary_uses_fixed_category_labels() -> None:
    """Never include server-provided category strings in a public summary."""
    marker = "synthetic private marker\nsynthetic log line"
    categories = [
        "LIGHT",
        "SMARTPLUG",
        "THERMOSTAT",
        "UNKNOWN",
        None,
        "",
        "OTHER",
        marker,
        "another private category",
    ]
    endpoints = [
        {"displayCategories": {"primary": {"value": category}}}
        for category in categories
    ]
    summary = summarize_endpoints(endpoints)
    assert summary == {
        "LIGHT": 1,
        "OTHER": 3,
        "SMARTPLUG": 1,
        "THERMOSTAT": 1,
        "UNKNOWN": 3,
    }
    assert sum(summary.values()) == len(endpoints)
    assert marker not in str(summary)
    assert endpoint_categories(endpoints[-2])[0] == marker


def test_parse_phoenix() -> None:
    """Phoenix JSON-in-JSON is flattened."""
    appliances = parse_phoenix(load_fixture("phoenix.json"))
    assert len(appliances) == 3
    assert [a["friendlyName"] for a in appliances if phoenix_is_thermostat(a)] == [
        "Hallway Thermostat"
    ]
    assert [a["friendlyName"] for a in appliances if phoenix_is_supported(a)] == [
        "Hallway Thermostat",
        "Coffee Maker",
    ]
    assert parse_phoenix({"networkDetail": "not json"}) == []
    assert parse_phoenix({}) == []


def _client(response: Any) -> AlexaSmartHomeClient:
    client = AlexaSmartHomeClient(MagicMock())
    client._request = AsyncMock(return_value=response)  # type: ignore[method-assign]
    return client


async def test_get_states_rich_and_minimal() -> None:
    """The right query is sent and results are keyed by endpoint id."""
    client = _client(load_fixture("state.json"))
    endpoint_ids = [
        "amzn1.alexa.endpoint.11111111-2222-3333-4444-555555555555",
        "amzn1.alexa.endpoint.aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    ]

    states = await client.async_get_states(endpoint_ids)
    assert list(states) == endpoint_ids
    sent = client._request.call_args.args[2]
    assert sent["query"] == QUERY_STATE_RICH
    assert sent["variables"] == {"endpointIds": endpoint_ids}

    await client.async_get_states(endpoint_ids, rich=False)
    assert client._request.call_args.args[2]["query"] == QUERY_STATE_MINIMAL


async def test_get_states_empty_ids_skips_request() -> None:
    """No ids, no request."""
    client = _client({})
    assert await client.async_get_states([]) == {}
    client._request.assert_not_called()


async def test_get_states_graphql_error() -> None:
    """Errors without data raise; partial errors are tolerated."""
    errors = [{"message": "Unknown type Setpoint", "path": ["x"]}]
    with pytest.raises(AlexaGraphQLError) as exc:
        await _client({"errors": errors}).async_get_states(["a"])
    assert exc.value.errors == [{"message": "GraphQL operation failed"}]
    assert "Unknown type Setpoint" not in str(exc.value)
    assert "Unknown type Setpoint" not in repr(exc.value)

    partial = load_fixture("state.json") | {"errors": errors}
    endpoint_ids = [
        "amzn1.alexa.endpoint.11111111-2222-3333-4444-555555555555",
        "amzn1.alexa.endpoint.aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    ]
    assert len(await _client(partial).async_get_states(endpoint_ids)) == 2


async def test_list_endpoints_error() -> None:
    """listEndpoints errors raise."""
    with pytest.raises(AlexaGraphQLError):
        await _client({"errors": [{"message": "boom"}]}).async_list_endpoints()


async def test_set_feature() -> None:
    """Mutation payload shape and error surfacing."""
    ok = {
        "data": {
            "setEndpointFeatures": {
                "featureControlResponses": [
                    {
                        "endpointId": "ep",
                        "featureName": "thermostat",
                        "instance": None,
                        "featureOperationName": "setThermostatMode",
                        "code": "SUCCESS",
                    }
                ],
                "errors": [],
            }
        }
    }
    client = _client(ok)
    await client.async_set_feature(
        "ep", "thermostat", "setThermostatMode", {"thermostatMode": "HEAT"}
    )
    request = client._request.call_args.args[2]["variables"]["featureControlRequests"][
        0
    ]
    assert request == {
        "endpointId": "ep",
        "featureName": "thermostat",
        "featureOperationName": "setThermostatMode",
        "payload": {"thermostatMode": "HEAT"},
    }

    bad = {
        "data": {
            "setEndpointFeatures": {
                "errors": [{"endpointId": "ep", "code": "DEVICE_OFFLINE"}]
            }
        }
    }
    with pytest.raises(AlexaGraphQLError, match="GraphQL operation failed"):
        await _client(bad).async_set_feature("ep", "thermostat", "setThermostatMode")


def _successful_feature_result(
    instance: str | None = None,
) -> dict[str, Any]:
    """Build a synthetic successful mutation result."""
    return {
        "featureControlResponses": [
            {
                "endpointId": "ep",
                "featureName": "power",
                "instance": instance,
                "featureOperationName": "turnOn",
                "code": "SUCCESS",
            }
        ],
        "errors": [],
    }


def _feature_response(result: Any) -> dict[str, Any]:
    """Wrap a mutation result in a GraphQL response."""
    return {"data": {"setEndpointFeatures": result}}


@pytest.mark.parametrize("envelope", ["dict", "array", "wrapper"])
@pytest.mark.parametrize("instance", [None, "11"])
async def test_set_feature_valid_response(envelope: str, instance: str | None) -> None:
    """Accept an explicit and correctly correlated success."""
    result = _successful_feature_result(instance)
    response = _feature_response(result)

    if envelope == "array":
        response = [response]
    elif envelope == "wrapper":
        response = {"generatedArrayWrapper": [response]}

    client = _client(response)

    actual = await client.async_set_feature("ep", "power", "turnOn", instance=instance)

    assert actual == result

    sent = client._request.call_args.args[2]
    request = sent["variables"]["featureControlRequests"][0]

    assert request["endpointId"] == "ep"
    assert request["featureName"] == "power"
    assert request["featureOperationName"] == "turnOn"

    if instance is None:
        assert "instance" not in request
    else:
        assert request["instance"] == instance


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("endpointId", "different-endpoint"),
        ("featureName", "thermostat"),
        ("instance", "99"),
        ("featureOperationName", "turnOff"),
        ("code", "FAILED"),
        ("code", "success"),
        ("code", None),
        ("code", True),
        ("code", 200),
        ("code", ""),
    ],
)
async def test_set_feature_rejects_mismatched_response(field: str, value: Any) -> None:
    """Reject responses that do not confirm the requested operation."""
    result = _successful_feature_result()
    result["featureControlResponses"][0][field] = value

    with pytest.raises(AlexaGraphQLResponseError):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


@pytest.mark.parametrize(
    "field",
    [
        "endpointId",
        "featureName",
        "instance",
        "featureOperationName",
        "code",
    ],
)
async def test_set_feature_rejects_missing_field(field: str) -> None:
    """Require every correlation and status field."""
    result = _successful_feature_result()
    del result["featureControlResponses"][0][field]

    with pytest.raises(AlexaGraphQLResponseError):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


@pytest.mark.parametrize(
    "response",
    [
        None,
        "",
        123,
        True,
        {},
        [],
        [None],
        [{}, {}],
        {"generatedArrayWrapper": {}},
        {"generatedArrayWrapper": None},
        {"generatedArrayWrapper": []},
        {"generatedArrayWrapper": [{}, {}]},
        {"generatedArrayWrapper": [{}], "errors": []},
        {"data": None},
        {"data": []},
        {"data": "invalid"},
        {"data": {}},
        {"errors": None},
        {"errors": {}},
        {"errors": "invalid"},
        {"errors": [None]},
        {"errors": ["invalid"]},
    ],
)
async def test_set_feature_rejects_malformed_envelope(
    response: Any,
) -> None:
    """Malformed envelopes must raise a controlled exception."""
    with pytest.raises(AlexaGraphQLResponseError):
        await _client(response).async_set_feature("ep", "power", "turnOn")


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        "",
        123,
        {},
        {"errors": []},
        {"featureControlResponses": [], "errors": []},
        {"featureControlResponses": [{}], "errors": []},
        {"featureControlResponses": [None], "errors": []},
        {"featureControlResponses": ["invalid"], "errors": []},
        {"featureControlResponses": {}, "errors": []},
        {"featureControlResponses": None, "errors": []},
        {"featureControlResponses": "invalid", "errors": []},
    ],
)
async def test_set_feature_rejects_malformed_result(
    result: Any,
) -> None:
    """Reject missing or invalid operation results."""
    with pytest.raises(AlexaGraphQLResponseError):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


@pytest.mark.parametrize(
    "errors",
    [
        None,
        {},
        "",
        False,
        123,
        [None],
        ["invalid"],
        [{"code": "DEVICE_OFFLINE"}],
    ],
)
async def test_set_feature_rejects_invalid_error_list(
    errors: Any,
) -> None:
    """Success does not override malformed or nonempty errors."""
    result = _successful_feature_result()
    result["errors"] = errors

    expected_error = (
        AlexaGraphQLError
        if isinstance(errors, list)
        and errors
        and all(isinstance(error, dict) for error in errors)
        else AlexaGraphQLResponseError
    )

    with pytest.raises(expected_error):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


async def test_set_feature_rejects_missing_error_list() -> None:
    """Require an explicit mutation error list."""
    result = _successful_feature_result()
    del result["errors"]

    with pytest.raises(AlexaGraphQLResponseError):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


async def test_set_feature_rejects_multiple_responses() -> None:
    """A single operation must have exactly one response."""
    result = _successful_feature_result()
    result["featureControlResponses"].append(
        result["featureControlResponses"][0].copy()
    )

    with pytest.raises(AlexaGraphQLResponseError):
        await _client(_feature_response(result)).async_set_feature(
            "ep", "power", "turnOn"
        )


@pytest.mark.parametrize("nested", [False, True])
async def test_set_feature_sanitizes_server_errors(
    nested: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Never expose arbitrary server error data."""
    secret = "SYNTHETIC_SECRET_MARKER_12345"

    errors = [
        {
            "message": secret,
            "path": [secret],
            "endpointId": secret,
            "code": secret,
            "extensions": {"token": secret},
        }
    ]

    result = _successful_feature_result()
    response = _feature_response(result)

    if nested:
        result["errors"] = errors
    else:
        response["errors"] = errors

    with caplog.at_level("DEBUG"), pytest.raises(AlexaGraphQLError) as exc:
        await _client(response).async_set_feature("ep", "power", "turnOn")

    assert secret not in str(exc.value)
    assert secret not in repr(exc.value)
    assert secret not in repr(exc.value.errors)
    assert secret not in repr(exc.value.args)
    assert secret not in vars(exc.value).__repr__()
    assert secret not in caplog.text


def _endpoint_response(endpoints: Any) -> dict[str, Any]:
    """Build a synthetic GraphQL endpoint response."""
    return {
        "data": {
            "listEndpoints": {
                "endpoints": endpoints,
            }
        }
    }


@pytest.mark.parametrize("operation", ["discovery", "states"])
@pytest.mark.parametrize("envelope", ["dict", "array", "wrapper"])
async def test_read_accepts_valid_envelopes(
    operation: str,
    envelope: str,
) -> None:
    """Accept the supported GraphQL response formats."""
    endpoints = [{"endpointId": "ep", "features": []}]
    response: Any = _endpoint_response(endpoints)

    if envelope == "array":
        response = [response]
    elif envelope == "wrapper":
        response = {"generatedArrayWrapper": [response]}

    client = _client(response)

    if operation == "discovery":
        assert await client.async_list_endpoints() == endpoints
    else:
        assert await client.async_get_states(["ep"]) == {"ep": endpoints[0]}


@pytest.mark.parametrize("operation", ["discovery", "states"])
async def test_read_accepts_explicit_empty_endpoints(
    operation: str,
) -> None:
    """An explicitly empty result is not a malformed response."""
    client = _client(_endpoint_response([]))

    if operation == "discovery":
        assert await client.async_list_endpoints() == []
    else:
        assert await client.async_get_states(["ep"]) == {}


@pytest.mark.parametrize("operation", ["discovery", "states"])
@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        [],
        {"data": None},
        {"data": []},
        {"data": "invalid"},
        {"data": {}},
        {"data": {"listEndpoints": None}},
        {"data": {"listEndpoints": []}},
        {"data": {"listEndpoints": {}}},
        _endpoint_response(None),
        _endpoint_response({}),
        _endpoint_response("invalid"),
        _endpoint_response([None]),
        _endpoint_response(["invalid"]),
        _endpoint_response([{}]),
        _endpoint_response([{"endpointId": None}]),
        _endpoint_response([{"endpointId": True}]),
        _endpoint_response([{"endpointId": 123}]),
        _endpoint_response([{"endpointId": ""}]),
        _endpoint_response([{"endpointId": "   "}]),
        _endpoint_response([{"endpointId": "ep"}, {"endpointId": "ep"}]),
    ],
)
async def test_read_rejects_malformed_response(
    operation: str,
    response: Any,
) -> None:
    """Invalid or ambiguous endpoints must not become valid data."""
    client = _client(response)

    with pytest.raises(AlexaGraphQLResponseError):
        if operation == "discovery":
            await client.async_list_endpoints()
        else:
            await client.async_get_states(["ep"])


@pytest.mark.parametrize(
    "endpoints",
    [
        [{"endpointId": "unexpected"}],
        [
            {"endpointId": "ep"},
            {"endpointId": "unexpected"},
        ],
    ],
)
async def test_states_reject_unrequested_endpoints(
    endpoints: list[dict[str, Any]],
) -> None:
    """Never accept state for an endpoint outside the request."""
    client = _client(_endpoint_response(endpoints))

    with pytest.raises(AlexaGraphQLResponseError):
        await client.async_get_states(["ep"])


async def test_states_accept_requested_subset() -> None:
    """An absent device must not be assigned another device's state."""
    endpoint = {"endpointId": "ep", "features": []}
    client = _client(_endpoint_response([endpoint]))

    assert await client.async_get_states(["ep", "other"]) == {"ep": endpoint}


async def test_discovery_rejects_partial_result() -> None:
    """Do not replace the known device list using incomplete discovery."""
    response = _endpoint_response([{"endpointId": "ep"}])
    response["errors"] = [{"message": "Synthetic discovery failure"}]

    with pytest.raises(AlexaGraphQLError):
        await _client(response).async_list_endpoints()


async def test_partial_states_do_not_log_server_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Partial state responses must not leak arbitrary server errors."""
    secret = "SYNTHETIC_READ_SECRET_MARKER"

    endpoint = {"endpointId": "ep", "features": []}
    response = _endpoint_response([endpoint])
    response["errors"] = [
        {
            "message": secret,
            "path": [secret],
            "extensions": {"token": secret},
        }
    ]

    with caplog.at_level("DEBUG"):
        states = await _client(response).async_get_states(["ep"])

    assert states == {"ep": endpoint}
    assert secret not in caplog.text


def _transport_client(
    origin: str = "https://alexa.amazon.de",
) -> tuple[AlexaSmartHomeClient, MagicMock]:
    """Build a client using a mocked authenticated HTTP wrapper."""
    api = MagicMock()
    api._session_state_data.alexa_website_url = URL(origin)

    wrapper = api._http_wrapper
    wrapper.session_request = AsyncMock(return_value=(MagicMock(), MagicMock()))
    wrapper.response_to_json = AsyncMock(return_value=_endpoint_response([]))

    return AlexaSmartHomeClient(api), wrapper


@pytest.mark.parametrize(
    "origin",
    [
        "https://alexa.amazon.de",
        "https://alexa.amazon.com",
        "https://alexa.amazon.co.uk",
        "https://alexa.amazon.co.jp",
    ],
)
async def test_transport_accepts_alexa_origins(origin: str) -> None:
    """Only trusted Alexa website origins are used."""
    client, wrapper = _transport_client(origin)

    assert await client.async_list_endpoints() == []

    kwargs = wrapper.session_request.call_args.kwargs
    assert kwargs["url"] == URL(origin).joinpath("nexus/v1/graphql")
    assert kwargs["method"] == "POST"
    assert kwargs["json_data"] is True
    assert kwargs["fail_fast"] is False
    assert kwargs["follow_redirects"] is True
    wrapper.response_to_json.assert_awaited_once()


@pytest.mark.parametrize(
    "origin",
    [
        "http://alexa.amazon.de",
        "https://alexa.amazon.de.example.com",
        "https://example.com",
        "https://www.amazon.de",
        "https://api.amazon.com",
        "https://api.amazonalexa.com",
        "https://alexa.amazon.de:8443",
        "https://user:pass@alexa.amazon.de",
        "https://alexa.amazon.de/unexpected",
        "https://alexa.amazon.de?unexpected=1",
        "https://alexa.amazon.de#unexpected",
        "https://127.0.0.1",
    ],
)
async def test_transport_rejects_invalid_origins(origin: str) -> None:
    """Reject invalid or unrelated origins before any network request."""
    client, wrapper = _transport_client(origin)

    with pytest.raises(CannotConnect):
        await client.async_list_endpoints()

    wrapper.session_request.assert_not_awaited()
    wrapper.response_to_json.assert_not_awaited()


async def test_transport_mutation_disables_status_retries() -> None:
    """Writes must request the fail-fast transport policy."""
    client, wrapper = _transport_client()

    wrapper.response_to_json.return_value = _feature_response(
        _successful_feature_result()
    )

    await client.async_set_feature("ep", "power", "turnOn")

    kwargs = wrapper.session_request.call_args.kwargs
    assert kwargs["fail_fast"] is True
    assert kwargs["follow_redirects"] is False
    wrapper.session_request.assert_awaited_once()


async def test_transport_states_preserve_retry_policy() -> None:
    """State queries retain the normal read retry policy."""
    client, wrapper = _transport_client()

    assert await client.async_get_states(["ep"]) == {}

    kwargs = wrapper.session_request.call_args.kwargs
    assert kwargs["fail_fast"] is False
    assert kwargs["follow_redirects"] is True


async def test_transport_phoenix_preserves_retry_policy() -> None:
    """Phoenix remains a read-only request with the normal retry policy."""
    client, wrapper = _transport_client()

    wrapper.response_to_json.return_value = {"networkDetail": {}}

    assert await client.async_get_phoenix() == {"networkDetail": {}}

    kwargs = wrapper.session_request.call_args.kwargs
    assert kwargs["url"] == URL("https://alexa.amazon.de/api/phoenix")
    assert kwargs["method"] == "GET"
    assert kwargs["json_data"] is False
    assert kwargs["fail_fast"] is False
    assert kwargs["follow_redirects"] is True


async def test_transport_sanitizes_json_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """JSON parsing failures must not expose arbitrary response text."""
    client, wrapper = _transport_client()

    secret = "SYNTHETIC_JSON_SECRET_MARKER"

    wrapper.response_to_json.side_effect = ValueError(secret)

    with (
        caplog.at_level("DEBUG"),
        pytest.raises(CannotRetrieveData, match="Invalid Amazon JSON response") as exc,
    ):
        await client.async_list_endpoints()

    assert secret not in str(exc.value)
    assert secret not in repr(exc.value)
    assert exc.value.__context__ is None
    assert exc.value.__cause__ is None
    assert secret not in caplog.text


@pytest.mark.parametrize(
    "error_type",
    [CannotAuthenticate, CannotConnect, CannotRetrieveData],
)
async def test_transport_preserves_library_exceptions(
    error_type: type[Exception],
) -> None:
    """Preserve library exception categories for HA error handling."""
    client, wrapper = _transport_client()

    error = error_type("Synthetic transport failure")
    wrapper.session_request.side_effect = error

    with pytest.raises(error_type) as exc:
        await client.async_list_endpoints()

    assert exc.value is error
    wrapper.response_to_json.assert_not_awaited()


async def test_transport_preserves_json_authentication_error() -> None:
    """A JSON-stage authentication failure must still trigger reauth."""
    client, wrapper = _transport_client()

    wrapper.response_to_json.side_effect = CannotAuthenticate("Authentication required")

    with pytest.raises(CannotAuthenticate):
        await client.async_list_endpoints()


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        True,
        123,
        "invalid",
        [],
        {},
        {"value": None},
        {"value": []},
        {"value": "invalid"},
        {"value": {}},
        {"value": {"text": None}},
        {"value": {"text": True}},
        {"value": {"text": 123}},
        {"value": {"text": []}},
        {"value": {"text": {}}},
        {"value": {"text": ""}},
        {"value": {"text": "   "}},
    ],
)
def test_endpoint_text_rejects_malformed_metadata(
    metadata: Any,
) -> None:
    """Invalid optional metadata is treated as unknown."""
    assert endpoint_text({"manufacturer": metadata}, "manufacturer") is None


def test_endpoint_text_preserves_valid_metadata() -> None:
    """Valid metadata is returned without modification."""
    endpoint = {"manufacturer": {"value": {"text": "Amazon"}}}

    assert endpoint_text(endpoint, "manufacturer") == "Amazon"


@pytest.mark.parametrize(
    "categories",
    [None, True, 123, "invalid", [], {}],
)
def test_endpoint_categories_rejects_invalid_container(
    categories: Any,
) -> None:
    """Invalid category containers do not cause parser failures."""
    assert endpoint_categories({"displayCategories": categories}) == (None, set())


@pytest.mark.parametrize(
    "value",
    [None, True, 123, [], {}, "", "   "],
)
def test_endpoint_categories_rejects_invalid_values(
    value: Any,
) -> None:
    """Category values must be nonempty strings."""
    endpoint = {
        "displayCategories": {
            "primary": {"value": value},
            "all": [{"value": value}],
        }
    }

    assert endpoint_categories(endpoint) == (None, set())


def test_endpoint_categories_preserves_valid_entries() -> None:
    """Malformed category entries do not hide valid entries."""
    endpoint = {
        "displayCategories": {
            "primary": {"value": "SMARTPLUG"},
            "all": [
                None,
                True,
                "invalid",
                {"value": []},
                {"value": "SMARTPLUG"},
                {"value": "SWITCH"},
            ],
        }
    }

    assert endpoint_categories(endpoint) == (
        "SMARTPLUG",
        {"SMARTPLUG", "SWITCH"},
    )


@pytest.mark.parametrize(
    "features",
    [
        None,
        True,
        123,
        "invalid",
        {},
        [None],
        [True],
        [123],
        ["invalid"],
        [{}],
        [{"name": []}],
        [{"name": {}}],
    ],
)
def test_device_kind_rejects_invalid_features(
    features: Any,
) -> None:
    """Malformed feature data cannot identify a supported device."""
    assert device_kind({"features": features}) is None


@pytest.mark.parametrize(
    "features",
    [
        None,
        True,
        123,
        "invalid",
        {},
        [None],
        ["invalid"],
        [{"name": "power", "properties": None}],
        [{"name": "power", "properties": {}}],
        [{"name": "power", "properties": "invalid"}],
        [{"name": "power", "properties": [None]}],
        [{"name": "power", "properties": ["invalid"]}],
        [{"name": [], "properties": [{"powerStateValue": "ON"}]}],
    ],
)
def test_power_state_rejects_malformed_structure(
    features: Any,
) -> None:
    """Malformed feature and property containers remain unknown."""
    assert power_state({"features": features}) is None


@pytest.mark.parametrize(
    "value",
    [None, True, False, 123, [], {}, "", "   ", "UNKNOWN"],
)
def test_power_state_rejects_invalid_scalar(
    value: Any,
) -> None:
    """Non-string or unknown power values are not accepted."""
    state = {
        "features": [
            {
                "name": "power",
                "properties": [{"powerStateValue": value}],
            }
        ]
    }

    assert power_state(state) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("ON", True), ("on", True), ("OFF", False), ("off", False)],
)
def test_power_state_preserves_valid_scalar(value: str, expected: bool) -> None:
    """Valid power states remain case-insensitive."""
    state = {
        "features": [
            None,
            {
                "name": "power",
                "properties": [
                    None,
                    "invalid",
                    {"powerStateValue": value},
                ],
            },
        ]
    }

    assert power_state(state) is expected


def _scalar_state(
    feature: str,
    properties: list[dict[str, Any]],
    *,
    instance: str | None = None,
) -> dict[str, Any]:
    """Build a synthetic endpoint state."""
    return {
        "features": [
            {
                "name": feature,
                "instance": instance,
                "properties": properties,
            }
        ]
    }


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        "21.5",
        "invalid",
        "NaN",
        "Infinity",
        [],
        {},
        float("nan"),
        float("inf"),
        float("-inf"),
        10**400,
    ],
)
def test_temperature_rejects_invalid_numbers(value: Any) -> None:
    """Invalid or non-finite numeric values remain unknown."""
    state = _scalar_state(
        "temperatureSensor",
        [
            {
                "name": "temperature",
                "value": {
                    "value": value,
                    "scale": "CELSIUS",
                },
            }
        ],
    )

    assert current_temperature(state) is None


@pytest.mark.parametrize(
    "scale",
    [None, True, 123, [], {}, "", "KELVIN", "invalid"],
)
def test_temperature_rejects_invalid_scales(scale: Any) -> None:
    """Unknown scales cannot be interpreted as valid temperatures."""
    state = _scalar_state(
        "temperatureSensor",
        [
            {
                "name": "temperature",
                "value": {
                    "value": 21,
                    "scale": scale,
                },
            }
        ],
    )

    assert current_temperature(state) is None


@pytest.mark.parametrize(
    "value",
    [None, True, 123, [], {}, "invalid", {"scale": "CELSIUS"}],
)
def test_temperature_rejects_invalid_container(value: Any) -> None:
    """Malformed temperature objects do not raise parser errors."""
    state = _scalar_state(
        "temperatureSensor",
        [{"name": "temperature", "value": value}],
    )

    assert current_temperature(state) is None


@pytest.mark.parametrize("scale", ["CELSIUS", "FAHRENHEIT"])
@pytest.mark.parametrize("value", [-10, 0, 21, 21.5])
def test_temperature_preserves_valid_numbers(value: int | float, scale: str) -> None:
    """Valid finite temperatures retain their value and scale."""
    state = _scalar_state(
        "temperatureSensor",
        [
            {
                "name": "temperature",
                "value": {
                    "value": value,
                    "scale": scale,
                },
            }
        ],
    )

    assert current_temperature(state) == (float(value), scale)


@pytest.mark.parametrize(
    "error",
    [False, True, 0, 1, "", {}, [], {"message": "synthetic"}],
)
def test_scalar_rejects_non_null_errors(error: Any) -> None:
    """Malformed or explicit errors must not become healthy readings."""
    temperature = _scalar_state(
        "thermostat",
        [
            {
                "name": "targetSetpoint",
                "error": error,
                "value": {
                    "value": 21,
                    "scale": "CELSIUS",
                },
            }
        ],
    )

    power = _scalar_state(
        "power",
        [{"powerStateValue": "ON", "error": error}],
    )

    reachable = _scalar_state(
        "connectivity",
        [{"reachabilityStatusValue": "OK", "error": error}],
    )

    assert target_setpoint(temperature) is None
    assert power_state(power) is None
    assert is_reachable(reachable) is False


@pytest.mark.parametrize(
    ("low", "high", "low_scale", "high_scale", "valid"),
    [
        (18, 24, "CELSIUS", "CELSIUS", True),
        (65, 75, "FAHRENHEIT", "FAHRENHEIT", True),
        (21, 21, "CELSIUS", "CELSIUS", True),
        (24, 18, "CELSIUS", "CELSIUS", False),
        (18, 75, "CELSIUS", "FAHRENHEIT", False),
        (None, 24, "CELSIUS", "CELSIUS", False),
        (18, float("inf"), "CELSIUS", "CELSIUS", False),
        (True, 24, "CELSIUS", "CELSIUS", False),
    ],
)
def test_auto_setpoint_consistency(
    low: Any,
    high: Any,
    low_scale: str,
    high_scale: str,
    valid: bool,
) -> None:
    """Auto setpoints must be finite, ordered and consistently scaled."""
    state = _scalar_state(
        "thermostat",
        [
            {
                "name": "lowerSetpoint",
                "value": {
                    "value": low,
                    "scale": low_scale,
                },
            },
            {
                "name": "upperSetpoint",
                "value": {
                    "value": high,
                    "scale": high_scale,
                },
            },
        ],
    )

    expected = (
        (
            (float(low), low_scale),
            (float(high), high_scale),
        )
        if valid
        else None
    )

    assert auto_setpoints(state) == expected


@pytest.mark.parametrize(
    "value",
    [None, True, 123, [], {}, "", "invalid"],
)
def test_thermostat_mode_rejects_invalid_values(value: Any) -> None:
    """Only supported thermostat modes are accepted."""
    state = _scalar_state(
        "thermostat",
        [{"name": "thermostatMode", "thermostatModeValue": value}],
    )

    assert thermostat_mode(state) is None


@pytest.mark.parametrize("mode", ["HEAT", "COOL", "OFF", "AUTO"])
def test_thermostat_mode_preserves_valid_values(mode: str) -> None:
    """Supported modes remain case-insensitive."""
    state = _scalar_state(
        "thermostat",
        [{"name": "thermostatMode", "thermostatModeValue": mode.lower()}],
    )

    assert thermostat_mode(state) == mode


@pytest.mark.parametrize(
    "value",
    [None, True, 123, [], {}, {"value": True}, {"value": []}],
)
def test_hvac_stage_rejects_invalid_values(value: Any) -> None:
    """Malformed HVAC stage values are not coerced into strings."""
    state = _scalar_state(
        "hvac",
        [{"coolerStageValue": value}],
    )

    assert hvac_stage(state, "coolerStage") is None


@pytest.mark.parametrize(
    "value",
    [None, True, 1, [], {}, "", "4", "unknown"],
)
def test_fan_mode_rejects_invalid_values(value: Any) -> None:
    """Fan mode identifiers must be supported strings."""
    state = _scalar_state(
        "mode",
        [{"modeValue": {"value": value}}],
        instance="5",
    )

    assert fan_mode(state) is None


@pytest.mark.parametrize("value", ["1", "2", "3"])
def test_fan_mode_preserves_valid_values(value: str) -> None:
    """Supported fan identifiers remain available."""
    state = _scalar_state(
        "mode",
        [{"modeValue": {"value": value}}],
        instance="5",
    )

    assert fan_mode(state) == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("OK", True),
        ("ok", True),
        ("UNREACHABLE", False),
        ("UNRESPONSIVE", False),
        (None, False),
        (True, False),
        (123, False),
        ([], False),
        ({}, False),
        ("", False),
        ("unknown", False),
    ],
)
def test_reachability_scalar_validation(value: Any, expected: bool | None) -> None:
    """Invalid explicitly reported statuses do not imply reachability."""
    state = _scalar_state(
        "connectivity",
        [{"reachabilityStatusValue": value}],
    )

    assert is_reachable(state) is expected


@pytest.mark.parametrize(
    ("minimum", "maximum", "expected"),
    [
        ({"value": 10}, {"value": 30}, (10.0, 30.0)),
        (
            {"value": 10, "scale": "CELSIUS"},
            {"value": 30, "scale": "CELSIUS"},
            (10.0, 30.0),
        ),
        ({"value": 30}, {"value": 10}, None),
        ({"value": True}, {"value": 30}, None),
        ({"value": "10"}, {"value": 30}, None),
        ({"value": float("nan")}, {"value": 30}, None),
        ({"value": 10}, {"value": float("inf")}, None),
        (None, {"value": 30}, None),
        ([], {"value": 30}, None),
        (
            {"value": 10, "scale": "CELSIUS"},
            {"value": 70, "scale": "FAHRENHEIT"},
            None,
        ),
        (
            {"value": 10, "scale": "CELSIUS"},
            {"value": 30},
            None,
        ),
        (
            {"value": 10, "scale": "KELVIN"},
            {"value": 30, "scale": "KELVIN"},
            None,
        ),
    ],
)
def test_allowed_range_validation(
    minimum: Any,
    maximum: Any,
    expected: tuple[float, float] | None,
) -> None:
    """Thermostat bounds must be finite and consistent."""
    state = _scalar_state(
        "thermostat",
        [
            {
                "thermostatAllowedTemperatureRangeValue": {
                    "heating": {
                        "minimum": minimum,
                        "maximum": maximum,
                    }
                }
            }
        ],
    )

    assert allowed_range(state, "heating") == expected


def test_allowed_range_rejects_errored_property() -> None:
    """An errored range must not supply thermostat limits."""
    state = _scalar_state(
        "thermostat",
        [
            {
                "error": {"message": "synthetic"},
                "thermostatAllowedTemperatureRangeValue": {
                    "heating": {
                        "minimum": {"value": 10},
                        "maximum": {"value": 30},
                    }
                },
            }
        ],
    )

    assert allowed_range(state, "heating") is None


def _phoenix_response(appliances: Any) -> dict[str, Any]:
    """Build a synthetic nested Phoenix response."""
    return {
        "networkDetail": {
            "locationDetails": {
                "location": {
                    "amazonBridgeDetails": {
                        "amazonBridgeDetails": {
                            "bridge": {
                                "applianceDetails": {
                                    "applianceDetails": appliances,
                                }
                            }
                        }
                    }
                }
            }
        }
    }


@pytest.mark.parametrize(
    "raw",
    [None, True, 123, [], "invalid", {}],
)
def test_phoenix_rejects_invalid_root(raw: Any) -> None:
    """Malformed response roots cannot cause parser exceptions."""
    assert parse_phoenix(raw) == []


@pytest.mark.parametrize(
    "detail",
    [
        None,
        True,
        123,
        [],
        {},
        "invalid JSON",
        "",
        "null",
        "true",
        "123",
        "[]",
        '"text"',
        "NaN",
        "Infinity",
        "-Infinity",
    ],
)
def test_phoenix_rejects_invalid_network_detail(detail: Any) -> None:
    """Network detail must decode to a usable JSON object."""
    assert parse_phoenix({"networkDetail": detail}) == []


@pytest.mark.parametrize(
    "locations",
    [None, True, 123, [], "invalid", {}],
)
def test_phoenix_rejects_invalid_locations(locations: Any) -> None:
    """Location containers must be JSON objects."""
    raw = {"networkDetail": {"locationDetails": locations}}

    assert parse_phoenix(raw) == []


@pytest.mark.parametrize(
    "appliances",
    [None, True, 123, [], "invalid", {}],
)
def test_phoenix_rejects_invalid_appliance_containers(
    appliances: Any,
) -> None:
    """Malformed appliance containers cannot produce device entries."""
    assert parse_phoenix(_phoenix_response(appliances)) == []


@pytest.mark.parametrize(
    "value",
    [None, True, 123, [], "invalid"],
)
@pytest.mark.parametrize(
    "level",
    [
        "location",
        "bridge_container",
        "bridges",
        "bridge",
        "appliance_container",
    ],
)
def test_phoenix_rejects_invalid_nested_containers(value: Any, level: str) -> None:
    """Every intermediate Phoenix container is validated."""
    raw = _phoenix_response({"device": {"friendlyName": "Synthetic"}})

    locations = raw["networkDetail"]["locationDetails"]
    location = locations["location"]
    bridge_container = location["amazonBridgeDetails"]
    bridges = bridge_container["amazonBridgeDetails"]
    bridge = bridges["bridge"]

    if level == "location":
        locations["location"] = value
    elif level == "bridge_container":
        location["amazonBridgeDetails"] = value
    elif level == "bridges":
        bridge_container["amazonBridgeDetails"] = value
    elif level == "bridge":
        bridges["bridge"] = value
    else:
        bridge["applianceDetails"] = value

    assert parse_phoenix(raw) == []


@pytest.mark.parametrize("encoded", [False, True])
def test_phoenix_preserves_valid_appliances(encoded: bool) -> None:
    """Both supported response representations preserve valid devices."""
    appliance = {"friendlyName": "Synthetic device"}
    raw = _phoenix_response({"device": appliance})

    if encoded:
        raw["networkDetail"] = json.dumps(raw["networkDetail"])

    assert parse_phoenix(raw) == [appliance]


def test_phoenix_skips_malformed_appliances() -> None:
    """Invalid devices do not hide valid sibling devices."""
    appliance = {"friendlyName": "Synthetic device"}

    raw = _phoenix_response(
        {
            "bad1": None,
            "bad2": True,
            "bad3": [],
            "bad4": "invalid",
            "bad5": 123,
            "valid": appliance,
        }
    )

    assert parse_phoenix(raw) == [appliance]


def test_phoenix_skips_malformed_sibling_locations() -> None:
    """Malformed locations do not hide valid sibling locations."""
    appliance = {"friendlyName": "Synthetic device"}
    raw = _phoenix_response({"valid": appliance})

    locations = raw["networkDetail"]["locationDetails"]
    locations["bad1"] = None
    locations["bad2"] = "invalid"
    locations["bad3"] = []

    assert parse_phoenix(raw) == [appliance]


def test_phoenix_rejects_excessive_json_nesting() -> None:
    """Excessively nested JSON must not raise a recursion error."""
    detail = "[" * 10000 + "0" + "]" * 10000

    assert parse_phoenix({"networkDetail": detail}) == []


@pytest.mark.parametrize(
    "constant",
    ["NaN", "Infinity", "-Infinity"],
)
def test_phoenix_rejects_nested_nonstandard_constants(
    constant: str,
) -> None:
    """Nonstandard JSON constants invalidate the encoded detail."""
    raw = _phoenix_response({"device": {"friendlyName": "PLACEHOLDER"}})

    detail = json.dumps(raw["networkDetail"]).replace('"PLACEHOLDER"', constant)

    assert parse_phoenix({"networkDetail": detail}) == []


@pytest.mark.parametrize(
    "types",
    [
        None,
        True,
        123,
        {},
        "THERMOSTAT",
        "SMARTPLUG",
        [None],
        [True],
        [123],
        [[]],
        [{}],
    ],
)
def test_phoenix_rejects_malformed_appliance_types(
    types: Any,
) -> None:
    """Only valid category lists can classify devices."""
    appliance = {
        "applianceTypes": types,
        "manufacturerName": "Amazon",
    }

    assert phoenix_is_thermostat(appliance) is False
    assert phoenix_is_supported(appliance) is False


@pytest.mark.parametrize(
    "capabilities",
    [
        None,
        True,
        123,
        {},
        "invalid",
        [None],
        [True],
        [123],
        ["invalid"],
        [{"interfaceName": None}],
        [{"interfaceName": True}],
        [{"interfaceName": 123}],
        [{"interfaceName": []}],
        [{"interfaceName": {}}],
    ],
)
def test_phoenix_rejects_malformed_capabilities(
    capabilities: Any,
) -> None:
    """Malformed capabilities cannot identify a thermostat."""
    appliance = {"capabilities": capabilities}

    assert phoenix_is_thermostat(appliance) is False
    assert phoenix_is_supported(appliance) is False


@pytest.mark.parametrize(
    "manufacturer",
    [None, True, 123, [], {}, "", "   ", "Other manufacturer"],
)
def test_phoenix_rejects_invalid_plug_manufacturer(
    manufacturer: Any,
) -> None:
    """Invalid manufacturers cannot classify Amazon smart plugs."""
    appliance = {
        "applianceTypes": ["SMARTPLUG"],
        "manufacturerName": manufacturer,
    }

    assert phoenix_is_supported(appliance) is False


def test_phoenix_preserves_valid_thermostat_category() -> None:
    """Valid thermostat categories survive malformed siblings."""
    appliance = {
        "applianceTypes": [None, {}, "THERMOSTAT", []],
    }

    assert phoenix_is_thermostat(appliance) is True
    assert phoenix_is_supported(appliance) is True


def test_phoenix_preserves_valid_thermostat_capability() -> None:
    """Valid thermostat capabilities survive malformed siblings."""
    appliance = {
        "capabilities": [
            None,
            {"interfaceName": []},
            {"interfaceName": "Alexa.ThermostatController"},
        ],
    }

    assert phoenix_is_thermostat(appliance) is True
    assert phoenix_is_supported(appliance) is True


def test_phoenix_preserves_valid_amazon_plug() -> None:
    """Valid Amazon smart plugs remain supported."""
    appliance = {
        "applianceTypes": [None, "SMARTPLUG", {}],
        "manufacturerName": "Amazon",
    }

    assert phoenix_is_supported(appliance) is True


def test_graphql_exception_hierarchy() -> None:
    """Structural errors must not trigger the GraphQL fallback handler."""
    assert issubclass(AlexaGraphQLError, CannotRetrieveData)
    assert issubclass(AlexaGraphQLResponseError, CannotRetrieveData)
    assert not issubclass(AlexaGraphQLResponseError, AlexaGraphQLError)
    assert not issubclass(AlexaGraphQLError, AlexaGraphQLResponseError)


@pytest.mark.parametrize("count", [0, 1, 2, 1000])
def test_graphql_error_summary_is_bounded(count: int) -> None:
    """Preserve the count without duplicating raw error objects."""
    secret = "SYNTHETIC_EXCEPTION_SECRET_MARKER"

    errors = [{"message": secret, "path": [secret]} for _ in range(count)]
    error = AlexaGraphQLError(errors)

    assert error.error_count == count
    assert len(error.errors) == min(count, 1)
    assert secret not in repr(error)
    assert secret not in str(error)
    assert secret not in repr(vars(error))
    assert secret not in repr(error.args)


@pytest.mark.parametrize("rich", [False, True])
async def test_invalid_state_response_has_distinct_exception(
    rich: bool,
) -> None:
    """Invalid state data must use the structural error category."""
    client = _client(_endpoint_response([{"endpointId": "unexpected"}]))

    with pytest.raises(
        AlexaGraphQLResponseError,
        match="Invalid GraphQL response",
    ) as exc:
        await client.async_get_states(["ep"], rich=rich)

    assert not isinstance(exc.value, AlexaGraphQLError)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


@pytest.mark.parametrize("rich", [False, True])
async def test_reported_state_error_preserves_exception_category(
    rich: bool,
) -> None:
    """Actual GraphQL errors retain their existing category."""
    client = _client({"errors": [{"message": "Unknown type Setpoint"}]})

    with pytest.raises(AlexaGraphQLError) as exc:
        await client.async_get_states(["ep"], rich=rich)

    assert not isinstance(exc.value, AlexaGraphQLResponseError)
    assert exc.value.error_count == 1


async def test_invalid_state_error_list_cannot_trigger_fallback() -> None:
    """An invalid error list is a structural response failure."""
    client = _client({"errors": ["synthetic"]})

    with pytest.raises(AlexaGraphQLResponseError):
        await client.async_get_states(["ep"])


async def test_structural_exception_does_not_expose_response_data() -> None:
    """Structural exceptions must not contain arbitrary server data."""
    secret = "SYNTHETIC_STRUCTURAL_SECRET_MARKER"

    client = _client(_endpoint_response([{"endpointId": secret}]))

    with pytest.raises(AlexaGraphQLResponseError) as exc:
        await client.async_get_states(["ep"])

    assert secret not in str(exc.value)
    assert secret not in repr(exc.value)
    assert secret not in repr(vars(exc.value))
    assert secret not in repr(exc.value.args)


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        ([{"message": "Unknown type Setpoint"}], True),
        ([{"message": "Unknown type 'Setpoint'."}], True),
        ([{"message": 'Unknown type "Setpoint".'}], True),
        (
            [
                {
                    "message": "Unknown type RangeConfiguration",
                    "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"},
                }
            ],
            True,
        ),
        ([{"message": "Unknown type OtherType"}], False),
        ([{"message": "Internal server error"}], False),
        (
            [{"message": "Unknown type Setpoint SYNTHETIC_SECRET_MARKER"}],
            False,
        ),
        (
            [{"message": "Unknown type Setpoint", "path": ["x"]}],
            False,
        ),
        (
            [
                {
                    "message": "Unknown type Setpoint",
                    "extensions": {"code": "UNAUTHENTICATED"},
                }
            ],
            False,
        ),
        (
            [
                {"message": "Unknown type Setpoint"},
                {"message": "Internal server error"},
            ],
            False,
        ),
        ([], False),
        ([{"message": True}], False),
        (
            [
                {
                    "message": "Unknown type Setpoint",
                    "extensions": "invalid",
                }
            ],
            False,
        ),
    ],
)
def test_rich_schema_error_classification(
    errors: list[dict[str, Any]], expected: bool
) -> None:
    """Only explicit rich fragment schema errors permit fallback."""
    error = AlexaGraphQLError(errors)

    assert error.schema_incompatible is expected
    assert "SYNTHETIC_SECRET_MARKER" not in repr(vars(error))
    assert "SYNTHETIC_SECRET_MARKER" not in repr(error.args)


async def test_state_schema_classification_survives_sanitization() -> None:
    """The derived compatibility flag survives API error sanitization."""
    client = _client(
        {
            "errors": [{"message": "Unknown type Setpoint"}],
        }
    )

    with pytest.raises(AlexaGraphQLError) as exc:
        await client.async_get_states(["ep"])

    assert exc.value.schema_incompatible is True
    assert "Unknown type Setpoint" not in repr(vars(exc.value))


def _wire_response(
    status: int = 200,
    *,
    body: bytes = b"{}",
    location: str | None = None,
) -> MagicMock:
    """Simulate an HTTP response at the aiohttp boundary."""
    response = MagicMock()
    response.url = URL("https://alexa.amazon.de/nexus/v1/graphql")
    response.status = status
    response.cookies = SimpleCookie()
    response.headers = {"Location": location} if location else {}
    response.read = AsyncMock(return_value=body)
    response.json = AsyncMock(side_effect=lambda **kwargs: kwargs["loads"](body))
    return response


def _real_wrapper_client(
    tmp_path: Path,
    responses: list[MagicMock],
) -> tuple[AlexaSmartHomeClient, MagicMock]:
    """Use the real library wrapper with a simulated HTTP session."""
    session = MagicMock()
    session.headers = {}
    session.auth = None
    session.trust_env = False
    session.cookie_jar = CookieJar()
    session.request = AsyncMock(side_effect=responses)

    state = AmazonSessionStateData(
        "https://www.amazon.de",
        "synthetic@example.invalid",
        "",
        login_data={
            "website_cookies": {"synthetic-cookie": "synthetic-value"},
            "store_authentication_cookie": {
                "cookie": "SYNTHETIC_SESSION_MARKER",
            },
        },
    )

    wrapper = AmazonHttpWrapper(
        session,
        state,
        AmazonSaveDataConfig(path=tmp_path),
    )

    api = MagicMock()
    api._session_state_data = state
    api._http_wrapper = wrapper

    return AlexaSmartHomeClient(api), session


@pytest.mark.parametrize("envelope", ["dict", "array", "wrapper"])
async def test_real_wrapper_decodes_graphql_response(
    tmp_path: Path,
    envelope: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exercise the actual library JSON normalization and HA parser."""
    endpoint = {"endpointId": "ep", "features": []}
    payload = _endpoint_response([endpoint])

    if envelope == "array":
        payload = [payload]
    elif envelope == "wrapper":
        payload = {"generatedArrayWrapper": [payload]}

    response = _wire_response(body=json.dumps(payload).encode("utf-8"))

    client, session = _real_wrapper_client(tmp_path, [response])

    with caplog.at_level("DEBUG"):
        assert await client.async_get_states(["ep"]) == {
            "ep": endpoint,
        }

    session.request.assert_awaited_once()

    request = session.request.await_args

    assert request.args == (
        "POST",
        URL("https://alexa.amazon.de/nexus/v1/graphql"),
    )
    assert request.kwargs["allow_redirects"] is False
    assert request.kwargs["raise_for_status"] is False

    sent = json.loads(request.kwargs["data"])
    assert sent["variables"] == {"endpointIds": ["ep"]}
    assert sent["query"] == QUERY_STATE_RICH

    response.read.assert_awaited_once()
    response.json.assert_awaited_once()

    secure_cookies = session.cookie_jar.filter_cookies(URL("https://alexa.amazon.de"))
    insecure_cookies = session.cookie_jar.filter_cookies(URL("http://alexa.amazon.de"))
    unrelated_cookies = session.cookie_jar.filter_cookies(
        URL("https://example.invalid")
    )

    assert secure_cookies["session-token"].value == "SYNTHETIC_SESSION_MARKER"
    assert "session-token" not in insecure_cookies
    assert "session-token" not in unrelated_cookies
    assert "SYNTHETIC_SESSION_MARKER" not in caplog.text


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_real_wrapper_retries_read_operations(
    tmp_path: Path,
    status: int,
) -> None:
    """Read requests may retry the documented transient HTTP statuses."""
    first = _wire_response(status)

    second = _wire_response(body=json.dumps(_endpoint_response([])).encode("utf-8"))

    client, session = _real_wrapper_client(tmp_path, [first, second])

    with patch(
        "aioamazondevices.http_wrapper.asyncio.sleep",
        new_callable=AsyncMock,
    ) as sleep:
        assert await client.async_list_endpoints() == []

    assert session.request.await_count == 2
    sleep.assert_awaited_once_with(2)
    first.release.assert_called_once()
    second.read.assert_awaited_once()


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_real_wrapper_does_not_retry_mutations(
    tmp_path: Path,
    status: int,
) -> None:
    """Fail-fast writes must not retry transient HTTP statuses."""
    response = _wire_response(status)

    client, session = _real_wrapper_client(tmp_path, [response])

    with (
        patch(
            "aioamazondevices.http_wrapper.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep,
        pytest.raises(CannotRetrieveData),
    ):
        await client.async_set_feature("ep", "power", "turnOn")

    session.request.assert_awaited_once()
    sleep.assert_not_awaited()
    response.release.assert_called_once()


@pytest.mark.parametrize(
    ("status", "location", "expected_error"),
    [
        (
            307,
            "https://example.invalid/collect",
            CannotConnect,
        ),
        (
            307,
            "https://alexa.amazon.com/nexus/v1/graphql",
            CannotConnect,
        ),
        (
            308,
            "https://alexa.amazon.com/nexus/v1/graphql",
            CannotConnect,
        ),
        (
            302,
            "https://www.amazon.de/ap/signin",
            CannotAuthenticate,
        ),
    ],
)
async def test_real_wrapper_rejects_cross_origin_mutation_redirect(
    tmp_path: Path,
    status: int,
    location: str,
    expected_error: type[Exception],
) -> None:
    """Never replay an authenticated mutation across origins."""
    response = _wire_response(status, location=location)

    client, session = _real_wrapper_client(tmp_path, [response])

    with pytest.raises(expected_error):
        await client.async_set_feature("ep", "power", "turnOn")

    session.request.assert_awaited_once()
    response.release.assert_called_once()
    response.read.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403])
async def test_real_wrapper_preserves_authentication_failure(
    tmp_path: Path,
    status: int,
) -> None:
    """HTTP authentication failures keep their original category."""
    response = _wire_response(status)

    client, session = _real_wrapper_client(tmp_path, [response])

    with pytest.raises(CannotAuthenticate):
        await client.async_list_endpoints()

    session.request.assert_awaited_once()
    response.release.assert_called_once()


@pytest.mark.parametrize(
    "body",
    [
        b'{"SYNTHETIC_JSON_MARKER":',
        b'"SYNTHETIC_JSON_MARKER"',
    ],
)
async def test_real_wrapper_sanitizes_json_failures(
    tmp_path: Path,
    body: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed JSON and unsupported roots cannot leak server data."""
    response = _wire_response(body=body)

    client, session = _real_wrapper_client(tmp_path, [response])

    with (
        caplog.at_level("DEBUG"),
        pytest.raises(
            CannotRetrieveData,
            match="Invalid Amazon JSON response",
        ) as exc,
    ):
        await client.async_list_endpoints()

    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert "SYNTHETIC_JSON_MARKER" not in str(exc.value)
    assert "SYNTHETIC_JSON_MARKER" not in repr(exc.value)
    assert "SYNTHETIC_JSON_MARKER" not in caplog.text

    session.request.assert_awaited_once()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_real_wrapper_blocks_same_origin_mutation_redirect(
    tmp_path: Path,
    status: int,
) -> None:
    """A mutation must never initiate a redirect follow-up request."""
    response = _wire_response(
        status,
        location="https://alexa.amazon.de/nexus/v1/graphql?redirected=1",
    )

    client, session = _real_wrapper_client(tmp_path, [response])

    with pytest.raises(CannotConnect, match="Amazon redirect not followed"):
        await client.async_set_feature("ep", "power", "turnOn")

    session.request.assert_awaited_once()
    response.release.assert_called_once()
    response.read.assert_not_awaited()
    response.json.assert_not_awaited()


async def test_real_wrapper_accepts_direct_mutation_success(
    tmp_path: Path,
) -> None:
    """The restrictive transport policy preserves direct success."""
    result = _successful_feature_result()

    response = _wire_response(
        body=json.dumps(_feature_response(result)).encode("utf-8"),
    )

    client, session = _real_wrapper_client(tmp_path, [response])

    assert await client.async_set_feature("ep", "power", "turnOn") == result

    session.request.assert_awaited_once()
    response.read.assert_awaited_once()
    response.json.assert_awaited_once()


@pytest.mark.parametrize(
    "state",
    [
        None,
        {},
        {"features": None},
        {"features": {}},
        {
            "features": [
                None,
                "invalid",
                {"name": "power", "properties": None},
                {"name": "thermostat", "properties": {}},
                {"name": "mode", "instance": "5", "properties": [None]},
            ]
        },
    ],
)
def test_optimistic_repairs_malformed_containers(state: Any) -> None:
    """A confirmed command can be reflected even with malformed cached data."""
    before = copy.deepcopy(state)
    updated = with_power_state(state, True)
    updated = with_thermostat_mode(updated, "HEAT")
    updated = with_target_setpoint(updated, 21, "CELSIUS")
    updated = with_auto_setpoints(updated, 18, 24, "CELSIUS")
    updated = with_fan_mode(updated, "3")
    assert state == before
    assert power_state(updated) is True
    assert thermostat_mode(updated) == "HEAT"
    assert target_setpoint(updated) == (21, "CELSIUS")
    assert auto_setpoints(updated) == ((18, "CELSIUS"), (24, "CELSIUS"))
    assert fan_mode(updated) == "3"


def test_optimistic_preserves_unrelated_properties() -> None:
    """Preserve other instances, unrelated properties and endpoint metadata."""
    other = {
        "name": "mode",
        "instance": "6",
        "properties": [{"modeValue": {"value": "2"}}],
    }
    unrelated = {"name": "other", "value": {"nested": [1]}}
    state = {
        "endpointId": "ep",
        "features": [
            other,
            {
                "name": "mode",
                "instance": "5",
                "configuration": {"test": 1},
                "properties": [
                    unrelated,
                    {
                        "name": "mode",
                        "modeValue": {"value": "1"},
                        "error": {"type": "X"},
                    },
                ],
            },
            {
                "name": "power",
                "properties": [
                    unrelated,
                    {"name": "powerState", "error": {"type": "X"}},
                ],
            },
        ],
    }
    before = copy.deepcopy(state)
    updated = with_fan_mode(state, "3")
    updated = with_power_state(updated, False)
    assert fan_mode(updated) == "3"
    assert power_state(updated) is False
    assert updated["endpointId"] == "ep"
    assert updated["features"][0] == other
    assert updated["features"][1]["configuration"] == {"test": 1}
    assert unrelated in updated["features"][1]["properties"]
    assert unrelated in updated["features"][2]["properties"]
    updated["features"][1]["properties"][0]["value"]["nested"].append(2)
    assert state == before


@pytest.mark.parametrize("separate_features", [False, True])
def test_ambiguous_properties_rejected_and_confirmed_updates_repair(
    separate_features: bool,
) -> None:
    """Neither conflicting nor identical duplicates establish a trusted value."""
    features = [
        {"name": "power", "properties": [{"powerStateValue": "ON"}]},
        {
            "name": "thermostat",
            "properties": [
                {"name": "targetSetpoint", "value": {"value": 21, "scale": "CELSIUS"}},
                {"name": "thermostatMode", "thermostatModeValue": "HEAT"},
            ],
        },
        {
            "name": "mode",
            "instance": "5",
            "properties": [{"modeValue": {"value": "1"}}],
        },
        {"name": "connectivity", "properties": [{"reachabilityStatusValue": "OK"}]},
    ]
    if separate_features:
        features += copy.deepcopy(features)
    else:
        for feature in features:
            feature["properties"] += copy.deepcopy(feature["properties"])
    state = {"features": features}
    before = copy.deepcopy(state)
    assert power_state(state) is None
    assert thermostat_mode(state) is None
    assert target_setpoint(state) is None
    assert fan_mode(state) is None
    assert is_reachable(state) is False
    updated = with_power_state(state, False)
    updated = with_thermostat_mode(updated, "COOL")
    updated = with_target_setpoint(updated, 23, "CELSIUS")
    updated = with_fan_mode(updated, "2")
    assert power_state(updated) is False
    assert thermostat_mode(updated) == "COOL"
    assert target_setpoint(updated) == (23, "CELSIUS")
    assert fan_mode(updated) == "2"
    assert is_reachable(updated) is False
    assert state == before


def test_duplicate_stage_and_limits_are_unknown() -> None:
    """Reject ambiguous HVAC stage and allowed-temperature properties."""
    stage = {"primaryHeaterStageValue": {"value": "ON"}}
    bounds = {
        "thermostatAllowedTemperatureRangeValue": {
            "heating": {"minimum": {"value": 10}, "maximum": {"value": 30}}
        }
    }
    assert (
        hvac_stage(_scalar_state("hvac", [stage, stage]), "primaryHeaterStage") is None
    )
    assert (
        allowed_range(_scalar_state("thermostat", [bounds, bounds]), "heating") is None
    )


def test_qs01e_temperature_property_error() -> None:
    """Even a valid numerical temperature is unknown when its property failed."""
    healthy = {"value": {"value": 20, "scale": "CELSIUS"}}
    assert _temperature(healthy) == (20.0, "CELSIUS")
    assert _temperature({**healthy, "error": {"type": "synthetic"}}) is None


def test_qs01e_unknown_temperature_range_kind() -> None:
    """Reject an unsupported range kind, even when it contains valid limits."""
    limits = {
        "minimum": {"value": 10, "scale": "CELSIUS"},
        "maximum": {"value": 30, "scale": "CELSIUS"},
    }
    state = {
        "features": [
            {
                "name": "thermostat",
                "properties": [
                    {
                        "thermostatAllowedTemperatureRangeValue": {
                            "heating": limits,
                            "unsupported": limits,
                        }
                    }
                ],
            }
        ]
    }
    assert allowed_range(state, "heating") == (10.0, 30.0)
    assert allowed_range(state, "unsupported") is None


async def test_qs01e_state_errors_without_endpoints(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty endpoint list with errors is a failure, not a valid empty state."""
    marker = "SYNTHETIC_GRAPHQL_ERROR"
    response = {
        "data": {"listEndpoints": {"endpoints": []}},
        "errors": [{"message": marker}],
    }
    client = AlexaSmartHomeClient(MagicMock())
    with (
        patch.object(client, "_graphql", AsyncMock(return_value=response)) as request,
        pytest.raises(AlexaGraphQLError) as caught,
    ):
        await client.async_get_states(["synthetic-endpoint"])
    request.assert_awaited_once_with(
        QUERY_STATE_RICH, {"endpointIds": ["synthetic-endpoint"]}
    )
    assert caught.value.error_count == 1
    assert marker not in str(caught.value)
    assert marker not in repr(caught.value)
    assert marker not in caplog.text
