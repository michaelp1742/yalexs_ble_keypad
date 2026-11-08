"""Tests for the credential names the integration gives Yale Access Bluetooth Activity."""

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yalexs_ble import LockCred

from custom_components.yalexs_ble_keypad.yalexs_ble_activity import (
    async_credential_name,
)
from homeassistant.core import HomeAssistant

from . import ADDRESS, BACK_ADDRESS


@pytest.mark.usefixtures("owner_entry")
@pytest.mark.parametrize(
    ("address", "credential_type", "slot", "name"),
    [
        pytest.param(ADDRESS, LockCred.PIN, 1, "Michael", id="stored PIN"),
        pytest.param(ADDRESS, LockCred.PIN, 2, None, id="slot not stored"),
        pytest.param(ADDRESS, LockCred.RF, 1, None, id="RF tag"),
        pytest.param(BACK_ADDRESS, LockCred.PIN, 1, None, id="no entry for the lock"),
    ],
)
async def test_credential_name_is_the_stored_pin_name(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    address: str,
    credential_type: LockCred,
    slot: int,
    name: str | None,
) -> None:
    """The name of a PIN slot is the name this integration stored with the PIN it set there."""
    hass_storage[f"yalexs_ble_keypad.{config_entry.entry_id}.pins"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"yalexs_ble_keypad.{config_entry.entry_id}.pins",
        "data": {"pins": {"1": {"pin": "123456", "name": "Michael"}}},
    }
    assert await hass.config_entries.async_setup(config_entry.entry_id)

    assert async_credential_name(hass, address, credential_type, slot) == name
