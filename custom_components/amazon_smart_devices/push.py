"""Optional cloud push invalidations with the existing polling fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import ssl

from aioamazondevices.api import AmazonEchoApi
from homeassistant.core import HomeAssistant
import httpx

from .const import LOGGER


class PushUpdates:
    """Own one dedicated HTTP/2 client and one coalescing refresh worker."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: AmazonEchoApi,
        on_change: Callable[[str | None], bool],
        refresh: Callable[[], Awaitable[None]],
    ) -> None:
        self._hass = hass
        self._api = api
        self._on_change = on_change
        self._refresh = refresh
        self._client: httpx.AsyncClient | None = None
        self._stream: asyncio.Task[None] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._pending = asyncio.Event()
        self._active = False

    async def async_start(self) -> None:
        """Start an isolated TLS client; a push failure must not break polling."""
        if self._active:
            return
        try:
            context = await self._hass.async_add_executor_job(
                ssl.create_default_context
            )
            self._client = httpx.AsyncClient(
                verify=context,
                http2=True,
                timeout=None,
                trust_env=False,
                follow_redirects=False,
            )
            self._active = True
            self._stream = await self._api.start_http2_processing(
                self._client, on_smart_home_change=self.async_event
            )
            self._stream.add_done_callback(self._stream_done)
            self._worker = self._hass.async_create_background_task(
                self._async_worker(), "amazon_smart_devices push refresh"
            )
        except asyncio.CancelledError:
            await self.async_stop()
            raise
        except Exception:  # noqa: BLE001 - optional transport must not break setup
            LOGGER.warning("Amazon push unavailable; periodic polling remains active")
            await self.async_stop()

    async def async_event(self, endpoint_id: str | None) -> None:
        """Queue one refresh, without blocking the incoming stream."""
        if self._active and self._on_change(endpoint_id):
            LOGGER.debug(
                "Amazon push connection ready"
                if endpoint_id is None
                else "Amazon push invalidation accepted"
            )
            self._pending.set()

    async def _async_worker(self) -> None:
        refresh_failed = False
        while self._active:
            await self._pending.wait()
            # Coalesce a burst and allow the cloud state cache to settle.
            await asyncio.sleep(1)
            self._pending.clear()
            try:
                LOGGER.debug("Amazon push refresh requested")
                await self._refresh()
            except Exception:  # noqa: BLE001 - never expose raw remote errors
                if not refresh_failed:
                    LOGGER.warning("Amazon push refresh failed; polling remains active")
                    refresh_failed = True
            else:
                if refresh_failed:
                    LOGGER.info("Amazon push refresh request recovered")
                    refresh_failed = False
            # Bound push-triggered calls, even if Amazon floods the stream.
            await asyncio.sleep(4)

    def _stream_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()  # retrieve without logging raw exception content
        if self._active:
            self._active = False
            self._pending.clear()
            if self._worker is not None:
                self._worker.cancel()
            LOGGER.warning("Amazon push stopped; periodic polling remains active")

    async def async_stop(self) -> None:
        """Stop the worker and stream before closing only our own client."""
        self._active = False
        self._pending.clear()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        if self._client is not None:
            try:
                await self._api.stop_http2_processing()
            except Exception:  # noqa: BLE001 - still close owned transport
                LOGGER.warning("Amazon push shutdown failed")
            finally:
                try:
                    await self._client.aclose()
                except Exception:  # noqa: BLE001 - polling must remain available
                    LOGGER.warning("Amazon push client cleanup failed")
                finally:
                    self._client = None
                    self._stream = None
