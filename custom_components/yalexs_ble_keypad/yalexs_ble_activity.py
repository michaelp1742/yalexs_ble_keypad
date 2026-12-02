"""The yalexs_ble_activity platform: the names of the PINs this integration keeps, for the records it matches."""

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
    LogRecord,
)

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .models import YaleXSBLEKeypadData


@callback
def async_record_name(
    hass: HomeAssistant, address: str, record: LogRecord
) -> str | None:
    """Return the name of the PIN this integration keeps at the record's slot on the lock at address, or None."""
    match record:
        case (
            CodeOperation(slot=slot)
            | CodeAdded(slot=slot)
            | CodeDeleted(slot=slot)
            | CodeAddedv2(slot=slot)
            | CodeDeletedv2(slot=slot)
        ):
            pass
        case CredentialOperation(
            credential_type=LockCred.PIN, credential_error=None, slot=slot
        ):
            pass
        case (
            CredentialAdded(credential_type=LockCred.PIN, slot=slot)
            | CredentialDeleted(credential_type=LockCred.PIN, slot=slot)
        ):
            pass
        case _:
            return None
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        data: YaleXSBLEKeypadData = entry.runtime_data
        if data.address == address:
            stored = data.pins.get(slot)
            return None if stored is None else stored.name
    return None
