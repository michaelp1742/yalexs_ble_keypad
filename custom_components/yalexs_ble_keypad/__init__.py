"""The Yale Access Bluetooth Keypad integration."""

import inspect
import logging
from typing import TYPE_CHECKING

from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_SCHEDULE_FRAME,
    CONF_WRITE_SEQUENCE,
    DOMAIN,
    OWNER_DOMAIN,
    WriteSequence,
)
from .models import YaleXSBLEKeypadConfigEntry, YaleXSBLEKeypadData, entry_options
from .services import async_setup_services
from .store import PinStore, async_remove_pin_store

if TYPE_CHECKING:
    from homeassistant.components.yalexs_ble import YALEXSBLEConfigEntry

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.EVENT]


@callback
def async_loaded_owners(hass: HomeAssistant) -> dict[str, YALEXSBLEConfigEntry]:
    """Return the loaded entries of core's yalexs_ble by lock address."""
    return {
        owner.data[CONF_ADDRESS]: owner
        for owner in hass.config_entries.async_loaded_entries(OWNER_DOMAIN)
    }


def _log_option_fallback(
    title: str, option: str, value: str, needs: str, fallback: str
) -> None:
    """Warn that the option's value needs a PushLock call this yalexs-ble does not have, and name the value the entry runs with."""
    _LOGGER.warning(
        "%s: The %s option %s needs %s, which this yalexs-ble does not have;"
        " the entry runs with the value %s",
        title,
        option,
        value,
        needs,
        fallback,
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the keypad PIN actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: YaleXSBLEKeypadConfigEntry
) -> bool:
    """Set up the entry on the PushLock of core's loaded entry for the lock."""
    address = entry.data[CONF_ADDRESS]
    if (owner := async_loaded_owners(hass).get(address)) is None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="owner_not_loaded"
        )
    lock = owner.runtime_data.lock
    options = entry_options(entry)
    clear_keycode_takes_pin = "pin" in inspect.signature(lock.clear_keycode).parameters
    write_sequence = WriteSequence(options[CONF_WRITE_SEQUENCE])
    if write_sequence is not WriteSequence.LIBRARY and not clear_keycode_takes_pin:
        _log_option_fallback(
            owner.title,
            CONF_WRITE_SEQUENCE,
            write_sequence,
            "a PushLock.clear_keycode with a pin parameter",
            WriteSequence.LIBRARY,
        )
        write_sequence = WriteSequence.LIBRARY
    schedule_frame: bool = options[CONF_SCHEDULE_FRAME]
    if schedule_frame and not hasattr(lock, "set_keycode_schedule"):
        _log_option_fallback(
            owner.title,
            CONF_SCHEDULE_FRAME,
            "on",
            "PushLock.set_keycode_schedule",
            "off",
        )
        schedule_frame = False
    pins = PinStore(hass, entry)
    await pins.async_load()
    entry.runtime_data = YaleXSBLEKeypadData(
        title=owner.title,
        address=address,
        lock=lock,
        clear_keycode_takes_pin=clear_keycode_takes_pin,
        write_sequence=write_sequence,
        schedule_frame=schedule_frame,
        pins=pins,
    )

    reload_scheduled = False

    @callback
    def _async_owner_changed() -> None:
        """Schedule one reload of this entry when core's entry changes state."""
        nonlocal reload_scheduled
        if reload_scheduled:
            return
        reload_scheduled = True
        # A reload started inside the listener loop of core's entry can remove this
        # listener while the loop runs, and the loop then skips the listener after it.
        hass.loop.call_soon(hass.config_entries.async_schedule_reload, entry.entry_id)

    entry.async_on_unload(owner.async_on_state_change(_async_owner_changed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: YaleXSBLEKeypadConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: YaleXSBLEKeypadConfigEntry
) -> None:
    """Remove stored data when the config entry is removed."""
    await async_remove_pin_store(hass, entry.entry_id)
