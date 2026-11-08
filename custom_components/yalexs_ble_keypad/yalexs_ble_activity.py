"""The yalexs_ble_activity platform: the names of the PINs this integration keeps, for Yale Access Bluetooth Activity's events."""

from yalexs_ble import LockCred

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .models import YaleXSBLEKeypadData


@callback
def async_credential_name(
    hass: HomeAssistant, address: str, credential_type: LockCred, slot: int
) -> str | None:
    """Return the name of the credential at slot on the lock at address, or None."""
    if credential_type is not LockCred.PIN:
        return None
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        data: YaleXSBLEKeypadData = entry.runtime_data
        if data.address == address:
            stored = data.pins.get(slot)
            return None if stored is None else stored.name
    return None
