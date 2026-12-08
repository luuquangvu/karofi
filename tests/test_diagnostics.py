"""Tests for the Karofi diagnostics platform."""

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.karofi.const import DOMAIN, WaterMode, WaterQuality
from custom_components.karofi.coordinator import KarofiDataCoordinator
from custom_components.karofi.diagnostics import async_get_config_entry_diagnostics
from custom_components.karofi.models import KarofiFilterData, PendingFilterReset
from tests.ha_test_harness import MockConfigEntry


async def test_diagnostics_without_coordinator(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Report the config entry state when no coordinator is loaded."""
    mock_config_entry.add_to_hass(hass)
    assert await async_get_config_entry_diagnostics(hass, mock_config_entry) == {
        "entry_state": "not_loaded"
    }


async def test_diagnostics_masks_mac_and_includes_filter_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Return useful diagnostics without exposing the full MAC address.

    Args:
        hass: Home Assistant test instance.
        mock_config_entry: Fixture providing mock config entry.
    """
    mock_config_entry.add_to_hass(hass)
    coordinator = KarofiDataCoordinator(
        hass,
        mock_config_entry,
        mac_address="aa:bb:cc:11:22:33",
        name="Karofi Purifier",
    )
    hass.data.setdefault(DOMAIN, {})[mock_config_entry.entry_id] = coordinator

    now = dt_util.utcnow()
    coordinator.data.connected = True
    coordinator.data.tds = 42
    coordinator.data.quality = WaterQuality.GOOD
    coordinator.data.hydrogen_ppb = 1200
    coordinator.data.alkaline_level = 2
    coordinator.data.water_mode = WaterMode.ALKALINE
    coordinator.data.supported_water_modes = {WaterMode.PURE, WaterMode.ALKALINE}
    coordinator.data.signal_strength = -60
    coordinator.data.last_seen = now
    coordinator.data.errors = [4]
    coordinator.data.filter_reset_dates["filter_1"] = now.isoformat()
    coordinator.data.filters["filter_1"] = KarofiFilterData(
        name="Carbon",
        remaining_hours=4320,
        lifetime_hours=8640,
        remaining_days=180,
        lifetime_days=360,
        percent=50,
        runtime_remaining_hours=100,
        runtime_total_hours=200,
        runtime_percent=50,
        telemetry_synced=True,
        last_seen=now,
    )
    coordinator._pending_filter_resets["filter_1"] = PendingFilterReset(
        generation=2,
        lifetime_hours=8640,
        baseline_hours=100,
        runtime_reset_applied=True,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    device = diagnostics["device"]
    assert isinstance(device, dict)
    assert device["mac"] == "**:**:**:**:22:33"
    assert device["name"] == "Karofi Purifier"
    assert device["connected"] is True

    tds = diagnostics["tds"]
    assert isinstance(tds, dict)
    assert tds["value"] == 42
    assert tds["quality"] == "good"

    filters = diagnostics["filters"]
    assert isinstance(filters, dict)
    filter_1 = filters["filter_1"]
    assert isinstance(filter_1, dict)
    assert filter_1["name"] == "Carbon"
    assert filter_1["percent"] == 50
    assert filter_1["stale"] is False

    pending = diagnostics["pending_resets"]
    assert isinstance(pending, dict)
    pending_filter_1 = pending["filter_1"]
    assert isinstance(pending_filter_1, dict)
    assert pending_filter_1["generation"] == 2
    assert pending_filter_1["runtime_reset_applied"] is True

    assert "aa:bb:cc:11:22:33" not in str(diagnostics)
