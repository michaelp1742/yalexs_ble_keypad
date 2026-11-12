"""The keypad PIN actions of the Yale Access Bluetooth Keypad integration."""

import asyncio
from collections.abc import Generator, Mapping
from contextlib import contextmanager
import logging
from typing import Any

from bleak.exc import BleakError
import probatio
from yalexs_ble import KeycodeError, OperationError, YaleXSBLEError

from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import (
    Context,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    entity_registry as er,
    service,
)
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_referenced_entity_ids,
)

from .cloud import CloudPin, LockPinParameters, lock_pin_parameters
from .const import (
    CONF_STATUS_RESULT,
    CREDENTIAL_TYPE_PIN,
    DOMAIN,
    EVENT_PIN_CLEARED,
    EVENT_PIN_SET,
    MAX_SLOT,
    OWNER_DOMAIN,
    PIN_PATTERN,
    WriteSequence,
    YaleXSBLEKeypadService,
    YaleXSBLEKeypadServiceArgument,
)
from .models import YaleXSBLEKeypadConfigEntry, entry_options
from .store import StoredPin

_LOGGER = logging.getLogger(__name__)

# The KeycodeError.command values of the Set, Access, and Commit steps. After a refusal at
# one, the slot is taken as empty when a Clear succeeded before it and as unchanged when
# none did.
_SET_STEPS = frozenset({"set_keycode", "set_keycode_access", "commit_keycode"})

_REFUSAL_KEYS: dict[OperationError | int, str] = {
    OperationError.KEYCODE_EXISTING_KEY: "pin_already_in_use",
    OperationError.KEYCODE_NOSPACE: "keycode_no_space",
    OperationError.KEYCODE_TIMEOUT: "keycode_timeout",
    OperationError.KEYCODE_SLOT_IN_USE: "keycode_slot_in_use",
}

_PROGRAMMING_LOG_TEXTS = {EVENT_PIN_SET: "PIN set", EVENT_PIN_CLEARED: "PIN cleared"}

_CREDENTIAL_TYPE = probatio.Required(YaleXSBLEKeypadServiceArgument.CREDENTIAL_TYPE)
_CREDENTIAL_INDEX = probatio.Required(YaleXSBLEKeypadServiceArgument.CREDENTIAL_INDEX)


def _slot() -> probatio.All:
    """Return a validator for the slot field."""
    return probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=MAX_SLOT))


def _keycode_slot_unchanged(
    err: BaseException | None, *, set_steps_follow_clear: bool = True
) -> bool:
    """Return if a failed keycode command left the slot as it was.

    That is the case for the RuntimeError the library raises when the PushLock
    is not running, and for a refusal by the lock, except one at the Set,
    Access, or Commit step when set_steps_follow_clear says that a Clear
    succeeded before that step.
    """
    return isinstance(err, RuntimeError) or (
        isinstance(err, KeycodeError)
        and not (set_steps_follow_clear and err.command in _SET_STEPS)
    )


@contextmanager
def _translate_keycode_errors(
    *, set_steps_follow_clear: bool = True
) -> Generator[None]:
    """Translate library errors from keycode operations.

    set_steps_follow_clear says whether a Clear succeeded before the Set step.
    When it is false, a refusal at the Set, Access, or Commit step whose error
    is in _REFUSAL_KEYS raises its key with _slot_unchanged appended.
    """
    try:
        yield
    except KeycodeError as err:
        if err.command in _SET_STEPS and (key := _REFUSAL_KEYS.get(err.error)):
            error_type = (
                ServiceValidationError
                if key == "pin_already_in_use"
                else HomeAssistantError
            )
            raise error_type(
                translation_domain=DOMAIN,
                translation_key=(
                    key if set_steps_follow_clear else f"{key}_slot_unchanged"
                ),
                translation_placeholders={"step": err.command},
            ) from err
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="keycode_error",
            translation_placeholders={"error": str(err)},
        ) from err
    except ValueError as err:
        _LOGGER.debug("Keycode operation failed: %s", type(err).__name__)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="invalid_response"
        ) from None
    except (YaleXSBLEError, BleakError, EOFError, OSError, TimeoutError) as err:
        # Library messages can include decrypted frames, which hold the PIN.
        _LOGGER.debug("Keycode operation failed: %s", type(err).__name__)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="communication_error"
        ) from None
    except RuntimeError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="lock_not_running",
        ) from err


@callback
def _async_target_entries(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, list[str]]:
    """Return the ids of the entries of the targeted locks, each with the lock entity ids that reached it."""
    entity_registry = er.async_get(hass)
    entries: dict[str, YaleXSBLEKeypadConfigEntry] = {
        entry.data[CONF_ADDRESS]: entry
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    }
    selected = async_extract_referenced_entity_ids(hass, TargetSelection(call.data))
    targets: dict[str, list[str]] = {}
    for entity_id in sorted(selected.referenced | selected.indirectly_referenced):
        if (
            (registry_entry := entity_registry.async_get(entity_id)) is None
            or registry_entry.domain != LOCK_DOMAIN
            or registry_entry.platform != OWNER_DOMAIN
            or registry_entry.config_entry_id is None
            or (
                owner := hass.config_entries.async_get_entry(
                    registry_entry.config_entry_id
                )
            )
            is None
        ):
            continue
        if (entry := entries.get(owner.data[CONF_ADDRESS])) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="lock_not_configured",
                translation_placeholders={"entity_id": entity_id},
            )
        targets.setdefault(entry.entry_id, []).append(entity_id)
    if not targets:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_lock_targeted"
        )
    return targets


def _check_keypad(parameters: LockPinParameters) -> None:
    """Raise when the lock's cloud record shows no keypad."""
    if parameters.has_keypad is False:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_keypad"
        )


def _check_slot(slot: int, parameters: LockPinParameters) -> None:
    """Raise when the slot is outside the lock's range of PIN slots."""
    if not parameters.pin_slot_min <= slot <= parameters.pin_slot_max:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_slot",
            translation_placeholders={
                "min": str(parameters.pin_slot_min),
                "max": str(parameters.pin_slot_max),
            },
        )


def _check_not_master_code_slot(slot: int, parameters: LockPinParameters) -> None:
    """Raise when the slot is the master code's, which the set and clear actions do not write or clear."""
    if slot == parameters.master_pin_slot:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="master_code_slot",
            translation_placeholders={"slot": str(slot)},
        )


def _check_pin(pin: str, parameters: LockPinParameters) -> None:
    """Raise when the PIN is not all digits, or its length is outside the parameters' range."""
    if (
        PIN_PATTERN.fullmatch(pin)
        and parameters.pin_length_min <= len(pin) <= parameters.pin_length_max
    ):
        return
    if parameters.pin_length_min == parameters.pin_length_max:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_pin_length",
            translation_placeholders={"length": str(parameters.pin_length_min)},
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_pin",
        translation_placeholders={
            "min": str(parameters.pin_length_min),
            "max": str(parameters.pin_length_max),
        },
    )


def _slot_holding_pin(
    pin: str,
    slot: int,
    kept_pins: Mapping[int, StoredPin],
    cloud_pins: tuple[CloudPin, ...],
) -> int | None:
    """Return the slot that holds the PIN: a stored slot other than the target, or any slot of the cloud record."""
    for kept_slot, stored in kept_pins.items():
        if kept_slot != slot and stored.pin == pin:
            return kept_slot
    for cloud_pin in cloud_pins:
        if cloud_pin.pin == pin:
            return cloud_pin.slot
    return None


def _cloud_pin_at(slot: int, cloud_pins: tuple[CloudPin, ...]) -> str | None:
    """Return the PIN of the cloud record's entry at the slot, or None when the record has no entry there."""
    return next(
        (cloud_pin.pin for cloud_pin in cloud_pins if cloud_pin.slot == slot), None
    )


@callback
def _async_record_programming(
    entry: YaleXSBLEKeypadConfigEntry,
    context: Context,
    event_type: str,
    slot: int,
    name: str | None,
    pin: str | None,
) -> None:
    """Log a PIN set or clear, and write it to the programming event while that entity is added."""
    _LOGGER.info(
        "%s: %s at slot %s%s%s",
        entry.runtime_data.title,
        _PROGRAMMING_LOG_TEXTS[event_type],
        slot,
        f", named {name}" if name else "",
        f", PIN {pin}" if pin else "",
    )
    if (event := entry.runtime_data.programming_event) is not None:
        event.async_record(context, event_type, slot, name, pin)


async def _async_clear_before_set(
    entry: YaleXSBLEKeypadConfigEntry, slot: int, pin: str
) -> bool:
    """Send the Clear the entry's write sequence puts before set_keycode, and return if the lock answered it with success."""
    lock = entry.runtime_data.lock
    match entry.runtime_data.write_sequence:
        case WriteSequence.LIBRARY if entry.runtime_data.clear_keycode_takes_pin:
            with _translate_keycode_errors():
                await lock.clear_keycode(slot)
            return True
        case WriteSequence.APPS:
            with _translate_keycode_errors():
                try:
                    await lock.clear_keycode(slot, pin)
                except KeycodeError as err:
                    _LOGGER.debug(
                        "%s: Clear before the set at slot %s refused: %s",
                        entry.runtime_data.title,
                        slot,
                        err,
                    )
                    return False
            return True
    return False


async def _async_send_schedule_frame(
    entry: YaleXSBLEKeypadConfigEntry, slot: int
) -> None:
    """Send the per-user schedule frame for the slot, whose PIN the lock has committed."""
    with _translate_keycode_errors():
        try:
            await entry.runtime_data.lock.set_keycode_schedule(slot)
        except TimeoutError:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_frame_unanswered",
                translation_placeholders={"slot": str(slot)},
            ) from None


async def _async_set_credential(
    hass: HomeAssistant,
    entry: YaleXSBLEKeypadConfigEntry,
    data: Mapping[str, Any],
    context: Context,
) -> None:
    """Set a keypad PIN on the entry's lock."""
    parameters = lock_pin_parameters(hass, entry.runtime_data.address)
    _check_keypad(parameters)
    slot: int = data[YaleXSBLEKeypadServiceArgument.CREDENTIAL_INDEX]
    _check_slot(slot, parameters)
    _check_not_master_code_slot(slot, parameters)
    pin: str = data[YaleXSBLEKeypadServiceArgument.CREDENTIAL_DATA]
    _check_pin(pin, parameters)
    pins = entry.runtime_data.pins
    if (
        used_slot := _slot_holding_pin(pin, slot, pins.pins(), parameters.cloud_pins)
    ) is not None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="pin_in_use",
            translation_placeholders={"slot": str(used_slot)},
        )
    # Every state counts: the lock holds the PIN of each entry but a created
    # one until the app's next sync acts on it, and a created entry is loaded
    # at that sync.
    if any(cloud_pin.slot == slot for cloud_pin in parameters.cloud_pins):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="slot_in_use",
            translation_placeholders={"slot": str(slot)},
        )
    with _translate_keycode_errors():
        held = await entry.runtime_data.lock.get_keycode(slot)
    if (kept := pins.get(slot)) is None:
        if held is not None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="slot_not_empty",
                translation_placeholders={"slot": str(slot)},
            )
    # The PIN being set passes, so that a set retried after one that stopped
    # partway is not refused for its own PIN.
    elif held not in (None, kept.pin, pin):
        await pins.async_remove(slot)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="slot_holds_other_pin",
            translation_placeholders={"slot": str(slot)},
        )
    # A library whose clear_keycode takes no PIN has a set_keycode that sends
    # its own Clear before the Set step.
    set_keycode_clears = not entry.runtime_data.clear_keycode_takes_pin
    slot_cleared = False
    try:
        slot_cleared = await _async_clear_before_set(entry, slot, pin)
        with _translate_keycode_errors(
            set_steps_follow_clear=slot_cleared or set_keycode_clears
        ):
            await entry.runtime_data.lock.set_keycode(slot, pin)
    except HomeAssistantError as err:
        # A Clear the lock answered with success leaves the slot empty, so the
        # record is dropped whatever failed after it.
        if slot_cleared or not _keycode_slot_unchanged(
            err.__cause__, set_steps_follow_clear=set_keycode_clears
        ):
            await pins.async_remove(slot)
        raise
    except asyncio.CancelledError:
        # Programming may have started, so the slot's record might be wrong.
        await pins.async_remove(slot)
        raise
    stored = StoredPin(
        pin=pin, name=data.get(YaleXSBLEKeypadServiceArgument.NAME) or None
    )
    await pins.async_set(slot, stored)
    if entry.runtime_data.schedule_frame and parameters.supports_schedule_per_user:
        await _async_send_schedule_frame(entry, slot)
    _async_record_programming(entry, context, EVENT_PIN_SET, slot, stored.name, pin)


async def _async_clear_credential(
    hass: HomeAssistant,
    entry: YaleXSBLEKeypadConfigEntry,
    data: Mapping[str, Any],
    context: Context,
) -> None:
    """Clear a keypad PIN on the entry's lock."""
    parameters = lock_pin_parameters(hass, entry.runtime_data.address)
    _check_keypad(parameters)
    slot: int = data[YaleXSBLEKeypadServiceArgument.CREDENTIAL_INDEX]
    _check_slot(slot, parameters)
    _check_not_master_code_slot(slot, parameters)
    pins = entry.runtime_data.pins
    stored = pins.get(slot)
    known_pin = stored.pin if stored else _cloud_pin_at(slot, parameters.cloud_pins)
    try:
        with _translate_keycode_errors():
            if entry.runtime_data.write_sequence is WriteSequence.LIBRARY:
                await entry.runtime_data.lock.clear_keycode(slot)
            else:
                await entry.runtime_data.lock.clear_keycode(slot, known_pin)
    except HomeAssistantError as err:
        if not _keycode_slot_unchanged(err.__cause__):
            await pins.async_remove(slot)
        raise
    except asyncio.CancelledError:
        # The PIN may already be gone, so the slot's record might be wrong.
        await pins.async_remove(slot)
        raise
    await pins.async_remove(slot)
    _async_record_programming(
        entry,
        context,
        EVENT_PIN_CLEARED,
        slot,
        stored.name if stored else None,
        known_pin,
    )


async def _async_credential_status(
    hass: HomeAssistant, entry: YaleXSBLEKeypadConfigEntry, data: Mapping[str, Any]
) -> dict[str, bool | str | None]:
    """Read a keypad PIN slot from the entry's lock."""
    parameters = lock_pin_parameters(hass, entry.runtime_data.address)
    _check_keypad(parameters)
    slot: int = data[YaleXSBLEKeypadServiceArgument.CREDENTIAL_INDEX]
    _check_slot(slot, parameters)
    if entry_options(entry)[CONF_STATUS_RESULT]:
        return await _async_slot_result(entry, slot)
    with _translate_keycode_errors():
        exists = await entry.runtime_data.lock.get_keycode(slot) is not None
    stored = entry.runtime_data.pins.get(slot) if exists else None
    return {
        "credential_exists": exists,
        "name": stored.name if stored else None,
    }


async def _async_slot_result(
    entry: YaleXSBLEKeypadConfigEntry, slot: int
) -> dict[str, bool | str | None]:
    """Read a keypad PIN slot and return its result and the PIN the lock returned.

    A refusal, a malformed PIN field, or no answer is a result, not an error.
    """
    exists: bool | None = None
    pin: str | None = None
    with _translate_keycode_errors():
        try:
            pin = await entry.runtime_data.lock.get_keycode(slot)
        except KeycodeError as err:
            result = (
                err.error.name
                if isinstance(err.error, OperationError)
                else f"0x{err.error:02X}"
            )
        except ValueError:
            result = "malformed"
        except TimeoutError:
            result = "timeout"
        else:
            exists = pin is not None
            result = "pin" if exists else "empty"
    _LOGGER.debug("Status read of slot %s: %s", slot, result)
    stored = entry.runtime_data.pins.get(slot) if exists else None
    return {
        "credential_exists": exists,
        "name": stored.name if stored else None,
        "result": result,
        "pin": pin,
    }


async def async_set_lock_credential(call: ServiceCall) -> None:
    """Set a keypad PIN in a slot of each targeted lock."""
    hass = call.hass
    for entry_id in _async_target_entries(hass, call):
        await _async_set_credential(
            hass,
            hass.config_entries.async_get_known_entry(entry_id),
            call.data,
            call.context,
        )


async def async_clear_lock_credential(call: ServiceCall) -> None:
    """Clear a keypad PIN slot of each targeted lock."""
    hass = call.hass
    for entry_id in _async_target_entries(hass, call):
        await _async_clear_credential(
            hass,
            hass.config_entries.async_get_known_entry(entry_id),
            call.data,
            call.context,
        )


async def async_get_lock_credential_status(call: ServiceCall) -> ServiceResponse:
    """Return the status of a keypad PIN slot of each targeted lock."""
    hass = call.hass
    response: dict[str, Any] = {}
    for entry_id, entity_ids in _async_target_entries(hass, call).items():
        status = await _async_credential_status(
            hass, hass.config_entries.async_get_known_entry(entry_id), call.data
        )
        response.update(dict.fromkeys(entity_ids, status))
    return response


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the keypad PIN actions."""
    service.async_register_admin_service(
        hass,
        DOMAIN,
        YaleXSBLEKeypadService.SET_LOCK_CREDENTIAL,
        async_set_lock_credential,
        cv.make_entity_service_schema(
            {
                _CREDENTIAL_TYPE: probatio.In([CREDENTIAL_TYPE_PIN]),
                probatio.Required(
                    YaleXSBLEKeypadServiceArgument.CREDENTIAL_DATA
                ): cv.string,
                _CREDENTIAL_INDEX: _slot(),
                probatio.Optional(YaleXSBLEKeypadServiceArgument.NAME): cv.string,
            }
        ),
    )

    service.async_register_admin_service(
        hass,
        DOMAIN,
        YaleXSBLEKeypadService.CLEAR_LOCK_CREDENTIAL,
        async_clear_lock_credential,
        cv.make_entity_service_schema(
            {
                _CREDENTIAL_TYPE: probatio.In([CREDENTIAL_TYPE_PIN]),
                _CREDENTIAL_INDEX: _slot(),
            }
        ),
    )

    service.async_register_admin_service(
        hass,
        DOMAIN,
        YaleXSBLEKeypadService.GET_LOCK_CREDENTIAL_STATUS,
        async_get_lock_credential_status,
        cv.make_entity_service_schema(
            {
                _CREDENTIAL_TYPE: probatio.In([CREDENTIAL_TYPE_PIN]),
                _CREDENTIAL_INDEX: _slot(),
            }
        ),
        SupportsResponse.ONLY,
    )
