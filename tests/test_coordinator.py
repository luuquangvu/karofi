"""Tests for Karofi data coordinator."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTServiceCollection
from bleak.exc import BleakError
from bluetooth_data_tools import monotonic_time_coarse
from habluetooth import get_manager
from habluetooth.const import UNAVAILABLE_TRACK_SECONDS
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_register_callback,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.karofi.const import (
    DEFAULT_FILTER_LIFETIME_DAYS,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FULL_TELEMETRY_SCAN_INTERVAL,
    MAX_FILTER_DAYS,
    MAX_FILTER_HOURS,
    MAX_FILTER_STAGES,
    NOTIFICATION_TELEMETRY_GRACE_SECONDS,
    NOTIFICATION_WAIT_SECONDS,
    NOTIFY_UUID_PREFIX,
    PENDING_RESET_STORAGE_SUFFIX,
    REQUEST_READ_DATA_COMMAND,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    GattProperty,
    KarofiCharacteristic,
    KarofiShortUUID,
    WaterMode,
    WaterQuality,
    build_reset_filter_command,
)
from custom_components.karofi.coordinator import (
    MAX_TRACKED_UNKNOWN_PAYLOAD_FIELDS,
    RESET_CONFIRMATION_POLLS,
    KarofiDataCoordinator,
    _NotificationWaitState,
    _StoredPendingReset,
)
from custom_components.karofi.models import (
    KarofiData,
    KarofiFilterData,
    PendingFilterReset,
    ResolvedGattTargets,
)
from tests.ha_test_harness import MockConfigEntry, async_fire_time_changed


@pytest.fixture
def coordinator(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> KarofiDataCoordinator:
    """Fixture providing a KarofiDataCoordinator instance.

    Args:
        hass: HomeAssistant test instance.
        mock_config_entry: Fixture providing mock config entry.

    Returns:
        KarofiDataCoordinator initialized for tests.
    """
    mock_config_entry.add_to_hass(hass)
    return KarofiDataCoordinator(
        hass,
        mock_config_entry,
        mac_address="aa:bb:cc:11:22:33",
        name=DEFAULT_NAME,
    )


def _mock_characteristic(uuid: str, properties: list[str] | None = None) -> MagicMock:
    """Create a mock BleakGATTCharacteristic with specified uuid and properties.

    Args:
        uuid: UUID string for the characteristic.
        properties: Optional list of characteristic properties (e.g. read, write, notify).

    Returns:
        MagicMock instance configured as a BleakGATTCharacteristic.
    """
    char = MagicMock(spec=BleakGATTCharacteristic)
    char.uuid = uuid
    if properties is not None:
        char.properties = properties
    return char


def _resolved_gatt_targets(
    read_target: BleakGATTCharacteristic,
    notify_target: BleakGATTCharacteristic,
    *,
    command_target: BleakGATTCharacteristic | None = None,
    read_characteristic: BleakGATTCharacteristic | None = None,
    can_read: bool = True,
) -> ResolvedGattTargets:
    """Build resolved GATT targets with explicit, named fields.

    Args:
        read_target: Characteristic used for direct reads.
        notify_target: Characteristic used for notifications.
        command_target: Optional command characteristic; defaults to notify target.
        read_characteristic: Optional resolved read characteristic; defaults to read target.
        can_read: Whether direct reads are supported.

    Returns:
        ResolvedGattTargets for coordinator tests.
    """
    return ResolvedGattTargets(
        read_target=read_target,
        notify_target=notify_target,
        command_target=command_target if command_target is not None else notify_target,
        read_characteristic=(
            read_characteristic if read_characteristic is not None else read_target
        ),
        can_read=can_read,
    )


async def _pending_disconnect() -> None:
    """Keep a mocked BLE disconnect pending until a timeout cancels it."""
    await asyncio.Event().wait()


async def test_coordinator_setup_loads_stored_dates(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Test coordinator setup loading existing dates from storage.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    key = f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}"
    hass_storage[key] = {
        "version": STORAGE_VERSION,
        "data": {
            "filter_1": "2026-01-01T00:00:00",
            "filter_2": "2026-02-01T00:00:00",
        },
    }
    await coordinator.async_setup()
    assert coordinator.data.filter_reset_dates["filter_1"] == "2026-01-01T00:00:00"
    assert coordinator.data.filter_reset_dates["filter_2"] == "2026-02-01T00:00:00"
    assert len(coordinator.data.filter_reset_dates) == 2
    assert coordinator.get_known_filter_keys() == ["filter_1", "filter_2"]


async def test_coordinator_setup_handles_empty_store(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Test coordinator setup handling None or corrupt storage.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    await coordinator.async_setup()
    assert coordinator.data.filter_reset_dates == {}
    assert coordinator.get_known_filter_keys() == []


async def test_coordinator_setup_registers_each_bluetooth_callback(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Bluetooth registration failures do not skip later addresses or callbacks.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    with (
        patch(
            "custom_components.karofi.coordinator.async_register_callback",
            side_effect=[RuntimeError("manager unavailable"), MagicMock()],
        ) as mock_scan,
        patch(
            "custom_components.karofi.coordinator.async_register_advertisement_callback",
            return_value=MagicMock(),
        ) as mock_advertisement,
        patch(
            "custom_components.karofi.coordinator.async_track_unavailable",
            return_value=MagicMock(),
        ) as mock_unavailable,
    ):
        await coordinator.async_setup()

    assert mock_scan.call_count == 2
    assert mock_advertisement.call_count == 2
    assert mock_unavailable.call_count == 2


async def test_coordinator_setup_no_save_when_valid(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Test coordinator setup does not save when storage already contains valid dates.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    key = f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}"
    valid_dates = dict.fromkeys(DEFAULT_FILTER_LIFETIME_DAYS, "2026-01-01T00:00:00+00:00")
    hass_storage[key] = {
        "version": STORAGE_VERSION,
        "data": valid_dates,
    }
    with patch.object(coordinator._store, "async_save") as mock_save:
        await coordinator.async_setup()
        mock_save.assert_not_called()


async def test_coordinator_setup_restores_pending_reset(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Restore a confirmed-reset wait across coordinator restarts.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    entry_id = coordinator.entry.entry_id
    hass_storage[f"{STORAGE_KEY_PREFIX}_{entry_id}"] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": "2026-10-22T00:00:00+00:00"},
    }
    hass_storage[f"{STORAGE_KEY_PREFIX}_{entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": 4320},
    }

    frozen_now = datetime(2026, 10, 22, tzinfo=UTC)
    with patch("homeassistant.util.dt.utcnow", return_value=frozen_now):
        await coordinator.async_setup()

        assert coordinator._pending_filter_resets["filter_1"] == PendingFilterReset(
            generation=0, lifetime_hours=4320
        )
        assert coordinator.get_filter_remaining_days("filter_1") == 180
        assert coordinator.data.filters["filter_1"].remaining_hours == 4320
        assert coordinator.data.filters["filter_1"].remaining_days == 180
        assert coordinator.data.filters["filter_1"].percent == 100
        coordinator._update_single_filter_stage(0, 2400, 4320, telemetry_generation=1)
        assert coordinator._pending_filter_resets["filter_1"] == PendingFilterReset(
            generation=0,
            mismatch_count=1,
            last_counted_generation=1,
            lifetime_hours=4320,
        )
        assert coordinator.data.filters["filter_1"].lifetime_hours == 4320
        assert coordinator.data.filters["filter_1"].lifetime_days == 180
        assert coordinator.get_filter_remaining_days("filter_1") == 180


async def test_coordinator_setup_recovers_pending_reset_date_from_pending_store(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Recover the reset date and pending marker from one interrupted write.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    entry_id = coordinator.entry.entry_id
    reset_date = "2026-10-22T00:00:00+00:00"
    hass_storage[f"{STORAGE_KEY_PREFIX}_{entry_id}"] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": "2020-01-01T00:00:00+00:00"},
    }
    hass_storage[f"{STORAGE_KEY_PREFIX}_{entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"] = {
        "version": STORAGE_VERSION,
        "data": {
            "filter_1": {
                "lifetime_hours": 4320,
                "reset_date": reset_date,
            }
        },
    }

    frozen_now = datetime(2026, 10, 22, tzinfo=UTC)
    with patch("homeassistant.util.dt.utcnow", return_value=frozen_now):
        await coordinator.async_setup()
        assert coordinator.data.filter_reset_dates["filter_1"] == reset_date
        assert coordinator._pending_filter_resets["filter_1"] == PendingFilterReset(
            generation=0,
            lifetime_hours=4320,
        )
        assert coordinator.get_filter_remaining_days("filter_1") == 180

    assert hass_storage[f"{STORAGE_KEY_PREFIX}_{entry_id}"]["data"]["filter_1"] == reset_date


@pytest.mark.parametrize(
    ("stored_pending_resets", "valid_lifetimes"),
    [
        (
            {
                "filter_01": 4320,
                "filter_2": 0,
                "filter_3": -24,
                "filter_4": True,
                "filter_5": 4320,
            },
            {"filter_5": 4320},
        ),
        (
            {
                "filter_16": 4320,
                "filter_17": 4320,
                "filter_99": 4320,
            },
            {"filter_16": 4320},
        ),
        (["filter_1", 4320], {}),
    ],
)
async def test_coordinator_setup_discards_invalid_pending_resets(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
    stored_pending_resets: object,
    valid_lifetimes: dict[str, int | None],
) -> None:
    """Discard malformed pending reset values and rewrite storage with valid entries only.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
        stored_pending_resets: Malformed pending reset payload to load.
        valid_lifetimes: Valid lifetime values expected after setup.
    """
    pending_key = (
        f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"
    )
    hass_storage[pending_key] = {
        "version": STORAGE_VERSION,
        "data": stored_pending_resets,
    }
    frozen_now = datetime(2026, 11, 6, tzinfo=UTC)

    with patch("homeassistant.util.dt.utcnow", return_value=frozen_now):
        await coordinator.async_setup()

    expected_pending_resets = {
        key: {
            "lifetime_hours": lifetime_hours,
            "reset_date": frozen_now.isoformat(),
        }
        for key, lifetime_hours in valid_lifetimes.items()
    }
    assert coordinator._get_pending_reset_storage() == expected_pending_resets
    assert hass_storage[pending_key]["data"] == expected_pending_resets


async def test_coordinator_reset_persists_pending_state_before_dates(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Save the recoverable pending record before the date cache.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    write_order: list[str] = []

    def _record_dates(_: object) -> None:
        """Record a filter-date write."""
        write_order.append("dates")

    def _record_pending(_: object) -> None:
        """Record a pending-reset write."""
        write_order.append("pending")

    with (
        patch.object(
            coordinator,
            "_async_send_reset_command",
            AsyncMock(return_value=True),
        ),
        patch.object(
            coordinator._store,
            "async_save",
            AsyncMock(side_effect=_record_dates),
        ),
        patch.object(
            coordinator._pending_reset_store,
            "async_save",
            AsyncMock(side_effect=_record_pending),
        ),
    ):
        await coordinator.async_reset_filter("filter_1")

    assert write_order == ["pending", "dates"]


async def test_coordinator_reset_filter(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Test resetting filter date updates store and notification.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage from test harness.
    """
    key = f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}"
    coordinator.data.filter_reset_dates["filter_1"] = "2020-01-01T00:00:00"
    coordinator._update_single_filter_stage(0, 3600, 4320)
    frozen_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    with (
        patch("homeassistant.util.dt.utcnow", return_value=frozen_now),
        patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)),
    ):
        await coordinator.async_reset_filter("filter_1")
        assert coordinator.data.filter_reset_dates["filter_1"] == frozen_now.isoformat()
        assert hass_storage[key]["data"]["filter_1"] == frozen_now.isoformat()
        assert coordinator.get_filter_remaining_days("filter_1") == 180
        assert "filter_1" in coordinator._pending_filter_resets
        pending_key = (
            f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"
        )
        assert hass_storage[pending_key]["data"] == {
            "filter_1": {
                "lifetime_hours": 4320,
                "reset_date": frozen_now.isoformat(),
            }
        }

        for generation in (1, 2):
            coordinator._process_tds_payload(
                b'{"iro_lTime":[3600],"iro_hsd":[4320]}\n{"iro_lTime":[3600],"iro_hsd":[4320]}',
                telemetry_generation=generation,
            )
            assert "filter_1" in coordinator._pending_filter_resets
            assert coordinator._pending_filter_resets["filter_1"] == PendingFilterReset(
                generation=coordinator._telemetry_generation,
                mismatch_count=generation,
                last_counted_generation=generation,
                lifetime_hours=4320,
                baseline_hours=3600,
            )
            assert coordinator.data.filters["filter_1"].remaining_days == 180
            assert coordinator.get_filter_remaining_days("filter_1") == 180

        coordinator._update_single_filter_stage(0, 4320, 4320, telemetry_generation=3)
        assert "filter_1" not in coordinator._pending_filter_resets
        assert coordinator.data.filters["filter_1"].telemetry_synced is True
        assert "filter_1" in hass_storage[pending_key]["data"]

    async_fire_time_changed(coordinator.hass, dt_util.utcnow() + timedelta(seconds=2))
    await coordinator.hass.async_block_till_done()
    assert hass_storage[pending_key]["data"] == {}


async def test_coordinator_update_data_device_not_found(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _async_update_data when device is not reachable by any proxy.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    with patch(
        "custom_components.karofi.coordinator.async_ble_device_from_address",
        return_value=None,
    ):
        data = await coordinator._async_update_data()
        assert data.connected is False


async def test_coordinator_update_data_success_water_levels(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data reading TDS and setting quality levels.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.disconnect = AsyncMock()

    # 1. Good water (< 50 ppm)
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":30}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 30
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True
        assert isinstance(data.last_seen, datetime)
        mock_client.read_gatt_char.assert_awaited_with(KarofiCharacteristic.TDS_SENSOR)
        mock_client.disconnect.assert_awaited_once()

    # 2. Fair water (50-150 ppm)
    mock_client.disconnect.reset_mock()
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":120}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 120
        assert data.quality == WaterQuality.FAIR
        mock_client.disconnect.assert_awaited_once()

    # 3. Poor water (> 150 ppm)
    mock_client.disconnect.reset_mock()
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":250}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 250
        assert data.quality == WaterQuality.POOR
        mock_client.disconnect.assert_awaited_once()


async def test_coordinator_disconnect_failure_keeps_successful_read(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """A failed disconnect must not discard a successful TDS read.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":42}'
    mock_client.disconnect.side_effect = BleakError("disconnect failed")

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()

    assert data.tds == 42
    assert data.quality == WaterQuality.GOOD
    assert data.connected is True


@pytest.mark.parametrize(
    "disconnect_error",
    [
        BleakError("disconnect failed"),
        None,
    ],
    ids=["bleak-error", "timeout"],
)
async def test_coordinator_reset_survives_disconnect_error(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
    disconnect_error: Exception | None,
) -> None:
    """A failed disconnect must not turn a successful reset write into a failure.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
        disconnect_error: Error raised while disconnecting, or None to exhaust the timeout.
    """
    mock_client = AsyncMock()
    mock_client.disconnect.side_effect = (
        disconnect_error if disconnect_error is not None else _pending_disconnect
    )

    write_char = _mock_characteristic(
        KarofiCharacteristic.NOTIFY,
        properties=[GattProperty.WRITE, GattProperty.NOTIFY],
    )

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
        patch(
            "custom_components.karofi.coordinator.BLE_DISCONNECT_TIMEOUT_SECONDS",
            0.01,
        ),
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=ResolvedGattTargets(
                read_target=write_char,
                notify_target=write_char,
                command_target=write_char,
                read_characteristic=None,
                can_read=False,
            ),
        ),
    ):
        result = await coordinator._async_send_reset_command(0)

    assert result is True
    mock_client.write_gatt_char.assert_awaited_once()


async def test_coordinator_disconnect_timeout_keeps_successful_read(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """A disconnect timeout must not discard a successful TDS read.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":42}'
    mock_client.disconnect.side_effect = _pending_disconnect

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
        patch(
            "custom_components.karofi.coordinator.BLE_DISCONNECT_TIMEOUT_SECONDS",
            0.01,
        ),
    ):
        data = await coordinator._async_update_data()

    assert data.tds == 42
    assert data.quality == WaterQuality.GOOD
    assert data.connected is True


async def test_coordinator_update_data_sentinel_error(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data with 0xFFFF sentinel error payload.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":65535}'
    mock_client.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.connected is True
        assert data.tds is None
        assert data.quality == WaterQuality.UNKNOWN
        mock_client.disconnect.assert_awaited_once()


async def test_coordinator_update_data_short_payload(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data with unexpected payload length.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.return_value = b"\x01"
    mock_client.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        coordinator.data.tds = 50
        data = await coordinator._async_update_data()
        assert data.connected is False
        mock_client.disconnect.assert_awaited_once()


async def test_coordinator_update_data_connection_errors(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data handling BleakError and OSError.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(side_effect=BleakError("Connection failed")),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.connected is False

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(side_effect=OSError("Socket closed")),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.connected is False


async def test_coordinator_bluetooth_event_logging(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test _async_handle_bluetooth_event caches advertisement RSSI without log spam.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    mock_service_info = MagicMock(spec=BluetoothServiceInfoBleak)
    mock_service_info.address = "AA:BB:CC:11:22:33"
    mock_service_info.rssi = -60
    mock_service_info.time = 100.0
    with patch.object(coordinator, "async_update_listeners") as mock_update_listeners:
        # The first reading is published immediately to make the sensor available.
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -60
        mock_update_listeners.assert_called_once()

        # Unchanged RSSI does not trigger redundant coordinator updates.
        mock_update_listeners.reset_mock()
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        mock_update_listeners.assert_not_called()

        # A new reading is cached but not published per advertisement; the next
        # coordinator refresh publishes it.
        mock_service_info.rssi = -71
        mock_service_info.time = 200.0
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -71
        mock_update_listeners.assert_not_called()

        # A zero RSSI means the scanner had no reading; keep the last valid value.
        mock_service_info.rssi = 0
        mock_service_info.time = 300.0
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -71
        mock_update_listeners.assert_not_called()

        # A delayed advertisement must not replace a newer accepted reading.
        mock_service_info.rssi = -55
        mock_service_info.time = 150.0
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -71
        mock_update_listeners.assert_not_called()

        # A newer advertisement is still accepted and cached without publishing.
        mock_service_info.time = 250.0
        coordinator._async_handle_bluetooth_event(mock_service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -55
        mock_update_listeners.assert_not_called()

    # Only one throttled diagnostic message is emitted per polling interval;
    # per-advertisement packets, missing RSSI, and out-of-order packets stay
    # silent.
    assert "Karofi advertisement seen" not in caplog.text
    assert caplog.text.count("Karofi advertisement for") == 1


async def test_coordinator_signal_strength_publishes_on_refresh(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test changed RSSI is published by the next coordinator refresh.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    service_info = MagicMock(spec=BluetoothServiceInfoBleak)
    service_info.address = "AA:BB:CC:11:22:33"
    service_info.rssi = -60
    service_info.time = 100.0

    published: list[int | None] = []
    remove_listener = coordinator.async_add_listener(
        lambda: published.append(coordinator.data.signal_strength)
    )
    try:
        coordinator._async_handle_bluetooth_event(service_info, BluetoothChange.ADVERTISEMENT)
        assert published == [-60]

        service_info.rssi = -75
        service_info.time = 101.0
        coordinator._async_handle_bluetooth_event(service_info, BluetoothChange.ADVERTISEMENT)
        assert coordinator.data.signal_strength == -75
        assert published == [-60]

        with patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=None,
        ):
            await coordinator.async_refresh()

        assert published == [-60, -75]
    finally:
        remove_listener()


@pytest.mark.usefixtures("enable_bluetooth")
@pytest.mark.parametrize("address", ["AA:BB:CC:11:22:33", "aa:bb:cc:11:22:33"])
@pytest.mark.parametrize("connectable", [True, False])
async def test_coordinator_advertisement_rssi_lifecycle(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    address: str,
    connectable: bool,
) -> None:
    """Receive unchanged advertisements, expire RSSI, recover, and unsubscribe.

    Args:
        hass: Home Assistant test instance.
        mock_config_entry: Entry loaded through the config entry manager.
        address: Address format reported by the scanner.
        connectable: Whether the scanner supports GATT connections.
    """
    manager = get_manager()
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.karofi.coordinator.async_register_callback",
            wraps=async_register_callback,
        ) as mock_register,
        patch.object(KarofiDataCoordinator, "_get_ble_device", return_value=None),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator: KarofiDataCoordinator = hass.data[DOMAIN][mock_config_entry.entry_id]
        coordinator.update_interval = None
        assert mock_register.call_count == 2
        for registration, candidate in zip(
            mock_register.call_args_list, coordinator._mac_candidates, strict=True
        ):
            assert registration.args[2] == {"address": candidate, "connectable": True}
            assert registration.args[3] == BluetoothScanningMode.ACTIVE

    def advertise(rssi: int, device_address: str = address) -> BluetoothServiceInfoBleak:
        """Send an advertisement with an otherwise unchanged payload."""
        service_info = BluetoothServiceInfoBleak(
            name="RSSI test device",
            address=device_address,
            rssi=rssi,
            manufacturer_data={},
            service_data={},
            service_uuids=[],
            source="test-scanner",
            device=BLEDevice(device_address, "RSSI test device", {}),
            advertisement=None,
            connectable=connectable,
            time=monotonic_time_coarse(),
            tx_power=None,
        )
        manager.scanner_adv_received(service_info)
        return service_info

    async def expire(info: BluetoothServiceInfoBleak) -> None:
        """Age the monotonic reading and run the manager's scheduled expiry check."""
        info.time -= 3600
        deadline = dt_util.utcnow() + timedelta(seconds=UNAVAILABLE_TRACK_SECONDS)
        async_fire_time_changed(hass, deadline)
        await hass.async_block_till_done()

    with patch.object(
        coordinator, "async_update_listeners", wraps=coordinator.async_update_listeners
    ) as mock_update_listeners:
        advertise(-90, "11:22:33:44:55:66")
        assert coordinator.data.signal_strength is None
        mock_update_listeners.assert_not_called()

        advertise(-60)
        assert coordinator.data.signal_strength == -60
        assert coordinator.data.connected is False
        mock_update_listeners.assert_called_once()

        mock_update_listeners.reset_mock()
        advertise(-60)
        mock_update_listeners.assert_not_called()

        service_info = advertise(-71)
        assert coordinator.data.signal_strength == -71
        # Changed RSSI is coalesced into the next coordinator refresh.
        mock_update_listeners.assert_not_called()

        # A missing GATT path must not clear RSSI while advertisements remain available.
        with patch.object(coordinator, "_get_ble_device", return_value=None):
            await coordinator.async_refresh()
        assert coordinator.data.signal_strength == -71
        mock_update_listeners.assert_called_once()

        mock_update_listeners.reset_mock()
        await expire(service_info)
        assert coordinator.data.signal_strength is None
        mock_update_listeners.assert_called_once()

        mock_update_listeners.reset_mock()
        coordinator._async_handle_bluetooth_unavailable(service_info)
        mock_update_listeners.assert_not_called()

        advertise(-71)
        assert coordinator.data.signal_strength == -71
        assert coordinator.data.connected is False
        mock_update_listeners.assert_called_once()

        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        mock_update_listeners.reset_mock()
        service_info = advertise(-82)
        await expire(service_info)
        assert coordinator.data.signal_strength == -71
        mock_update_listeners.assert_not_called()


async def test_coordinator_notify_fallback_success(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _read_tds_characteristic using GATT notification subscription fallback.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_char.uuid = KarofiCharacteristic.TDS_SENSOR
    mock_char.properties = ["notify"]

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_characteristic.return_value = mock_char

    mock_client = AsyncMock()
    mock_client.services = mock_services

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Mock start_notify callback execution.

        Args:
            char: Characteristic object.
            callback: Notification callback callable.
        """
        callback(char, bytearray(b'{"pc":"iro_tds","d":42}'))

    mock_client.start_notify.side_effect = _mock_start_notify
    mock_client.stop_notify = AsyncMock()
    mock_client.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 42
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True
        mock_client.start_notify.assert_awaited_once()
        mock_client.stop_notify.assert_awaited_once()


async def test_coordinator_notify_split_packet_reassembly(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test reassembly of fragmented BLE notification packets.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_char.uuid = KarofiCharacteristic.TDS_SENSOR
    mock_char.properties = ["notify"]

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_characteristic.return_value = mock_char

    mock_client = AsyncMock()
    mock_client.services = mock_services

    async def _mock_start_notify_split(char: object, callback: Any) -> None:
        """Deliver split notification frames."""
        callback(char, bytearray(b'\x01{"pc":"iro_td'))
        callback(char, bytearray(b's","d":42,"iro_nuo'))
        callback(char, bytearray(b'cIn":1}\x04'))

    mock_client.start_notify.side_effect = _mock_start_notify_split
    mock_client.stop_notify = AsyncMock()
    mock_client.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 42
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True
        mock_client.start_notify.assert_awaited_once()
        mock_client.stop_notify.assert_awaited_once()

    # Unknown fields split across notification fragments are reported from the
    # assembled frame before the earlier packets are discarded.
    assert "iro_nuocIn=1" in caplog.text


def test_coordinator_notify_timeout_logs_assembled_unknown_fields(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test timeout handling inspects the assembled notification frame.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    received_packets = [
        bytearray(b'\x01{"pc":"iro_'),
        bytearray(b'nuocIn","d":1}\x04'),
    ]

    result = coordinator._resolve_notify_timeout(received_packets)

    assert result == received_packets[-1]
    assert "pc='iro_nuocIn'" in caplog.text


async def test_coordinator_lost_connection_logging(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test error logging when connection is lost after previously being connected.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    coordinator.data.connected = True
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(side_effect=BleakError("Connection drop")),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.connected is False


async def test_coordinator_update_data_json_payloads(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data correctly parsing various JSON payloads from device.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.disconnect = AsyncMock()

    # Case 1: Framed SOH/EOT JSON payload with pc='iro_tds' and int data
    mock_client.read_gatt_char.return_value = b'\x01{"pc":"iro_tds","d":35}\x04'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 35
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True

    # Case 2: Clean JSON payload with string data in 'd'
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":"85"}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 85
        assert data.quality == WaterQuality.FAIR

    # Case 3: List data payload
    mock_client.read_gatt_char.return_value = b'{"d":[180]}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 180
        assert data.quality == WaterQuality.POOR

    # Case 4: Invalid JSON or malformed content
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":"invalid"}'
    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds is None
        assert data.quality == WaterQuality.UNKNOWN


async def test_coordinator_process_handshake_payload(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _process_tds_payload handling protocol handshake without logging warning.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    raw_np = bytes.fromhex("017b226574223a224e50227d04")
    coordinator.data.tds = 75
    coordinator.data.quality = WaterQuality.FAIR
    coordinator.data.connected = False

    with patch("custom_components.karofi.coordinator._LOGGER.warning") as mock_warn:
        coordinator._process_tds_payload(raw_np)
        assert coordinator.data.connected
        assert coordinator.data.last_seen is not None
        assert coordinator.data.tds == 75
        assert coordinator.data.quality == WaterQuality.FAIR
        mock_warn.assert_not_called()


async def test_coordinator_update_data_direct_read_handshake(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data attempts polling and falls back to handshake frame.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.return_value = bytes.fromhex("017b226574223a224e50227d04")
    mock_client.disconnect = AsyncMock()
    coordinator.data.tds = 50
    coordinator.data.quality = WaterQuality.GOOD

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 50
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True
        assert data.last_seen is not None
        mock_client.read_gatt_char.assert_awaited()
        mock_client.start_notify.assert_awaited_once()


async def test_coordinator_update_data_fallback_when_direct_read_fails(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _async_update_data polls via notify when direct read raises BleakError.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_client = AsyncMock()
    mock_client.read_gatt_char.side_effect = BleakError("Direct read not supported")
    mock_client.disconnect = AsyncMock()

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Simulate device sending TDS telemetry notification after write."""
        callback(char, bytearray(b'{"pc":"iro_tds","d":45}'))

    mock_client.start_notify.side_effect = _mock_start_notify

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 45
        assert data.quality == WaterQuality.GOOD
        assert data.connected is True
        mock_client.read_gatt_char.assert_awaited_once()
        mock_client.start_notify.assert_awaited_once()
        mock_client.write_gatt_char.assert_awaited_once()


async def test_coordinator_notify_skips_handshake_echo(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test notification listener skips handshake echo and resolves on actual sensor packet.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_char.uuid = KarofiCharacteristic.TDS_SENSOR
    mock_char.properties = ["notify"]

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_characteristic.return_value = mock_char

    mock_client = AsyncMock()
    mock_client.services = mock_services

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Simulate device echoing handshake first, then sending TDS telemetry."""
        callback(char, bytearray(bytes.fromhex("017b226574223a224e50227d04")))
        callback(char, bytearray(b'{"pc":"iro_tds","d":60}'))

    mock_client.start_notify.side_effect = _mock_start_notify
    mock_client.disconnect = AsyncMock()

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(return_value=mock_client),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.tds == 60
        assert data.quality == WaterQuality.FAIR
        assert data.connected is True


def test_coordinator_resolve_tds_characteristic(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test characteristic resolution prioritization.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = MagicMock()
    mock_client.services = None
    assert coordinator._resolve_tds_characteristic(mock_client) is None

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_services.get_characteristic.return_value = mock_char
    mock_client.services = mock_services
    assert coordinator._resolve_tds_characteristic(mock_client) is mock_char

    # Fallback to service characteristics when direct UUID match not present
    mock_services.get_characteristic.return_value = None
    mock_service = MagicMock()
    candidate_char = MagicMock(spec=BleakGATTCharacteristic)
    candidate_char.properties = ["read"]
    mock_service.characteristics = [candidate_char]
    mock_services.get_service.return_value = mock_service
    assert coordinator._resolve_tds_characteristic(mock_client) is candidate_char


def test_coordinator_parse_tds_reading_variations(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test parsing various payload formats and edge cases.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator._parse_tds_reading(b'{"pc":"iro_tds","d":15}') == 15
    assert coordinator._parse_tds_reading(b'{"pc":"iro_tds","d":[25]}') == 25
    assert coordinator._parse_tds_reading(b'{"pc":"iro_tds","d":"35,120"}') == 35
    assert coordinator._parse_tds_reading(b'{"iro_tds":45}') == 45
    assert coordinator._parse_tds_reading(b'{"pure_index":55}') == 55
    assert coordinator._parse_tds_reading(b'{"pi":65}') == 65
    assert coordinator._parse_tds_reading(b'{"d":75}') == 75
    # Property codes other than iro_tds must return None
    assert coordinator._parse_tds_reading(b'{"pc":"iro_errs","d":[0]}') is None
    assert coordinator._parse_tds_reading(b'{"pc":"iro_rtr","d":[180]}') is None
    # Handshake payload
    assert coordinator._parse_tds_reading(bytes.fromhex("017b226574223a224e50227d04")) is None


def test_coordinator_is_handshake_payload() -> None:
    """Test KarofiDataCoordinator._is_handshake_payload with various inputs."""
    assert KarofiDataCoordinator._is_handshake_payload(bytes.fromhex("017b226574223a224e50227d04"))
    assert KarofiDataCoordinator._is_handshake_payload(b'{"et":"NP"}')
    assert KarofiDataCoordinator._is_handshake_payload(b'{"et":"CP"}')
    assert not KarofiDataCoordinator._is_handshake_payload(b'{"pc":"iro_tds","d":30}')
    assert not KarofiDataCoordinator._is_handshake_payload(b'{"pc":"iro_tds","d":"invalid"}')
    assert not KarofiDataCoordinator._is_handshake_payload(b"invalid-json")
    assert not KarofiDataCoordinator._is_handshake_payload(b"")


def test_coordinator_log_discovered_services(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _log_discovered_services handles None, debug guard, and valid collections.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = MagicMock()
    mock_client.services = None
    coordinator._log_discovered_services(mock_client)

    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_char.uuid = KarofiCharacteristic.NOTIFY
    mock_char.properties = [GattProperty.NOTIFY, GattProperty.WRITE_WITHOUT_RESPONSE]

    mock_service = MagicMock()
    mock_service.uuid = "000012ac-0000-1000-8000-00805f9b34fb"
    mock_service.characteristics = [mock_char]

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.__iter__.return_value = iter([mock_service])
    mock_client.services = mock_services

    with patch("custom_components.karofi.coordinator._LOGGER.isEnabledFor", return_value=True):
        coordinator._log_discovered_services(mock_client)

        mock_client.services = None
        coordinator._log_discovered_services(mock_client)


def test_is_command_characteristic() -> None:
    """Test _is_command_characteristic matches command and notify UUIDs and short prefixes."""
    assert KarofiDataCoordinator._is_command_characteristic(KarofiCharacteristic.NOTIFY)
    assert KarofiDataCoordinator._is_command_characteristic(KarofiCharacteristic.COMMAND)
    assert KarofiDataCoordinator._is_command_characteristic(KarofiShortUUID.NOTIFY)
    assert KarofiDataCoordinator._is_command_characteristic(KarofiShortUUID.COMMAND)
    assert KarofiDataCoordinator._is_command_characteristic("0000ac02-0000-1000-8000-00805f9b34fb")
    assert KarofiDataCoordinator._is_command_characteristic(f"{NOTIFY_UUID_PREFIX}-custom")

    # Non-command characteristics
    assert not KarofiDataCoordinator._is_command_characteristic(KarofiCharacteristic.SERVICE)
    assert not KarofiDataCoordinator._is_command_characteristic(KarofiShortUUID.SERVICE)
    assert not KarofiDataCoordinator._is_command_characteristic(
        "000012ac-0000-1000-8000-00805f9b34fb"
    )
    assert not KarofiDataCoordinator._is_command_characteristic("random-char-uuid")


def test_coordinator_find_char_by_property() -> None:
    """Test _find_char_by_property with direct UUID matches, service fallbacks, and misses."""
    mock_services = MagicMock(spec=BleakGATTServiceCollection)

    # 1. Match by candidate UUID
    char_uuid = MagicMock(spec=BleakGATTCharacteristic)
    char_uuid.properties = ["notify"]
    mock_services.get_characteristic.side_effect = lambda u: char_uuid if u == "uuid1" else None

    found = KarofiDataCoordinator._find_char_by_property(
        mock_services, ("uuid1", "uuid2"), ("notify",)
    )
    assert found is char_uuid

    # 2. Match by candidate service fallback
    mock_services.get_characteristic.return_value = None
    service_char = MagicMock(spec=BleakGATTCharacteristic)
    service_char.properties = ["write"]
    mock_service = MagicMock()
    mock_service.characteristics = [service_char]
    mock_services.get_service.side_effect = lambda s: mock_service if "12ac" in s else None

    found_service = KarofiDataCoordinator._find_char_by_property(
        mock_services, ("uuid3",), ("write",)
    )
    assert found_service is service_char

    # 3. No match found
    mock_services.get_service.return_value = None
    not_found = KarofiDataCoordinator._find_char_by_property(
        mock_services, ("uuid3",), ("indicate",)
    )
    assert not_found is None


def test_coordinator_resolve_notify_and_cmd_characteristics(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test characteristic resolution for NOTIFY and COMMAND characteristics.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = MagicMock()
    mock_client.services = None
    assert coordinator._resolve_notify_characteristic(mock_client) is None
    assert coordinator._resolve_command_characteristic(mock_client) is None

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    notify_char = MagicMock(spec=BleakGATTCharacteristic)
    notify_char.properties = ["notify"]
    cmd_char = MagicMock(spec=BleakGATTCharacteristic)
    cmd_char.properties = ["write"]

    def _get_char(uuid: str) -> BleakGATTCharacteristic | None:
        """Mock get characteristic method.

        Args:
            uuid: UUID of the characteristic to get.

        Returns:
            The characteristic if found, None otherwise.
        """
        return notify_char if "ac02" in uuid else None

    mock_services.get_characteristic.side_effect = _get_char
    mock_services.get_service.return_value = None
    mock_client.services = mock_services

    assert coordinator._resolve_notify_characteristic(mock_client) is notify_char


def test_coordinator_resolve_command_characteristic_uses_command_service(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Prefer the writable command characteristic in COMMAND_SERVICE when UUIDs collide."""
    non_writable_char = _mock_characteristic(KarofiCharacteristic.COMMAND, [GattProperty.NOTIFY])
    writable_command_char = _mock_characteristic(KarofiCharacteristic.COMMAND, [GattProperty.WRITE])
    command_service = MagicMock()
    command_service.characteristics = [writable_command_char]

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_characteristic.return_value = non_writable_char
    mock_services.get_service.side_effect = lambda uuid: (
        command_service
        if uuid in (KarofiCharacteristic.COMMAND_SERVICE, KarofiShortUUID.COMMAND_SERVICE)
        else None
    )
    mock_client = MagicMock()
    mock_client.services = mock_services

    assert coordinator._resolve_command_characteristic(mock_client) is writable_command_char


async def test_coordinator_write_command_with_fallback() -> None:
    """Test _write_command_with_fallback handling responses and error fallbacks."""
    mock_client = AsyncMock()
    mock_char = MagicMock(spec=BleakGATTCharacteristic)
    mock_char.properties = ["write"]

    # 1. Success on normal write
    mock_client.write_gatt_char.return_value = None
    res = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char, b"\x01test\x04"
    )
    assert res is True

    # 2. Send the full command in one write when chunking is disabled.
    long_command = b"\x01" + b"x" * 40 + b"\x04"
    mock_char_both = MagicMock(spec=BleakGATTCharacteristic)
    mock_char_both.properties = ["write", "write-without-response"]
    mock_client.write_gatt_char.reset_mock()
    res_unchunked = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client,
        mock_char_both,
        long_command,
        prefer_with_response=True,
        chunked=False,
    )
    assert res_unchunked is True
    mock_client.write_gatt_char.assert_awaited_once_with(
        mock_char_both,
        long_command,
        response=True,
    )

    # 3. Prefer no response when write-without-response is only option
    mock_char_no_resp = MagicMock(spec=BleakGATTCharacteristic)
    mock_char_no_resp.properties = ["write-without-response"]
    res_no_resp = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char_no_resp, b"\x01test\x04"
    )
    assert res_no_resp is True
    mock_client.write_gatt_char.assert_awaited_with(
        mock_char_no_resp,
        b"\x01test\x04",
        response=False,
    )

    # Characteristic properties take precedence over the preferred mode.
    mock_client.write_gatt_char.reset_mock()
    res_with_resp = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client,
        mock_char_no_resp,
        b"\x01test\x04",
        prefer_with_response=True,
    )
    assert res_with_resp is True
    mock_client.write_gatt_char.assert_awaited_once_with(
        mock_char_no_resp,
        b"\x01test\x04",
        response=False,
    )

    # 4. Fallback on BleakError to opposite response mode
    mock_client.write_gatt_char.side_effect = [BleakError("Write failed"), None]
    res_fallback = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char, b"\x01test\x04"
    )
    assert res_fallback is True

    # 5. Both attempts fail
    mock_client.write_gatt_char.side_effect = BleakError("All write attempts failed")
    res_fail = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char, b"\x01test\x04"
    )
    assert res_fail is False

    # 6. Direct OSError failure
    mock_client.write_gatt_char.side_effect = OSError("Connection aborted")
    res_os_fail = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char, b"\x01test\x04"
    )
    assert res_os_fail is False

    # 7. TypeError from both response modes is treated as a failed write
    mock_client.write_gatt_char.side_effect = [
        TypeError("unsupported response mode"),
        TypeError("unsupported response mode"),
    ]
    res_type_fail = await KarofiDataCoordinator._write_command_with_fallback(
        mock_client, mock_char, b"\x01test\x04"
    )
    assert res_type_fail is False


async def test_coordinator_read_characteristic_safe() -> None:
    """Test _read_characteristic_safe returns bytearray or handles BleakError and OSError."""
    mock_client = AsyncMock()

    # Success
    mock_client.read_gatt_char.return_value = b"test_data"
    res = await KarofiDataCoordinator._read_characteristic_safe(mock_client, "uuid1")
    assert res == bytearray(b"test_data")

    # BleakError
    mock_client.read_gatt_char.side_effect = BleakError("GATT read error")
    res_bleak_err = await KarofiDataCoordinator._read_characteristic_safe(mock_client, "uuid1")
    assert res_bleak_err == bytearray()

    # OSError
    mock_client.read_gatt_char.side_effect = OSError("Socket error")
    res_os_err = await KarofiDataCoordinator._read_characteristic_safe(mock_client, "uuid1")
    assert res_os_err == bytearray()


async def test_coordinator_subscribe_tds_notification_id_notify(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _subscribe_tds_notification when device notifies ID triggering characteristic read.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = AsyncMock()

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Simulate device notifying ID update.

        Args:
            char: Characteristic object.
            callback: Notification callback callable.
        """
        callback(char, bytearray(b'{"id":"12ac"}'))

    mock_client.start_notify.side_effect = _mock_start_notify
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":18}'
    mock_client.write_gatt_char.return_value = None

    result = await coordinator._subscribe_tds_notification(
        mock_client,
        target="0000ac02-0000-1000-8000-00805f9b34fb",
        read_target="000012ac-0000-1000-8000-00805f9b34fb",
    )
    assert coordinator._parse_tds_reading(result) == 18


async def test_coordinator_subscribe_tds_notification_start_notify_failure(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _subscribe_tds_notification returns empty bytearray when start_notify fails.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = AsyncMock()
    mock_client.start_notify.side_effect = BleakError("Failed to enable notifications")

    result = await coordinator._subscribe_tds_notification(
        mock_client, target="0000ac02-0000-1000-8000-00805f9b34fb"
    )
    assert result == bytearray()


async def test_coordinator_schedules_id_read_from_concatenated_frames(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Schedule an ID read when the pointer shares a packet with other frames.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    read_func = AsyncMock()
    bg_tasks: set[asyncio.Task[None]] = set()
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)

    coordinator._check_and_schedule_id_read(
        MagicMock(),
        bytearray(b'{"et":"NP"}{"id":"ac03"}'),
        "default_read",
        bg_tasks,
        read_func,
        wait_state,
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    read_func.assert_awaited_once_with("default_read")
    notify_future.cancel()


async def test_coordinator_schedules_id_read_from_split_frame(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Schedule an ID read when a split ID frame completes in the stream.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    read_func = AsyncMock()
    bg_tasks: set[asyncio.Task[None]] = set()
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    packets = [
        bytearray(b'{"et":"NP"}{"id":"ac'),
        bytearray(b'03"}'),
    ]

    coordinator._check_and_schedule_id_read(
        MagicMock(),
        packets[-1],
        "default_read",
        bg_tasks,
        read_func,
        wait_state,
        received_packets=packets,
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    read_func.assert_awaited_once_with("default_read")
    notify_future.cancel()


async def test_coordinator_schedules_each_id_target_once_per_wait(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not repeatedly read the same characteristic during one notification wait.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    read_func = AsyncMock()
    bg_tasks: set[asyncio.Task[None]] = set()
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    id_packet = bytearray(b'{"id":"ac03"}')
    follow_up_packet = bytearray(b'{"et":"NP"}')
    packets = [id_packet, follow_up_packet]

    coordinator._check_and_schedule_id_read(
        MagicMock(),
        follow_up_packet,
        "default_read",
        bg_tasks,
        read_func,
        wait_state,
        received_packets=packets,
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    coordinator._check_and_schedule_id_read(
        MagicMock(),
        follow_up_packet,
        "default_read",
        bg_tasks,
        read_func,
        wait_state,
        received_packets=packets,
    )
    await asyncio.sleep(0)

    assert read_func.await_count == 1
    notify_future.cancel()


async def test_coordinator_reschedules_id_repeated_in_new_packet(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Treat a repeated ID in a new packet as a fresh device pointer.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    read_func = AsyncMock()
    bg_tasks: set[asyncio.Task[None]] = set()
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    packets = [bytearray(b'{"id":"ac03"}')]

    for _ in range(2):
        coordinator._check_and_schedule_id_read(
            MagicMock(),
            packets[0],
            "default_read",
            bg_tasks,
            read_func,
            wait_state,
            received_packets=packets,
        )
        await asyncio.sleep(0)

    assert read_func.await_count == 2
    notify_future.cancel()


async def test_coordinator_handle_notify_packet_schedules_concatenated_id_read(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Wire accumulated packets into ID-pointer detection.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    bg_tasks: set[asyncio.Task[None]] = set()
    received_packets: list[bytearray] = []

    with patch.object(coordinator, "_async_read_char_on_id_notify", AsyncMock()) as read_func:
        coordinator._handle_notify_packet(
            MagicMock(),
            bytearray(b'{"et":"NP"}{"id":"ac03"}'),
            "notify_target",
            "read_target",
            received_packets,
            notify_future,
            bg_tasks,
            wait_state,
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    read_func.assert_awaited_once()
    notify_future.cancel()


def test_coordinator_rejects_implausible_notified_char_id() -> None:
    """Reject empty and non-UUID ID fragments instead of matching any UUID."""
    assert KarofiDataCoordinator._is_plausible_notified_char_id("ac03")
    assert not KarofiDataCoordinator._is_plausible_notified_char_id("")
    assert not KarofiDataCoordinator._is_plausible_notified_char_id("2")
    assert not KarofiDataCoordinator._is_plausible_notified_char_id("zz")
    assert (
        KarofiDataCoordinator._resolve_notified_char(MagicMock(), "", "default_target")
        == "default_target"
    )
    assert (
        KarofiDataCoordinator._resolve_notified_char(MagicMock(), "2", "default_target")
        == "default_target"
    )


async def test_coordinator_read_tds_characteristic_post_cmd_read(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _read_tds_characteristic resolves TDS on follow-up read after command.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = AsyncMock()
    mock_client.services = None

    # First read (direct) returns handshake frame
    # Follow-up read returns sensor data
    mock_client.read_gatt_char.side_effect = [
        bytes.fromhex("017b226574223a224e50227d04"),
        b'{"pc":"iro_tds","d":22}',
    ]

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Notification does not produce TDS (e.g. handshake echo)."""
        callback(char, bytearray(bytes.fromhex("017b226574223a224e50227d04")))

    mock_client.start_notify.side_effect = _mock_start_notify

    result = await coordinator._read_tds_characteristic(mock_client)
    assert coordinator._parse_tds_reading(result) == 22


def test_coordinator_parse_json_payload_array(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _parse_json_payload decodes JSON array payloads with TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator._parse_json_payload(b'[{"pc":"iro_tds","d":25}]') == {
        "pc": "iro_tds",
        "d": 25,
    }
    assert coordinator._parse_json_payload(b'[{"pc":"other","d":1},{"pc":"iro_tds","d":35}]') == {
        "pc": "iro_tds",
        "d": 35,
    }
    assert coordinator._parse_json_payload(b'[{"id":"12ac"}]') == {"id": "12ac"}
    assert coordinator._parse_json_payload(b"[not valid json]") is None


def test_coordinator_process_tds_payload_array(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _process_tds_payload handles JSON array containing TDS object.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator.data.tds = None
    coordinator.data.quality = WaterQuality.UNKNOWN

    coordinator._process_tds_payload(b'[{"pc":"iro_tds","d":20}]')
    assert coordinator.data.tds == 20
    assert coordinator.data.quality == WaterQuality.GOOD
    assert coordinator.data.connected is True


def test_coordinator_get_readable_data_characteristics(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test filtering and ordering of candidate readable data characteristics.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = MagicMock()
    mock_client.services = None
    assert coordinator._get_readable_data_characteristics(mock_client) == []

    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.services = mock_services
    mock_services.get_service.return_value = None
    assert coordinator._get_readable_data_characteristics(mock_client) == []

    mock_service = MagicMock()
    char_cmd = _mock_characteristic(
        "0000ac02-0000-1000-8000-00805f9b34fb", ["read", "write", "notify"]
    )
    char_data1 = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read", "notify"])
    char_data2 = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read", "notify"])

    mock_service.characteristics = [char_cmd, char_data1, char_data2]
    mock_services.get_service.return_value = mock_service

    # ac02 is excluded as a command channel
    candidates = coordinator._get_readable_data_characteristics(mock_client)
    assert candidates == [char_data1, char_data2]

    # Prioritizes known TDS UUID
    coordinator._known_tds_char_uuid = "0000ac04-0000-1000-8000-00805f9b34fb"
    candidates_sorted = coordinator._get_readable_data_characteristics(mock_client)
    assert candidates_sorted == [char_data2, char_data1]


async def test_coordinator_scan_data_characteristics_success(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test scanning service data characteristics when direct read only returns handshake echo.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = AsyncMock()
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.services = mock_services

    char_cmd = _mock_characteristic(
        "0000ac02-0000-1000-8000-00805f9b34fb", ["read", "write", "notify"]
    )
    char_tds = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read", "notify"])
    char_filter_lifetime = _mock_characteristic(
        "0000ac04-0000-1000-8000-00805f9b34fb", ["read", "notify"]
    )
    char_filter_remaining = _mock_characteristic(
        "0000ac05-0000-1000-8000-00805f9b34fb", ["read", "notify"]
    )

    mock_service = MagicMock()
    mock_service.characteristics = [char_cmd, char_tds, char_filter_lifetime, char_filter_remaining]
    mock_services.get_service.return_value = mock_service
    mock_services.get_characteristic.side_effect = lambda u: next(
        (char for char in mock_service.characteristics if char.uuid == str(u)), None
    )

    async def _mock_read(target: object) -> bytes:
        """Simulate reading characteristic bytes based on target UUID.

        Args:
            target: Characteristic target object or UUID.

        Returns:
            Mocked payload bytes.
        """
        target_uuid = getattr(target, "uuid", str(target))
        if "ac02" in target_uuid:
            return bytes.fromhex("017b226574223a224e50227d04")
        if "ac03" in target_uuid:
            return b'{"pc":"iro_tds","d":42}'
        if "ac04" in target_uuid:
            return b'{"pc":"iro_lTime","d":[2160,4320]}'
        if "ac05" in target_uuid:
            return b'{"pc":"iro_hsd","d":[4320,8640]}'
        return b""

    mock_client.read_gatt_char.side_effect = _mock_read
    mock_client.write_gatt_char.return_value = None
    mock_client.start_notify.side_effect = BleakError("CCCD descriptor missing")

    coordinator._known_tds_char_uuid = None
    result = await coordinator._read_tds_characteristic(mock_client)

    assert coordinator._parse_tds_reading(result) == 42
    assert coordinator._known_tds_char_uuid == "0000ac03-0000-1000-8000-00805f9b34fb"
    coordinator._process_tds_payload(result)
    assert coordinator.get_known_filter_keys() == ["filter_1", "filter_2"]
    assert coordinator.get_filter_lifetime_days("filter_1") == 180
    assert coordinator.get_filter_remaining_days("filter_1") == 90


async def test_coordinator_scan_logs_unknown_payload_fields(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test characteristic scans log unsupported payload fields for model support.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    char = _mock_characteristic("0000ac05-0000-1000-8000-00805f9b34fb", ["read"])
    mock_client = AsyncMock()
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_service = MagicMock()
    mock_service.characteristics = [char]
    mock_services.get_service.return_value = mock_service
    mock_client.services = mock_services
    mock_client.read_gatt_char.return_value = b'{"d":1,"lid":"1","pc":"iro_nuocIn"}'

    result, fallback = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())

    assert result is None
    assert fallback == bytearray(b'{"d":1,"lid":"1","pc":"iro_nuocIn"}')
    assert "Unknown Karofi payload key/value" in caplog.text
    assert "pc='iro_nuocIn'" in caplog.text


async def test_coordinator_direct_tds_read_still_collects_filter_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test a successful direct TDS read does not skip filter telemetry polling.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    tds_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    filter_payload = bytearray(b'{"pc":"iro_rtr","d":[1200]}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    notify_char = _mock_characteristic("0000ac02-0000-1000-8000-00805f9b34fb", ["notify"])
    mock_client = AsyncMock()
    send_read_request = AsyncMock()
    scan_characteristics = AsyncMock(return_value=(filter_payload, bytearray()))

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, notify_char),
        ),
        patch.object(
            coordinator,
            "_try_direct_read",
            AsyncMock(return_value=(tds_payload, tds_payload)),
        ),
        patch.object(coordinator, "_send_read_request", send_read_request),
        patch.object(coordinator, "_scan_candidate_data_chars", scan_characteristics),
    ):
        result = await coordinator._read_tds_characteristic(mock_client)

    assert coordinator._parse_tds_reading(result) == 9
    assert [payload["pc"] for payload in coordinator._extract_all_payload_dicts(result)] == [
        "iro_tds",
        "iro_rtr",
    ]
    send_read_request.assert_awaited_once_with(mock_client, notify_char, notify_char)
    scan_args = scan_characteristics.await_args
    assert scan_args is not None
    assert scan_args.args == (mock_client, read_char, tds_payload)
    assert isinstance(scan_args.kwargs["timeout_at"], float)


async def test_coordinator_supplemental_scan_preserves_direct_tds_uuid(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep the direct TDS UUID when supplemental telemetry includes another TDS source."""
    tds_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    candidate_payload = bytearray(b'{"pc":"iro_tds","d":42}')
    filter_payload = bytearray(b'{"pc":"iro_rtr","d":[1200]}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    candidate_char = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read"])
    filter_char = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read"])
    mock_client = AsyncMock()
    mock_client.services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.read_gatt_char.side_effect = [tds_payload, candidate_payload, filter_payload]

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, read_char),
        ),
        patch.object(
            coordinator,
            "_get_readable_data_characteristics",
            return_value=[read_char, candidate_char, filter_char],
        ),
        patch.object(coordinator, "_send_read_request", AsyncMock()),
    ):
        result = await coordinator._read_tds_characteristic(mock_client)

    assert coordinator._known_tds_char_uuid == read_char.uuid
    assert coordinator._parse_tds_reading(result) == 9
    assert [payload["d"] for payload in coordinator._extract_all_payload_dicts(result)] == [
        9,
        42,
        [1200],
    ]


async def test_coordinator_direct_tds_survives_supplemental_poll_timeout(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test supplemental telemetry timeout does not discard a direct TDS reading.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    tds_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    notify_char = _mock_characteristic("0000ac02-0000-1000-8000-00805f9b34fb", ["notify"])
    mock_client = AsyncMock()
    scan_characteristics = AsyncMock()

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, notify_char),
        ),
        patch.object(
            coordinator,
            "_try_direct_read",
            AsyncMock(return_value=(tds_payload, tds_payload)),
        ),
        patch.object(
            coordinator,
            "_send_read_request",
            AsyncMock(side_effect=TimeoutError),
        ),
        patch.object(coordinator, "_scan_candidate_data_chars", scan_characteristics),
    ):
        result = await coordinator._read_tds_characteristic(mock_client)

    assert result == tds_payload
    scan_characteristics.assert_not_awaited()


async def test_coordinator_skips_supplemental_poll_near_ble_deadline(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test little remaining BLE time skips supplemental polling after direct TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    tds_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    notify_char = _mock_characteristic("0000ac02-0000-1000-8000-00805f9b34fb", ["notify"])
    mock_client = AsyncMock()
    send_read_request = AsyncMock()
    scan_characteristics = AsyncMock()
    deadline = asyncio.get_running_loop().time() + 1

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, notify_char),
        ),
        patch.object(
            coordinator,
            "_try_direct_read",
            AsyncMock(return_value=(tds_payload, tds_payload)),
        ),
        patch.object(coordinator, "_send_read_request", send_read_request),
        patch.object(coordinator, "_scan_candidate_data_chars", scan_characteristics),
    ):
        result = await coordinator._read_tds_characteristic(mock_client, deadline=deadline)

    assert result == tds_payload
    send_read_request.assert_not_awaited()
    scan_characteristics.assert_not_awaited()


async def test_coordinator_characteristic_scan_timeout_returns_partial_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test characteristic scan timeout retains telemetry read before expiration.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    first_char = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read"])
    second_char = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read"])
    mock_client = MagicMock()
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.services = mock_services
    mock_service = MagicMock()
    mock_service.characteristics = [first_char, second_char]
    mock_services.get_service.return_value = mock_service
    filter_payload = bytearray(b'{"pc":"iro_rtr","d":[1200]}')

    async def _read_characteristic(
        _client: object, characteristic: BleakGATTCharacteristic
    ) -> tuple[bytearray, bool]:
        """Return filter data once, then wait long enough to trigger scan timeout."""
        if characteristic == first_char:
            return filter_payload, True
        await asyncio.sleep(1)
        return bytearray(), True

    with patch.object(
        coordinator,
        "_read_characteristic_for_scan",
        side_effect=_read_characteristic,
    ):
        telemetry, _ = await coordinator._scan_candidate_data_chars(
            mock_client, None, bytearray(), timeout_at=asyncio.get_running_loop().time() + 0.02
        )

    assert telemetry == filter_payload


async def test_coordinator_filter_telemetry_uses_follow_up_tds(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test filter-only telemetry is retained when follow-up reading finds TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    filter_payload = bytearray(b'{"pc":"iro_rtr","d":[1200]}')
    tds_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    notify_char = _mock_characteristic("0000ac02-0000-1000-8000-00805f9b34fb", ["notify"])
    mock_client = AsyncMock()
    follow_up_read = AsyncMock(return_value=(tds_payload, bytearray()))

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, notify_char),
        ),
        patch.object(
            coordinator,
            "_try_direct_read",
            AsyncMock(return_value=(None, bytearray())),
        ),
        patch.object(
            coordinator,
            "_try_active_polling",
            AsyncMock(return_value=(None, filter_payload)),
        ),
        patch.object(
            coordinator,
            "_scan_candidate_data_chars",
            AsyncMock(return_value=(None, bytearray())),
        ),
        patch.object(coordinator, "_try_follow_up_read", follow_up_read),
    ):
        result = await coordinator._read_tds_characteristic(mock_client)

    assert [payload["pc"] for payload in coordinator._extract_all_payload_dicts(result)] == [
        "iro_tds",
        "iro_rtr",
    ]
    follow_up_read.assert_awaited_once_with(
        mock_client, read_char, True, bytearray(), timeout_at=None
    )


async def test_coordinator_active_polling_tds_precedes_candidate_tds(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep active-polling TDS first while retaining candidate telemetry."""
    polling_payload = bytearray(b'{"pc":"iro_tds","d":9}')
    candidate_payload = bytearray(b'{"pc":"iro_tds","d":42}')
    read_char = _mock_characteristic("0000ac0a-0000-1000-8000-00805f9b34fb", ["read"])
    notify_char = _mock_characteristic("0000ac02-0000-1000-8000-00805f9b34fb", ["notify"])
    mock_client = AsyncMock()

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=_resolved_gatt_targets(read_char, notify_char),
        ),
        patch.object(coordinator, "_try_direct_read", AsyncMock(return_value=(None, bytearray()))),
        patch.object(
            coordinator,
            "_try_active_polling",
            AsyncMock(return_value=(polling_payload, polling_payload)),
        ),
        patch.object(
            coordinator,
            "_scan_candidate_data_chars",
            AsyncMock(return_value=(candidate_payload, bytearray())),
        ) as scan_characteristics,
    ):
        result = await coordinator._read_tds_characteristic(mock_client)

    assert coordinator._parse_tds_reading(result) == 9
    assert [payload["d"] for payload in coordinator._extract_all_payload_dicts(result)] == [9, 42]
    scan_characteristics.assert_awaited_once_with(
        mock_client, read_char, bytearray(), timeout_at=None
    )


def test_coordinator_process_invalid_then_valid_tds_frame(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Continue past invalid TDS frames and store the first valid reading."""
    coordinator._process_tds_payload(b'{"pc":"iro_tds","d":65535}\n{"pc":"iro_tds","d":27}')

    assert coordinator.data.tds == 27
    assert coordinator.data.quality == WaterQuality.GOOD


async def test_coordinator_notify_id_resolves_service_characteristic(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test notification containing ID resolves matching service characteristic and reads TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = AsyncMock()
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.services = mock_services

    char_tds = MagicMock(spec=BleakGATTCharacteristic)
    char_tds.uuid = "0000ac03-0000-1000-8000-00805f9b34fb"

    mock_service = MagicMock()
    mock_service.characteristics = [char_tds]
    mock_services.get_service.return_value = mock_service

    async def _mock_start_notify(char: object, callback: Any) -> None:
        """Simulate notification with AC03 ID.

        Args:
            char: Characteristic object.
            callback: Notification callback callable.
        """
        callback(char, bytearray(b'{"id":"AC03"}'))

    mock_client.start_notify.side_effect = _mock_start_notify
    mock_client.read_gatt_char.return_value = b'{"pc":"iro_tds","d":28}'
    mock_client.write_gatt_char.return_value = None

    result = await coordinator._subscribe_tds_notification(
        mock_client,
        target="0000ac02-0000-1000-8000-00805f9b34fb",
    )
    assert coordinator._parse_tds_reading(result) == 28
    assert coordinator._known_tds_char_uuid == "0000ac03-0000-1000-8000-00805f9b34fb"


def test_coordinator_parse_concatenated_json_stream(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test parsing concatenated multi-frame JSON packets from BLE notification stream.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    # 1. ACK handshake packet followed by TDS data packet in single buffer
    stream_payload = b'\x01{"et":"NP"}\x04\x01{"pc":"iro_tds","d":45}\x04'
    assert coordinator._parse_tds_reading(stream_payload) == 45

    # 2. Back-to-back JSON objects without framing bytes
    raw_concatenated = b'{"et":"NP"}{"pc":"iro_tds","d":52}'
    assert coordinator._parse_tds_reading(raw_concatenated) == 52

    # 3. Concatenated list with TDS data
    stream_list = b'{"et":"NP"}[{"pc":"iro_tds","d":63}]'
    assert coordinator._parse_tds_reading(stream_list) == 63


def test_coordinator_coerce_int_overflow_and_invalid() -> None:
    """Test _coerce_int handles infinite, NaN, and corrupt float values safely."""
    assert KarofiDataCoordinator._coerce_int("inf") is None
    assert KarofiDataCoordinator._coerce_int("-inf") is None
    assert KarofiDataCoordinator._coerce_int(float("inf")) is None
    assert KarofiDataCoordinator._coerce_int(float("nan")) is None
    assert KarofiDataCoordinator._coerce_int("invalid") is None
    assert KarofiDataCoordinator._coerce_int(None) is None


def test_coordinator_non_tds_d_field_ignored(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test payloads with generic 'd' field and non-TDS keys are rejected.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    # Payload with 'state' and 'd' must not be mistaken for TDS reading
    assert coordinator._parse_tds_reading(b'{"state":"idle","d":0}') is None
    assert coordinator._parse_tds_reading(b'{"status":"running","d":1}') is None
    # Payload with only 'd' should be accepted
    assert coordinator._parse_tds_reading(b'{"d":75}') == 75
    # Payload with 'd' and 'id' should be accepted
    assert coordinator._parse_tds_reading(b'{"d":80,"id":"12ac"}') == 80


def test_coordinator_filter_calculation_helpers(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test get_filter_remaining_days and get_filter_percent coordinator methods.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    now = dt_util.utcnow()
    # Filter installed 30 days ago (180 - 30 = 150 days remaining)
    coordinator.data.filter_reset_dates["filter_1"] = (now - timedelta(days=30)).isoformat()
    assert coordinator.get_filter_remaining_days("filter_1") == 150
    # 150 / 180 * 100 = 83%
    assert coordinator.get_filter_percent("filter_1") == 83

    # Filter installed in the future (NTP skew): clamped to lifetime
    coordinator.data.filter_reset_dates["filter_2"] = (now + timedelta(days=10)).isoformat()
    assert coordinator.get_filter_remaining_days("filter_2") == 270
    assert coordinator.get_filter_percent("filter_2") == 100

    # Unknown filter key: fallback to 365
    assert coordinator.get_filter_remaining_days("unknown_stage") == 365
    assert coordinator.get_filter_percent("unknown_stage") == 100

    # Zero or negative max_days: guarded against ZeroDivisionError and returns 0
    assert coordinator.get_filter_remaining_days("filter_1", max_days=0) == 0
    assert coordinator.get_filter_percent("filter_1", max_days=0) == 0
    assert coordinator.get_filter_remaining_days("filter_1", max_days=-5) == 0
    assert coordinator.get_filter_percent("filter_1", max_days=-5) == 0


async def test_coordinator_bleak_error_duplicate_uuid_handled(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test BleakError on duplicate characteristic UUIDs is suppressed gracefully.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    mock_client = MagicMock()
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_client.services = mock_services

    # Simulate BleakError when querying get_characteristic with candidate UUID
    mock_services.get_characteristic.side_effect = BleakError(
        "Multiple Characteristics with this UUID"
    )

    char_fallback = MagicMock(spec=BleakGATTCharacteristic)
    char_fallback.uuid = "000012ac-0000-1000-8000-00805f9b34fb"
    char_fallback.properties = ["read"]

    mock_service = MagicMock()
    mock_service.characteristics = [char_fallback]
    mock_services.get_service.return_value = mock_service

    resolved = coordinator._resolve_tds_characteristic(mock_client)
    assert resolved == char_fallback


async def test_coordinator_update_data_timeout_handled(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test timeout during BLE connection in _async_update_data is handled.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    coordinator.data.connected = True

    with (
        patch.object(coordinator, "_get_ble_device", return_value=mock_ble_device),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            side_effect=TimeoutError("BLE connection timeout"),
        ),
    ):
        data = await coordinator._async_update_data()
        assert data.connected is False


async def test_coordinator_timeout_warning_is_emitted_once_per_outage(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Warn on the first timeout and keep repeat failures at debug level.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.karofi.coordinator")
    coordinator.data.connected = True

    with (
        patch.object(coordinator, "_get_ble_device", return_value=mock_ble_device),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            side_effect=TimeoutError("BLE connection timeout"),
        ),
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert caplog.text.count("Timed out after") == 1


def test_coordinator_get_ble_device_discovered_service_info_fallback(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Test _get_ble_device fallback to async_discovered_service_info.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    mock_service_info = MagicMock(spec=BluetoothServiceInfoBleak)
    mock_service_info.address = "AA:BB:CC:11:22:33"
    mock_service_info.device = mock_ble_device

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=None,
        ),
        patch(
            "custom_components.karofi.coordinator.async_discovered_service_info",
            return_value=[mock_service_info],
        ),
    ):
        dev = coordinator._get_ble_device()
        assert dev == mock_ble_device


@pytest.mark.parametrize(
    "payload",
    [
        b"{{malformed:json}",
        b'{"et":"unknown_event","info":"test"}',
    ],
)
def test_coordinator_process_tds_payload_malformed_and_missing_tds(
    coordinator: KarofiDataCoordinator, payload: bytes
) -> None:
    """Test _process_tds_payload with malformed JSON and payload lacking TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        payload: Byte payload to test without valid TDS.
    """
    coordinator.data.connected = True
    coordinator._process_tds_payload(payload)
    assert coordinator.data.connected
    assert coordinator.data.tds is None


@pytest.mark.parametrize(
    ("payload", "expected_field"),
    [
        (b'{"d":1,"lid":"1","pc":"iro_nuocIn"}', "pc='iro_nuocIn'"),
        (b'{"lid":"1"}', "lid='1'"),
        (b'{"et":"XX","pc":"iro_tds","d":11}', "et='XX'"),
        (b'{"future_sensor":42}', "future_sensor=42"),
        (b'{"pc":"iro_rsft","d":0}', "pc='iro_rsft'"),
    ],
)
def test_coordinator_logs_unknown_payload_fields_once(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
    payload: bytes,
    expected_field: str,
) -> None:
    """Test unknown payload fields are logged once for model support.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
        payload: Payload containing an unsupported field.
        expected_field: Key/value fragment expected in the debug message.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(payload)
    assert "Unknown Karofi payload key/value" in caplog.text
    assert expected_field in caplog.text

    caplog.clear()
    coordinator._process_tds_payload(payload)
    assert "Unknown Karofi payload key/value" not in caplog.text


def test_coordinator_unknown_payload_debug_is_rate_limited(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test unknown payload diagnostics emit at most one message per poll interval.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"first_unknown":1}')
    assert caplog.text.count("Unknown Karofi payload key/value") == 1

    # A different unknown field inside the same polling interval is queued.
    coordinator._process_tds_payload(b'{"second_unknown":2}')
    assert caplog.text.count("Unknown Karofi payload key/value") == 1
    assert "second_unknown=2" not in caplog.text

    # The queued field is reported after the interval even when it never
    # appears again.
    coordinator._debug_log_times["unknown_payload"] = time.monotonic() - DEFAULT_SCAN_INTERVAL
    coordinator._process_tds_payload(b'{"pc":"iro_tds","d":11}')
    assert caplog.text.count("Unknown Karofi payload key/value") == 2
    assert "second_unknown=2" in caplog.text


def test_coordinator_unknown_payload_log_omits_filter_names(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test unknown payload diagnostics do not include filter name values.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"filter_names":["Private filter"],"future_sensor":42}')
    assert "future_sensor=42" in caplog.text
    assert "Private filter" not in caplog.text
    assert '"filter_names"' not in caplog.text


def test_coordinator_does_not_log_supported_payload_fields(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test supported payload keys and protocol values do not produce unknown logs.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"et":"NP","pc":"iro_tds","d":11}')
    coordinator._process_tds_payload(b'{"pc":"iro_lTime","d":[4320]}')
    coordinator._process_tds_payload(b'{"iro_rtr":[1104],"iro_rtt":[1200]}')
    coordinator._process_tds_payload(b'{"pc":"iro_rtr","d":[1104]}')
    coordinator._process_tds_payload(b'{"pc":"iro_rtt","d":[1200]}')
    assert "Unknown Karofi payload key/value" not in caplog.text


def test_coordinator_logs_non_string_discriminator_values(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test non-string property codes and event types are reported as unsupported.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"pc":123,"et":true,"d":1}')
    assert "pc=123" in caplog.text
    assert "et=True" in caplog.text


def test_coordinator_escapes_unknown_payload_key_control_characters(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test control characters in unknown JSON keys are escaped in debug logs.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"bad\\nkey":1,"bad\\u001bkey":2}')
    assert "bad\\nkey=1" in caplog.text
    assert "bad\\x1bkey=2" in caplog.text
    assert "bad\nkey" not in caplog.text
    assert "\x1b" not in caplog.text


def test_coordinator_unknown_payload_tracking_is_bounded(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test unknown payload tracking evicts old entries at the configured cap.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    field_ids = [f"key:field_{index}" for index in range(MAX_TRACKED_UNKNOWN_PAYLOAD_FIELDS + 10)]
    coordinator._remember_logged_unknown_payload_fields(field_ids)
    assert len(coordinator._logged_unknown_payload_fields) == MAX_TRACKED_UNKNOWN_PAYLOAD_FIELDS
    assert "key:field_0" not in coordinator._logged_unknown_payload_fields
    assert (
        f"key:field_{MAX_TRACKED_UNKNOWN_PAYLOAD_FIELDS + 9}"
        in coordinator._logged_unknown_payload_fields
    )

    coordinator._pending_unknown_payload_fields.update(dict.fromkeys(field_ids, "field=1"))
    coordinator._trim_pending_unknown_payload_fields()
    assert len(coordinator._pending_unknown_payload_fields) == MAX_TRACKED_UNKNOWN_PAYLOAD_FIELDS
    assert "key:field_0" not in coordinator._pending_unknown_payload_fields


async def test_coordinator_queued_unknown_payload_flushes_after_cooldown(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test queued unknown payload diagnostics flush without another payload.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    with patch("custom_components.karofi.coordinator.DEFAULT_SCAN_INTERVAL", 0.05):
        coordinator._process_tds_payload(b'{"first_unknown":1}')
        assert caplog.text.count("Unknown Karofi payload key/value") == 1

        coordinator._process_tds_payload(b'{"second_unknown":2}')
        assert "second_unknown=2" not in caplog.text

        await asyncio.sleep(0.3)

    assert caplog.text.count("Unknown Karofi payload key/value") == 2
    assert "second_unknown=2" in caplog.text


async def test_coordinator_shutdown_cancels_pending_unknown_payload_flush(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test shutdown cancels queued unknown payload diagnostics.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    with patch("custom_components.karofi.coordinator.DEFAULT_SCAN_INTERVAL", 0.05):
        coordinator._process_tds_payload(b'{"first_unknown":1}')
        coordinator._process_tds_payload(b'{"second_unknown":2}')
        assert "second_unknown=2" not in caplog.text
        assert coordinator._unknown_payload_flush_handle is not None

        await coordinator.async_shutdown()
        assert coordinator._unknown_payload_flush_handle is None
        await asyncio.sleep(0.2)

    assert "second_unknown=2" not in caplog.text


async def test_coordinator_shutdown_serializes_in_flight_refresh_before_flush(
    coordinator: KarofiDataCoordinator,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flush delayed writes only after an in-flight refresh has finished.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_config_entry: Fixture providing mock config entry.
        hass_storage: Fixture providing mock storage from test harness.
        caplog: Enable diagnostics while the in-flight refresh completes.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    coordinator._process_tds_payload(b'{"first_unknown":1}')
    coordinator._storage_ready = True
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def _slow_update() -> KarofiData:
        """Wait until the test releases the refresh, then update filter data."""
        refresh_started.set()
        await release_refresh.wait()
        coordinator._process_tds_payload(b'{"iro_lTime":[4320],"late_unknown":2}')
        return coordinator.data

    with patch.object(coordinator, "_async_update_data", new=_slow_update):
        refresh_task = asyncio.create_task(coordinator.async_refresh())
        await refresh_started.wait()

        shutdown_task = asyncio.create_task(coordinator.async_shutdown())
        await asyncio.sleep(0)
        assert not shutdown_task.done()

        release_refresh.set()
        await refresh_task
        await shutdown_task

    storage_key = f"{STORAGE_KEY_PREFIX}_{mock_config_entry.entry_id}"
    assert coordinator._unknown_payload_flush_handle is None
    assert not coordinator._pending_unknown_payload_fields
    assert coordinator._filter_dates_save_pending is False
    assert hass_storage[storage_key]["data"] == coordinator.data.filter_reset_dates
    assert coordinator.data.filter_reset_dates


async def test_coordinator_id_notify_read_logs_assembled_unknown_fields(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the ID-triggered read path inspects assembled notification packets.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    client = AsyncMock()
    client.read_gatt_char.return_value = b'42}{"pc":"iro_tds","d":11}'
    received_packets = [bytearray(b'{"future_sensor":')]
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)

    await coordinator._async_read_char_on_id_notify(
        client, "char_notify", received_packets, notify_future, wait_state
    )

    assert notify_future.done()
    assert notify_future.result() == bytearray(b'42}{"pc":"iro_tds","d":11}')
    assert "future_sensor=42" in caplog.text


async def test_coordinator_id_notify_read_preserves_buffered_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Include buffered filter telemetry when an ID read completes with TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    telemetry_packet = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    tds_packet = bytearray(b'{"pc":"iro_tds","d":11}')
    client = AsyncMock()
    client.read_gatt_char.return_value = tds_packet
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future, telemetry=telemetry_packet)

    await coordinator._async_read_char_on_id_notify(
        client, "char_notify", [], notify_future, wait_state
    )

    assert notify_future.done()
    result = notify_future.result()
    assert coordinator._has_filter_telemetry_payload(result)
    assert coordinator._parse_tds_reading(result) == 11


async def test_coordinator_notification_debug_is_rate_limited(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test per-notification raw packet diagnostics are rate limited.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    client = MagicMock()
    notify_future: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    received_packets: list[bytearray] = []
    bg_tasks: set[asyncio.Task[None]] = set()
    packet = bytearray(b'{"et":"NP"}')

    coordinator._handle_notify_packet(
        client,
        packet,
        "char_notify",
        "char_read",
        received_packets,
        notify_future,
        bg_tasks,
        wait_state,
    )
    coordinator._handle_notify_packet(
        client,
        packet,
        "char_notify",
        "char_read",
        received_packets,
        notify_future,
        bg_tasks,
        wait_state,
    )

    assert caplog.text.count("Received BLE notification") == 1


def test_coordinator_masked_mac(coordinator: KarofiDataCoordinator) -> None:
    """Test coordinator exposes masked_mac without leaking sensitive info.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator.masked_mac == "**:**:**:**:22:33"


def test_coordinator_process_tds_payload_dynamic_filters_and_names(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _process_tds_payload dynamically creates filters and parses custom names.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    raw_payload = (
        b'\x01{"et":"NP","iro_tds":18,'
        b'"iro_rtr":[1200,2400,3600,4800,6000,7200,8400],'
        b'"iro_lTime":[4320,8640,8640,17280,8640,8640,8640],'
        b'"iro_hsd":[8640,8640,8640,25920,8640,8640,8640],'
        b'"iro_rtt":[1200,2400,3600,4800,6000,7200,8400],'
        b'"iro_names":['
        b'"Sediment","OCB-GAC","PP 1M","RO Membrane","Mineral","Hydrogen","Nano Silver"]}'
        b"\x04"
    )
    coordinator._process_tds_payload(raw_payload)

    assert coordinator.data.tds == 18
    assert coordinator.data.quality == WaterQuality.GOOD
    assert len(coordinator.data.filters) == 7
    assert coordinator.get_known_filter_keys() == [
        "filter_1",
        "filter_2",
        "filter_3",
        "filter_4",
        "filter_5",
        "filter_6",
        "filter_7",
    ]
    assert coordinator.get_filter_name("filter_1") == "Sediment"
    assert coordinator.get_filter_name("filter_2") == "OCB-GAC"
    assert coordinator.get_filter_name("filter_4") == "RO Membrane"
    assert coordinator.get_filter_name("filter_7") == "Nano Silver"
    assert coordinator.get_filter_remaining_days("filter_2") == 360  # 8640 hours / 24
    assert coordinator.get_filter_lifetime_days("filter_2") == 360  # 8640 hours / 24
    assert coordinator.data.filters["filter_1"].runtime_remaining_hours == 1200
    assert coordinator.data.filters["filter_1"].runtime_total_hours == 1200
    assert coordinator.data.filters["filter_1"].runtime_percent == 100
    assert coordinator.data.filters["filter_5"].runtime_remaining_hours == 6000
    assert coordinator.data.filters["filter_5"].runtime_total_hours == 6000
    assert coordinator.data.filters["filter_5"].runtime_percent == 100


def test_coordinator_process_payloads_preserves_first_tds_reading(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test later conflicting TDS frames do not replace the prioritized value.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"d":12}\n{"pc":"iro_tds","d":9}\n{"pc":"iro_tds","d":99}\n{"pc":"iro_lTime","d":[1200]}'
    )

    assert coordinator.data.tds == 9
    assert coordinator.data.filters["filter_1"].remaining_days == 50


@pytest.mark.parametrize(
    ("filter_index", "expected_data"),
    [(0, 0), (11, 11), (12, 12)],
    ids=["first-stage", "last-named-stage", "first-dynamic-stage"],
)
async def test_coordinator_async_send_reset_command_ble(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
    filter_index: int,
    expected_data: int,
) -> None:
    """Test _async_send_reset_command writes one full command to notify characteristic.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
        filter_index: 0-based index to encode in the reset command.
        expected_data: 0-based filter index expected in the payload.
    """
    mock_client = AsyncMock()
    mock_client.disconnect = AsyncMock()
    mock_client.write_gatt_char = AsyncMock()

    write_char = _mock_characteristic(
        KarofiCharacteristic.COMMAND,
        properties=[GattProperty.WRITE_WITHOUT_RESPONSE, GattProperty.NOTIFY],
    )
    notify_char = _mock_characteristic(
        KarofiCharacteristic.NOTIFY,
        properties=[
            GattProperty.READ,
            GattProperty.WRITE_WITHOUT_RESPONSE,
            GattProperty.WRITE,
            GattProperty.NOTIFY,
        ],
    )
    mock_services = MagicMock(spec=BleakGATTServiceCollection)

    def _get_char(uuid: str) -> BleakGATTCharacteristic | None:
        """Return write characteristic if uuid matches COMMAND."""
        return write_char if uuid == KarofiCharacteristic.COMMAND else None

    mock_services.get_characteristic.side_effect = _get_char
    mock_client.services = mock_services

    with (
        patch(
            "custom_components.karofi.coordinator.async_ble_device_from_address",
            return_value=mock_ble_device,
        ),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            return_value=mock_client,
        ),
    ):
        with patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=ResolvedGattTargets(
                read_target=write_char,
                notify_target=notify_char,
                command_target=write_char,
                read_characteristic=None,
                can_read=False,
            ),
        ):
            await coordinator._async_send_reset_command(filter_index)

        expected_command = build_reset_filter_command(expected_data)
        mock_client.write_gatt_char.assert_awaited_once_with(
            notify_char,
            expected_command,
            response=True,
        )
        mock_client.start_notify.assert_awaited_once_with(
            notify_char,
            coordinator._log_reset_notification,
        )


def test_build_reset_filter_command_rejects_negative_index() -> None:
    """Reject a negative index instead of building an invalid device command."""
    with pytest.raises(ValueError, match="non-negative"):
        build_reset_filter_command(-1)


@pytest.mark.parametrize(
    ("filter_index", "expected_data"),
    [(0, 0), (5, 5)],
)
def test_build_reset_filter_command_preserves_zero_based_index(
    filter_index: int,
    expected_data: int,
) -> None:
    """Encode zero-based filter indices directly as the device stage value."""
    assert build_reset_filter_command(filter_index) == (
        b"\x01" + f'{{"et":"CP","pc":"iro_rsft","d":{expected_data}}}'.encode() + b"\x04"
    )


def test_request_read_data_command_is_unframed_json() -> None:
    """Encode poll commands as raw JSON, matching the official app's BLE writes."""
    assert REQUEST_READ_DATA_COMMAND == b'{"et":"NP"}'


async def test_coordinator_reset_filter_rejects_invalid_key(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not send reset commands for filter keys outside the positive stage range."""
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock()) as send_command:
        await coordinator.async_reset_filter("filter_0")

    send_command.assert_not_awaited()


def test_coordinator_find_tds_prefers_combined_packets(coordinator: KarofiDataCoordinator) -> None:
    """Test _find_tds_in_packets prefers combined buffer when multiple packets arrive.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    # Single packet
    p_single = bytearray(b'{"et":"NP","iro_tds":25}')
    assert coordinator._find_tds_in_packets([p_single]) == p_single

    # Incomplete packet with marker does not match
    p1 = bytearray(b'\x01{"et":"NP","iro_rtr":[1200, 2400],')
    assert coordinator._find_tds_in_packets([p1]) is None

    # Multiple packets with telemetry split across frames match once combined
    p2 = bytearray(b'"iro_lTime":[4320, 8640]}\x04')
    combined = coordinator._find_tds_in_packets([p1, p2])
    assert combined is not None
    assert combined == p1 + p2


def test_coordinator_resolve_initial_dates_legacy_keys_filtered(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _resolve_initial_dates excludes legacy and non-standard keys.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    stored = {
        "filter_ro": "2026-01-01T00:00:00",
        "filter_1": "2026-01-01T00:00:00",
        "filter_mineral": "2026-01-01T00:00:00",
        "filter_17": "2026-01-01T00:00:00",
        "filter_99": "2026-01-01T00:00:00",
        "unsupported_key": "2026-01-01T00:00:00",
    }
    resolved, needs_save = coordinator._resolve_initial_dates(stored)
    assert resolved == {"filter_1": "2026-01-01T00:00:00"}
    assert "filter_ro" not in resolved
    assert "filter_mineral" not in resolved
    assert "filter_17" not in resolved
    assert "filter_99" not in resolved
    assert "unsupported_key" not in resolved
    assert needs_save is True

    corrupt, corrupt_needs_save = coordinator._resolve_initial_dates(["corrupt"])
    assert corrupt == {}
    assert corrupt_needs_save is True

    missing, missing_needs_save = coordinator._resolve_initial_dates(None)
    assert missing == {}
    assert missing_needs_save is False


def test_coordinator_process_tds_payload_delays_save(coordinator: KarofiDataCoordinator) -> None:
    """Test _process_tds_payload calls async_delay_save on filter updates.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    with patch.object(coordinator._store, "async_delay_save") as mock_delay_save:
        raw_payload = b'\x01{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}\x04'
        coordinator._process_tds_payload(raw_payload)
        mock_delay_save.assert_called_once()
        args, _ = mock_delay_save.call_args
        assert callable(args[0])
        assert args[1] == 10

        # Subsequent payload with unchanged reset dates does not schedule another save
        coordinator._process_tds_payload(raw_payload)
        assert mock_delay_save.call_count == 1


async def test_coordinator_reset_filter_command_failure(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test async_reset_filter reports BLE command failure without applying a local reset.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=False)):
        with pytest.raises(HomeAssistantError):
            await coordinator.async_reset_filter("filter_1")
        assert "Hardware reset command failed for filter_1" in caplog.text
        assert "filter_1" not in coordinator.data.filter_reset_dates


async def test_coordinator_reset_filter_unconfirmed_reverts_to_device_telemetry(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Revert to device telemetry when it does not confirm after three polls.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    coordinator._update_single_filter_stage(0, 1200, 4320)
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    assert coordinator.get_filter_remaining_days("filter_1") == 180
    for generation in range(1, 4):
        coordinator._update_single_filter_stage(0, 1200, 4320, telemetry_generation=generation)
        if generation < RESET_CONFIRMATION_POLLS:
            assert "filter_1" in coordinator._pending_filter_resets
            assert coordinator.get_filter_remaining_days("filter_1") == 180

    coordinator._update_single_filter_stage(0, 1200, 4320, telemetry_generation=4)

    assert "filter_1" not in coordinator._pending_filter_resets
    assert coordinator.data.filters["filter_1"].remaining_hours == 1200
    assert coordinator.data.filters["filter_1"].remaining_days == 50
    assert coordinator.data.filters["filter_1"].telemetry_synced is True
    assert coordinator.get_filter_remaining_days("filter_1") == 50
    assert "Device did not confirm reset for filter_1 after 3 telemetry polls" in caplog.text
    assert "reverting to device telemetry" in caplog.text
    assert caplog.text.count("Filter reset telemetry for filter_1") == 3
    assert "confirmation poll=4/3" not in caplog.text


async def test_shutdown_flushes_confirmation_received_during_reset_save(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Persist confirmation even when it arrives before the reset save returns."""
    coordinator._storage_ready = True
    store = coordinator._pending_reset_store
    save = store.async_save

    async def save_then_confirm(data: dict[str, _StoredPendingReset]) -> None:
        """Deliver newer telemetry before returning to the reset caller."""
        await save(data)
        coordinator._process_tds_payload(b'{"iro_lTime":[8640],"iro_hsd":[8640]}', 2)

    coordinator._process_tds_payload(b'{"iro_lTime":[1200],"iro_hsd":[8640]}', 1)
    with (
        patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)),
        patch.object(store, "async_save", side_effect=save_then_confirm),
    ):
        await coordinator.async_reset_filter("filter_1")

    assert "filter_1" in hass_storage[store.key]["data"]
    await coordinator.async_shutdown()
    assert hass_storage[store.key]["data"] == {}


async def test_coordinator_reset_confirms_against_rated_lifetime_hours(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Confirm a reset when iro_lTime reaches the iro_hsd rated lifetime."""
    coordinator._process_tds_payload(
        b'{"iro_lTime":[8635],"iro_hsd":[8640]}',
        telemetry_generation=1,
    )
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.lifetime_hours == 8640
    assert fdata.lifetime_days == 360
    assert fdata.remaining_days == 360
    assert fdata.percent == 100

    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    coordinator._process_tds_payload(
        b'{"iro_lTime":[8640],"iro_hsd":[8640]}',
        telemetry_generation=2,
    )

    assert "filter_1" not in coordinator._pending_filter_resets
    assert fdata.telemetry_synced is True
    assert fdata.remaining_days == 360


async def test_coordinator_reset_not_confirmed_when_near_full_telemetry_unchanged(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Do not confirm a reset when near-full telemetry did not increase.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    coordinator._update_single_filter_stage(0, 8623, 8640)
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    for generation in range(1, RESET_CONFIRMATION_POLLS + 1):
        coordinator._update_single_filter_stage(0, 8623, 8640, telemetry_generation=generation)

    assert "filter_1" not in coordinator._pending_filter_resets
    assert coordinator.data.filters["filter_1"].remaining_hours == 8623
    assert "Device confirmed reset for filter_1" not in caplog.text
    assert "Device did not confirm reset for filter_1" in caplog.text


@pytest.mark.parametrize(
    ("lifetime_hours", "remaining_hours", "reported_lifetime_hours"),
    [(0, 0, 0), (10, 0, 10), (4320, 0, 0)],
    ids=["unknown-lifetime", "small-lifetime-not-near-full", "invalid-reported-lifetime"],
)
async def test_coordinator_reset_requires_valid_near_full_lifetime(
    coordinator: KarofiDataCoordinator,
    lifetime_hours: int,
    remaining_hours: int,
    reported_lifetime_hours: int,
) -> None:
    """Keep reset pending when lifetime telemetry is invalid or not near full.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        lifetime_hours: Rated lifetime reported before reset.
        remaining_hours: Remaining time reported after reset.
        reported_lifetime_hours: Rated lifetime reported after reset.
    """
    coordinator._update_single_filter_stage(0, lifetime_hours, lifetime_hours)
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    coordinator._update_single_filter_stage(
        0, remaining_hours, reported_lifetime_hours, telemetry_generation=1
    )

    assert coordinator._pending_filter_resets["filter_1"].mismatch_count == 1


def test_coordinator_coerce_int_list_preserves_none(coordinator: KarofiDataCoordinator) -> None:
    """Test _coerce_int_list preserves None for invalid entries when requested.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    raw = [1200, "corrupt", 3600, False, 4800]
    assert coordinator._coerce_int_list(raw, preserve_none=True) == [1200, None, 3600, None, 4800]
    assert coordinator._coerce_int_list(raw, preserve_none=False) == [1200, 3600, 4800]


def test_coordinator_update_single_filter_stage_leaves_date_unset_without_remaining(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _update_single_filter_stage does not fabricate a reset date without remaining hours.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._update_single_filter_stage(0, None, 4320, "Sediment")
    assert "filter_1" not in coordinator.data.filter_reset_dates
    assert coordinator.data.filters["filter_1"].remaining_days is None


def test_coordinator_process_errors_stores_codes(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _process_errors_from_payload stores reported error codes.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator._process_errors_from_payload({"iro_errs": [1, 4, 100]}) is True
    assert coordinator.data.errors == [1, 4, 100]


def test_coordinator_process_errors_empty_list_clears_errors(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _process_errors_from_payload clears errors on empty list.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator.data.errors = [1, 2, 3]
    assert coordinator._process_errors_from_payload({"iro_errs": []}) is True
    assert not coordinator.data.errors


@pytest.mark.parametrize(
    ("payload", "expected_errors"),
    [
        ({"iro_errs": [0]}, []),
        ({"iro_errs": 0}, []),
        ({"iro_errs": -3}, []),
        ({"iro_errs": [1, 0, 4]}, [1, 4]),
        ({"iro_errs": 5}, [5]),
        ({"iro_errs": 2.0}, [2]),
        ({"iro_errs": "1,0,4"}, [1, 4]),
    ],
    ids=[
        "zero-list",
        "zero-scalar",
        "negative-scalar",
        "mixed-list",
        "positive-scalar",
        "integral-float",
        "comma-string",
    ],
)
def test_coordinator_process_errors_filters_invalid_codes(
    coordinator: KarofiDataCoordinator,
    payload: dict[str, object],
    expected_errors: list[int],
) -> None:
    """Ignore non-positive error sentinels and accept scalar error codes.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        payload: Error payload to process.
        expected_errors: Expected active error codes.
    """
    coordinator.data.errors = [9]

    assert coordinator._process_errors_from_payload(payload) is True
    assert coordinator.data.errors == expected_errors


@pytest.mark.parametrize("value", [1.5, "1.5", -0.5])
def test_coordinator_process_errors_rejects_fractional_scalars(
    coordinator: KarofiDataCoordinator,
    value: object,
) -> None:
    """Ignore fractional scalar error codes without changing stored errors.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        value: Fractional scalar error value to reject.
    """
    coordinator.data.errors = [9]

    assert coordinator._process_errors_from_payload({"iro_errs": value}) is False
    assert coordinator.data.errors == [9]


def test_coordinator_filter_names_ignore_invalid_values(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Ignore null, numeric, and blank filter names without breaking alignment.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_names":[null,"Carbon",42,"   "]}')

    assert coordinator.data.filters["filter_1"].name is None
    assert coordinator.data.filters["filter_2"].name == "Carbon"
    assert coordinator.data.filters["filter_3"].name is None
    assert coordinator.data.filters["filter_4"].name is None


def test_coordinator_filter_names_reject_all_invalid_list(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not create filter stages from a name list with no usable names.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_names":[null,42,"   "]}')

    assert not coordinator.data.filters


def test_coordinator_is_handshake_payload_excludes_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _is_handshake_payload excludes frames containing telemetry fields.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator._is_handshake_payload(b'{"et":"NP"}') is True
    assert coordinator._is_handshake_payload(b'{"et":"CP"}') is True

    assert coordinator._is_handshake_payload(b'{"et":"NP","iro_rtt":[100]}') is False
    assert coordinator._is_handshake_payload(b'{"et":"NP","iro_errs":[1]}') is False
    assert coordinator._is_handshake_payload(b'{"et":"NP","names":["Sediment"]}') is False
    assert coordinator._is_handshake_payload(b'{"et":"NP","tds":45}') is False


def test_coordinator_telemetry_synced_tracking(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Use device remaining-time telemetry as the source of truth.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._update_single_filter_stage(0, 2400, 4320, "Sediment")
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.telemetry_synced is True
    assert fdata.remaining_days == 100
    assert coordinator.get_filter_remaining_days("filter_1") == 100

    # An existing stored reset date does not override device telemetry.
    coordinator.data.filter_reset_dates["filter_1"] = (
        dt_util.utcnow() - timedelta(days=20)
    ).isoformat()
    coordinator._process_tds_payload(
        b'{"iro_lTime":[1200],"iro_hsd":[2400],"names":["Sediment"]}',
        telemetry_generation=1,
    )
    assert fdata.telemetry_synced is True
    assert fdata.remaining_days == 50
    assert fdata.lifetime_hours == 2400
    assert fdata.lifetime_days == 100
    assert fdata.percent == 50
    assert coordinator.get_filter_remaining_days("filter_1") == 50

    # Subsequent device changes are reflected directly.
    coordinator._process_tds_payload(
        b'{"iro_lTime":[1920],"iro_hsd":[2400],"names":["Sediment"]}',
        telemetry_generation=2,
    )
    assert fdata.remaining_days == 80
    assert coordinator.get_filter_remaining_days("filter_1") == 80


def test_coordinator_filter_days_follow_remaining_and_rated_hours(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Use iro_lTime/iro_hsd rather than iro_rtt/iro_rtr for filter days.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"d":[8624,8624,8624,25904,8624],"lid":"1","pc":"iro_lTime"}\n'
        b'{"d":[8640,8640,8640,25920,8640],"lid":"1","pc":"iro_hsd"}\n'
        b'{"d":[1200,1200,1200,3600,1200],"lid":"1","pc":"iro_rtt"}\n'
        b'{"d":[1200,1200,1200,3600,1200],"lid":"1","pc":"iro_rtr"}',
        telemetry_generation=1,
    )

    assert coordinator.data.filters["filter_1"].remaining_hours == 8624
    assert coordinator.data.filters["filter_1"].lifetime_hours == 8640
    assert coordinator.data.filters["filter_1"].runtime_remaining_hours == 1200
    assert coordinator.data.filters["filter_1"].runtime_total_hours == 1200
    assert coordinator.data.filters["filter_1"].runtime_percent == 100
    assert coordinator.get_filter_remaining_days("filter_1") == 359
    assert coordinator.get_filter_lifetime_days("filter_1") == 360
    assert coordinator.data.filters["filter_1"].percent == 100

    assert coordinator.data.filters["filter_4"].remaining_hours == 25904
    assert coordinator.data.filters["filter_4"].lifetime_hours == 25920
    assert coordinator.data.filters["filter_4"].runtime_remaining_hours == 3600
    assert coordinator.data.filters["filter_4"].runtime_total_hours == 3600
    assert coordinator.data.filters["filter_4"].runtime_percent == 100
    assert coordinator.get_filter_remaining_days("filter_4") == 1079
    assert coordinator.get_filter_lifetime_days("filter_4") == 1080


@pytest.mark.parametrize(
    ("payload", "expected_lifetime_hours", "expected_remaining_hours"),
    [
        (
            b'{"iro_hsd":[2147483647],"iro_lTime":[4320]}',
            None,
            4320,
        ),
        (
            b'{"iro_hsd":[4320],"iro_lTime":[2147483647]}',
            4320,
            None,
        ),
        (
            b'{"iro_hsd":[2147483647],"iro_lTime":[2147483647]}',
            None,
            None,
        ),
        (
            b'{"iro_hsd":[438001],"iro_lTime":[4320]}',
            None,
            4320,
        ),
    ],
    ids=[
        "implausible-lifetime",
        "implausible-remaining",
        "implausible-both",
        "above-supported-maximum",
    ],
)
def test_coordinator_rejects_implausible_filter_hours(
    coordinator: KarofiDataCoordinator,
    payload: bytes,
    expected_lifetime_hours: int | None,
    expected_remaining_hours: int | None,
) -> None:
    """Reject implausible filter-hour values instead of overflowing date math.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        payload: Filter payload containing implausible hour values.
        expected_lifetime_hours: Expected stored rated lifetime.
        expected_remaining_hours: Expected stored remaining lifetime.
    """
    coordinator._process_tds_payload(payload)

    if expected_lifetime_hours is None and expected_remaining_hours is None:
        assert not coordinator.data.filters
        return

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.lifetime_hours == expected_lifetime_hours
    assert fdata.remaining_hours == expected_remaining_hours
    assert fdata.lifetime_days is not None
    assert 0 < fdata.lifetime_days <= MAX_FILTER_DAYS
    if expected_remaining_hours is None:
        assert fdata.remaining_days is None
    else:
        assert fdata.remaining_days is not None
        assert 0 <= fdata.remaining_days <= MAX_FILTER_DAYS


def test_coordinator_rejects_implausible_filter_hours_without_shifting(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep valid later filter hours in place after an invalid earlier value.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_lTime":[2147483647,4320],"iro_hsd":[4320,4320]}')

    assert coordinator.data.filters["filter_1"].remaining_hours is None
    assert coordinator.data.filters["filter_2"].remaining_hours == 4320


def test_coordinator_ignores_implausible_runtime_hours(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Reject implausible runtime values while retaining valid companion fields.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_rtr":[2147483647],"iro_rtt":[1200]}')

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours is None
    assert fdata.runtime_total_hours == 1200
    assert fdata.runtime_percent is None


async def test_coordinator_setup_discards_implausible_pending_lifetime(
    coordinator: KarofiDataCoordinator,
    hass_storage: dict[str, Any],
) -> None:
    """Discard a stored pending reset whose lifetime exceeds the safe range.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass_storage: Fixture providing mock storage.
    """
    pending_key = (
        f"{STORAGE_KEY_PREFIX}_{coordinator.entry.entry_id}_{PENDING_RESET_STORAGE_SUFFIX}"
    )
    hass_storage[pending_key] = {
        "version": STORAGE_VERSION,
        "data": {"filter_1": MAX_FILTER_HOURS + 1},
    }

    await coordinator.async_setup()

    assert coordinator._get_pending_reset_storage() == {}
    assert hass_storage[pending_key]["data"] == {}


def test_coordinator_runtime_parsing_from_direct_keys(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Parse runtime remaining and rated hours from direct payload keys.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_rtr":[1104],"iro_rtt":[1200]}')

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == 1104
    assert fdata.runtime_total_hours == 1200
    assert fdata.runtime_percent == 92
    assert coordinator.get_filter_runtime_remaining_hours("filter_1") == 1104
    assert coordinator.get_filter_runtime_total_hours("filter_1") == 1200
    assert coordinator.get_filter_runtime_percent("filter_1") == 92


def test_coordinator_runtime_parsing_from_property_codes(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Parse runtime telemetry from property-code frames.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"pc":"iro_rtr","d":[1104,600]}\n{"pc":"iro_rtt","d":[1200,1200]}'
    )

    assert coordinator.data.filters["filter_1"].runtime_remaining_hours == 1104
    assert coordinator.data.filters["filter_1"].runtime_total_hours == 1200
    assert coordinator.data.filters["filter_1"].runtime_percent == 92
    assert coordinator.data.filters["filter_2"].runtime_remaining_hours == 600
    assert coordinator.data.filters["filter_2"].runtime_total_hours == 1200
    assert coordinator.data.filters["filter_2"].runtime_percent == 50


def test_coordinator_runtime_only_payload_creates_filters(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Create filters when a payload contains only runtime telemetry.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_rtr":[1104],"iro_rtt":[1200]}')

    assert coordinator.get_known_filter_keys() == ["filter_1"]
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.remaining_days is None
    assert fdata.telemetry_synced is False
    # Calendar fallback is full life, so runtime usage becomes the effective life.
    assert coordinator.get_filter_percent("filter_1") == 92


@pytest.mark.parametrize(
    ("payload", "expected_remaining_hours", "expected_total_hours"),
    [
        (b'{"iro_rtr":[1104]}', 1104, None),
        (b'{"iro_rtt":[1200]}', None, 1200),
    ],
    ids=["remaining-only", "total-only"],
)
def test_coordinator_runtime_missing_side_leaves_percent_unavailable(
    coordinator: KarofiDataCoordinator,
    payload: bytes,
    expected_remaining_hours: int | None,
    expected_total_hours: int | None,
) -> None:
    """Store available runtime values while leaving the percentage unavailable.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        payload: Runtime payload containing only one side of the pair.
        expected_remaining_hours: Expected remaining runtime hours.
        expected_total_hours: Expected rated runtime hours.
    """
    coordinator._process_tds_payload(payload)

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == expected_remaining_hours
    assert fdata.runtime_total_hours == expected_total_hours
    assert fdata.runtime_percent is None
    assert coordinator.get_filter_runtime_percent("filter_1") is None


def test_coordinator_runtime_zero_total_leaves_percent_unavailable(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Treat a zero rated runtime as unavailable capacity.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_rtr":[600],"iro_rtt":[0]}')

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_total_hours == 0
    assert fdata.runtime_percent is None


def test_coordinator_runtime_values_are_clamped(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Clamp negative runtime counters and percentages above 100.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_rtr":[-5],"iro_rtt":[-10]}')

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == 0
    assert fdata.runtime_total_hours == 0
    assert fdata.runtime_percent is None

    coordinator._process_tds_payload(b'{"iro_rtr":[1300],"iro_rtt":[1200]}')
    assert fdata.runtime_remaining_hours == 1300
    assert fdata.runtime_total_hours == 1200
    assert fdata.runtime_percent == 100


@pytest.mark.parametrize(
    ("calendar_percent", "runtime_percent", "expected_percent"),
    [(80, 50, 50), (30, 90, 30)],
    ids=["runtime-lower", "calendar-lower"],
)
def test_coordinator_effective_life_uses_lower_percentage(
    coordinator: KarofiDataCoordinator,
    calendar_percent: int,
    runtime_percent: int,
    expected_percent: int,
) -> None:
    """Return the lower of calendar and runtime percentages.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        calendar_percent: Stored calendar percentage.
        runtime_percent: Stored runtime percentage.
        expected_percent: Expected effective percentage.
    """
    coordinator.data.filters["filter_1"] = KarofiFilterData(
        lifetime_days=100,
        percent=calendar_percent,
        telemetry_synced=True,
        runtime_percent=runtime_percent,
    )

    assert coordinator.get_filter_calendar_percent("filter_1") == calendar_percent
    assert coordinator.get_filter_runtime_percent("filter_1") == runtime_percent
    assert coordinator.get_filter_percent("filter_1") == expected_percent


def test_coordinator_effective_life_falls_back_to_calendar(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Use calendar life when runtime telemetry is unavailable.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator.data.filters["filter_1"] = KarofiFilterData(
        lifetime_days=100,
        percent=80,
        telemetry_synced=True,
    )

    assert coordinator.get_filter_runtime_percent("filter_1") is None
    assert coordinator.get_filter_percent("filter_1") == 80


def test_coordinator_effective_life_uses_calendar_during_pending_reset(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep the effective life on the calendar path while a reset is pending.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator.data.filters["filter_1"] = KarofiFilterData(
        lifetime_days=100,
        percent=80,
        telemetry_synced=True,
        runtime_percent=50,
    )
    coordinator._pending_filter_resets["filter_1"] = PendingFilterReset(generation=0)

    assert coordinator.get_filter_percent("filter_1") == 80


def test_coordinator_runtime_getters_handle_unknown_and_out_of_range(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Return None for unknown filters and clamp stored runtime percentages.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator.get_filter_runtime_remaining_hours("filter_99") is None
    assert coordinator.get_filter_runtime_total_hours("filter_99") is None
    assert coordinator.get_filter_runtime_percent("filter_99") is None

    coordinator.data.filters["filter_1"] = KarofiFilterData(
        runtime_remaining_hours=1300,
        runtime_total_hours=1200,
        runtime_percent=150,
    )
    assert coordinator.get_filter_runtime_percent("filter_1") == 100

    coordinator.data.filters["filter_1"].runtime_percent = -10
    assert coordinator.get_filter_runtime_percent("filter_1") == 0


def test_coordinator_update_filter_runtime_ignores_stale_generation(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Ignore runtime telemetry whose generation predates the pending reset.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    fdata = KarofiFilterData(
        runtime_remaining_hours=1200,
        runtime_total_hours=1200,
        runtime_percent=100,
    )
    pending_reset = PendingFilterReset(generation=5)

    KarofiDataCoordinator._update_filter_runtime(fdata, 600, 1200, pending_reset, 5)
    assert fdata.runtime_remaining_hours == 1200
    assert fdata.runtime_percent == 100

    KarofiDataCoordinator._update_filter_runtime(fdata, 600, 1200, pending_reset, 6)
    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_percent == 50


async def test_coordinator_reset_optimistically_restores_runtime_with_known_capacity(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Reset runtime remaining and percentage when capacity is known.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_percent == 50

    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    assert fdata.runtime_remaining_hours == 1200
    assert fdata.runtime_total_hours == 1200
    assert fdata.runtime_percent == 100
    assert coordinator._pending_filter_resets["filter_1"].runtime_reset_applied is True


async def test_coordinator_reset_with_unknown_runtime_capacity_populates_from_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Leave unknown runtime capacity untouched until telemetry arrives.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[8640]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours is None
    assert fdata.runtime_total_hours is None
    assert fdata.runtime_percent is None
    assert coordinator._pending_filter_resets["filter_1"].runtime_reset_applied is False

    coordinator._update_single_filter_stage(
        0,
        4320,
        8640,
        runtime_remaining_hours=600,
        runtime_total_hours=1200,
        telemetry_generation=2,
    )

    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_total_hours == 1200
    assert fdata.runtime_percent == 50


async def test_coordinator_reset_holds_optimistic_runtime_until_confirmation(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not let fresh-generation stale counters lower the optimistic runtime.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    coordinator._process_tds_payload(
        b'{"iro_lTime":[600],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
        telemetry_generation=2,
    )

    fdata = coordinator.data.filters["filter_1"]
    assert "filter_1" in coordinator._pending_filter_resets
    assert fdata.runtime_remaining_hours == 1200
    assert fdata.runtime_percent == 100
    assert coordinator.get_filter_percent("filter_1") == 100

    coordinator._process_tds_payload(
        b'{"iro_lTime":[8640],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
        telemetry_generation=3,
    )

    assert "filter_1" not in coordinator._pending_filter_resets
    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_percent == 50
    assert coordinator.get_filter_percent("filter_1") == 50


async def test_coordinator_reset_abandonment_accepts_fresh_runtime_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Accept device runtime telemetry after a pending reset is abandoned.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    for generation in range(1, RESET_CONFIRMATION_POLLS + 1):
        coordinator._process_tds_payload(
            b'{"iro_lTime":[600],"iro_hsd":[8640],"iro_rtr":[600],"iro_rtt":[1200]}',
            telemetry_generation=generation,
        )

    fdata = coordinator.data.filters["filter_1"]
    assert "filter_1" not in coordinator._pending_filter_resets
    assert fdata.runtime_remaining_hours == 600
    assert fdata.runtime_percent == 50
    assert fdata.percent == 7
    assert coordinator.get_filter_percent("filter_1") == 7


async def test_coordinator_try_active_polling_accepts_filter_only_telemetry(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Test _try_active_polling accepts filter-only telemetry without requiring TDS reading.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    client = MagicMock()
    filter_only_payload = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    with patch.object(
        coordinator,
        "_subscribe_tds_notification",
        AsyncMock(return_value=filter_only_payload),
    ):
        result, raw = await coordinator._try_active_polling(
            client, "char_notify", "char_cmd", "char_read"
        )
        assert result == filter_only_payload
        assert raw == filter_only_payload


async def test_coordinator_handle_notify_packet_grace_window(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep listening briefly for TDS after filter telemetry, then fall back.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    client = MagicMock()
    loop = asyncio.get_running_loop()
    bg_tasks: set[asyncio.Task[None]] = set()

    # 1. Filter-only telemetry opens a grace window instead of resolving.
    filter_packet = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    filter_future: asyncio.Future[bytearray] = loop.create_future()
    filter_state = _NotificationWaitState(notify_future=filter_future)
    filter_packets: list[bytearray] = []
    coordinator._handle_notify_packet(
        client,
        filter_packet,
        "char_notify",
        "char_read",
        filter_packets,
        filter_future,
        bg_tasks,
        filter_state,
    )
    assert not filter_future.done()
    assert filter_state.telemetry == filter_packet
    assert filter_state.timer is not None

    # 2. A TDS frame inside the grace window wins and cancels the timer.
    tds_packet = bytearray(b'{"tds":45}')
    coordinator._handle_notify_packet(
        client,
        tds_packet,
        "char_notify",
        "char_read",
        filter_packets,
        filter_future,
        bg_tasks,
        filter_state,
    )
    assert filter_future.done()
    assert filter_future.result() == filter_packet + tds_packet
    assert filter_state.timer is None

    # 3. With no TDS, the grace timer resolves with the filter telemetry.
    fallback_future: asyncio.Future[bytearray] = loop.create_future()
    fallback_state = _NotificationWaitState(notify_future=fallback_future)
    fallback_packets: list[bytearray] = []
    coordinator._handle_notify_packet(
        client,
        filter_packet,
        "char_notify",
        "char_read",
        fallback_packets,
        fallback_future,
        bg_tasks,
        fallback_state,
    )
    assert not fallback_future.done()
    await asyncio.sleep(NOTIFICATION_TELEMETRY_GRACE_SECONDS + 0.05)
    assert fallback_future.done()
    assert fallback_future.result() == filter_packet
    assert fallback_state.timer is None


async def test_coordinator_reset_without_calendar_telemetry_abandons_and_ages(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Abandon a reset that never receives calendar telemetry and age the values.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    for generation in range(2, 2 + RESET_CONFIRMATION_POLLS):
        coordinator._process_tds_payload(
            b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
            telemetry_generation=generation,
        )

    fdata = coordinator.data.filters["filter_1"]
    assert "filter_1" not in coordinator._pending_filter_resets
    assert fdata.runtime_remaining_hours == 1104
    assert fdata.runtime_percent == 92
    assert "did not report calendar telemetry" in caplog.text

    future = dt_util.utcnow() + timedelta(days=30)
    with patch("custom_components.karofi.coordinator.dt_util.utcnow", return_value=future):
        assert coordinator.get_filter_remaining_days("filter_1") == 150
        assert coordinator.get_filter_percent("filter_1") == 83


async def test_coordinator_pending_reset_value_ages_from_reset_date(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Age the optimistic pending value from the stored reset date.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    future = dt_util.utcnow() + timedelta(days=30)
    with patch("custom_components.karofi.coordinator.dt_util.utcnow", return_value=future):
        assert "filter_1" in coordinator._pending_filter_resets
        assert coordinator.get_filter_remaining_days("filter_1") == 150


async def test_coordinator_ltime_only_reset_recomputes_percent(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Recompute percent from lifetime days when only iro_lTime is reported.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"iro_lTime":[4000]}', telemetry_generation=1)
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    for generation in range(2, 6):
        coordinator._process_tds_payload(
            b'{"iro_lTime":[2150]}',
            telemetry_generation=generation,
        )

    fdata = coordinator.data.filters["filter_1"]
    assert "filter_1" not in coordinator._pending_filter_resets
    assert fdata.remaining_hours == 2150
    assert fdata.lifetime_hours is None
    assert fdata.lifetime_days == 180
    assert fdata.remaining_days == 90
    assert fdata.percent == 50
    assert coordinator.get_filter_percent("filter_1") == 50


def test_coordinator_comma_list_preserves_empty_positions(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Preserve positional filter data when a comma list contains empty slots.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    assert coordinator._coerce_int_list("8640,,4320", preserve_none=True) == [
        8640,
        None,
        4320,
    ]
    assert coordinator._coerce_int_list("8640,,4320") == [8640, 4320]

    coordinator._process_tds_payload(b'{"iro_lTime":"8640,,4320","iro_hsd":"8640,8640,8640"}')
    assert coordinator.data.filters["filter_1"].remaining_hours == 8640
    assert coordinator.data.filters["filter_2"].remaining_hours is None
    assert coordinator.data.filters["filter_3"].remaining_hours == 4320


def test_coordinator_caps_unknown_filter_stage_counts(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cap dynamic filter discovery at the supported maximum.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.karofi.coordinator")
    values = ",".join("4320" for _ in range(200))
    coordinator._process_tds_payload(f'{{"iro_lTime":"{values}"}}'.encode())

    assert len(coordinator.get_known_filter_keys()) == MAX_FILTER_STAGES
    assert caplog.text.count("beyond the supported maximum") == 1

    # Stored data beyond the cap must not create additional entities.
    coordinator.data.filters["filter_99"] = KarofiFilterData()
    coordinator.data.filter_reset_dates["filter_100"] = "2026-01-01T00:00:00+00:00"
    assert len(coordinator.get_known_filter_keys()) == MAX_FILTER_STAGES


def test_coordinator_out_of_range_telemetry_does_not_refresh_freshness(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Ignore dynamic values beyond the supported stage cap when tracking freshness.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    payload = json.dumps({"iro_lTime": [None] * MAX_FILTER_STAGES + [4320]}).encode()
    coordinator._process_tds_payload(payload)

    assert coordinator.data.filters_last_seen is None


async def test_coordinator_serializes_poll_and_reset_sessions(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Ensure a reset waits for an in-flight poll to finish.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()
    reset_started = asyncio.Event()
    order: list[str] = []

    async def _fake_poll() -> KarofiData:
        """Simulate a slow poll holding the BLE session."""
        poll_started.set()
        await release_poll.wait()
        order.append("poll")
        return coordinator.data

    async def _fake_reset(_filter_index: int) -> bool:
        """Simulate a reset once it acquires the BLE session."""
        reset_started.set()
        order.append("reset")
        return True

    with (
        patch.object(coordinator, "_async_update_data_locked", new=_fake_poll),
        patch.object(coordinator, "_async_send_reset_command", new=_fake_reset),
    ):
        poll_task = asyncio.create_task(coordinator._async_update_data())
        await poll_started.wait()
        reset_task = asyncio.create_task(coordinator.async_reset_filter("filter_1"))
        await asyncio.sleep(0)
        assert not reset_started.is_set()

        release_poll.set()
        await poll_task
        await reset_task

    assert order == ["poll", "reset"]


def test_coordinator_invalid_payload_warning_is_rate_limited(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Emit only one warning across repeated identical invalid payloads.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.karofi.coordinator")
    for _ in range(5):
        coordinator._process_tds_payload(b"\x01\x02\x03")

    warnings = [
        record
        for record in caplog.records
        if "Received invalid non-JSON payload" in record.getMessage()
    ]
    assert len(warnings) == 1


async def test_coordinator_scan_uses_cached_telemetry_characteristics(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Read only cached telemetry characteristics on later scans.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    tds_char = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read"])
    ltime_char = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read"])
    hsd_char = _mock_characteristic("0000ac05-0000-1000-8000-00805f9b34fb", ["read"])
    status_char = _mock_characteristic("0000ac06-0000-1000-8000-00805f9b34fb", ["read"])
    mock_service = MagicMock()
    mock_service.characteristics = [tds_char, ltime_char, hsd_char, status_char]
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_service.return_value = mock_service
    mock_client = AsyncMock()
    mock_client.services = mock_services

    read_calls: list[str] = []

    async def _read(
        _client: object, characteristic: BleakGATTCharacteristic
    ) -> tuple[bytearray, bool]:
        """Return characteristic-specific payloads and record reads."""
        read_calls.append(characteristic.uuid)
        if characteristic is tds_char:
            return bytearray(b'{"pc":"iro_tds","d":42}'), True
        if characteristic is ltime_char:
            return bytearray(b'{"pc":"iro_lTime","d":[2160,4320]}'), True
        if characteristic is hsd_char:
            return bytearray(b'{"pc":"iro_hsd","d":[4320,8640]}'), True
        return bytearray(b"status"), True

    with patch.object(coordinator, "_read_characteristic_for_scan", side_effect=_read):
        first, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        first_calls = list(read_calls)
        read_calls.clear()
        second, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        second_calls = list(read_calls)
        read_calls.clear()
        coordinator._telemetry_char_uuids = ["0000dead-0000-1000-8000-00805f9b34fb"]
        third, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        coordinator._polls_since_full_scan = FULL_TELEMETRY_SCAN_INTERVAL
        read_calls.clear()
        fourth, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())

    assert first is not None
    assert second is not None
    assert third is not None
    assert fourth is not None
    assert len(first_calls) == 4
    assert set(second_calls) == {tds_char.uuid, ltime_char.uuid, hsd_char.uuid}
    assert status_char.uuid not in second_calls
    assert set(read_calls) == {
        tds_char.uuid,
        ltime_char.uuid,
        hsd_char.uuid,
        status_char.uuid,
    }
    assert coordinator._polls_since_full_scan == 0


def test_coordinator_prepare_scan_phases_preserves_cache_order(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Read cached telemetry characteristics in most-recently-used order.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    first = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read"])
    second = _mock_characteristic("0000ac05-0000-1000-8000-00805f9b34fb", ["read"])
    coordinator._telemetry_char_uuids = [second.uuid, first.uuid]

    phases, full_scan, used_cache = coordinator._prepare_scan_phases([first, second])

    assert phases[0] == [second, first]
    assert full_scan is False
    assert used_cache is True


async def test_coordinator_scan_retries_characteristic_after_failed_read(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not seed a partial cache when a characteristic read fails.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    tds_char = _mock_characteristic("0000ac03-0000-1000-8000-00805f9b34fb", ["read"])
    ltime_char = _mock_characteristic("0000ac04-0000-1000-8000-00805f9b34fb", ["read"])
    hsd_char = _mock_characteristic("0000ac05-0000-1000-8000-00805f9b34fb", ["read"])
    mock_service = MagicMock()
    mock_service.characteristics = [tds_char, ltime_char, hsd_char]
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_service.return_value = mock_service
    mock_client = AsyncMock()
    mock_client.services = mock_services

    fail_ltime = True
    read_calls: list[str] = []

    async def _read(
        _client: object, characteristic: BleakGATTCharacteristic
    ) -> tuple[bytearray, bool]:
        """Return characteristic-specific payloads and record reads."""
        read_calls.append(characteristic.uuid)
        if characteristic is tds_char:
            return bytearray(b'{"pc":"iro_tds","d":42}'), True
        if characteristic is ltime_char:
            if fail_ltime:
                return bytearray(), False
            return bytearray(b'{"pc":"iro_lTime","d":[2160]}'), True
        return bytearray(b'{"pc":"iro_hsd","d":[4320]}'), True

    with patch.object(coordinator, "_read_characteristic_for_scan", side_effect=_read):
        first, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        assert first is not None
        assert coordinator._telemetry_char_uuids == []

        fail_ltime = False
        read_calls.clear()
        second, _ = await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        assert second is not None
        assert ltime_char.uuid in read_calls
        assert set(coordinator._telemetry_char_uuids) >= {ltime_char.uuid, hsd_char.uuid}

        # A failure in a cached characteristic must invalidate the cache so the
        # next poll performs a true full scan.
        fail_ltime = True
        read_calls.clear()
        await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        assert ltime_char.uuid in read_calls
        assert coordinator._telemetry_char_uuids == []

        fail_ltime = False
        read_calls.clear()
        await coordinator._scan_candidate_data_chars(mock_client, None, bytearray())
        assert ltime_char.uuid in read_calls
        assert set(coordinator._telemetry_char_uuids) >= {ltime_char.uuid, hsd_char.uuid}


async def test_coordinator_reset_command_device_unreachable(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Return False and avoid BLE work when the reset device is unreachable.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.karofi.coordinator")
    with patch.object(coordinator, "_get_ble_device", return_value=None):
        assert await coordinator._async_send_reset_command(0) is False
    assert "device not reachable" in caplog.text


async def test_coordinator_reset_command_transport_error(
    coordinator: KarofiDataCoordinator,
    mock_ble_device: BLEDevice,
) -> None:
    """Return False when the reset connection raises a transport error.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mock_ble_device: Fixture providing mock BLEDevice.
    """
    with (
        patch.object(coordinator, "_get_ble_device", return_value=mock_ble_device),
        patch(
            "custom_components.karofi.coordinator.establish_connection",
            AsyncMock(side_effect=BleakError("connection failed")),
        ),
    ):
        assert await coordinator._async_send_reset_command(0) is False


async def test_coordinator_missing_frame_does_not_count_when_ltime_arrives_same_poll(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not count a missing-telemetry frame when ltime arrives later in the poll.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    coordinator._process_tds_payload(
        b'{"names":["Sediment"]}\n{"iro_lTime":[3600],"iro_hsd":[4320]}',
        telemetry_generation=2,
    )

    pending = coordinator._pending_filter_resets["filter_1"]
    assert pending.missing_telemetry_polls == 0
    assert pending.mismatch_count == 1
    assert pending.last_counted_missing is False


async def test_coordinator_missing_threshold_defers_to_later_ltime_same_poll(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Do not abandon on a names frame when ltime follows in the same generation.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    caplog.set_level(logging.WARNING, logger="custom_components.karofi.coordinator")
    for generation in (2, 3):
        coordinator._process_tds_payload(
            b'{"names":["Sediment"]}',
            telemetry_generation=generation,
        )
    assert coordinator._pending_filter_resets["filter_1"].missing_telemetry_polls == 2

    coordinator._process_tds_payload(
        b'{"names":["Sediment"]}\n{"iro_lTime":[3600],"iro_hsd":[4320]}',
        telemetry_generation=4,
    )

    pending = coordinator._pending_filter_resets["filter_1"]
    assert pending.missing_telemetry_polls == 0
    assert pending.mismatch_count == 1
    assert pending.last_counted_missing is False
    assert "did not report calendar telemetry" not in caplog.text


async def test_coordinator_missing_threshold_applies_later_runtime_same_poll(
    coordinator: KarofiDataCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Apply later runtime telemetry and abandon after the generation completes.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        caplog: Fixture capturing log messages.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    caplog.set_level(logging.WARNING, logger="custom_components.karofi.coordinator")
    for generation in (2, 3):
        coordinator._process_tds_payload(
            b'{"names":["Sediment"]}',
            telemetry_generation=generation,
        )

    coordinator._process_tds_payload(
        b'{"names":["Sediment"]}\n{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=4,
    )

    assert "filter_1" not in coordinator._pending_filter_resets
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.runtime_remaining_hours == 1104
    assert fdata.runtime_percent == 92
    assert "did not report calendar telemetry" in caplog.text


async def test_coordinator_missing_threshold_preserves_later_confirmation_same_poll(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Confirm a reset when ltime arrives after the missing threshold in one generation.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_rtr":[1104],"iro_rtt":[1200]}',
        telemetry_generation=1,
    )
    with patch.object(coordinator, "_async_send_reset_command", AsyncMock(return_value=True)):
        await coordinator.async_reset_filter("filter_1")

    for generation in (2, 3):
        coordinator._process_tds_payload(
            b'{"names":["Sediment"]}',
            telemetry_generation=generation,
        )

    coordinator._process_tds_payload(
        b'{"names":["Sediment"]}\n{"iro_lTime":[4320],"iro_hsd":[4320]}',
        telemetry_generation=4,
    )

    assert "filter_1" not in coordinator._pending_filter_resets
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.remaining_hours == 4320
    assert fdata.telemetry_synced is True


async def test_coordinator_subscribe_filter_only_uses_grace_window(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Return filter telemetry after the grace window without waiting for TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    filter_packet = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    client = AsyncMock()
    client.stop_notify = AsyncMock()

    async def _start_notify(_char: object, callback: Any) -> None:
        """Deliver one filter-only notification."""
        callback(_char, filter_packet)

    client.start_notify.side_effect = _start_notify

    with patch.object(coordinator, "_send_read_request", AsyncMock()):
        started = time.monotonic()
        result = await coordinator._subscribe_tds_notification(client, "char_notify")
        elapsed = time.monotonic() - started

    assert result == filter_packet
    assert elapsed < NOTIFICATION_WAIT_SECONDS
    client.stop_notify.assert_awaited_once()


async def test_coordinator_grace_window_waits_for_tds_when_disabled(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Wait for TDS without starting the grace timer when early return is disabled.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    loop = asyncio.get_running_loop()
    notify_future: asyncio.Future[bytearray] = loop.create_future()
    wait_state = _NotificationWaitState(
        notify_future=notify_future,
        allow_early_telemetry_return=False,
    )
    filter_packet = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    tds_packet = bytearray(b'{"pc":"iro_tds","d":42}')
    received_packets: list[bytearray] = []
    bg_tasks: set[asyncio.Task[None]] = set()

    coordinator._handle_notify_packet(
        MagicMock(),
        filter_packet,
        "char_notify",
        "char_read",
        received_packets,
        notify_future,
        bg_tasks,
        wait_state,
    )
    assert notify_future.done() is False
    assert wait_state.timer is None
    assert wait_state.telemetry == filter_packet

    coordinator._handle_notify_packet(
        MagicMock(),
        tds_packet,
        "char_notify",
        "char_read",
        received_packets,
        notify_future,
        bg_tasks,
        wait_state,
    )
    assert notify_future.done() is True
    result = notify_future.result()
    assert coordinator._parse_tds_reading(result) == 42
    assert coordinator._has_filter_telemetry_payload(result)


async def test_coordinator_notification_only_tds_survives_grace_window(
    coordinator: KarofiDataCoordinator,
    hass: HomeAssistant,
) -> None:
    """Capture a late TDS notification when no readable TDS path exists.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        hass: HomeAssistant test instance.
    """
    notify_char = MagicMock(spec=BleakGATTCharacteristic)
    notify_char.uuid = KarofiCharacteristic.NOTIFY
    notify_char.properties = ["notify"]
    filter_packet = bytearray(b'{"et":"NP","iro_rtr":[1200],"iro_lTime":[4320]}')
    tds_packet = bytearray(b'{"pc":"iro_tds","d":42}')

    mock_service = MagicMock()
    mock_service.characteristics = [notify_char]
    mock_services = MagicMock(spec=BleakGATTServiceCollection)
    mock_services.get_service.return_value = mock_service

    client = AsyncMock()
    client.services = mock_services
    client.stop_notify = AsyncMock()
    client.write_gatt_char = AsyncMock()

    async def _start_notify(_char: object, callback: Any) -> None:
        """Deliver filter telemetry first and TDS after the grace window."""
        hass.loop.call_soon(callback, notify_char, filter_packet)
        hass.loop.call_later(
            NOTIFICATION_TELEMETRY_GRACE_SECONDS + 0.2,
            callback,
            notify_char,
            tds_packet,
        )

    client.start_notify.side_effect = _start_notify

    with (
        patch.object(
            coordinator,
            "_resolve_io_targets",
            return_value=ResolvedGattTargets(
                read_target=notify_char,
                notify_target=notify_char,
                command_target=notify_char,
                read_characteristic=None,
                can_read=False,
            ),
        ),
        patch.object(coordinator, "_send_read_request", AsyncMock()),
    ):
        result = await coordinator._read_tds_characteristic(client)

    assert coordinator._parse_tds_reading(result) == 42


async def test_coordinator_grace_window_waits_for_pending_id_read(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not cancel an ID-triggered read that may still supply TDS.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    packet = bytearray(b'{"id":"ac04","iro_rtr":[1200],"iro_lTime":[4320]}')
    client = AsyncMock()
    client.stop_notify = AsyncMock()
    delivered = False

    async def _start_notify(_char: object, callback: Any) -> None:
        """Deliver the ID/filter notification once."""
        nonlocal delivered
        if delivered:
            return
        delivered = True
        callback(_char, packet)

    client.start_notify.side_effect = _start_notify

    async def _slow_tds_read(_char: object) -> bytearray:
        """Return TDS after the initial grace decision point."""
        await asyncio.sleep(NOTIFICATION_TELEMETRY_GRACE_SECONDS + 0.1)
        return bytearray(b'{"pc":"iro_tds","d":42}')

    client.read_gatt_char.side_effect = _slow_tds_read

    with patch.object(coordinator, "_send_read_request", AsyncMock()):
        result = await coordinator._subscribe_tds_notification(client, "char_notify")

    assert coordinator._parse_tds_reading(result) == 42


async def test_coordinator_filter_telemetry_still_schedules_id_read(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Schedule ID-pointer reads while filter telemetry is in its grace window.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    client = MagicMock()
    loop = asyncio.get_running_loop()
    packet = bytearray(b'{"id":"12ac","iro_rtr":[1200],"iro_lTime":[4320]}')
    notify_future: asyncio.Future[bytearray] = loop.create_future()
    wait_state = _NotificationWaitState(notify_future=notify_future)
    received_packets: list[bytearray] = []
    bg_tasks: set[asyncio.Task[None]] = set()

    with patch.object(coordinator, "_check_and_schedule_id_read") as schedule_read:
        coordinator._handle_notify_packet(
            client,
            packet,
            "char_notify",
            "char_read",
            received_packets,
            notify_future,
            bg_tasks,
            wait_state,
        )

    assert not notify_future.done()
    assert wait_state.telemetry == packet
    schedule_read.assert_called_once()
    assert schedule_read.call_args.args[1] == packet
    if wait_state.timer is not None:
        wait_state.timer.cancel()
        wait_state.timer = None


def test_coordinator_filter_staleness_tracks_dynamic_filter_payloads(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Use dynamic filter telemetry timestamps rather than any-JSON last_seen.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"tds":42}')
    assert coordinator.data.last_seen is not None
    assert coordinator.data.filters_last_seen is None

    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[4320],"iro_rtr":[1200],"iro_rtt":[1200]}'
    )
    fdata = coordinator.data.filters["filter_1"]
    assert coordinator.data.filters_last_seen is not None
    assert fdata.last_seen is not None
    assert coordinator.is_filter_data_stale() is False
    assert coordinator.is_filter_data_stale("filter_1") is False

    # A fresh TDS payload must not refresh filter-data freshness.
    filter_last_seen = fdata.last_seen
    coordinator._process_tds_payload(b'{"tds":43}')
    assert coordinator.data.last_seen is not None
    assert fdata.last_seen == filter_last_seen

    # Stale filter timestamps mark both the global and per-filter state stale.
    stale_time = dt_util.utcnow() - timedelta(hours=2)
    coordinator.data.filters_last_seen = stale_time
    fdata.last_seen = stale_time
    assert coordinator.is_filter_data_stale() is True
    assert coordinator.is_filter_data_stale("filter_1") is True

    # A filter record with no dynamic telemetry of this session is stale even
    # when the connection is currently healthy.
    coordinator.data.filters_last_seen = None
    fdata.last_seen = None
    coordinator.data.connected = True
    assert coordinator.is_filter_data_stale() is True
    assert coordinator.is_filter_data_stale("filter_1") is True


def test_coordinator_filter_staleness_ignores_static_ratings_per_filter(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Do not treat rated or named filter fields as fresh dynamic telemetry.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(
        b'{"iro_hsd":[4320],"iro_rtt":[1200],"filter_names":["Sediment"]}'
    )
    fdata = coordinator.data.filters["filter_1"]
    assert fdata.name == "Sediment"
    assert fdata.last_seen is None
    assert coordinator.data.filters_last_seen is None
    assert coordinator.is_filter_data_stale("filter_1") is True

    # filter_1 receives dynamic values; filter_2 receives only static ratings.
    coordinator._process_tds_payload(
        b'{"iro_lTime":[4320],"iro_hsd":[4320,4320],"iro_rtr":[1200],"iro_rtt":[1200,1200]}'
    )
    assert coordinator.data.filters_last_seen is not None
    assert coordinator.data.filters["filter_1"].last_seen is not None
    assert coordinator.data.filters["filter_2"].last_seen is None
    assert coordinator.is_filter_data_stale("filter_1") is False
    assert coordinator.is_filter_data_stale("filter_2") is True


def test_coordinator_processes_hydrogen_and_water_mode(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Parse dissolved hydrogen and the pure/alkaline water mode.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"pc":"hydrogenPpb","d":1300}')
    assert coordinator.data.hydrogen_ppb == 1300
    assert coordinator.data.hydrogen == 1300

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":0}')
    assert coordinator.data.alkaline_level == 0
    assert coordinator.data.water_mode is WaterMode.PURE

    coordinator._process_tds_payload(b'{"iro_alk":2}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.ALKALINE

    coordinator._process_tds_payload(b'{"hydrogenPpb":[1450]}')
    assert coordinator.data.hydrogen_ppb == 1450


@pytest.mark.parametrize(
    ("raw_text", "expected_mode", "expected_level"),
    [
        ("pure", WaterMode.PURE, 0),
        (" Pure Water ", WaterMode.PURE, 0),
        ("pure_water", WaterMode.PURE, 0),
        ("ALKALINE", WaterMode.ALKALINE, None),
        (" alkaline water ", WaterMode.ALKALINE, None),
        ("alkaline-water", WaterMode.ALKALINE, None),
        ("hydrogen", WaterMode.HYDROGEN, None),
        ("alkaline_hydro-ion", WaterMode.HYDROGEN, None),
        ("alkaline-hyDRO-ions695", WaterMode.HYDROGEN, None),
        (" skin care ", WaterMode.SKIN_CARE, None),
        ("skin_lotion", WaterMode.SKIN_CARE, None),
        ("HOT WATER", WaterMode.HOT, None),
        ("cool_water", WaterMode.COLD, None),
        ("cold_water", WaterMode.AMBIENT, None),
        ("soda_water", WaterMode.SODA, None),
    ],
)
def test_coordinator_parses_water_mode_text_aliases(
    coordinator: KarofiDataCoordinator,
    raw_text: str,
    expected_mode: WaterMode,
    expected_level: int | None,
) -> None:
    """Parse every textual water mode after case and whitespace normalization.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        raw_text: Textual mode value to parse.
        expected_mode: Expected parsed water mode.
        expected_level: Expected alkaline level.
    """
    payload = json.dumps({"pc": "iro_mode", "d": raw_text}).encode()
    coordinator._process_tds_payload(payload)
    assert coordinator.data.water_mode is expected_mode
    assert coordinator.data.alkaline_level == expected_level
    assert expected_mode in coordinator.data.supported_water_modes


@pytest.mark.parametrize(
    ("level", "expected_mode"),
    [
        (0, WaterMode.PURE),
        (5, WaterMode.ALKALINE),
        (6, WaterMode.OTHER),
        (11, WaterMode.OTHER),
    ],
)
def test_coordinator_accepts_extended_numeric_water_modes(
    coordinator: KarofiDataCoordinator,
    level: int,
    expected_mode: WaterMode,
) -> None:
    """Accept the wider numeric range used by premium water purifier models.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        level: Numeric water option reported by the device.
        expected_mode: Expected parsed water mode.
    """
    coordinator._process_tds_payload(json.dumps({"pc": "iro_alk", "d": level}).encode())
    assert coordinator.data.alkaline_level == level
    assert coordinator.data.water_mode is expected_mode
    assert expected_mode in coordinator.data.supported_water_modes


@pytest.mark.parametrize(
    "key",
    [
        "iro_mode",
        "iro_waterMode",
        "water_mode",
        "waterMode",
    ],
)
def test_coordinator_accepts_water_mode_key_aliases(
    coordinator: KarofiDataCoordinator,
    key: str,
) -> None:
    """Accept every supported direct water-mode payload key.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        key: Direct payload key carrying the mode.
    """
    coordinator._process_tds_payload(json.dumps({key: "hydrogen"}).encode())
    assert coordinator.data.water_mode is WaterMode.HYDROGEN


def test_coordinator_invalid_water_mode_text_preserves_prior_state(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Ignore invalid textual modes without clearing the last known state.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"alkalineLevel":2,"water_mode":"hydrogen"}')
    coordinator._process_tds_payload(b'{"pc":"iro_mode","d":"hybrid water"}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.HYDROGEN


def test_coordinator_processes_water_mode_aliases_and_rejects_invalid_values(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Accept known model aliases while ignoring out-of-range readings.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"pc":"iro_mode","d":"pure"}')
    assert coordinator.data.water_mode is WaterMode.PURE
    assert coordinator.data.alkaline_level == 0

    coordinator._process_tds_payload(b'{"pc":"iro_h2","d":1300}')
    assert coordinator.data.hydrogen_ppb == 1300

    coordinator._process_tds_payload(b'{"pc":"unknownHydrogenPpb","d":999}')
    assert coordinator.data.hydrogen_ppb == 1300

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":99}')
    assert coordinator.data.alkaline_level == 0
    assert coordinator.data.water_mode is WaterMode.PURE

    coordinator._process_tds_payload(b'{"pc":"hydrogenPpb","d":-1}')
    assert coordinator.data.hydrogen_ppb == 1300


def test_coordinator_reads_alkaline_level_and_water_mode_independently(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep the alkaline level when an explicit mode reports hydrogen.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"alkalineLevel":2,"water_mode":"hydrogen"}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.HYDROGEN

    coordinator._process_tds_payload(b'{"pc":"waterMode","d":"hydrogen","alkalineLevel":3}')
    assert coordinator.data.alkaline_level == 3
    assert coordinator.data.water_mode is WaterMode.HYDROGEN


def test_coordinator_preserves_hydrogen_mode_across_separate_alkaline_frame(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Keep hydrogen active when a later frame reports only an alkaline level.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"pc":"iro_mode","d":"hydrogen"}')
    assert coordinator.data.alkaline_level is None
    assert coordinator.data.water_mode is WaterMode.HYDROGEN

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":2}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.HYDROGEN

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":0}')
    assert coordinator.data.alkaline_level == 0
    assert coordinator.data.water_mode is WaterMode.PURE


@pytest.mark.parametrize(
    ("mode_text", "expected_mode"),
    [
        ("skin_care", WaterMode.SKIN_CARE),
        ("hot", WaterMode.HOT),
        ("cold", WaterMode.COLD),
        ("cold_water", WaterMode.AMBIENT),
        ("soda_water", WaterMode.SODA),
    ],
)
def test_coordinator_level_frame_preserves_explicit_water_modes(
    coordinator: KarofiDataCoordinator,
    mode_text: str,
    expected_mode: WaterMode,
) -> None:
    """Keep explicit modes when a separate frame reports only a level.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
        mode_text: Explicit water mode reported by the device.
        expected_mode: Expected parsed water mode.
    """
    coordinator._process_tds_payload(json.dumps({"water_mode": mode_text}).encode())
    assert coordinator.data.water_mode is expected_mode

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":2}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is expected_mode

    coordinator._process_tds_payload(b'{"pc":"iro_alk","d":0}')
    assert coordinator.data.alkaline_level == 0
    assert coordinator.data.water_mode is WaterMode.PURE


def test_coordinator_rejects_fractional_hydrogen_and_alkaline_readings(
    coordinator: KarofiDataCoordinator,
) -> None:
    """Reject fractional readings instead of truncating them.

    Args:
        coordinator: Fixture providing KarofiDataCoordinator.
    """
    coordinator._process_tds_payload(b'{"hydrogenPpb":1300,"alkalineLevel":2}')

    coordinator._process_tds_payload(b'{"hydrogenPpb":-0.5,"alkalineLevel":-0.5}')
    assert coordinator.data.hydrogen_ppb == 1300
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.ALKALINE

    coordinator._process_tds_payload(b'{"pc":"waterMode","d":0.5}')
    assert coordinator.data.alkaline_level == 2
    assert coordinator.data.water_mode is WaterMode.ALKALINE

    coordinator._process_tds_payload(b'{"hydrogenPpb":1400.0,"alkalineLevel":3.0}')
    assert coordinator.data.hydrogen_ppb == 1400
    assert coordinator.data.alkaline_level == 3
    assert coordinator.data.water_mode is WaterMode.ALKALINE
