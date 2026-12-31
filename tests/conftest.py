"""Fixtures and common test utilities for Karofi tests."""

from collections.abc import AsyncIterator
from unittest.mock import MagicMock, patch

import pytest
from bleak.backends.device import BLEDevice
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant

from custom_components.karofi.const import DOMAIN
from custom_components.karofi.coordinator import KarofiDataCoordinator
from tests.ha_test_harness import MockConfigEntry


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable custom integrations for all tests.

    Args:
        enable_custom_integrations: HA test fixture enabling custom components.
    """


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return a mock config entry.

    Returns:
        MockConfigEntry configured with test MAC and name.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="Máy lọc nước Karofi",
        data={
            CONF_MAC: "aa:bb:cc:11:22:33",
            CONF_NAME: "Máy lọc nước Karofi",
        },
        unique_id="aa:bb:cc:11:22:33",
        entry_id="test_karofi_entry_id_1",
    )


@pytest.fixture
async def loaded_coordinator(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, enable_bluetooth: None
) -> AsyncIterator[KarofiDataCoordinator]:
    """Load all platforms in Vietnamese with a real Bluetooth manager and no GATT device."""
    hass.config.language = "vi"
    mock_config_entry.add_to_hass(hass)
    entry_id = mock_config_entry.entry_id
    with patch.object(KarofiDataCoordinator, "_get_ble_device", return_value=None) as lookup:
        assert await hass.config_entries.async_setup(entry_id)
        try:
            await hass.async_block_till_done(wait_background_tasks=True)
            lookup.assert_called()
            yield hass.data[DOMAIN][entry_id]
        finally:
            if mock_config_entry.state is ConfigEntryState.LOADED:
                assert await hass.config_entries.async_unload(entry_id)
            await hass.async_block_till_done()


@pytest.fixture
def mock_ble_device() -> BLEDevice:
    """Return a mock BLEDevice instance.

    Returns:
        Mock BLEDevice with valid address and name.
    """
    device = MagicMock(spec=BLEDevice)
    device.address = "AA:BB:CC:11:22:33"
    device.name = "karofi-365"
    return device
