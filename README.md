# Yale Access Bluetooth Keypad

A proof of concept, for testers, of a parallel integration to `yalexs_ble`, Home Assistant's
[Yale Access Bluetooth](https://www.home-assistant.io/integrations/yalexs_ble/) integration. It adds three actions
that set, clear, and read the keypad PINs of a Yale lock that Yale Access Bluetooth has loaded, and it keeps each PIN
it sets, with the slot's name when the call gives one. The actions run over Yale Access Bluetooth's connection to the
lock. For each lock, the integration adds one event entity that records each PIN set and clear, on a device of its own
linked to the lock's device, and it changes nothing in Yale Access Bluetooth itself. It reads nothing from the lock's
activity log and sets no `changed_by`.

The actions are the PIN actions of [home-assistant/core#185596](https://github.com/home-assistant/core/pull/185596),
with its action names, fields, and admin rule, in an integration of their own. The actions check a slot and a PIN
against the lock's cloud record, as the Yale Home integration holds it, and a set reads the slot from the lock first.
The entry has three options, **Status answer**, **Write sequence**, and **Per-user schedule frame**, under
[The options](#the-options).

## What it adds

Three actions, each for admin users only, and the [PIN programming event](#pin-programming-event) for each lock. Each
action targets a Yale Access Bluetooth lock entity, or a device or area that holds one, and ignores any other entity. A
call runs once for each targeted lock, however many of the lock's entities it reaches. It runs the locks one after
another, and the first failure ends the call.

The lock's cloud record gives the rules the actions check:

| Rule | From the record | Without the record or its capabilities |
|---|---|---|
| The slot range | `pinSlotMin` to `pinSlotMax`; 1 to 250 when either is missing | 1 to 250 |
| The PIN length | `pinLengthMin` to `pinLengthMax` digits, or else `pinLength` digits, or else 5 digits | 4 to 8 digits |
| The keypad | every action is refused with `no_keypad` when the record has no `keypad` block and its capabilities do not set `integratedKeypad` | every action is offered |
| The master code's slot | `masterPinSlot` when it is above 0, otherwise none | 65518 (`0xFFEE`) |

The action form takes a slot from 0 to 65535, and each action refuses a slot outside the lock's range before anything
is sent to the lock, the master code's slot included when it is outside the range. What each rule needs is under
[Requirements](#requirements).

With [Yale Access Bluetooth Activity](https://github.com/michaelp1742/yalexs_ble_activity) installed, its events for a
slot whose PIN this integration keeps hold the name stored with that PIN, and no name when the set gave none.

### Set lock credential

`yalexs_ble_keypad.set_lock_credential` writes a PIN to a slot.

| Field | Value |
|---|---|
| `credential_type` | `pin`, the only type |
| `credential_data` | the PIN, in digits |
| `credential_index` | the slot |
| `name` | optional: a name for the slot, stored with the PIN. Each set replaces the slot's name, so a set that leaves `name` out or empty stores no name, even when the slot had one. |

Before anything is sent to the lock, the action refuses:

- a slot outside the range, and the master code's slot;
- a PIN that is not all digits or not of the allowed length;
- a PIN equal to one that this integration keeps at another slot of the lock, or to one that the lock's cloud record
  holds at any slot (`pin_in_use`);
- a slot that any entry of the `pins` block of the lock's cloud record holds, whatever the entry's state
  (`slot_in_use`).

The action then reads the slot from the lock with yalexs-ble's `get_keycode`. At a slot for which this integration keeps
no PIN, it refuses the set with `slot_not_empty` when the lock answers that the slot holds a PIN. This finds a PIN the
record does not show, such as one added in the Yale Home app since Yale Home last fetched the record. At a slot for
which this integration keeps a PIN, the set goes on when the slot is empty, holds that PIN, or holds the PIN being set,
so a set replaces that PIN in place, and a set retried after one that stopped partway is not refused for its own PIN.
When the slot holds any other PIN, the action refuses the set with `slot_holds_other_pin` and drops the slot's record,
since the slot no longer holds the PIN this integration wrote. A read that fails fails the set, nothing is written, and
the slot's record stays as it was.

The action then writes the PIN, valid at all times, with yalexs-ble's `set_keycode`. Whether it calls `clear_keycode`
before it, and the frames the calls send, follow the yalexs-ble and [**Write sequence**](#the-options):

| yalexs-ble | **Write sequence** | Calls | Frames |
|---|---|---|---|
| a `clear_keycode` with no `pin` parameter | **Library**, the only value the entry runs with | `set_keycode(slot, pin)` | a Clear with seven `0xFF`, then Set, Access, and Commit |
| a `clear_keycode` with a `pin` parameter | **Library** | `clear_keycode(slot)`, then `set_keycode(slot, pin)` | a Clear with seven `0xFF`, then Set, Access, and Commit |
| a `clear_keycode` with a `pin` parameter | **Apps** | `clear_keycode(slot, pin)`, then `set_keycode(slot, pin)` | a Clear with the PIN being set, then Set, Access, and Commit |
| a `clear_keycode` with a `pin` parameter | **No Clear** | `set_keycode(slot, pin)` | Set, Access, and Commit |

Under **Library** a Clear that the lock refuses fails the set with `keycode_error`, and no Set is sent. Under **Apps**
the integration logs every refusal of the Clear at debug and the set goes on to `set_keycode`; any other failure of
the Clear fails the set.

When the lock answers the Commit with success, the integration keeps the PIN with the name the call gave, or with no
name when it gave none. With [**Per-user schedule frame**](#the-options) on and `supportsSchedulePerUser` true in the
lock's cloud record, the action then calls yalexs-ble's `set_keycode_schedule(slot)`, which sends the per-user
schedule frame, an always-valid Access frame that names the slot. A set succeeds when the lock answers its Commit with
success and, when the set sends the schedule frame, answers that frame.

When the Clear or `set_keycode` fails, what happens to the slot's record depends on the yalexs-ble and on whether a
Clear succeeded in that set:

- On a yalexs-ble whose `clear_keycode` has no `pin` parameter, the integration keeps the slot's record when the write
  fails with `lock_not_running`, or because the lock refused the Clear that starts the set, and drops it on any other
  failure of the write.
- On a yalexs-ble whose `clear_keycode` has a `pin` parameter, when the Clear fails the set, the integration keeps the
  record for a refusal (under **Library**) and for `lock_not_running`, and drops it on any other failure. After a Clear
  that succeeded, the integration takes the slot as empty, and every failure of `set_keycode` drops the record,
  `lock_not_running` included. With no Clear that succeeded, under **No Clear** or under **Apps** with a refused Clear,
  the integration keeps the record when the lock refuses a step of `set_keycode` or the write fails with
  `lock_not_running`, and drops it on any other failure.
- When the call is cancelled while the Clear or `set_keycode` runs, the integration drops the record.

When the schedule frame fails, the set fails and the slot's record keeps the new PIN, since the lock committed it. A
schedule frame that the lock does not answer fails the set with `schedule_frame_unanswered`, and any other failure of
it raises the key that failure raises in the other calls, such as `lock_not_running` or `communication_error`. A call
cancelled while the schedule frame runs keeps the record with the new PIN too.

### Clear lock credential

`yalexs_ble_keypad.clear_lock_credential` empties a slot, whether or not this integration set it.

| Field | Value |
|---|---|
| `credential_type` | `pin` |
| `credential_index` | the slot |

The action refuses a slot outside the range and the master code's slot before anything is sent, and then sends the
Clear with yalexs-ble's `clear_keycode`, with no read of the slot first. Under **Write sequence** at **Library** the
Clear's key is seven `0xFF`, whatever the slot holds, a PIN added in the Yale Home app included. Under **Apps** and
**No Clear** its key is the slot's PIN: the one this integration keeps for the slot, else the one that the `pins`
block of the lock's cloud record holds at the slot, else seven `0xFF` when it knows neither. When the lock answers the
Clear with success, the clear succeeds and the integration drops the slot's record. When the clear fails with
`lock_not_running`, or because the lock refused it, the integration keeps the record. On any other failure, and when
the call is cancelled, it drops the record.

### Get lock credential status

`yalexs_ble_keypad.get_lock_credential_status` reads a slot from the lock with yalexs-ble's `get_keycode` and returns a
response. It takes `credential_type` and `credential_index`, as the clear does, and refuses a slot outside the range
before anything is sent.

```yaml
action: yalexs_ble_keypad.get_lock_credential_status
target:
  entity_id: lock.front_door
data:
  credential_type: pin
  credential_index: 12
response_variable: slot
```

The response holds one answer for each targeted entity of the lock:

```yaml
lock.front_door:
  credential_exists: true
  name: Cleaner
  result: pin
  pin: "482916"
```

| Key | Value |
|---|---|
| `credential_exists` | `true` when the lock answers that the slot holds a PIN, `false` when the slot is empty, and `null` when **Status answer** is on and `result` is neither `pin` nor `empty` |
| `name` | the name this integration keeps for the slot when the slot holds a PIN, otherwise `null` |
| `result` | with **Status answer** on: the result of the read, as in the table under [The options](#the-options) |
| `pin` | with **Status answer** on: the PIN the lock returned for the slot, or `null` when the slot is empty or the read failed |

With **Status answer** off, the response has no `result` and no `pin`, and never holds the PIN. `credential_exists`
is `true` or `false`, and a read that fails raises its error.

### Errors

An action that fails raises an error with one of these keys. The action refuses these before anything is sent to the
lock:

| Key | When |
|---|---|
| `no_lock_targeted` | the call targets no Yale Access Bluetooth lock |
| `lock_not_configured` | a targeted lock has no loaded Yale Access Bluetooth Keypad entry |
| `invalid_slot` | the slot is outside the range |
| `master_code_slot` | a set or clear is at the master code's slot |
| `invalid_pin`, `invalid_pin_length` | the PIN is not all digits, or not of the allowed length |
| `pin_in_use` | this integration keeps the PIN at another slot, or the lock's cloud record holds it |
| `no_keypad` | the lock's cloud record shows no keypad |
| `slot_in_use` | the lock's cloud record has a PIN at the slot |

These come from the lock or the connection:

| Key | When |
|---|---|
| `slot_not_empty` | the read before a set found a PIN at a slot where this integration keeps none; nothing is written |
| `slot_holds_other_pin` | the read before a set found a PIN other than the one this integration keeps at the slot, and other than the PIN being set; nothing is written, and the slot's record is dropped |
| `pin_already_in_use`, `pin_already_in_use_slot_unchanged` | the lock answered `KEYCODE_EXISTING_KEY` (`0x06`) to the Set, Access, or Commit step of a set |
| `keycode_no_space`, `keycode_no_space_slot_unchanged` | the lock answered `KEYCODE_NOSPACE` (`0x07`) to the Set, Access, or Commit step of a set |
| `keycode_timeout`, `keycode_timeout_slot_unchanged` | the lock answered `KEYCODE_TIMEOUT` (`0x08`) to the Set, Access, or Commit step of a set |
| `keycode_slot_in_use`, `keycode_slot_in_use_slot_unchanged` | the lock answered `KEYCODE_SLOT_IN_USE` (`0x45`) to the Set, Access, or Commit step of a set |
| `keycode_error` | the lock refused, with any answer, the read before a set, the Clear that starts a set under **Library**, a clear, or a status read with **Status answer** off, or refused the Set, Access, or Commit step of a set with an answer not listed above |
| `schedule_frame_unanswered` | the lock committed the PIN and did not answer the per-user schedule frame that follows; the slot's record keeps the new PIN |
| `communication_error` | the lock did not answer a command other than the schedule frame, the connection failed, or Yale Access Bluetooth's connection to the lock stopped during a command |
| `invalid_response` | the lock's answer to a read of a slot held no valid PIN |
| `lock_not_running` | Yale Access Bluetooth's connection to the lock was not running when the integration was to send a command, so that command was not sent |

Each of the four refusals of the Set, Access, or Commit step has two keys. The first key is raised after a Clear that
succeeded in that set, and its text says that the slot was cleared and is now empty. The key ending `_slot_unchanged`
is raised when no Clear succeeded in that set, under **No Clear** or under **Apps** with a refused Clear, and its text
says that the slot holds what it held.

`no_keypad` and `slot_in_use` come only with the lock's cloud record. `master_code_slot` comes only where the record's
`masterPinSlot` is inside the slot range in use. Without the record or its capabilities, the master code's slot, 65518,
is outside the range of 1 to 250, and `invalid_slot` refuses it first.

### PIN programming event

Each entry adds one event entity, such as `event.front_door_keypad_pin_programming`, named **Front Door Keypad PIN
programming**, enabled by default. After a set or clear that succeeded, the action writes the entity's state once,
under the action call's context. The set or clear then appears under the user who called the action, after the action
call itself, in the **Activity** panel and in the **Activity** card of the lock's device page and of the **Front Door
Keypad** device page. The entity's state is the time of the last set or clear, and its `event_type` is one of two
event types, for an `event.received` trigger or a state trigger:

| `event_type` | Shown as | When |
|---|---|---|
| `pin_set` | PIN set | a set that succeeded |
| `pin_cleared` | PIN cleared | a clear that succeeded |

Its attributes:

| Attribute | Value |
|---|---|
| `slot` | the slot |
| `name` | for a set, the name the slot now has; for a clear, the name this integration kept for the slot; otherwise `null` |
| `pin` | for a set, the PIN written; for a clear, the PIN this integration kept at the slot, else the PIN that the lock's cloud record holds at the slot, else `null` |

A set or clear that fails or is stopped, a set whose schedule frame failed included, and a status read, write no
state. With the entity disabled, the actions run as they do with it enabled, and write nothing to it.

Each set and clear that succeeded also logs one line at info, whether or not the entity is enabled, such as
`Front Door: PIN set at slot 12, named Cleaner, PIN 1234`. The line holds the slot's name when there is one, and the
PIN in plain text when one is known, the same PIN as the entity's `pin`. Home Assistant logs it when the
`custom_components.yalexs_ble_keypad` logger is at info or debug, such as with **Enable debug logging** on the
integration's page. A set whose schedule frame failed logs no such line.

## Requirements

- Home Assistant 2026.10.0 or later.
- The Yale Access Bluetooth integration, set up for the lock.
- A yalexs-ble with `NotRunningError` and `ResultUnknownError`, the typed errors of
  [Yale-Libs/yalexs-ble#449](https://github.com/Yale-Libs/yalexs-ble/pull/449), and with the keycode changes that set
  `KeycodeError.command` to the `Commands` member of the refused frame and export `Commands` from `yalexs_ble`. No
  yalexs-ble release has either. This integration imports `Commands`, `KeycodeError`, `NotRunningError`, and
  `OperationError` from `yalexs_ble` and calls the lock's `get_keycode`, `set_keycode`, and `clear_keycode`. The
  yalexs-ble that Home Assistant 2026.10 installs, 4.0.1, has none of these four, and the one that Home Assistant
  2026.11 installs, 4.1.2, has only `KeycodeError` of them. With either, or with any other yalexs-ble that has no
  `Commands` or no `NotRunningError` in `yalexs_ble`, Home Assistant cannot load this integration and logs an
  `ImportError`.
- That yalexs-ble requires cryptography 50.0.2 or later. Home Assistant 2026.11 pins cryptography 50.0.2.
  Home Assistant 2026.10 pins cryptography 50.0.1, so on 2026.10 no cryptography version meets both.
- For **Write sequence** at **Apps** or **No Clear**, a yalexs-ble whose `clear_keycode` has a `pin` parameter, and for
  **Per-user schedule frame**, a yalexs-ble whose `PushLock` has `set_keycode_schedule`. The yalexs-ble with the
  keycode changes above has both, and its `set_keycode` sends no Clear. The integration takes a `clear_keycode` with a
  `pin` parameter to mean a `set_keycode` that sends no Clear, and under **Library** then calls `clear_keycode(slot)`
  before `set_keycode`, so the lock receives the same frames under **Library** whether or not `clear_keycode` has a
  `pin` parameter. At each setup the integration reads whether the lock's `PushLock` has each of the two. When an
  option's value needs one that it lacks, the integration logs a warning, such as
  `Front Door: The write_sequence option apps needs a PushLock.clear_keycode with a pin parameter, which this yalexs-ble does not have; the entry runs with the value library`,
  and the entry runs with **Write sequence** at **Library**, or with **Per-user schedule frame** off. The schedule
  frame also needs `supportsSchedulePerUser` true in the lock's cloud record, which needs the two items below; without
  it a set sends no schedule frame, and nothing says so.
- For every check that reads the lock's cloud record, the Yale Home integration, set up for the account that holds the
  lock. These are the four rules of [What it adds](#what-it-adds), the check of a PIN against the record's PINs, and
  the check of a set's slot against the record's `pins` block. The record also gives the clear action's Clear its PIN
  under **Apps** and **No Clear** at a slot whose PIN this integration does not keep, and the set its
  `supportsSchedulePerUser`. This integration finds the record in Yale Home's loaded entry by the lock's Bluetooth
  address, and makes no cloud request of its own. Yale Home fetches the record when it sets up and then every 24 hours,
  so a PIN added in the Yale Home app since the last fetch is not in it. A record that only the August integration
  holds is not read. Without a record, the two checks against the record's PINs refuse nothing, the four rules take
  their values without the record, the clear action's Clear has seven `0xFF` at a slot whose PIN this integration does
  not keep, and a set sends no schedule frame.
- For the four rules and for `supportsSchedulePerUser`, a yalexs whose `LockDetail` has a `capabilities` property,
  with the lock's capabilities fetched. The yalexs that Home Assistant 2026.10 and 2026.11 install, 9.2.13, has no
  such property. Without it, the four rules take their values without the record, a set sends no schedule frame, and
  nothing says so. The two checks against the record's PINs, and the PIN of the clear action's Clear, need only the
  record.
- At each start, Home Assistant installs the yalexs-ble and yalexs versions that Yale Access Bluetooth and Yale Home
  pin, in place of any other. Other versions stay installed when Home Assistant runs with
  `--skip-pip-packages yalexs-ble,yalexs`, or with `--skip-pip`, which skips the requirements of every integration.

## Installation

With [HACS](https://hacs.xyz/):

1. In HACS, open the menu at the top right and pick **Custom repositories**.
2. Add `https://github.com/Michaelp1742/yalexs_ble_keypad` with the type **Integration**.
3. Find **Yale Access Bluetooth Keypad** in HACS, download it, and restart Home Assistant.

Without HACS, copy `custom_components/yalexs_ble_keypad` into the `custom_components` folder of your Home Assistant
configuration, then restart Home Assistant.

## Setup

1. In **Settings** > **Devices & services**, add **Yale Access Bluetooth Keypad**.
2. Pick the lock. The list shows each lock that Yale Access Bluetooth has loaded and that has no Yale Access Bluetooth
   Keypad entry yet.

The entry takes the title of the lock's Yale Access Bluetooth entry and starts with **Status answer** on, **Write
sequence** at **Library**, and **Per-user schedule frame** off. It adds a device named after the lock, such as **Front
Door Keypad**, which the lock's device lists under **Linked devices**, with one entity, the [PIN programming
event](#pin-programming-event). When Yale Access Bluetooth reloads or unloads the lock's entry, this entry reloads,
and it sets up again once Yale Access Bluetooth has loaded the lock. Removing the entry deletes the PINs and names it
keeps, its device, and its entity; the PINs stay on the lock.

## The options

The options are in the entry's options, and a change reloads the entry. An entry that holds no value for an option
runs with the option's default.

| Option | Values | Default |
|---|---|---|
| **Status answer** | on, off | on |
| **Write sequence** | **Library**, **Apps**, **No Clear**, stored as `library`, `apps`, and `no_clear` | **Library** |
| **Per-user schedule frame** | on, off | off |

**Status answer.** With it on, the status action adds `result` and `pin` to its answer. `pin` is the PIN the lock
returned, or `null` when `result` is not `pin`. `result` is one of these, and none of them raises an error:

| `result` | The lock's answer |
|---|---|
| `pin` | the slot holds a PIN |
| `empty` | the slot is empty |
| the refusal's name, such as `NACK`, or its value in hex | the lock refused the read |
| `malformed` | the answer held no valid PIN |
| `timeout` | no answer |

`credential_exists` is `null` unless `result` is `pin` or `empty`. A connection that is not running or fails still
raises an error. Off, the status action answers as #185596's does: `credential_exists` and `name`, never the PIN, and
a read that fails raises its error.

**Write sequence.** The frames the set action sends after its checks and its read of the slot, and the key of the
clear action's Clear:

| Value | The set action sends | The clear action's Clear has |
|---|---|---|
| **Library** | a Clear with seven `0xFF`, then Set, Access, and Commit | seven `0xFF` |
| **Apps** | a Clear with the PIN being set, then Set, Access, and Commit, a sequence based on a static analysis of the vendor's apps; the set goes on when the lock refuses the Clear | the slot's PIN, else seven `0xFF` |
| **No Clear** | Set, Access, and Commit | the slot's PIN, else seven `0xFF` |

The slot's PIN is the one this integration keeps for the slot, else the one that the `pins` block of the lock's cloud
record holds at the slot. **Apps** and **No Clear** need a yalexs-ble whose `clear_keycode` has a `pin` parameter;
with any other, the entry runs as **Library** and logs a warning at setup ([Requirements](#requirements)). The calls,
and the slot's record after a failed set, are under [Set lock credential](#set-lock-credential).

**Per-user schedule frame.** With it on, after the lock answers the set's Commit with success and this integration has
stored the PIN, the set action sends the per-user schedule frame, an always-valid Access frame that names the slot,
when the lock's cloud record has `supportsSchedulePerUser` true. When that frame fails, the set fails and the PIN stays
stored. The option needs a yalexs-ble whose `PushLock` has `set_keycode_schedule`; with any other, the entry runs with
the option off and logs a warning at setup ([Requirements](#requirements)).

An entry made by an earlier version holds no value for **Write sequence** or **Per-user schedule frame**, and runs with
**Library** and off until its options are saved.

An entry made by version 0.1.0 keeps the value of **Status answer** it stored, which 0.1.0 set off for a new entry.
Of the other five options of 0.1.0, four are now the integration's behavior and **Slots 1 to 65535** is gone, since no
action goes past the slot range. The values such an entry stored for the five are not read.

## Where the PIN is kept

- This integration keeps each PIN it sets, with the slot's name, in plain text in
  `.storage/yalexs_ble_keypad.<entry id>.pins` in the Home Assistant configuration folder, and so in Home Assistant's
  backups. Removing the entry deletes the file.
- Home Assistant records each action call, with its data, as a `call_service` event in the recorder's database. The
  PIN of each set is therefore in the database in plain text until the recorder purges the event, after 10 days by
  default (`purge_keep_days`), and in each backup that includes the database. A recorder `exclude` of the event type
  `call_service` keeps every action call out of the database.
- The PIN programming event holds the PIN of each set, and of each clear whose PIN this integration kept or the lock's
  cloud record holds, in its `pin` attribute, in plain text. The recorder keeps each of the entity's states with its
  attributes in its database, so the PIN is in the entity's history until the recorder purges the state, and in each
  backup that includes the database. A recorder `exclude` of the entity keeps its states out of the database. Home
  Assistant also keeps the entity's last state, with its attributes, in `.storage/core.restore_state`, so the last PIN
  is in that file and in each backup.
- The info line of each set and clear holds the same PIN in plain text, in the Home Assistant log when the integration's
  logger is at info or debug.
- With **Status answer** on, the status action's response holds the PIN of the slot it reads, so the PIN is in any
  automation or script variable that holds the response, and in a trace that records it.
- With the `yalexs_ble` logger at debug, yalexs-ble logs each frame it receives from the lock, decrypted, in
  hexadecimal, and the lock's answers to a set and to a status read hold the PIN.

## Icon

The integration's icon is drawn from the lock-smart icon (`mdi-lock-smart`) of Material Design Icons by
[Pictogrammers](https://pictogrammers.com/), which is under the Apache License 2.0.

## Development

```sh
uv venv --python 3.14
uv pip install -r requirements_test.txt
.venv/bin/python -m pytest
.venv/bin/pre-commit run --all-files
```

`requirements_test.txt` installs yalexs-ble and yalexs from local clones at fixed commits, so it resolves only on a
machine that has those clones.
