"""Tests for the Karofi component initialization and unloading."""

import asyncio
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from bleak.backends.device import BLEDevice
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceRegistry
from homeassistant.helpers.entity_registry import EntityRegistry
from homeassistant.util import dt as dt_util

from custom_components.karofi import async_remove_entry
from custom_components.karofi.const import (
    DOMAIN,
    PENDING_RESET_STORAGE_SUFFIX,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    WaterQuality,
)
from custom_components.karofi.coordinator import KarofiDataCoordinator
from custom_components.karofi.models import KarofiData, PendingFilterReset
from tests.ha_test_harness import MockConfigEntry, async_fire_time_changed


async def test_setup_and_unload_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test successful setup and unload of a config entry.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        hass_storage: Fixture providing mock storage from test harness.
        caplog: Fixture capturing log messages.
    """
    mock_config_entry.add_to_hass(hass)
    caplog.set_level(logging.ERROR, logger="custom_components.karofi.coordinator")

    initial_data = KarofiData(
        tds=None,
        quality=WaterQuality.UNKNOWN,
        connected=False,
        last_seen=None,
        filters_last_seen=None,
        filter_reset_dates={},
    )
    with patch(
        "custom_components.karofi.coordinator.KarofiDataCoordinator._async_update_data",
        new_callable=AsyncMock,
        return_value=initial_data,
    ) as update:
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is True
        await hass.async_block_till_done(wait_background_tasks=True)
        update.assert_awaited_once()

        assert DOMAIN in hass.data
        assert mock_config_entry.entry_id in hass.data[DOMAIN]
        assert "Unexpected error updating listener" not in caplog.text

        unload_result = await hass.config_entries.async_unload(mock_config_entry.entry_id)
        assert unload_result is True
        await hass.async_block_till_done()

        assert mock_config_entry.entry_id not in hass.data[DOMAIN]
        assert f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}" not in hass_storage
        assert (
            f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"
        ) not in hass_storage


async def test_registered_entities_follow_coordinator_and_button_service(
    hass: HomeAssistant,
    loaded_coordinator: KarofiDataCoordinator,
    entity_registry: EntityRegistry,
    device_registry: DeviceRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exercise dynamic platform listeners, device association, recovery and service routing."""
    coordinator = loaded_coordinator
    mac = coordinator.mac_address
    device = device_registry.async_get_device_by_connection(
        (CONNECTION_BLUETOOTH, mac.upper()), coordinator.entry.entry_id
    )
    assert device is not None
    assert (DOMAIN, mac) in device.identifiers
    device_id = device.id

    def registered_id(platform: str, suffix: str) -> str:
        """Look up the entity independently of its localized display name."""
        entity_id = entity_registry.async_get_entity_id(platform, DOMAIN, f"{mac}_{suffix}")
        assert entity_id is not None
        entry = entity_registry.async_get(entity_id)
        assert entry is not None
        assert entry.device_id == device_id
        return entity_id

    tds = registered_id("sensor", "tds")
    rssi = registered_id("sensor", "signal_strength")
    assert hass.states.is_state(tds, STATE_UNAVAILABLE)
    button_uid = f"{mac}_btn_reset_filter_1"
    assert entity_registry.async_get_entity_id("button", DOMAIN, button_uid) is None
    data = coordinator.data
    data.connected = True
    data.tds = 42
    data.signal_strength = -62
    data.filter_reset_dates["filter_1"] = "2026-01-01T00:00:00"
    coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()
    assert hass.states.is_state(tds, "42")
    assert hass.states.is_state(rssi, "-62")
    button = registered_id("button", "btn_reset_filter_1")
    assert hass.states.get(registered_id("sensor", "filter_1_days")) is not None

    coordinator.async_set_update_error(TimeoutError())
    assert hass.states.is_state(tds, STATE_UNAVAILABLE)
    assert hass.states.is_state(button, STATE_UNAVAILABLE)
    assert hass.states.is_state(rssi, "-62")
    coordinator.async_set_updated_data(data)
    assert hass.states.is_state(tds, "42")
    with patch.object(coordinator, "_async_send_reset_command", return_value=True) as send:
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: button}, blocking=True)
        send.assert_awaited_once_with(0)
    assert data.filter_reset_dates["filter_1"] != "2026-01-01T00:00:00"
    assert await hass.config_entries.async_unload(coordinator.entry.entry_id)
    await hass.async_block_till_done()
    # Unload keeps registered entities as unavailable until the entry is removed.
    assert hass.states.is_state(button, STATE_UNAVAILABLE)
    assert hass.states.is_state(tds, STATE_UNAVAILABLE)
    assert "Unexpected error updating listener" not in caplog.text
    assert not any(
        record.name == "homeassistant.helpers.frame" and DOMAIN in record.getMessage().lower()
        for record in (*caplog.get_records("setup"), *caplog.records)
        if record.levelno >= logging.WARNING
    )


async def test_remove_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test removing a config entry cleans up persistent storage.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        hass_storage: Fixture providing mock storage from test harness.
    """
    mock_config_entry.add_to_hass(hass)
    storage_key = f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}"
    pending_storage_key = f"{storage_key}_{PENDING_RESET_STORAGE_SUFFIX}"
    hass_storage[storage_key] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": "2026-01-01T00:00:00"},
    }
    hass_storage[pending_storage_key] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": 4320},
    }
    await async_remove_entry(hass, mock_config_entry)
    assert storage_key not in hass_storage
    assert pending_storage_key not in hass_storage


async def test_setup_entry_schedules_background_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test setup entry runs coordinator setup and schedules background refresh.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
    """
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ) as mock_setup,
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ) as mock_refresh,
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is True
        mock_setup.assert_awaited_once()
        await hass.async_block_till_done()
        mock_refresh.assert_awaited_once()


async def test_setup_entry_fails_on_coordinator_setup_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test setup entry fails when coordinator async_setup raises an error.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
    """
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            side_effect=RuntimeError("Storage failure"),
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ) as mock_refresh,
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is False
        mock_refresh.assert_not_called()
        assert mock_config_entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_unload_entry_cancels_background_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test unloading an entry cancels background refresh tasks.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
    """
    mock_config_entry.add_to_hass(hass)

    task_cancelled = asyncio.Event()

    async def _mock_slow_refresh() -> None:
        """Simulate slow refresh waiting until cancelled."""
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            task_cancelled.set()
            raise

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            side_effect=_mock_slow_refresh,
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is True

        unload_result = await hass.config_entries.async_unload(mock_config_entry.entry_id)
        assert unload_result is True
        await hass.async_block_till_done()

        assert task_cancelled.is_set()
        assert mock_config_entry.entry_id not in hass.data[DOMAIN]


async def test_unload_entry_cancels_pending_unknown_payload_flush(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test unloading an entry cancels queued unknown payload diagnostics.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is True
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]
        coordinator._process_tds_payload(b'{"first_unknown":1}')
        coordinator._process_tds_payload(b'{"second_unknown":2}')
        assert "second_unknown=2" not in caplog.text
        assert coordinator._unknown_payload_flush_handle is not None

        unload_result = await hass.config_entries.async_unload(mock_config_entry.entry_id)
        assert unload_result is True
        await hass.async_block_till_done()

        assert coordinator._unknown_payload_flush_handle is None
        coordinator._handle_unknown_payload_flush()
        assert "second_unknown=2" not in caplog.text


async def test_unload_entry_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test unload failure when platforms fail to unload.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        hass_storage: Storage retained until the entry is explicitly removed.
    """
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert result is True
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=False),
        ):
            unload_result = await hass.config_entries.async_unload(mock_config_entry.entry_id)
            assert unload_result is False
            assert mock_config_entry.entry_id in hass.data[DOMAIN]

        coordinator: KarofiDataCoordinator = hass.data[DOMAIN][mock_config_entry.entry_id]
        key = f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}"
        with patch.object(coordinator, "_async_send_reset_command", return_value=True) as send:
            await coordinator.async_reset_filter("filter_1")
            assert "filter_1" in hass_storage[key]["data"]
            await hass.config_entries.async_remove(mock_config_entry.entry_id)
            assert key not in hass_storage
            with pytest.raises(HomeAssistantError, match="shutdown"):
                await coordinator.async_reset_filter("filter_1")
            send.assert_awaited_once_with(0)


async def test_setup_entry_cleans_up_when_platform_setup_fails(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Remove coordinator state when platform forwarding fails.

    Args:
        hass: Home Assistant test instance.
        mock_config_entry: Fixture providing mock config entry.
    """
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("platform setup failed")),
        ),
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)

    assert result is False
    assert mock_config_entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_setup_entry_removes_coordinator_when_platform_cleanup_fails(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drop coordinator state even when platform cleanup cannot complete.

    Args:
        hass: Home Assistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        caplog: Fixture capturing log messages.
    """
    mock_config_entry.add_to_hass(hass)
    caplog.set_level(logging.ERROR, logger="custom_components.karofi")

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("platform setup failed")),
        ),
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(side_effect=RuntimeError("platform cleanup failed")),
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)

    assert result is False
    assert mock_config_entry.entry_id not in hass.data.get(DOMAIN, {})
    assert "Failed to unload Karofi platforms after setup failure" in caplog.text


async def test_setup_entry_removes_coordinator_when_platform_cleanup_returns_false(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drop coordinator state when platform cleanup reports failure.

    Args:
        hass: Home Assistant test instance.
        mock_config_entry: Fixture providing mock config entry.
        caplog: Fixture capturing log messages.
    """
    mock_config_entry.add_to_hass(hass)
    caplog.set_level(logging.ERROR, logger="custom_components.karofi")

    with (
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_setup",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.karofi.coordinator.KarofiDataCoordinator.async_refresh",
            new_callable=AsyncMock,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("platform setup failed")),
        ),
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=False),
        ),
    ):
        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)

    assert result is False
    assert mock_config_entry.entry_id not in hass.data.get(DOMAIN, {})
    assert "Failed to unload Karofi platforms after setup failure" in caplog.text


async def test_unload_cancels_poll_with_reset_waiting_for_ble(
    hass: HomeAssistant, loaded_coordinator: KarofiDataCoordinator
) -> None:
    """Let Core cancel the background poll before a queued reset can acquire BLE."""
    coordinator = loaded_coordinator
    polling = asyncio.Event()
    queued = asyncio.Event()

    async def poll() -> KarofiData:
        """Hold the BLE session until entry task cancellation."""
        polling.set()
        await asyncio.Event().wait()
        return coordinator.data

    async def reset() -> None:
        """Queue the reset behind the active poll."""
        queued.set()
        await coordinator.async_reset_filter("filter_1")

    with (
        patch.object(coordinator, "_async_update_data_locked", new=poll),
        patch.object(coordinator, "_async_send_reset_command") as command,
    ):
        task = coordinator.entry.async_create_background_task(
            hass, coordinator.async_refresh(), name="karofi_test_poll"
        )
        await polling.wait()
        reset_task = asyncio.create_task(reset())
        await queued.wait()
        async with asyncio.timeout(5):
            assert await hass.config_entries.async_unload(coordinator.entry.entry_id)
            with pytest.raises(HomeAssistantError, match="shutdown"):
                await reset_task
        assert task.cancelled()
        command.assert_not_called()


async def test_remove_waits_for_in_flight_reset(
    hass: HomeAssistant,
    loaded_coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Do not let a BLE reset recreate either store after removal."""
    coordinator = loaded_coordinator
    entry_id = coordinator.entry.entry_id
    key = f"{STORAGE_KEY_PREFIX}_{entry_id}"
    pending_key = f"{key}_{PENDING_RESET_STORAGE_SUFFIX}"
    command_started = asyncio.Event()
    release_command = asyncio.Event()
    unload_started = asyncio.Event()
    saving_dates = asyncio.Event()
    release_dates = asyncio.Event()
    callbacks_started = asyncio.Event()
    coordinator.entry.async_on_unload(callbacks_started.set)
    prepare = coordinator.async_prepare_unload
    save_dates = coordinator._async_save_filter_tracking

    async def prepare_unload() -> None:
        """Observe the drain before Core starts its time-limited callbacks."""
        unload_started.set()
        await prepare()

    async def send(_index: int) -> bool:
        """Hold the command until removal has started."""
        command_started.set()
        await release_command.wait()
        return True

    async def save() -> None:
        """Pause between the pending marker and the filter date write."""
        saving_dates.set()
        await release_dates.wait()
        await save_dates()

    with (
        patch.object(coordinator, "_async_send_reset_command", side_effect=send) as command,
        patch.object(coordinator, "_async_save_filter_tracking", new=save),
        patch.object(coordinator, "async_prepare_unload", new=prepare_unload),
    ):
        reset = asyncio.create_task(coordinator.async_reset_filter("filter_1"))
        await command_started.wait()
        queued = asyncio.create_task(coordinator.async_reset_filter("filter_2"))
        remove = asyncio.create_task(hass.config_entries.async_remove(entry_id))
        try:
            await unload_started.wait()
            assert not callbacks_started.is_set()
            release_command.set()
            await saving_dates.wait()
            assert not callbacks_started.is_set()
            assert "filter_1" in hass_storage[pending_key]["data"]
            assert key not in hass_storage
        finally:
            release_command.set()
            release_dates.set()
            await reset
            await remove
        with pytest.raises(HomeAssistantError, match="shutdown"):
            await queued
        command.assert_awaited_once_with(0)

    assert callbacks_started.is_set()
    assert key not in hass_storage
    assert pending_key not in hass_storage


@pytest.mark.parametrize("remove_entry", [False, True])
async def test_manual_refresh_after_unload_timeout(
    hass: HomeAssistant,
    loaded_coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    remove_entry: bool,
) -> None:
    """Preserve late telemetry on unload and delete it only on explicit removal."""
    coordinator = loaded_coordinator
    entry_id = coordinator.entry.entry_id
    key = f"{STORAGE_KEY_PREFIX}_{entry_id}"
    reading = asyncio.Event()
    release = asyncio.Event()
    removing = asyncio.Event()

    async def remove(hass: HomeAssistant, entry: MockConfigEntry) -> None:
        """Signal when Core reaches the integration's remove callback."""
        removing.set()
        await async_remove_entry(hass, entry)

    async def read(_client: object, *, deadline: float) -> bytearray:
        """Return filter telemetry only after the unload timeout."""
        reading.set()
        await release.wait()
        return bytearray(b'{"iro_lTime":[4320]}')

    def expire_unload_wait() -> None:
        """Advance the timer after Core schedules its wait for unload callbacks."""
        hass.loop.call_soon(async_fire_time_changed, hass, dt_util.utcnow() + timedelta(seconds=11))

    coordinator.entry.async_on_unload(expire_unload_wait)
    with (
        patch.object(coordinator, "_get_ble_device", return_value=mock_ble_device),
        patch(
            "custom_components.karofi.coordinator.establish_connection", return_value=AsyncMock()
        ),
        patch.object(coordinator, "_read_tds_characteristic", new=read),
        patch("custom_components.karofi.async_remove_entry", new=remove),
    ):
        refresh = asyncio.create_task(coordinator.async_request_refresh())
        await reading.wait()
        removal = None
        try:
            assert await hass.config_entries.async_unload(entry_id)
            assert "did not complete in time" in caplog.text
            assert hass.data[DOMAIN][entry_id] is coordinator
            if remove_entry:
                removal = asyncio.create_task(hass.config_entries.async_remove(entry_id))
                await removing.wait()
                assert not removal.done()
        finally:
            release.set()
            await refresh
            if removal is not None:
                await removal
    await hass.async_block_till_done()
    assert entry_id not in hass.data[DOMAIN]
    assert "filter_1" in coordinator.data.filter_reset_dates
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    if remove_entry:
        assert key not in hass_storage
    else:
        assert hass_storage[key]["data"] == coordinator.data.filter_reset_dates


async def test_unload_entry_flushes_pending_delayed_saves(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    loaded_coordinator: KarofiDataCoordinator,
) -> None:
    """Flush delayed writes on unload and ensure timers cannot recreate removed data."""
    storage_key = f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}"
    pending_storage_key = f"{storage_key}_{PENDING_RESET_STORAGE_SUFFIX}"

    coordinator = loaded_coordinator
    coordinator._process_tds_payload(b'{"iro_lTime":[4320]}')
    coordinator._pending_filter_resets["filter_1"] = PendingFilterReset(generation=0)
    coordinator._clear_pending_reset("filter_1")
    assert storage_key not in hass_storage
    assert pending_storage_key not in hass_storage
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert coordinator._filter_dates_save_pending is False
    assert coordinator._pending_reset_save_pending is False
    assert "filter_1" in hass_storage[storage_key]["data"]
    assert hass_storage[pending_storage_key]["data"] == {}

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert storage_key not in hass_storage
    assert pending_storage_key not in hass_storage
