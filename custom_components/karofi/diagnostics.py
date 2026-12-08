"""Diagnostics support for the Karofi integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, WaterMode, WaterQuality
from .coordinator import KarofiDataCoordinator


def _quality_text(quality: WaterQuality | str) -> str:
    """Return a JSON-friendly quality value.

    Args:
        quality: Quality enum or raw string from the coordinator.

    Returns:
        The enum value or the raw string.
    """
    return quality.value if isinstance(quality, WaterQuality) else str(quality)


def _water_mode_text(water_mode: WaterMode | str) -> str:
    """Return a JSON-friendly water-mode value.

    Args:
        water_mode: Water-mode enum or raw string from the coordinator.

    Returns:
        The enum value or the raw string.
    """
    return water_mode.value if isinstance(water_mode, WaterMode) else str(water_mode)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, object]:
    """Return diagnostics for a Karofi config entry.

    Args:
        hass: HomeAssistant instance.
        entry: Integration config entry.

    Returns:
        JSON-serializable diagnostics with the device MAC masked.
    """
    coordinator: KarofiDataCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        return {"entry_state": entry.state.value}
    data = coordinator.data

    filters: dict[str, dict[str, object]] = {}
    for filter_key in coordinator.get_known_filter_keys():
        filter_data = data.filters.get(filter_key)
        if filter_data is None:
            continue
        filters[filter_key] = {
            "name": filter_data.name,
            "remaining_hours": filter_data.remaining_hours,
            "lifetime_hours": filter_data.lifetime_hours,
            "remaining_days": filter_data.remaining_days,
            "lifetime_days": filter_data.lifetime_days,
            "percent": filter_data.percent,
            "runtime_remaining_hours": filter_data.runtime_remaining_hours,
            "runtime_total_hours": filter_data.runtime_total_hours,
            "runtime_percent": filter_data.runtime_percent,
            "telemetry_synced": filter_data.telemetry_synced,
            "last_seen": filter_data.last_seen.isoformat() if filter_data.last_seen else None,
            "stale": coordinator.is_filter_data_stale(filter_key),
            "reset_date": data.filter_reset_dates.get(filter_key),
        }

    return {
        "device": {
            "name": coordinator.device_name,
            "mac": coordinator.masked_mac,
            "connected": data.connected,
            "signal_strength": data.signal_strength,
            "last_seen": data.last_seen.isoformat() if data.last_seen else None,
        },
        "tds": {
            "value": data.tds,
            "quality": _quality_text(data.quality),
        },
        "hydrogen_ppb": data.hydrogen_ppb,
        "alkaline_level": data.alkaline_level,
        "water_mode": _water_mode_text(data.water_mode),
        "supported_water_modes": sorted(mode.value for mode in data.supported_water_modes),
        "errors": list(data.errors),
        "filters": filters,
        "pending_resets": coordinator.get_pending_reset_diagnostics(),
    }
