"""Offline tests of the optional push integration."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amazon_smart_devices.const import CONF_LOGIN_DATA
from custom_components.amazon_smart_devices.push import PushUpdates

from .conftest import LOGIN_DATA


async def test_push_filters_and_coalesces(hass: HomeAssistant) -> None:
    """Only accepted events schedule a refresh; bursts do not fan out."""
    api = MagicMock()
    api.start_http2_processing = AsyncMock()
    api.stop_http2_processing = AsyncMock()
    stream = asyncio.get_running_loop().create_future()
    api.start_http2_processing.return_value = stream
    refresh = AsyncMock()
    client = MagicMock()
    client.aclose = AsyncMock()
    push = PushUpdates(hass, api, lambda eid: eid == "known", refresh)
    with patch(
        "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
        return_value=client,
    ) as factory:
        await push.async_start()
    assert factory.call_args.kwargs["http2"] is True
    assert factory.call_args.kwargs["trust_env"] is False
    assert factory.call_args.kwargs["follow_redirects"] is False
    try:
        await push.async_event("unknown")
        assert not push._pending.is_set()
        for _ in range(10):
            await push.async_event("known")
        assert push._pending.is_set()
        called = asyncio.Event()
        refresh.side_effect = called.set
        await asyncio.wait_for(called.wait(), timeout=5)
        refresh.assert_awaited_once()
    finally:
        await push.async_stop()
        stream.cancel()
    api.stop_http2_processing.assert_awaited_once()
    client.aclose.assert_awaited_once()
    await push.async_event("known")
    assert not push._pending.is_set()


async def test_push_start_failure_falls_back(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    api = MagicMock()
    api.start_http2_processing = AsyncMock(side_effect=RuntimeError("SECRET_MARKER"))
    api.stop_http2_processing = AsyncMock()
    client = MagicMock()
    client.aclose = AsyncMock()
    push = PushUpdates(hass, api, lambda _: True, AsyncMock())
    with patch(
        "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
        return_value=client,
    ):
        await push.async_start()
    client.aclose.assert_awaited_once()
    assert not push._active
    assert "SECRET_MARKER" not in caplog.text
    assert "periodic polling remains active" in caplog.text


async def test_push_updates_tokens_and_rejects_stale_entry(
    hass: HomeAssistant,
    mock_echo_api: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    coordinator = config_entry.runtime_data
    assert coordinator.name == "Amazon Smart Devices"
    assert not coordinator._accept_push("unknown")
    assert coordinator._accept_push(next(iter(coordinator.devices)))
    refreshed = deepcopy(LOGIN_DATA) | {"access_token": "synthetic-new-token"}
    mock_echo_api.login_data_snapshot.return_value = refreshed
    assert coordinator._accept_push(None)
    assert config_entry.data[CONF_LOGIN_DATA] == refreshed
    wrong_account = deepcopy(refreshed)
    wrong_account["customer_info"]["user_id"] = "different-account"
    mock_echo_api.login_data_snapshot.return_value = wrong_account
    assert not coordinator._accept_push(None)
    assert config_entry.data[CONF_LOGIN_DATA] == refreshed
    newer = deepcopy(LOGIN_DATA) | {"access_token": "synthetic-newer-token"}
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_LOGIN_DATA: newer}
    )
    assert not coordinator._accept_push(None)
    assert config_entry.data[CONF_LOGIN_DATA] == newer
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_push_stops_worker_when_stream_ends(hass: HomeAssistant) -> None:
    api = MagicMock()
    stream = asyncio.get_running_loop().create_future()
    api.start_http2_processing = AsyncMock(return_value=stream)
    api.stop_http2_processing = AsyncMock()
    client = MagicMock()
    client.aclose = AsyncMock()
    refresh = AsyncMock()
    push = PushUpdates(hass, api, lambda _: True, refresh)
    with patch(
        "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
        return_value=client,
    ):
        await push.async_start()
    try:
        stream.set_exception(RuntimeError("synthetic failure"))
        await asyncio.sleep(0)
        assert not push._active
        await push.async_event("known")
        assert not push._pending.is_set()
        refresh.assert_not_awaited()
    finally:
        await push.async_stop()
    client.aclose.assert_awaited_once()


async def test_qs01c_duplicate_push_start(hass: HomeAssistant) -> None:
    """Repeated start requests must not create another HTTP client or worker."""
    api = MagicMock()
    stream = asyncio.get_running_loop().create_future()
    api.start_http2_processing = AsyncMock(return_value=stream)
    api.stop_http2_processing = AsyncMock()
    client = MagicMock()
    client.aclose = AsyncMock()
    push = PushUpdates(hass, api, lambda _: True, AsyncMock())
    try:
        with patch(
            "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
            return_value=client,
        ) as factory:
            await push.async_start()
            worker = push._worker
            await push.async_start()
        factory.assert_called_once()
        api.start_http2_processing.assert_awaited_once()
        assert worker is not None
        assert push._worker is worker
    finally:
        await push.async_stop()
        stream.cancel()
    client.aclose.assert_awaited_once()


async def test_qs01c_cancelled_start_releases_transport(hass: HomeAssistant) -> None:
    """Cancellation is propagated after the owned transport is cleaned up."""
    api = MagicMock()
    api.start_http2_processing = AsyncMock(side_effect=asyncio.CancelledError)
    api.stop_http2_processing = AsyncMock()
    client = MagicMock()
    client.aclose = AsyncMock()
    push = PushUpdates(hass, api, lambda _: True, AsyncMock())
    with (
        patch(
            "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
            return_value=client,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await push.async_start()
    api.stop_http2_processing.assert_awaited_once()
    client.aclose.assert_awaited_once()
    assert not push._active
    assert push._client is None
    assert push._stream is None
    assert push._worker is None


async def test_qs01c_refresh_failure_and_worker_exit(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed refresh is sanitized; the worker exits when push is stopped."""
    refresh = AsyncMock()
    push = PushUpdates(hass, MagicMock(), lambda _: True, refresh)

    async def fail_and_stop() -> None:
        push._active = False
        raise RuntimeError("SYNTHETIC_REFRESH_SECRET")

    refresh.side_effect = fail_and_stop
    push._active = True
    await push.async_event("known")
    # Run the worker directly with no real time delay or network activity.
    with patch(
        "custom_components.amazon_smart_devices.push.asyncio.sleep",
        new_callable=AsyncMock,
    ):
        await push._async_worker()
    refresh.assert_awaited_once()
    assert not push._pending.is_set()
    assert not push._active
    assert "Amazon push refresh failed; polling remains active" in caplog.text
    assert "SYNTHETIC_REFRESH_SECRET" not in caplog.text


async def test_qs01c_stream_done_without_worker(hass: HomeAssistant) -> None:
    """The completion handler also tolerates a partially initialized transport."""
    push = PushUpdates(hass, MagicMock(), lambda _: True, AsyncMock())
    # Exercise the defensive callback state with no worker allocated yet.
    push._active = True
    push._pending.set()
    stream = asyncio.get_running_loop().create_future()
    stream.cancel()
    push._stream_done(stream)
    assert not push._active
    assert not push._pending.is_set()
    assert push._worker is None


async def test_qs01c_cleanup_errors_are_sanitized(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Both shutdown errors are contained without retaining transport references."""
    api = MagicMock()
    stream = asyncio.get_running_loop().create_future()
    api.start_http2_processing = AsyncMock(return_value=stream)
    api.stop_http2_processing = AsyncMock(
        side_effect=RuntimeError("SYNTHETIC_SHUTDOWN_SECRET")
    )
    client = MagicMock()
    client.aclose = AsyncMock(side_effect=RuntimeError("SYNTHETIC_CLOSE_SECRET"))
    push = PushUpdates(hass, api, lambda _: True, AsyncMock())
    try:
        with patch(
            "custom_components.amazon_smart_devices.push.httpx.AsyncClient",
            return_value=client,
        ):
            await push.async_start()
    finally:
        await push.async_stop()
        stream.cancel()
    api.stop_http2_processing.assert_awaited_once()
    client.aclose.assert_awaited_once()
    assert not push._active
    assert push._worker is None
    assert push._client is None
    assert push._stream is None
    assert "Amazon push shutdown failed" in caplog.text
    assert "Amazon push client cleanup failed" in caplog.text
    assert "SYNTHETIC_SHUTDOWN_SECRET" not in caplog.text
    assert "SYNTHETIC_CLOSE_SECRET" not in caplog.text
    await push.async_stop()
    client.aclose.assert_awaited_once()


async def test_qs05b_push_refresh_logs_state_transitions(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Only log callback failures and recoveries once per sequence."""
    caplog.set_level(20)
    marker = "SYNTHETIC_PUSH_REFRESH_SECRET"
    refresh = AsyncMock()
    push = PushUpdates(hass, MagicMock(), lambda _: True, refresh)
    failures = iter((True, True, False, False, True, False))
    seen: list[bool] = []

    async def refresh_once() -> None:
        failed = next(failures)
        seen.append(failed)
        if len(seen) == 6:
            push._active = False
        else:
            await push.async_event("known")
        if failed:
            raise RuntimeError(marker)

    refresh.side_effect = refresh_once
    push._active = True
    await push.async_event("known")
    with patch(
        "custom_components.amazon_smart_devices.push.asyncio.sleep",
        new_callable=AsyncMock,
    ):
        await push._async_worker()
    assert seen == [True, True, False, False, True, False]
    assert refresh.await_count == 6
    assert caplog.text.count("Amazon push refresh failed; polling remains active") == 2
    assert caplog.text.count("Amazon push refresh request recovered") == 2
    assert marker not in caplog.text
    assert not push._active
