"""Privacy-minimized, cached diagnostics for Amazon Smart Devices."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Any

from homeassistant.core import HomeAssistant

from .api import DeviceKind, is_reachable
from .coordinator import SmartDevicesConfigEntry

# Unknown server-provided category names can themselves contain personal data.
_CATEGORIES = frozenset({"LIGHT", "SMARTPLUG", "THERMOSTAT", "UNKNOWN"})


def _lib_version() -> str:
    try:
        return version("aioamazondevices")
    except PackageNotFoundError:
        return "unknown"


def _safe_summary(summary: dict[str, int]) -> dict[str, int]:
    result: dict[str, int] = {}
    for key, count in summary.items():
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            continue
        category = key if key in _CATEGORIES else "OTHER"
        result[category] = result.get(category, 0) + count
    return result


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SmartDevicesConfigEntry
) -> dict[str, Any]:
    """Export only cached, aggregate values, never raw account/device payloads."""
    coordinator = entry.runtime_data
    counts = {"reachable": 0, "unreachable": 0, "unknown": 0}
    for state in (coordinator.data or {}).values():
        reachable = is_reachable(state)
        key = {True: "reachable", False: "unreachable", None: "unknown"}[reachable]
        counts[key] += 1
    return {
        "aioamazondevices_version": _lib_version(),
        "rich_state_supported": coordinator.rich_state_supported is True,
        "last_update_success": coordinator.last_update_success is True,
        "endpoint_summary": _safe_summary(coordinator.endpoint_summary),
        "device_kinds": sorted(
            kind.value
            for kind in coordinator.kinds.values()
            if isinstance(kind, DeviceKind)
        ),
        "state_summary": counts,
    }
