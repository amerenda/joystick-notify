# joystick-notify core contract v1

Locked with the core (`core.lock`, CODEOWNERS). Design agreed by Alex 2026-12-31 (WO-0604).
`tests/test_core_contract.py` compares this file with `sequencer.py`.

## Layers

| Layer | Content | Rule |
|---|---|---|
| Core (locked) | Each file in `src/joystick_notify/core/`: `state_machine`, `sequencer`, `debounce`, `activity_gate`, `supervisor`, `health`, `boot_time`, `event_log`, `atomic_json` | Imports only the standard library and the core |
| Actions (open) | `src/joystick_notify/actions/`. `session_actions.py` holds one class for each action | Import the core. No action calls a different action |
| Shell (open) | `daemon.py`, config, devices, wizard, tray, packaging, systemd, udev, sunshine scripts, tools | Gives the actions and the probes to the core |

## Rules

- The core owns the mode logic (desk, couch, couch idle), the step order and the failure policy.
- The core holds no device name, no command and no config file. The shell gives the core its timing values.
- An action names one phase. It holds its own session state. It reads its own config.
- An action reads no fact from a different action. Steps whose order depends on a device fact are one action. Example: `screen` holds CEC and the display, because their order depends on "the TV is on".
- Actions of the same phase must not depend on the order between them.
- A fix in one action changes only that action.
- A new order rule between two phases is a core change.

## Phases

- Entry order: `prepare`, `screen`, `sound`, `controls`, `app`
- Stop order: `app`, `controls`, `sound`, `screen`, `prepare`
- Exit order: `app`, `controls`, `screen`, `sound`, `prepare`

| Phase | Purpose | Actions today |
|---|---|---|
| `prepare` | The desktop session is ready for couch mode | `screen lock`, `notifications` |
| `screen` | The picture is on the couch screen | `screen` (CEC, display, layout guard, CEC follower) |
| `sound` | The sound is on the couch output | `sound` |
| `controls` | The controller shortcuts work | `controls` (manual exit watcher) |
| `app` | The app runs | `launch` |

## Sequences

Entry (desk to couch):
1. User hooks `prestart`.
2. `enter` of each action, in the entry order, phases `prepare` to `controls`.
3. The mode becomes couch.
4. `enter` of each action of phase `app`.
5. User hooks `poststart`.

Exit (couch to desk):
1. User hooks `preexit`.
2. `stop_watchers` of each action, in the stop order.
3. `exit` of each action, in the exit order.
4. `exit_late` of each action, in the exit order.
5. The mode becomes desk. User hooks `postexit`.

Idle (couch, the owner is absent, the app runs): `idle_enter` in the entry order. On the reconnect: `idle_exit` in the reverse of the entry order, then `reconnect` in the entry order.

The exit order is not the reverse of the entry order: the display changes before the sound, and the slow steps (`exit_late`: TV standby) come last.

## Failure policy

- Entry, phases `prepare` to `controls`: an error in a `required` action stops the entry and starts the full exit. An error in an action that is not `required` is reported to Health, and the entry continues.
- Entry, phase `app`: an error is reported and never undoes the entry. An action of phase `app` cannot be `required`.
- Exit: each step runs, also after an error in an earlier step. After an error the mode is desk and the exit is "incomplete": the Desk command repeats it.
- Idle and reconnect: an error stops the sequence and is reported.

## Action interface

Base class: `core.sequencer.Action`. Fields: `name` (unique), `phase`, `required` (default true).

| Call | When |
|---|---|
| `enter(device_id)` | Entry |
| `stop_watchers()` | Exit, first: stop watchers and background tasks |
| `exit()` | Exit: put the desk state back |
| `exit_late()` | Exit, last: slow, best-effort steps |
| `idle_enter()` | The session goes idle |
| `idle_exit()` | The owner is back in an idle session |
| `reconnect(device_id)` | The owner connects again in couch mode |

- `stop_watchers`, `exit` and `exit_late` are safe with no `enter` before them and when they run two times. A fresh boot and a daemon restart run the exit with no entry.
- An action raises `core.state_machine.ActivationError(component, reason)` to name the Health component of an error.

## Probes

`core.sequencer.Probes`. The shell gives them.

| Probe | Result |
|---|---|
| `app_alive()` | The app runs. No app configured: true |
| `has_app()` | An app is configured |
| `owner_present(device_id)` | The controller is connected and live |
| `live_mode()` | `Mode.DESK`, `Mode.COUCH`, `MIXED_LAYOUT`, or None when not readable |
| `fix_mixed_layout()` | Switch only the displays to the desk layout |
| `user_hooks(point)` | Run the user commands of `prestart`, `poststart`, `preexit` or `postexit` |

## Changes

| Change | Where | Core change |
|---|---|---|
| A fix or a new step in one action | That action | No |
| A new action in a phase that exists | `session_actions.py` | No |
| New hardware, a new launcher, a new config field | Actions and shell | No |
| A new phase, a new order between phases, a new call, a new failure rule, a new mode | Core | Yes |

A core change needs a work order with the line "Core change: yes". It changes this file and `core.lock` (`python3 tools/core_lock.py --write`) in the same PR. `tests/test_step_order.py` holds the full step order of the real actions: a core change that changes the order changes that test.
