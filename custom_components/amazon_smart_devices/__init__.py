"""The Amazon Smart Devices integration."""

from __future__ import annotations

from aioamazondevices.exceptions import AmazonError
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import aiohttp_client, device_registry as dr

from .const import DOMAIN
from .coordinator import SmartDevicesConfigEntry, SmartDevicesCoordinator
from .library_identity import ReviewedLibraryError, require_reviewed_library

# Amazon Smart Plug -> switch, Amazon Smart Thermostat -> climate.
PLATFORMS: list[Platform] = [Platform.CLIMATE, Platform.SWITCH]


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartDevicesConfigEntry
) -> bool:
    """Set up Amazon Smart Devices from a config entry."""
    # A dedicated session: aioamazondevices keeps Amazon cookies in the
    # session's cookie jar, which must not be shared with other integrations.
    try:
        await hass.async_add_executor_job(require_reviewed_library)
    except ReviewedLibraryError:
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="library_mismatch"
        ) from None
    session = aiohttp_client.async_create_clientsession(hass)
    setup_complete = False
    coordinator = None
    try:
        try:
            coordinator = SmartDevicesCoordinator(hass, entry, session)
        except (AmazonError, KeyError, TypeError, ValueError):
            coordinator = None
        if coordinator is None:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            )
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        await coordinator.async_start_push()
        setup_complete = True
        return True
    finally:
        if not setup_complete:
            if coordinator is not None:
                await coordinator.async_close_session()
            else:
                session.cookie_jar.clear()
                session.detach()


async def async_unload_entry(
    hass: HomeAssistant, entry: SmartDevicesConfigEntry
) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and (coordinator := getattr(entry, "runtime_data", None)) is not None:
        await coordinator.async_close_session()
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SmartDevicesConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow removing a device that is no longer on the Alexa account."""
    return not any(
        identifier
        for identifier in device.identifiers
        if identifier[0] == DOMAIN and identifier[1] in entry.runtime_data.devices
    )
