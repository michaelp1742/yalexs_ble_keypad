"""Tests for the PIN names the integration gives Yale Access Bluetooth Activity."""

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yalexs_ble import DoorStatus, LockStatus
from yalexs_ble_activity_log import (
    CodeAdded,
    CodeAddedv2,
    CodeDeleted,
    CodeDeletedv2,
    CodeOperation,
    CredentialAdded,
    CredentialDeleted,
    CredentialOperation,
    LockCred,
    LockOperation,
    LogRecord,
    OpCode,
)

from custom_components.yalexs_ble_keypad.yalexs_ble_activity import async_record_name
from homeassistant.core import HomeAssistant

from . import ADDRESS, BACK_ADDRESS

RAW = bytes(18)


def _code_operation(slot: int) -> CodeOperation:
    return CodeOperation(
        raw=RAW,
        time_stamp=0,
        current_lock_state=LockStatus.UNLOCKED,
        current_door_state=DoorStatus.CLOSED,
        slot=slot,
        error=0,
        battery_level=0,
        battery_level_percent=0,
    )


def _credential(
    cls: type[CredentialAdded | CredentialDeleted | CredentialOperation],
    credential_type: LockCred,
    credential_error: int | None = None,
) -> CredentialAdded | CredentialDeleted | CredentialOperation:
    return cls(
        raw=RAW,
        time_stamp=0,
        credential_type=credential_type,
        slot=1,
        credential_error=credential_error,
        current_lock_state=None,
        current_door_state=None,
        battery_level=0,
        battery_level_percent=0,
    )


async def _set_up_stored_pin(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
) -> None:
    hass_storage[f"yalexs_ble_keypad.{config_entry.entry_id}.pins"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"yalexs_ble_keypad.{config_entry.entry_id}.pins",
        "data": {"pins": {"1": {"pin": "123456", "name": "Michael"}}},
    }
    assert await hass.config_entries.async_setup(config_entry.entry_id)


@pytest.mark.usefixtures("owner_entry")
@pytest.mark.parametrize(
    "record",
    [
        pytest.param(_code_operation(1), id="CodeOperation"),
        pytest.param(
            CodeAdded(raw=RAW, time_stamp=0, slot=1, code="123456"), id="CodeAdded"
        ),
        pytest.param(CodeDeleted(raw=RAW, time_stamp=0, slot=1), id="CodeDeleted"),
        pytest.param(
            CodeAddedv2(raw=RAW, time_stamp=0, slot=1, code="123456"), id="CodeAddedv2"
        ),
        pytest.param(CodeDeletedv2(raw=RAW, time_stamp=0, slot=1), id="CodeDeletedv2"),
        pytest.param(
            _credential(CredentialOperation, LockCred.PIN), id="CredentialOperation PIN"
        ),
        pytest.param(
            _credential(CredentialAdded, LockCred.PIN), id="CredentialAdded PIN"
        ),
        pytest.param(
            _credential(CredentialDeleted, LockCred.PIN), id="CredentialDeleted PIN"
        ),
    ],
)
async def test_record_name_is_the_stored_pin_name(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    record: LogRecord,
) -> None:
    """A record of a PIN slot is named by the PIN this integration keeps there."""
    await _set_up_stored_pin(hass, hass_storage, config_entry)

    assert async_record_name(hass, ADDRESS, record) == "Michael"


@pytest.mark.usefixtures("owner_entry")
@pytest.mark.parametrize(
    ("address", "record"),
    [
        pytest.param(ADDRESS, _code_operation(2), id="slot not kept"),
        pytest.param(BACK_ADDRESS, _code_operation(1), id="no entry for the lock"),
        pytest.param(
            ADDRESS,
            _credential(CredentialOperation, LockCred.PIN, credential_error=0xF1),
            id="CredentialOperation PIN with error",
        ),
        pytest.param(
            ADDRESS,
            _credential(CredentialOperation, LockCred.INSIDE_DOOR_PIN),
            id="CredentialOperation inside door PIN",
        ),
        pytest.param(
            ADDRESS,
            _credential(CredentialOperation, LockCred.RF),
            id="CredentialOperation RF",
        ),
        pytest.param(
            ADDRESS, _credential(CredentialAdded, LockCred.RF), id="CredentialAdded RF"
        ),
        pytest.param(
            ADDRESS,
            _credential(CredentialDeleted, LockCred.RF),
            id="CredentialDeleted RF",
        ),
        pytest.param(
            ADDRESS,
            LockOperation(
                raw=RAW,
                op_code=OpCode.AUTO_RELOCK,
                current_lock_state=LockStatus.LOCKED,
                key_slot=1,
                time_stamp=0,
                battery_level=0,
                temperature=0,
                battery_level_percent=0,
            ),
            id="LockOperation",
        ),
    ],
)
async def test_record_name_is_none_without_a_kept_pin(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    address: str,
    record: LogRecord,
) -> None:
    """A record this integration does not match, or a slot it keeps no PIN at, has no name."""
    await _set_up_stored_pin(hass, hass_storage, config_entry)

    assert async_record_name(hass, address, record) is None
