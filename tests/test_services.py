"""Test the Yale Access Bluetooth lock credential services."""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, create_autospec, patch

from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import BleakNotFoundError, BleakOutOfConnectionSlotsError
import probatio
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_capture_events,
)
from yalexs_ble import (
    Commands,
    KeycodeError,
    NotRunningError,
    ResultUnknownError,
    YaleXSBLEError,
)
from yalexs_ble.const import OperationError
from yalexs_ble.session import ResponseError

from custom_components.yalexs_ble_keypad.const import DOMAIN, OWNER_DOMAIN
from custom_components.yalexs_ble_keypad.store import PinStore
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, EVENT_STATE_CHANGED, STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store

from . import ADDRESS, TITLE, async_setup_cloud, async_setup_owner, cloud_record

ENTITY_ID = "lock.front_door"
SECURE_ENTITY_ID = "lock.front_door_secure_mode"
EVENT_ENTITY_ID = "event.front_door_keypad_pin_programming"
STORAGE_KEY = "yalexs_ble_keypad.{}.pins"
GUEST = {"3": {"pin": "4321", "name": "Guest"}}

# A constructed cloud record of the Front Door with a keypad block, and the capabilities a test reads for it.
FRONT_DOOR_RECORD = cloud_record(
    "front",
    ADDRESS,
    keypad={
        "_id": "keypad",
        "serialNumber": "keypad-serial",
        "currentFirmwareVersion": "1.0.0",
        "batteryLevel": "Full",
    },
)
FRONT_DOOR_CAPABILITIES = {
    "lock": {"pinLength": 6, "masterPinSlot": 65518, "pinSlotMin": 1, "pinSlotMax": 100}
}


async def _clear_keycode_without_pin_parameter(slot: int) -> None:
    """Stand in for a clear_keycode that has no pin parameter, with which a set calls set_keycode alone."""


async def _clear_keycode_with_pin_parameter(slot: int, pin: str | None = None) -> None:
    """Stand in for a clear_keycode that has a pin parameter, with which a set calls clear_keycode before set_keycode under library and apps."""


async def _set_keycode_schedule(slot: int, credential_type: int = 0xFF) -> None:
    """Stand in for PushLock.set_keycode_schedule."""


class MockLock:
    """Holder for the mocked PushLock."""

    def __init__(
        self,
        clear_keycode: Callable[..., Awaitable[None]],
        set_keycode_schedule: Callable[..., Awaitable[None]] | None,
    ) -> None:
        """Initialize the mock, with clear_keycode in the signature given, and set_keycode_schedule in the signature given or absent when None."""
        self.push_lock = MagicMock()
        self.push_lock.address = ADDRESS
        self.push_lock.get_keycode = AsyncMock(return_value=None)
        self.push_lock.set_keycode = AsyncMock()
        self.push_lock.clear_keycode = create_autospec(clear_keycode)
        if set_keycode_schedule is None:
            del self.push_lock.set_keycode_schedule
        else:
            self.push_lock.set_keycode_schedule = create_autospec(set_keycode_schedule)


@pytest.fixture
def clear_keycode() -> Callable[..., Awaitable[None]]:
    """Return the function the mocked clear_keycode takes its signature from: the one with no pin parameter, unless a test parametrizes the other."""
    return _clear_keycode_without_pin_parameter


@pytest.fixture
def set_keycode_schedule() -> Callable[..., Awaitable[None]] | None:
    """Return the function the mocked set_keycode_schedule takes its signature from: None, for a PushLock without it, unless a test parametrizes the function."""
    return None


@pytest.fixture
def mock_lock(
    clear_keycode: Callable[..., Awaitable[None]],
    set_keycode_schedule: Callable[..., Awaitable[None]] | None,
) -> MockLock:
    """Return a mocked lock."""
    return MockLock(clear_keycode, set_keycode_schedule)


@pytest.fixture
def options() -> dict[str, Any]:
    """Return the keypad entry's options: none, so each option takes its default."""
    return {}


@pytest.fixture
async def entry(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_lock: MockLock,
    options: dict[str, Any],
) -> MockConfigEntry:
    """Set up a keypad entry on core's entry with a mocked lock and its two lock entities."""
    owner = await async_setup_owner(hass)
    owner.runtime_data.lock = mock_lock.push_lock
    device = device_registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, ADDRESS)},
    )
    for unique_id, object_id in (
        (ADDRESS, "front_door"),
        (f"{ADDRESS}_secure_mode", "front_door_secure_mode"),
    ):
        entity_registry.async_get_or_create(
            LOCK_DOMAIN,
            OWNER_DOMAIN,
            unique_id,
            suggested_object_id=object_id,
            config_entry=owner,
            device_id=device.id,
        )
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title=TITLE,
        data={CONF_ADDRESS: ADDRESS},
        options=options,
        unique_id=ADDRESS,
    )
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


def _stored_pins(
    hass_storage: dict[str, Any], entry: MockConfigEntry
) -> dict[str, dict[str, str | None]]:
    """Return the PINs in the entry's store file."""
    return hass_storage[STORAGE_KEY.format(entry.entry_id)]["data"]["pins"]


async def _set_guest(hass: HomeAssistant) -> None:
    """Store PIN 4321 named Guest at slot 3 through the set action."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "4321", "credential_index": 3, "name": "Guest"},
    )


def _call(
    hass: HomeAssistant, service: str, data: dict[str, Any], **kwargs: Any
) -> Any:
    """Call a yalexs_ble lock service."""
    return hass.services.async_call(
        DOMAIN,
        service,
        {"entity_id": ENTITY_ID, "credential_type": "pin", **data},
        blocking=True,
        **kwargs,
    )


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("clear_keycode", "options", "clear_error", "writes", "debug_logs"),
    [
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            [call.set_keycode(12, "1234")],
            [],
            id="no_pin_parameter",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {"write_sequence": "apps"},
            None,
            [call.set_keycode(12, "1234")],
            [],
            id="no_pin_parameter_apps",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            [call.set_keycode(12, "1234")],
            [],
            id="no_pin_parameter_no_clear",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            None,
            [call.clear_keycode(12), call.set_keycode(12, "1234")],
            [],
            id="pin_parameter",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            None,
            [call.clear_keycode(12, "1234"), call.set_keycode(12, "1234")],
            [],
            id="pin_parameter_apps",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            KeycodeError(Commands.KEYCODE_CLEAR, OperationError.NO_BUFS),
            [call.clear_keycode(12, "1234"), call.set_keycode(12, "1234")],
            [
                "Front Door: Clear before the set at slot 12 refused: KEYCODE_CLEAR"
                " failed: NO_BUFS (0x39)"
            ],
            id="pin_parameter_apps_clear_refused",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            [call.set_keycode(12, "1234")],
            [],
            id="pin_parameter_no_clear",
        ),
    ],
)
async def test_set_credential_writes_the_slot_and_stores_pin_and_name(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    clear_error: Exception | None,
    writes: list[Any],
    debug_logs: list[str],
) -> None:
    """Test a set calls the clear_keycode its write sequence names before set_keycode when clear_keycode has a pin parameter, and set_keycode alone when it has none or the sequence is no_clear, logs a refused Clear at debug under apps and goes on, and stores the PIN and its name for the slot."""
    caplog.set_level(logging.DEBUG, logger="custom_components.yalexs_ble_keypad")
    mock_lock.push_lock.clear_keycode.side_effect = clear_error
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 12, "name": "Cleaner"},
    )

    assert mock_lock.push_lock.mock_calls == [call.get_keycode(12), *writes]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.yalexs_ble_keypad.services"
        and record.levelno == logging.DEBUG
    ] == debug_logs
    assert _stored_pins(hass_storage, entry) == {
        "12": {"pin": "1234", "name": "Cleaner"}
    }


async def test_reload_keeps_stored_pins(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test the stored PINs survive a reload, with the store file unchanged."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 12, "name": "Cleaner"},
    )
    stored = deepcopy(hass_storage[STORAGE_KEY.format(entry.entry_id)])

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    mock_lock.push_lock.get_keycode.return_value = "1234"
    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 12},
        return_response=True,
    )

    assert entry.state is ConfigEntryState.LOADED
    assert response == {
        ENTITY_ID: {
            "credential_exists": True,
            "name": "Cleaner",
            "result": "pin",
            "pin": "1234",
        }
    }
    assert hass_storage[STORAGE_KEY.format(entry.entry_id)] == stored


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "name_field",
    [
        pytest.param({}, id="absent"),
        pytest.param({"name": ""}, id="empty"),
    ],
)
async def test_set_credential_without_name_stores_no_name(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    name_field: dict[str, str],
) -> None:
    """Test a set with no name or an empty name at a named slot replaces the PIN and leaves the slot with no name."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 5, "name": "Guest"},
    )
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "5678", "credential_index": 5, **name_field},
    )
    mock_lock.push_lock.get_keycode.return_value = "5678"

    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 5},
        return_response=True,
    )

    assert _stored_pins(hass_storage, entry) == {"5": {"pin": "5678", "name": None}}
    assert response == {
        ENTITY_ID: {
            "credential_exists": True,
            "name": None,
            "result": "pin",
            "pin": "5678",
        }
    }


@pytest.mark.usefixtures("entry")
async def test_set_credential_empty_name_on_empty_slot_stores_no_name(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test an empty name on a slot with no record stores the PIN with no name."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "5678", "credential_index": 5, "name": ""},
    )
    mock_lock.push_lock.get_keycode.return_value = "5678"

    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 5},
        return_response=True,
    )

    assert _stored_pins(hass_storage, entry) == {"5": {"pin": "5678", "name": None}}
    assert response == {
        ENTITY_ID: {
            "credential_exists": True,
            "name": None,
            "result": "pin",
            "pin": "5678",
        }
    }


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "pin",
    ["123", "123456789", "12a4", "١٢٣٤"],
    ids=["short", "long", "alpha", "unicode"],
)
async def test_set_credential_invalid_pin(
    hass: HomeAssistant, mock_lock: MockLock, pin: str
) -> None:
    """Test an invalid PIN is rejected before talking to the lock."""
    with pytest.raises(ServiceValidationError, match="4 to 8 digits"):
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": pin, "credential_index": 1},
        )
    mock_lock.push_lock.set_keycode.assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("data", "exception"),
    [
        pytest.param({"credential_index": 0}, ServiceValidationError, id="slot_low"),
        pytest.param({"credential_index": 251}, ServiceValidationError, id="slot_high"),
        pytest.param(
            {"credential_index": 1, "credential_type": "rfid"},
            probatio.MultipleInvalid,
            id="type",
        ),
    ],
)
async def test_set_credential_rejects_slot_and_type_before_the_lock(
    hass: HomeAssistant,
    mock_lock: MockLock,
    data: dict[str, Any],
    exception: type[Exception],
) -> None:
    """Test a slot outside the PIN range or a credential type other than pin is refused and the lock is not called."""
    with pytest.raises(exception):
        await _call(hass, "set_lock_credential", {"credential_data": "1234", **data})
    mock_lock.push_lock.set_keycode.assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("error", "exception", "message"),
    [
        pytest.param(
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_EXISTING_KEY),
            ServiceValidationError,
            "already exists on the lock",
            id="existing_key",
        ),
        pytest.param(
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.NACK),
            HomeAssistantError,
            "rejected the keypad request",
            id="keycode_error",
        ),
        pytest.param(
            YaleXSBLEError("boom"),
            HomeAssistantError,
            "Failed to communicate",
            id="ble_error",
        ),
        pytest.param(
            TimeoutError("slow"),
            HomeAssistantError,
            "Failed to communicate",
            id="timeout",
        ),
    ],
)
async def test_set_credential_errors(
    hass: HomeAssistant,
    mock_lock: MockLock,
    hass_storage: dict[str, Any],
    error: Exception,
    exception: type[Exception],
    message: str,
) -> None:
    """Test library errors are translated and no name is stored."""
    mock_lock.push_lock.set_keycode.side_effect = error
    with pytest.raises(exception, match=message):
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 3, "name": "Nope"},
        )
    assert not any(key.startswith("yalexs_ble_keypad.") for key in hass_storage)
    assert hass.states.get(EVENT_ENTITY_ID).state == STATE_UNKNOWN


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    (
        "clear_keycode",
        "options",
        "clear_error",
        "set_error",
        "exception",
        "translation_key",
        "writes",
        "expected",
    ),
    [
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            KeycodeError(Commands.KEYCODE_CLEAR, OperationError.KEYCODE_NOSPACE),
            HomeAssistantError,
            "keycode_error",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_pin_parameter_clear_refused",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_NOSPACE),
            HomeAssistantError,
            "keycode_no_space",
            [call.set_keycode(3, "1234")],
            {},
            id="no_pin_parameter_commit_refused",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            NotRunningError("Front Door: set_keycode not possible because not running"),
            HomeAssistantError,
            "lock_not_running",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_pin_parameter_not_running",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            BleakError("gone"),
            HomeAssistantError,
            "communication_error",
            [call.set_keycode(3, "1234")],
            {},
            id="no_pin_parameter_bleak",
        ),
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            None,
            ResultUnknownError(
                "Front Door: stopped during set_keycode; its result is unknown"
            ),
            HomeAssistantError,
            "communication_error",
            [call.set_keycode(3, "1234")],
            {},
            id="no_pin_parameter_stopped",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            KeycodeError(Commands.KEYCODE_CLEAR, OperationError.NO_BUFS),
            None,
            HomeAssistantError,
            "keycode_error",
            [call.clear_keycode(3)],
            GUEST,
            id="pin_parameter_clear_refused",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            NotRunningError(
                "Front Door: clear_keycode not possible because not running"
            ),
            None,
            HomeAssistantError,
            "lock_not_running",
            [call.clear_keycode(3)],
            GUEST,
            id="pin_parameter_clear_not_running",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            BleakError("gone"),
            None,
            HomeAssistantError,
            "communication_error",
            [call.clear_keycode(3)],
            {},
            id="pin_parameter_clear_bleak",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            None,
            NotRunningError("Front Door: set_keycode not possible because not running"),
            HomeAssistantError,
            "lock_not_running",
            [call.clear_keycode(3), call.set_keycode(3, "1234")],
            {},
            id="pin_parameter_not_running_after_the_clear",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_EXISTING_KEY),
            ServiceValidationError,
            "pin_already_in_use",
            [call.clear_keycode(3), call.set_keycode(3, "1234")],
            {},
            id="pin_parameter_commit_refused_after_the_clear",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_TIMEOUT),
            HomeAssistantError,
            "keycode_timeout",
            [call.clear_keycode(3, "1234"), call.set_keycode(3, "1234")],
            {},
            id="apps_commit_refused_after_the_clear",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            KeycodeError(Commands.KEYCODE_CLEAR, OperationError.NO_BUFS),
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_EXISTING_KEY),
            ServiceValidationError,
            "pin_already_in_use_slot_unchanged",
            [call.clear_keycode(3, "1234"), call.set_keycode(3, "1234")],
            GUEST,
            id="apps_clear_refused_commit_refused",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            NotRunningError(
                "Front Door: clear_keycode not possible because not running"
            ),
            None,
            HomeAssistantError,
            "lock_not_running",
            [call.clear_keycode(3, "1234")],
            GUEST,
            id="apps_clear_not_running",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            BleakError("gone"),
            None,
            HomeAssistantError,
            "communication_error",
            [call.clear_keycode(3, "1234")],
            {},
            id="apps_clear_bleak",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            ResultUnknownError(
                "Front Door: stopped during clear_keycode; its result is unknown"
            ),
            None,
            HomeAssistantError,
            "communication_error",
            [call.clear_keycode(3, "1234")],
            {},
            id="apps_clear_stopped",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_SLOT_IN_USE),
            HomeAssistantError,
            "keycode_slot_in_use_slot_unchanged",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_clear_commit_slot_in_use",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_NOSPACE),
            HomeAssistantError,
            "keycode_no_space_slot_unchanged",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_clear_commit_no_space",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.KEYCODE_TIMEOUT),
            HomeAssistantError,
            "keycode_timeout_slot_unchanged",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_clear_commit_keycode_timeout",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            KeycodeError(Commands.KEYCODE_COMMIT, OperationError.NACK),
            HomeAssistantError,
            "keycode_error",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_clear_commit_nack",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            NotRunningError("Front Door: set_keycode not possible because not running"),
            HomeAssistantError,
            "lock_not_running",
            [call.set_keycode(3, "1234")],
            GUEST,
            id="no_clear_not_running",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            ResultUnknownError(
                "Front Door: stopped during set_keycode; its result is unknown"
            ),
            HomeAssistantError,
            "communication_error",
            [call.set_keycode(3, "1234")],
            {},
            id="no_clear_stopped",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            None,
            TimeoutError("commit_keycode unanswered"),
            HomeAssistantError,
            "communication_error",
            [call.set_keycode(3, "1234")],
            {},
            id="no_clear_timeout",
        ),
    ],
)
async def test_failed_set_credential_record_handling(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    clear_error: Exception | None,
    set_error: Exception | None,
    exception: type[HomeAssistantError],
    translation_key: str,
    writes: list[Any],
    expected: dict[str, dict[str, str | None]],
) -> None:
    """Test a failed set keeps the slot's record only when the slot is unchanged, raises a refusal's _slot_unchanged key when the refusal has a key of its own and no Clear succeeded before the refused step, and calls nothing on the library after the call that failed the set."""
    await _set_guest(hass)
    calls_before = len(mock_lock.push_lock.mock_calls)
    mock_lock.push_lock.clear_keycode.side_effect = clear_error
    mock_lock.push_lock.set_keycode.side_effect = set_error
    with pytest.raises(HomeAssistantError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 3},
        )
    assert type(exc_info.value) is exception
    assert exc_info.value.translation_key == translation_key
    assert mock_lock.push_lock.mock_calls[calls_before:] == [
        call.get_keycode(3),
        *writes,
    ]
    assert _stored_pins(hass_storage, entry) == expected


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("clear_keycode", "options", "translation_key"),
    [
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {},
            "keycode_no_space",
            id="no_pin_parameter",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            "keycode_no_space_slot_unchanged",
            id="no_clear",
        ),
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        pytest.param(Commands.KEYCODE_SET, id="set"),
        pytest.param(Commands.KEYCODE_ACCESS, id="access"),
        pytest.param(Commands.KEYCODE_COMMIT, id="commit"),
    ],
)
async def test_set_step_refusal_names_the_step(
    hass: HomeAssistant,
    mock_lock: MockLock,
    command: Commands,
    translation_key: str,
) -> None:
    """A refusal at the Set, Access, or Commit step raises its key, with the step's Commands member name as the step placeholder."""
    mock_lock.push_lock.set_keycode.side_effect = KeycodeError(
        command, OperationError.KEYCODE_NOSPACE
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 3},
        )
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {"step": command.name}


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("method", "service", "data", "extra", "options"),
    [
        pytest.param(
            "set_keycode",
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 3},
            {},
            {},
            id="set",
        ),
        pytest.param(
            "clear_keycode",
            "clear_lock_credential",
            {"credential_index": 3},
            {},
            {},
            id="clear",
        ),
        pytest.param(
            "get_keycode",
            "get_lock_credential_status",
            {"credential_index": 3},
            {"return_response": True},
            {"status_result": False},
            id="status_answer_off",
        ),
    ],
)
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(BleakError("gone"), "communication_error", id="bleak"),
        pytest.param(
            BleakDBusError("org.bluez.Error", []),
            "communication_error",
            id="bleak_dbus",
        ),
        pytest.param(
            BleakOutOfConnectionSlotsError("no slots"),
            "communication_error",
            id="no_slots",
        ),
        pytest.param(
            BleakNotFoundError("missing"), "communication_error", id="not_found"
        ),
        pytest.param(EOFError("eof"), "communication_error", id="eof"),
        pytest.param(BrokenPipeError("pipe"), "communication_error", id="broken_pipe"),
        pytest.param(
            NotRunningError("Front Door: set_keycode not possible because not running"),
            "lock_not_running",
            id="not_running",
        ),
        pytest.param(
            ResultUnknownError(
                "Front Door: stopped during set_keycode; its result is unknown"
            ),
            "communication_error",
            id="stopped",
        ),
        pytest.param(
            ValueError("Malformed PIN field: 1234ffffff"),
            "invalid_response",
            id="malformed_pin",
        ),
        pytest.param(
            ResponseError("bad frame 1234ffffff"),
            "communication_error",
            id="response_error",
        ),
    ],
)
async def test_credential_services_translate_library_errors(
    hass: HomeAssistant,
    mock_lock: MockLock,
    method: str,
    service: str,
    data: dict[str, Any],
    extra: dict[str, Any],
    error: Exception,
    translation_key: str,
) -> None:
    """Test every escaping library error is translated by each service."""
    getattr(mock_lock.push_lock, method).side_effect = error
    with pytest.raises(HomeAssistantError) as exc_info:
        await _call(hass, service, data, **extra)
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders in (None, {})
    assert "1234" not in str(exc_info.value)


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options", [pytest.param({"status_result": False}, id="status_answer_off")]
)
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            ValueError("Malformed PIN field: 1234ffffff"),
            "invalid_response",
            id="malformed_pin",
        ),
        pytest.param(
            ResponseError("frame 1234ffffff"), "communication_error", id="response"
        ),
    ],
)
async def test_credential_errors_do_not_expose_pin_data(
    hass: HomeAssistant,
    mock_lock: MockLock,
    error: Exception,
    translation_key: str,
) -> None:
    """Test PIN bytes in library errors never reach the raised error."""
    mock_lock.push_lock.get_keycode.side_effect = error
    with pytest.raises(HomeAssistantError) as exc_info:
        await _call(
            hass,
            "get_lock_credential_status",
            {"credential_index": 3},
            return_response=True,
        )
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders is None
    assert exc_info.value.__cause__ is None
    assert "1234" not in str(exc_info.value)


@pytest.mark.usefixtures("entry")
async def test_clear_credential_removes_name(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test clearing a slot removes its stored name."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 7, "name": "Cleaner"},
    )
    await _call(hass, "clear_lock_credential", {"credential_index": 7})

    mock_lock.push_lock.clear_keycode.assert_awaited_once_with(7)
    assert _stored_pins(hass_storage, entry) == {}


@pytest.mark.usefixtures("entry")
async def test_clear_credential_unnamed_slot(
    hass: HomeAssistant, mock_lock: MockLock, hass_storage: dict[str, Any]
) -> None:
    """Test clearing a slot without a stored name does not write storage."""
    await _call(hass, "clear_lock_credential", {"credential_index": 8})

    mock_lock.push_lock.clear_keycode.assert_awaited_once_with(8)
    assert not any(key.startswith("yalexs_ble_keypad.") for key in hass_storage)


@pytest.mark.usefixtures("entry")
async def test_clear_credential_error(hass: HomeAssistant, mock_lock: MockLock) -> None:
    """Test clear errors are translated."""
    mock_lock.push_lock.clear_keycode.side_effect = YaleXSBLEError("boom")
    with pytest.raises(HomeAssistantError, match="Failed to communicate"):
        await _call(hass, "clear_lock_credential", {"credential_index": 8})
    assert hass.states.get(EVENT_ENTITY_ID).state == STATE_UNKNOWN


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options", [pytest.param({"status_result": False}, id="status_answer_off")]
)
async def test_credential_status(hass: HomeAssistant, mock_lock: MockLock) -> None:
    """Test status with the status answer off reports existence and name but never the PIN."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "4321", "credential_index": 9, "name": "Nan"},
    )
    event_state = hass.states.get(EVENT_ENTITY_ID)
    mock_lock.push_lock.get_keycode.return_value = "4321"

    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 9},
        return_response=True,
    )
    assert response == {
        ENTITY_ID: {"credential_exists": True, "name": "Nan"},
    }
    assert "4321" not in str(response)

    mock_lock.push_lock.get_keycode.return_value = None
    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 9},
        return_response=True,
    )
    assert response == {ENTITY_ID: {"credential_exists": False, "name": None}}
    assert hass.states.get(EVENT_ENTITY_ID) == event_state


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("options", "error", "translation_key", "message"),
    [
        pytest.param(
            {"status_result": False},
            KeycodeError(Commands.KEYCODE_GET, OperationError.KEYCODE_TIMEOUT),
            "keycode_error",
            "rejected the keypad request",
            id="status_answer_off_refused",
        ),
        pytest.param(
            {},
            NotRunningError("Front Door: get_keycode not possible because not running"),
            "lock_not_running",
            "The lock connection is not running",
            id="status_answer_on_not_running",
        ),
        pytest.param(
            {},
            ResultUnknownError(
                "Front Door: stopped during get_keycode; its result is unknown"
            ),
            "communication_error",
            "Failed to communicate with the lock",
            id="status_answer_on_stopped",
        ),
    ],
)
async def test_credential_status_error(
    hass: HomeAssistant,
    mock_lock: MockLock,
    error: Exception,
    translation_key: str,
    message: str,
) -> None:
    """Test a failed status read raises its translated error."""
    mock_lock.push_lock.get_keycode.side_effect = error
    with pytest.raises(HomeAssistantError, match=message) as exc_info:
        await _call(
            hass,
            "get_lock_credential_status",
            {"credential_index": 9},
            return_response=True,
        )
    assert exc_info.value.translation_key == translation_key


@pytest.mark.usefixtures("entry")
async def test_services_require_admin(
    hass: HomeAssistant, hass_read_only_user: MockUser
) -> None:
    """Test the credential services need an admin user."""
    with pytest.raises(Unauthorized):
        await _call(
            hass,
            "clear_lock_credential",
            {"credential_index": 1},
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_remove_deletes_store(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test removing the entry deletes its stored PINs."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 2, "name": "Temp"},
    )
    key = STORAGE_KEY.format(entry.entry_id)
    assert key in hass_storage

    await hass.config_entries.async_unload(entry.entry_id)

    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


def _call_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entry: MockConfigEntry,
    service: str,
    data: dict[str, Any],
    **kwargs: Any,
) -> Any:
    """Call a yalexs_ble lock service targeting the whole device."""
    owner = hass.config_entries.async_entry_for_domain_unique_id(
        OWNER_DOMAIN, entry.unique_id
    )
    device = device_registry.async_get_device_by_connection(
        ("bluetooth", ADDRESS), owner.entry_id
    )
    return hass.services.async_call(
        DOMAIN,
        service,
        {"device_id": device.id, "credential_type": "pin", **data},
        blocking=True,
        **kwargs,
    )


async def test_device_target_set_credential_runs_once(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test targeting both lock entities sets the PIN and name once."""
    with patch.object(
        PinStore,
        "async_set",
        autospec=True,
        side_effect=PinStore.async_set,
    ) as name_set:
        await _call_device(
            hass,
            device_registry,
            entry,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 5, "name": "Jesse"},
        )

    mock_lock.push_lock.set_keycode.assert_awaited_once_with(5, "1234")
    assert name_set.await_count == 1
    assert _stored_pins(hass_storage, entry) == {"5": {"pin": "1234", "name": "Jesse"}}


async def test_device_target_clear_credential_runs_once(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
) -> None:
    """Test targeting both lock entities clears the PIN and name once."""
    with patch.object(
        PinStore,
        "async_remove",
        autospec=True,
        side_effect=PinStore.async_remove,
    ) as name_remove:
        await _call_device(
            hass,
            device_registry,
            entry,
            "clear_lock_credential",
            {"credential_index": 5},
        )

    mock_lock.push_lock.clear_keycode.assert_awaited_once_with(5)
    assert name_remove.await_count == 1


async def test_device_target_status_shared(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
) -> None:
    """Test both lock entities report the same single status read."""
    mock_lock.push_lock.get_keycode.return_value = "4321"
    response = await _call_device(
        hass,
        device_registry,
        entry,
        "get_lock_credential_status",
        {"credential_index": 9},
        return_response=True,
    )

    mock_lock.push_lock.get_keycode.assert_awaited_once_with(9)
    expected = {
        "credential_exists": True,
        "name": None,
        "result": "pin",
        "pin": "4321",
    }
    assert response == {ENTITY_ID: expected, SECURE_ENTITY_ID: expected}


@pytest.mark.usefixtures("entry")
async def test_parallel_set_credential_different_slots_both_run(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """Test concurrent calls sharing a context but not data both run."""
    context = Context()
    await asyncio.gather(
        *(
            _call(
                hass,
                "set_lock_credential",
                {"credential_data": pin, "credential_index": slot},
                context=context,
            )
            for slot, pin in ((1, "1234"), (2, "5678"))
        )
    )

    assert sorted(c.args for c in mock_lock.push_lock.set_keycode.await_args_list) == [
        (1, "1234"),
        (2, "5678"),
    ]


@pytest.mark.usefixtures("entry")
async def test_parallel_status_different_slots_both_run(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """Test concurrent status reads for different slots return their own result."""
    mock_lock.push_lock.get_keycode.side_effect = {1: "1234"}.get
    context = Context()
    first, second = await asyncio.gather(
        *(
            _call(
                hass,
                "get_lock_credential_status",
                {"credential_index": slot},
                context=context,
                return_response=True,
            )
            for slot in (1, 2)
        )
    )

    assert first[ENTITY_ID] == {
        "credential_exists": True,
        "name": None,
        "result": "pin",
        "pin": "1234",
    }
    assert second[ENTITY_ID] == {
        "credential_exists": False,
        "name": None,
        "result": "empty",
        "pin": None,
    }


@pytest.mark.parametrize(
    ("service", "data", "method", "message"),
    [
        pytest.param(
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 5},
            "set_keycode",
            "Failed to communicate",
            id="set",
        ),
        pytest.param(
            "clear_lock_credential",
            {"credential_index": 5},
            "clear_keycode",
            "Failed to communicate",
            id="clear",
        ),
    ],
)
async def test_device_target_failure_runs_once(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    service: str,
    data: dict[str, Any],
    method: str,
    message: str,
) -> None:
    """Test a failure is raised once, translated, and not retried per entity."""
    getattr(mock_lock.push_lock, method).side_effect = YaleXSBLEError("boom")
    with pytest.raises(HomeAssistantError, match=message):
        await _call_device(hass, device_registry, entry, service, data)

    getattr(mock_lock.push_lock, method).assert_awaited_once()


async def test_device_target_invalid_pin(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
) -> None:
    """Test PIN validation still raises when both entities are targeted."""
    with pytest.raises(ServiceValidationError, match="PIN"):
        await _call_device(
            hass,
            device_registry,
            entry,
            "set_lock_credential",
            {"credential_data": "12", "credential_index": 5},
        )
    mock_lock.push_lock.set_keycode.assert_not_awaited()


@pytest.mark.usefixtures("entry")
async def test_cancelled_set_credential_removes_record(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test cancelling a set after programming started drops the slot's record."""
    await _set_guest(hass)
    event_state = hass.states.get(EVENT_ENTITY_ID)
    started = asyncio.Event()

    async def hang(slot: int, pin: str) -> None:
        started.set()
        await asyncio.Event().wait()

    mock_lock.push_lock.set_keycode.side_effect = hang
    task = hass.async_create_task(
        _call(
            hass,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 3, "name": "New"},
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _stored_pins(hass_storage, entry) == {}
    assert hass.states.get(EVENT_ENTITY_ID) == event_state


async def test_unload_waits_for_in_flight_name_save_before_removal(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test unload waits for an in-flight name save, so removal afterwards leaves no stored names."""
    original_write = Store._async_write_data
    write_started = asyncio.Event()
    write_done = asyncio.Event()
    release = asyncio.Event()

    async def blocked_write(self: Store, data: dict) -> None:
        async def write() -> None:
            write_started.set()
            await release.wait()
            await original_write(self, data)
            write_done.set()

        # An executor write keeps running when its awaiting task is cancelled.
        await asyncio.shield(hass.async_create_background_task(write(), "write"))

    with patch.object(Store, "_async_write_data", blocked_write):
        task = hass.async_create_task(
            _call(
                hass,
                "set_lock_credential",
                {"credential_data": "1234", "credential_index": 3, "name": "New"},
            )
        )
        await write_started.wait()
        hass.loop.call_later(0.05, release.set)
        await hass.config_entries.async_unload(entry.entry_id)
        assert write_done.is_set()
        await task
        await hass.config_entries.async_remove(entry.entry_id)
        await write_done.wait()

    assert STORAGE_KEY.format(entry.entry_id) not in hass_storage


@pytest.mark.usefixtures("entry")
async def test_cancelled_clear_credential_removes_record(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Test cancelling a clear after it started drops the slot's record."""
    await _set_guest(hass)
    started = asyncio.Event()

    async def hang(slot: int) -> None:
        started.set()
        await asyncio.Event().wait()

    mock_lock.push_lock.clear_keycode.side_effect = hang
    task = hass.async_create_task(
        _call(hass, "clear_lock_credential", {"credential_index": 3})
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _stored_pins(hass_storage, entry) == {}


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(
            KeycodeError(Commands.KEYCODE_CLEAR, OperationError.KEYCODE_NOSPACE),
            GUEST,
            id="clear_failed",
        ),
        pytest.param(
            NotRunningError(
                "Front Door: clear_keycode not possible because not running"
            ),
            GUEST,
            id="not_running",
        ),
        pytest.param(
            ResultUnknownError(
                "Front Door: stopped during clear_keycode; its result is unknown"
            ),
            {},
            id="stopped",
        ),
        pytest.param(BleakError("gone"), {}, id="bleak"),
    ],
)
async def test_failed_clear_credential_record_handling(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    error: Exception,
    expected: dict[str, dict[str, str | None]],
) -> None:
    """Test a failed clear keeps the slot's record only when the slot is unchanged."""
    await _set_guest(hass)
    mock_lock.push_lock.clear_keycode.side_effect = error
    with pytest.raises(HomeAssistantError):
        await _call(hass, "clear_lock_credential", {"credential_index": 3})
    assert _stored_pins(hass_storage, entry) == expected


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options", [pytest.param({"cloud_pin_rules": False}, id="stored_off")]
)
@pytest.mark.parametrize(
    ("capabilities", "refused_pin", "key", "placeholders", "sent_pin"),
    [
        pytest.param(
            FRONT_DOOR_CAPABILITIES,
            "12345",
            "invalid_pin_length",
            {"length": "6"},
            "123456",
            id="pin_length",
        ),
        pytest.param(
            {"lock": {"pinLengthMin": 4, "pinLengthMax": 8}},
            "123",
            "invalid_pin",
            {"min": "4", "max": "8"},
            "1234",
            id="pin_length_range",
        ),
        pytest.param(
            {"lock": {}},
            "123456",
            "invalid_pin_length",
            {"length": "5"},
            "12345",
            id="no_length_key",
        ),
    ],
)
async def test_pin_length_from_the_record(
    hass: HomeAssistant,
    mock_lock: MockLock,
    capabilities: dict[str, Any],
    refused_pin: str,
    key: str,
    placeholders: dict[str, str],
    sent_pin: str,
) -> None:
    """A PIN of a length the record does not allow is refused before any frame, and one of an allowed length is sent, on an entry that stored cloud_pin_rules off."""
    await async_setup_cloud(hass, [FRONT_DOOR_RECORD], {"front": capabilities})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": refused_pin, "credential_index": 12},
        )
    assert exc_info.value.translation_key == key
    assert exc_info.value.translation_placeholders == placeholders
    mock_lock.push_lock.set_keycode.assert_not_awaited()

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": sent_pin, "credential_index": 12},
    )
    mock_lock.push_lock.set_keycode.assert_awaited_once_with(12, sent_pin)


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options", [pytest.param({"slot_range_source": "constants"}, id="stored_constants")]
)
async def test_slot_range_from_the_record(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """The record's top slot is sent and the slot past it is refused with the record's range, whatever slot_range_source value the entry stored."""
    await async_setup_cloud(
        hass, [FRONT_DOOR_RECORD], {"front": FRONT_DOOR_CAPABILITIES}
    )

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "123456", "credential_index": 100},
    )
    mock_lock.push_lock.set_keycode.assert_awaited_once_with(100, "123456")

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "567890", "credential_index": 101},
        )
    assert exc_info.value.translation_key == "invalid_slot"
    assert exc_info.value.translation_placeholders == {"min": "1", "max": "100"}
    mock_lock.push_lock.set_keycode.assert_awaited_once()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options", [pytest.param({"slot_field_width": True}, id="stored_field_width")]
)
@pytest.mark.parametrize(
    ("service", "data", "extra", "method"),
    [
        pytest.param(
            "set_lock_credential",
            {"credential_data": "123456", "credential_index": 0},
            {},
            "set_keycode",
            id="set_slot_0",
        ),
        pytest.param(
            "get_lock_credential_status",
            {"credential_index": 101},
            {"return_response": True},
            "get_keycode",
            id="status_past_the_top",
        ),
        pytest.param(
            "clear_lock_credential",
            {"credential_index": 101},
            {},
            "clear_keycode",
            id="clear_past_the_top",
        ),
        pytest.param(
            "get_lock_credential_status",
            {"credential_index": 65518},
            {"return_response": True},
            "get_keycode",
            id="status_master_code_slot",
        ),
        pytest.param(
            "set_lock_credential",
            {"credential_data": "123456", "credential_index": 65518},
            {},
            "set_keycode",
            id="set_master_code_slot",
        ),
    ],
)
async def test_every_action_refuses_a_slot_outside_the_record_range(
    hass: HomeAssistant,
    mock_lock: MockLock,
    service: str,
    data: dict[str, Any],
    extra: dict[str, Any],
    method: str,
) -> None:
    """A slot outside the record's range, the master code's slot included, is refused with the range before any frame, whatever slot_field_width value the entry stored."""
    await async_setup_cloud(
        hass, [FRONT_DOOR_RECORD], {"front": FRONT_DOOR_CAPABILITIES}
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(hass, service, data, **extra)
    assert exc_info.value.translation_key == "invalid_slot"
    assert exc_info.value.translation_placeholders == {"min": "1", "max": "100"}
    getattr(mock_lock.push_lock, method).assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("service", "data", "method"),
    [
        pytest.param(
            "set_lock_credential",
            {"credential_data": "123456", "credential_index": 100},
            "set_keycode",
            id="set",
        ),
        pytest.param(
            "clear_lock_credential",
            {"credential_index": 100},
            "clear_keycode",
            id="clear",
        ),
    ],
)
async def test_set_and_clear_refuse_the_master_code_slot_inside_the_range(
    hass: HomeAssistant,
    mock_lock: MockLock,
    service: str,
    data: dict[str, Any],
    method: str,
) -> None:
    """A set or clear at a masterPinSlot inside the record's range is refused with master_code_slot before any frame."""
    # No record on file puts masterPinSlot inside its slot range, so this record is constructed with the master code's slot at its top slot.
    await async_setup_cloud(
        hass,
        [FRONT_DOOR_RECORD],
        {"front": {"lock": {**FRONT_DOOR_CAPABILITIES["lock"], "masterPinSlot": 100}}},
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(hass, service, data)
    assert exc_info.value.translation_key == "master_code_slot"
    assert exc_info.value.translation_placeholders == {"slot": "100"}
    getattr(mock_lock.push_lock, method).assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("side_effect", "expected"),
    [
        pytest.param(
            ["4321"],
            {
                "credential_exists": True,
                "name": "Guest",
                "result": "pin",
                "pin": "4321",
            },
            id="pin",
        ),
        pytest.param(
            [None],
            {
                "credential_exists": False,
                "name": None,
                "result": "empty",
                "pin": None,
            },
            id="empty",
        ),
        pytest.param(
            KeycodeError(Commands.KEYCODE_GET, OperationError.KEYCODE_NOSPACE),
            {
                "credential_exists": None,
                "name": None,
                "result": "KEYCODE_NOSPACE",
                "pin": None,
            },
            id="refusal",
        ),
        pytest.param(
            ValueError("Malformed PIN field"),
            {
                "credential_exists": None,
                "name": None,
                "result": "malformed",
                "pin": None,
            },
            id="malformed",
        ),
        pytest.param(
            TimeoutError("The lock did not answer get_keycode"),
            {
                "credential_exists": None,
                "name": None,
                "result": "timeout",
                "pin": None,
            },
            id="timeout",
        ),
    ],
)
async def test_status_result_returns_the_slots_result_and_pin_without_raising(
    hass: HomeAssistant,
    mock_lock: MockLock,
    side_effect: Any,
    expected: dict[str, bool | str | None],
) -> None:
    """With the status answer at its default, the status action returns the slot's result and the PIN the lock returned, and raises no error for a refusal, a malformed PIN field, or no answer."""
    await _set_guest(hass)
    mock_lock.push_lock.get_keycode.reset_mock()
    mock_lock.push_lock.get_keycode.side_effect = side_effect

    response = await _call(
        hass,
        "get_lock_credential_status",
        {"credential_index": 3},
        return_response=True,
    )

    mock_lock.push_lock.get_keycode.assert_awaited_once_with(3)
    assert response == {ENTITY_ID: expected}


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {"occupancy_cloud_pins": False, "occupancy_read": False}, id="stored_off"
        )
    ],
)
async def test_set_refuses_a_slot_in_the_pins_block(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """A set at a slot that a created entry of the pins block holds is refused before any frame, on an entry that stored occupancy_cloud_pins and occupancy_read off."""
    # A constructed pins block with one entry in the created state, the one state whose PIN is not yet on the lock.
    record = {
        **FRONT_DOOR_RECORD,
        "pins": {
            "created": [
                {"slot": 100, "pin": "975310", "state": "created", "type": "pin"}
            ]
        },
    }
    await async_setup_cloud(hass, [record], {"front": FRONT_DOOR_CAPABILITIES})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "123456", "credential_index": 100},
        )
    assert exc_info.value.translation_key == "slot_in_use"
    assert exc_info.value.translation_placeholders == {"slot": "100"}
    mock_lock.push_lock.get_keycode.assert_not_awaited()
    mock_lock.push_lock.set_keycode.assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {"occupancy_cloud_pins": False, "occupancy_read": False}, id="stored_off"
        )
    ],
)
async def test_set_refuses_a_slot_that_holds_a_pin(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """A set at a slot the store does not hold is refused when the lock answers with a PIN, after one read and no write, on an entry that stored occupancy_cloud_pins and occupancy_read off."""
    mock_lock.push_lock.get_keycode.return_value = "975310"

    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 12},
        )
    assert exc_info.value.translation_key == "slot_not_empty"
    assert exc_info.value.translation_placeholders == {"slot": "12"}
    mock_lock.push_lock.get_keycode.assert_awaited_once_with(12)
    mock_lock.push_lock.set_keycode.assert_not_awaited()


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {"occupancy_cloud_pins": False, "occupancy_read": False}, id="stored_off"
        )
    ],
)
async def test_set_reads_the_slot_before_each_write(
    hass: HomeAssistant, mock_lock: MockLock
) -> None:
    """A set at an empty slot is read then written, and a second set at that slot, now in the store, is written after a read that answers the kept PIN, on an entry that stored occupancy_cloud_pins and occupancy_read off."""
    await _set_guest(hass)
    mock_lock.push_lock.get_keycode.assert_awaited_once_with(3)
    mock_lock.push_lock.set_keycode.assert_awaited_once_with(3, "4321")
    mock_lock.push_lock.get_keycode.reset_mock()
    mock_lock.push_lock.set_keycode.reset_mock()
    mock_lock.push_lock.get_keycode.return_value = "4321"

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "8765", "credential_index": 3},
    )
    mock_lock.push_lock.get_keycode.assert_awaited_once_with(3)
    mock_lock.push_lock.set_keycode.assert_awaited_once_with(3, "8765")


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(None, id="empty"),
        pytest.param("4321", id="kept_pin"),
        pytest.param("8765", id="pin_being_set"),
    ],
)
async def test_set_at_a_kept_slot_writes_when_the_read_answers_empty_or_either_pin(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    answer: str | None,
) -> None:
    """A set at a slot the store holds is written after one read that answers an empty slot, the kept PIN, or the PIN being set."""
    await _set_guest(hass)
    mock_lock.push_lock.get_keycode.reset_mock()
    mock_lock.push_lock.set_keycode.reset_mock()
    mock_lock.push_lock.get_keycode.return_value = answer

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "8765", "credential_index": 3},
    )

    mock_lock.push_lock.get_keycode.assert_awaited_once_with(3)
    mock_lock.push_lock.set_keycode.assert_awaited_once_with(3, "8765")
    assert _stored_pins(hass_storage, entry) == {"3": {"pin": "8765", "name": None}}


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("read", "exception", "translation_key", "placeholders", "expected"),
    [
        pytest.param(
            ["975310"],
            ServiceValidationError,
            "slot_holds_other_pin",
            {"slot": "3"},
            {},
            id="other_pin",
        ),
        pytest.param(
            KeycodeError(Commands.KEYCODE_GET, OperationError.NACK),
            HomeAssistantError,
            "keycode_error",
            {"error": str(KeycodeError(Commands.KEYCODE_GET, OperationError.NACK))},
            GUEST,
            id="read_refused",
        ),
        pytest.param(
            KeycodeError(Commands.KEYCODE_GET, OperationError.KEYCODE_NOSPACE),
            HomeAssistantError,
            "keycode_error",
            {"error": "KEYCODE_GET failed: KEYCODE_NOSPACE (0x07)"},
            GUEST,
            id="read_refused_no_space",
        ),
        pytest.param(
            ResultUnknownError(
                "Front Door: stopped during get_keycode; its result is unknown"
            ),
            HomeAssistantError,
            "communication_error",
            None,
            GUEST,
            id="read_stopped",
        ),
    ],
)
async def test_set_at_a_kept_slot_is_refused_after_the_read(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    read: list[str] | Exception,
    exception: type[HomeAssistantError],
    translation_key: str,
    placeholders: dict[str, str] | None,
    expected: dict[str, dict[str, str | None]],
) -> None:
    """A set at a slot the store holds writes nothing when the read answers another PIN, which drops the record, or is refused or fails, which keeps it."""
    await _set_guest(hass)
    mock_lock.push_lock.get_keycode.reset_mock()
    mock_lock.push_lock.set_keycode.reset_mock()
    mock_lock.push_lock.get_keycode.side_effect = read

    with pytest.raises(exception) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "8765", "credential_index": 3},
        )

    assert type(exc_info.value) is exception
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == placeholders
    mock_lock.push_lock.get_keycode.assert_awaited_once_with(3)
    mock_lock.push_lock.set_keycode.assert_not_awaited()
    assert _stored_pins(hass_storage, entry) == expected


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("name_field", "name"),
    [
        pytest.param({"name": "Cleaner"}, "Cleaner", id="named"),
        pytest.param({}, None, id="no_name_at_a_named_slot"),
    ],
)
async def test_set_records_pin_set_under_the_call_context(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    name_field: dict[str, str],
    name: str | None,
) -> None:
    """A set writes the programming event once, under the call's context, with the slot, the name the store now holds, and the PIN written."""
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "4321", "credential_index": 12, "name": "Old"},
    )
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    context = Context(user_id=hass_admin_user.id)

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 12, **name_field},
        context=context,
    )

    (event,) = [e for e in events if e.data["entity_id"] == EVENT_ENTITY_ID]
    state = event.data["new_state"]
    assert state == hass.states.get(EVENT_ENTITY_ID)
    assert state.context is context
    assert state.attributes["event_type"] == "pin_set"
    assert (
        state.attributes["slot"],
        state.attributes["name"],
        state.attributes["pin"],
    ) == (12, name, "1234")


async def _async_keep_slot_12_and_load_slot_20(hass: HomeAssistant) -> None:
    """Load a cloud record whose pins block holds PIN 975310 at slot 20, and set PIN 123456 named Cleaner at slot 12."""
    # A constructed pins block with one entry in the loaded state at slot 20.
    record = {
        **FRONT_DOOR_RECORD,
        "pins": {
            "loaded": [{"slot": 20, "pin": "975310", "state": "loaded", "type": "pin"}]
        },
    }
    await async_setup_cloud(hass, [record], {"front": FRONT_DOOR_CAPABILITIES})
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "123456", "credential_index": 12, "name": "Cleaner"},
    )


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("clear_keycode", "options", "slot", "clear"),
    [
        pytest.param(
            _clear_keycode_without_pin_parameter,
            {"write_sequence": "apps"},
            12,
            call.clear_keycode(12),
            id="no_pin_parameter_apps_kept",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {},
            12,
            call.clear_keycode(12),
            id="pin_parameter_library_kept",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            12,
            call.clear_keycode(12, "123456"),
            id="pin_parameter_apps_kept",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            20,
            call.clear_keycode(20, "975310"),
            id="pin_parameter_apps_cloud_record",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "apps"},
            30,
            call.clear_keycode(30, None),
            id="pin_parameter_apps_neither",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            12,
            call.clear_keycode(12, "123456"),
            id="pin_parameter_no_clear_kept",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            {"write_sequence": "no_clear"},
            20,
            call.clear_keycode(20, "975310"),
            id="pin_parameter_no_clear_cloud_record",
        ),
    ],
)
async def test_clear_sends_the_slots_pin_as_the_key_under_apps_and_no_clear(
    hass: HomeAssistant, mock_lock: MockLock, slot: int, clear: Any
) -> None:
    """A clear calls clear_keycode with the kept PIN, else the cloud record's PIN at the slot, else None, under apps and no_clear on a library whose clear_keycode has a pin parameter, and with the slot alone otherwise."""
    await _async_keep_slot_12_and_load_slot_20(hass)
    calls_before = len(mock_lock.push_lock.mock_calls)

    await _call(hass, "clear_lock_credential", {"credential_index": slot})

    assert mock_lock.push_lock.mock_calls[calls_before:] == [clear]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        pytest.param(
            {"write_sequence": "apps"},
            f"{TITLE}: The write_sequence option apps needs a PushLock.clear_keycode"
            " with a pin parameter, which this yalexs-ble does not have; the entry"
            " runs with the value library",
            id="write_sequence_apps",
        ),
        pytest.param(
            {"write_sequence": "no_clear"},
            f"{TITLE}: The write_sequence option no_clear needs a"
            " PushLock.clear_keycode with a pin parameter, which this yalexs-ble does"
            " not have; the entry runs with the value library",
            id="write_sequence_no_clear",
        ),
        pytest.param(
            {"schedule_frame": True},
            f"{TITLE}: The schedule_frame option on needs"
            " PushLock.set_keycode_schedule, which this yalexs-ble does not have; the"
            " entry runs with the value off",
            id="schedule_frame",
        ),
    ],
)
async def test_option_without_its_library_call_warns_once(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    entry: MockConfigEntry,
    message: str,
) -> None:
    """Setup logs one warning naming the option and the call when the option needs a call the library's PushLock does not have."""
    # The entry fixture sets the entry up, so the warning is among caplog's records of the setup phase.
    warnings = [
        record
        for record in caplog.get_records("setup")
        if record.name == "custom_components.yalexs_ble_keypad"
        and record.levelno == logging.WARNING
    ]
    assert [record.getMessage() for record in warnings] == [message]
    assert entry.state is ConfigEntryState.LOADED


# Parametrizes a test with a PushLock that has a clear_keycode pin parameter and set_keycode_schedule, and with the schedule frame option on.
_SCHEDULE_FRAME_ON = pytest.mark.parametrize(
    ("clear_keycode", "set_keycode_schedule", "options"),
    [
        pytest.param(
            _clear_keycode_with_pin_parameter,
            _set_keycode_schedule,
            {"schedule_frame": True},
            id="schedule_frame_on",
        )
    ],
)


async def _async_load_front_door_record(
    hass: HomeAssistant, supports_schedule_per_user: bool
) -> None:
    """Load the Front Door's cloud record with supportsSchedulePerUser as given."""
    capabilities = deepcopy(FRONT_DOOR_CAPABILITIES)
    capabilities["lock"]["supportsSchedulePerUser"] = supports_schedule_per_user
    await async_setup_cloud(hass, [FRONT_DOOR_RECORD], {"front": capabilities})


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("clear_keycode", "set_keycode_schedule", "options", "record", "schedule_calls"),
    [
        pytest.param(
            _clear_keycode_with_pin_parameter,
            _set_keycode_schedule,
            {"schedule_frame": True},
            True,
            [call.set_keycode_schedule(12)],
            id="on_supported",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            _set_keycode_schedule,
            {"schedule_frame": True},
            False,
            [],
            id="on_not_supported",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            _set_keycode_schedule,
            {"schedule_frame": True},
            None,
            [],
            id="on_no_record",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            _set_keycode_schedule,
            {},
            True,
            [],
            id="off_supported",
        ),
        pytest.param(
            _clear_keycode_with_pin_parameter,
            None,
            {"schedule_frame": True},
            True,
            [],
            id="on_supported_no_library_call",
        ),
    ],
)
async def test_set_sends_the_schedule_frame_when_on_and_the_record_supports_it(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    record: bool | None,
    schedule_calls: list[Any],
) -> None:
    """A set calls set_keycode_schedule(slot) after set_keycode only with the option on, the library call present, and supportsSchedulePerUser true in the cloud record, and stores the PIN and records pin_set either way."""
    if record is not None:
        await _async_load_front_door_record(hass, record)

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "123456", "credential_index": 12, "name": "Cleaner"},
    )

    assert mock_lock.push_lock.mock_calls == [
        call.get_keycode(12),
        call.clear_keycode(12),
        call.set_keycode(12, "123456"),
        *schedule_calls,
    ]
    assert _stored_pins(hass_storage, entry) == {
        "12": {"pin": "123456", "name": "Cleaner"}
    }
    assert hass.states.get(EVENT_ENTITY_ID).attributes["event_type"] == "pin_set"


@pytest.mark.usefixtures("entry")
@_SCHEDULE_FRAME_ON
async def test_schedule_frame_follows_the_store_and_precedes_the_event(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """A set calls set_keycode_schedule once the store holds the new PIN and before it writes the pin_set event."""
    await _async_load_front_door_record(hass, True)
    at_frame: list[tuple[dict[str, Any], str]] = []

    async def frame(slot: int, credential_type: int = 0xFF) -> None:
        at_frame.append(
            (
                deepcopy(_stored_pins(hass_storage, entry)),
                hass.states.get(EVENT_ENTITY_ID).state,
            )
        )

    mock_lock.push_lock.set_keycode_schedule.side_effect = frame

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "123456", "credential_index": 12, "name": "Cleaner"},
    )

    assert at_frame == [({"12": {"pin": "123456", "name": "Cleaner"}}, STATE_UNKNOWN)]
    assert hass.states.get(EVENT_ENTITY_ID).state != STATE_UNKNOWN


@pytest.mark.usefixtures("entry")
@_SCHEDULE_FRAME_ON
@pytest.mark.parametrize(
    ("error", "key", "message"),
    [
        pytest.param(
            TimeoutError(
                "Front Door: lock did not answer set_keycode_schedule:"
                " KEYCODE_ACCESS unanswered"
            ),
            "schedule_frame_unanswered",
            "The lock committed the PIN at slot 12, and the per-user schedule frame"
            " that follows it was not answered",
            id="unanswered",
        ),
        pytest.param(
            NotRunningError(
                "Front Door: set_keycode_schedule not possible because not running"
            ),
            "lock_not_running",
            "The lock connection is not running",
            id="not_running",
        ),
        pytest.param(
            ResultUnknownError(
                "Front Door: stopped during set_keycode_schedule; its result is unknown"
            ),
            "communication_error",
            "Failed to communicate with the lock",
            id="stopped",
        ),
    ],
)
async def test_failed_schedule_frame_keeps_the_new_pin_and_records_nothing(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    key: str,
    message: str,
) -> None:
    """A set whose set_keycode_schedule call fails raises that failure's key, keeps the slot's record with the new PIN, and writes no event and no info line."""
    await _async_load_front_door_record(hass, True)
    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "123456", "credential_index": 12, "name": "Old"},
    )
    event_state = hass.states.get(EVENT_ENTITY_ID)
    calls_before = len(mock_lock.push_lock.mock_calls)
    mock_lock.push_lock.get_keycode.return_value = "123456"
    mock_lock.push_lock.set_keycode_schedule.side_effect = error
    caplog.clear()
    caplog.set_level(logging.INFO, logger="custom_components.yalexs_ble_keypad")

    with pytest.raises(HomeAssistantError, match=message) as exc_info:
        await _call(
            hass,
            "set_lock_credential",
            {"credential_data": "654321", "credential_index": 12, "name": "New"},
        )

    assert exc_info.value.translation_key == key
    assert mock_lock.push_lock.mock_calls[calls_before:] == [
        call.get_keycode(12),
        call.clear_keycode(12),
        call.set_keycode(12, "654321"),
        call.set_keycode_schedule(12),
    ]
    assert _stored_pins(hass_storage, entry) == {"12": {"pin": "654321", "name": "New"}}
    assert hass.states.get(EVENT_ENTITY_ID) == event_state
    assert not [
        record
        for record in caplog.records
        if record.name == "custom_components.yalexs_ble_keypad.services"
        and record.levelno == logging.INFO
    ]


@pytest.mark.usefixtures("entry")
@_SCHEDULE_FRAME_ON
async def test_cancelled_schedule_frame_keeps_the_new_pin_and_records_nothing(
    hass: HomeAssistant,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """A set cancelled during its set_keycode_schedule call keeps the slot's record with the new PIN, writes no event, and ends in CancelledError."""
    await _async_load_front_door_record(hass, True)
    event_state = hass.states.get(EVENT_ENTITY_ID)
    started = asyncio.Event()

    async def hang(slot: int, credential_type: int = 0xFF) -> None:
        started.set()
        await asyncio.Event().wait()

    mock_lock.push_lock.set_keycode_schedule.side_effect = hang
    task = hass.async_create_task(
        _call(
            hass,
            "set_lock_credential",
            {"credential_data": "123456", "credential_index": 12, "name": "Cleaner"},
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _stored_pins(hass_storage, entry) == {
        "12": {"pin": "123456", "name": "Cleaner"}
    }
    assert hass.states.get(EVENT_ENTITY_ID) == event_state


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("slot", "name", "pin"),
    [
        pytest.param(12, "Cleaner", "123456", id="kept"),
        pytest.param(20, None, "975310", id="cloud_record"),
        pytest.param(30, None, None, id="neither"),
    ],
)
async def test_clear_records_pin_cleared_with_the_slots_pin(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    mock_lock: MockLock,
    slot: int,
    name: str | None,
    pin: str | None,
) -> None:
    """A clear writes the programming event once, under the call's context, with the name the store held and the kept PIN, else the cloud record's PIN at the slot, else none."""
    await _async_keep_slot_12_and_load_slot_20(hass)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    context = Context(user_id=hass_admin_user.id)

    await _call(
        hass, "clear_lock_credential", {"credential_index": slot}, context=context
    )

    mock_lock.push_lock.clear_keycode.assert_awaited_once_with(slot)
    (event,) = [e for e in events if e.data["entity_id"] == EVENT_ENTITY_ID]
    state = event.data["new_state"]
    assert state.context is context
    assert state.attributes["event_type"] == "pin_cleared"
    assert (
        state.attributes["slot"],
        state.attributes["name"],
        state.attributes["pin"],
    ) == (slot, name, pin)


async def test_set_with_the_event_disabled_records_nothing(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    entity_registry: er.EntityRegistry,
    mock_lock: MockLock,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """A set with the programming event disabled in the registry stores the PIN, logs it, writes no state, and triggers no update of the disabled entity."""
    caplog.set_level(logging.INFO, logger="custom_components.yalexs_ble_keypad")
    entity_registry.async_update_entity(
        EVENT_ENTITY_ID, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get(EVENT_ENTITY_ID) is None

    await _call(
        hass,
        "set_lock_credential",
        {"credential_data": "1234", "credential_index": 12, "name": "Cleaner"},
    )

    mock_lock.push_lock.set_keycode.assert_awaited_once_with(12, "1234")
    assert _stored_pins(hass_storage, entry) == {
        "12": {"pin": "1234", "name": "Cleaner"}
    }
    assert hass.states.get(EVENT_ENTITY_ID) is None
    assert "incorrectly being triggered" not in caplog.text
    assert "Front Door: PIN set at slot 12, named Cleaner, PIN 1234" in caplog.text


@pytest.mark.usefixtures("entry")
@pytest.mark.parametrize(
    ("service", "data", "message"),
    [
        pytest.param(
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 12, "name": "Cleaner"},
            "Front Door: PIN set at slot 12, named Cleaner, PIN 1234",
            id="set_named",
        ),
        pytest.param(
            "set_lock_credential",
            {"credential_data": "1234", "credential_index": 12},
            "Front Door: PIN set at slot 12, PIN 1234",
            id="set_unnamed",
        ),
        pytest.param(
            "clear_lock_credential",
            {"credential_index": 3},
            "Front Door: PIN cleared at slot 3, named Guest, PIN 4321",
            id="clear_named",
        ),
        pytest.param(
            "clear_lock_credential",
            {"credential_index": 30},
            "Front Door: PIN cleared at slot 30",
            id="clear_no_record",
        ),
    ],
)
async def test_set_and_clear_log_the_pin_at_info(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    service: str,
    data: dict[str, Any],
    message: str,
) -> None:
    """A set or clear the lock answered logs one info line with the lock's title, the slot, the name when there is one, and the PIN when one is known."""
    await _set_guest(hass)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="custom_components.yalexs_ble_keypad")

    await _call(hass, service, data)

    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.yalexs_ble_keypad.services"
        and record.levelno >= logging.INFO
    ] == [(logging.INFO, message)]
