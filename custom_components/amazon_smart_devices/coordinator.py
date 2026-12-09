"""Data update coordinator for Amazon Smart Devices."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from aioamazondevices.api import AmazonEchoApi
from aioamazondevices.exceptions import (
    AmazonError,
    CannotAuthenticate,
)
from aioamazondevices.structures import AmazonSaveDataConfig
from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AlexaGraphQLError,
    AlexaSmartHomeClient,
    DeviceKind,
    device_kind,
    endpoint_text,
    summarize_endpoints,
)
from .auth_data import snapshot_login_data
from .const import CONF_LOGIN_DATA, DISCOVERY_INTERVAL, DOMAIN, LOGGER, SCAN_INTERVAL
from .push import PushUpdates

type SmartDevicesConfigEntry = ConfigEntry[SmartDevicesCoordinator]


class SmartDevicesCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls raw Alexa feature state for every supported device.

    ``data`` maps endpoint id -> raw GraphQL endpoint state. Parsing lives in
    ``api.py`` helpers used by the entities, so the raw payload stays
    available to diagnostics unchanged.
    """

    config_entry: SmartDevicesConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: SmartDevicesConfigEntry,
        session: ClientSession,
    ) -> None:
        """Initialize the coordinator."""
        self._session = session
        self._input_data = deepcopy(dict(entry.data))
        username = self._input_data.get(CONF_USERNAME)
        if not isinstance(username, str) or not username.strip():
            raise CannotAuthenticate("Invalid stored Amazon username")
        stored = snapshot_login_data(
            self._input_data.get(CONF_LOGIN_DATA), expected_account=entry.unique_id
        )
        api = AmazonEchoApi(
            session,
            username,
            "",
            login_data=stored,
            save_data=AmazonSaveDataConfig(path=Path(hass.config.path(DOMAIN))),
        )
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name="Amazon Smart Devices",
            update_interval=SCAN_INTERVAL,
        )
        self.client = AlexaSmartHomeClient(api)
        # endpoint id -> listEndpoints metadata (name, model, features ...)
        self.devices: dict[str, dict[str, Any]] = {}
        self.kinds: dict[str, DeviceKind] = {}
        self.endpoint_summary: dict[str, int] = {}
        self.rich_state_supported = True
        self._last_discovery: datetime | None = None
        self._rediscovery_failed = False
        self._no_supported_devices = False
        self._push: PushUpdates | None = None
        self._push_entry_data: Mapping[str, Any] | None = None

    async def async_start_push(self) -> None:
        """Enable optional push after the first successful state refresh."""
        if self._push is not None:
            return
        self._push_entry_data = self.config_entry.data
        self._push = PushUpdates(
            self.hass, self.client.api, self._accept_push, self.async_request_refresh
        )
        await self._push.async_start()

    def _accept_push(self, endpoint_id: str | None) -> bool:
        """Accept only known endpoints; persist refreshed tokens on connection."""
        if self._push_entry_data != self.config_entry.data:
            return False  # a newer config entry must not be overwritten
        if endpoint_id is not None:
            return endpoint_id in self.devices
        try:
            snapshot = snapshot_login_data(
                self.client.api.login_data_snapshot(),
                expected_account=self.config_entry.unique_id,
            )
            updated = {**self.config_entry.data, CONF_LOGIN_DATA: snapshot}
            updated.pop(CONF_PASSWORD, None)
            if updated != self.config_entry.data:
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=updated
                )
            self._push_entry_data = self.config_entry.data
        except (AmazonError, KeyError, TypeError, ValueError):
            LOGGER.warning("Amazon push token snapshot rejected")
            return False
        return True

    async def async_close_session(self) -> None:
        """Close this entry's dedicated HTTP session, not a shared HA session."""
        try:
            if self._push is not None:
                await self._push.async_stop()
        finally:
            self._push = None
            self._push_entry_data = None
            self._input_data = {}
            self._session.cookie_jar.clear()
            self._session.detach()

    def _persist_login_data(self, login_data: object) -> None:
        """Persist a detached, account-bound snapshot without overwriting reauth."""
        expected = snapshot_login_data(
            self._input_data.get(CONF_LOGIN_DATA),
            expected_account=self.config_entry.unique_id,
        )["customer_info"]["user_id"]
        snapshot = snapshot_login_data(login_data, expected_account=expected)
        current = dict(self.config_entry.data)
        if current != self._input_data:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="entry_changed"
            )
        updated = {**current, CONF_LOGIN_DATA: snapshot}
        updated.pop(CONF_PASSWORD, None)
        if updated != current:
            self.hass.config_entries.async_update_entry(self.config_entry, data=updated)
        self._input_data = {}

    async def _async_setup(self) -> None:
        """Log in with stored tokens, persist refresh results and discover devices."""
        try:
            login_data = await self.client.api.login.login_mode_stored_data()
            self._persist_login_data(login_data)
        except (CannotAuthenticate, KeyError, TypeError, ValueError):
            auth_failed = True
        except AmazonError:
            auth_failed = False
        else:
            await self._async_discover()
            return
        if auth_failed:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            )
        raise UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": "Amazon authentication request failed"},
        )

    async def _async_discover(self) -> None:
        """(Re)read the endpoint list and register supported devices."""
        auth_failed: bool | None
        try:
            endpoints = await self.client.async_list_endpoints()
        except CannotAuthenticate:
            auth_failed = True
        except (AmazonError, ValueError):
            if self.devices:
                if not self._rediscovery_failed:
                    LOGGER.warning("Device re-discovery failed")
                    self._rediscovery_failed = True
                return
            auth_failed = False
        else:
            auth_failed = None
        if auth_failed is True:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            )
        if auth_failed is False:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": "Amazon device discovery failed"},
            )

        self.endpoint_summary = summarize_endpoints(endpoints)
        devices: dict[str, dict[str, Any]] = {}
        kinds: dict[str, DeviceKind] = {}
        for endpoint in endpoints:
            endpoint_id = endpoint.get("endpointId")
            if endpoint_id and (kind := device_kind(endpoint)):
                devices[endpoint_id] = endpoint
                kinds[endpoint_id] = kind
        self.devices, self.kinds = devices, kinds
        self._last_discovery = dt_util.utcnow()
        self._register_devices()
        self._log_discovery_result(len(endpoints))

    def _log_discovery_result(self, endpoint_count: int) -> None:
        """Log discovery transitions without repeating unchanged conditions."""
        if self._rediscovery_failed:
            LOGGER.info("Device re-discovery recovered")
            self._rediscovery_failed = False
        if not self.devices:
            if not self._no_supported_devices:
                LOGGER.warning(
                    "No supported device among %d Alexa endpoints (categories: %s)",
                    endpoint_count,
                    self.endpoint_summary,
                )
                self._no_supported_devices = True
        elif self._no_supported_devices:
            LOGGER.info("Supported Alexa devices found again")
            self._no_supported_devices = False

    def _register_devices(self) -> None:
        """Create/refresh a device registry entry per supported device.

        Done here (not only from entities) so a device type without an entity
        platform yet (the thermostat until Milestone 3) still shows up under
        Settings -> Devices.
        """
        registry = dr.async_get(self.hass)
        for endpoint_id, endpoint in self.devices.items():
            registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, endpoint_id)},
                manufacturer=endpoint_text(endpoint, "manufacturer") or "Amazon",
                model=endpoint_text(endpoint, "model"),
                name=endpoint_text(endpoint, "friendlyNameObject")
                or self.kinds[endpoint_id].replace("_", " ").title(),
                serial_number=endpoint_text(endpoint, "serialNumber"),
                sw_version=endpoint_text(endpoint, "softwareVersion"),
            )

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch raw state for all supported devices."""
        if (
            self._last_discovery is None
            or dt_util.utcnow() - self._last_discovery > DISCOVERY_INTERVAL
        ):
            await self._async_discover()

        ids = list(self.devices)

        try:
            try:
                return await self.client.async_get_states(
                    ids, rich=self.rich_state_supported
                )
            except AlexaGraphQLError as err:
                if not self.rich_state_supported or not err.schema_incompatible:
                    raise

            LOGGER.debug("Rich state schema incompatible; trying the minimal query")

            data = await self.client.async_get_states(ids, rich=False)

            LOGGER.warning("Rich state schema incompatible; using the minimal query")
            self.rich_state_supported = False
            return data

        except CannotAuthenticate:
            auth_failed = True
        except (AmazonError, ValueError):
            auth_failed = False
        if auth_failed:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            )
        raise UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="cannot_retrieve_data",
            translation_placeholders={"error": "Amazon state request failed"},
        )

    def ids_of(self, kind: DeviceKind) -> list[str]:
        """Return endpoint ids of one device type."""
        return [eid for eid, k in self.kinds.items() if k is kind]

    def async_set_optimistic(self, endpoint_id: str, state: dict[str, Any]) -> None:
        """Replace one device's state after a successful command.

        Alexa's state cache can lag a command by a few seconds, so an
        immediate re-poll may return the old value; the next scheduled poll
        reconciles.
        """
        self.async_set_updated_data({**(self.data or {}), endpoint_id: state})
