import asyncio
import tempfile
from pathlib import Path

import pytest

from joystick_notify.core.debounce import DeviceEvent, StableKind
from joystick_notify.core.health import Health, Status
from joystick_notify.core.state_machine import MIXED_LAYOUT, ActionHooks, ActivationError, Mode, StateMachine


def make_health(tmp_path):
    return Health(path=Path(tmp_path) / "health.json")


def make_hooks(**overrides):
    calls = {"couch": 0, "desk": 0, "launch": 0, "desk_display": 0}

    async def activate_couch(device_id):
        calls["couch"] += 1

    async def activate_desk():
        calls["desk"] += 1

    async def launch():
        calls["launch"] += 1

    async def activate_desk_display():
        calls["desk_display"] += 1

    hooks = ActionHooks(
        activate_couch=overrides.get("activate_couch", activate_couch),
        activate_desk=overrides.get("activate_desk", activate_desk),
        launch=overrides.get("launch", launch),
        is_launch_process_alive=overrides.get("is_launch_process_alive"),
        is_owner_present=overrides.get("is_owner_present"),
        on_reconnect_while_couch=overrides.get("on_reconnect_while_couch"),
        has_launch_target=overrides.get("has_launch_target"),
        enter_couch_idle=overrides.get("enter_couch_idle"),
        exit_couch_idle=overrides.get("exit_couch_idle"),
        detect_live_mode=overrides.get("detect_live_mode"),
        activate_desk_display=overrides.get("activate_desk_display", activate_desk_display),
    )
    return hooks, calls


@pytest.mark.asyncio
async def test_connect_transitions_to_couch_and_launches(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert sm.mode == Mode.COUCH
    assert sm.owner == "dev1"
    assert calls["couch"] == 1
    assert calls["launch"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_second_controller_connect_does_not_change_owner(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev2", kind=StableKind.CONNECTED))

    assert sm.owner == "dev1"
    assert calls["couch"] == 1  # only activated once, not re-triggered by dev2
    await sm.aclose()


@pytest.mark.asyncio
async def test_disconnect_after_grace_tears_down(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.03, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    assert sm.mode == Mode.COUCH  # not immediate

    await asyncio.sleep(0.08)
    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconnect_within_grace_cancels_teardown(tmp_path):
    """Direct regression test for v1's Pattern A/C: a controller that
    disconnect/reconnects within the grace window (receiver flapping) must
    never trigger a teardown — the pending grace timer has to be a real
    cancelable task, not a fire-and-forget sleep.
    """
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.02)
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.COUCH
    assert calls["desk"] == 0
    assert calls["couch"] == 1  # not re-activated on reconnect, only on the original desk->couch edge
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconnect_while_couch_fires_hook_without_reactivating_couch(tmp_path):
    """Direct regression test for the manual-exit-shortcut-doesn't-survive-
    reconnect gap: a reconnect while ALREADY in COUCH mode (e.g. a brief
    Bluetooth drop that lands on a renumbered evdev node) must fire
    on_reconnect_while_couch(device_id) exactly once, and must NOT
    re-run activate_couch() -- this isn't a fresh desk->couch activation.
    """
    health = make_health(tmp_path)
    reconnects = []

    async def on_reconnect_while_couch(device_id):
        reconnects.append(device_id)

    hooks, calls = make_hooks(on_reconnect_while_couch=on_reconnect_while_couch)
    sm = StateMachine(hooks, health, disconnect_grace_s=10, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    assert calls["couch"] == 1
    assert reconnects == []

    # Still connected (owner never disconnected) -- a second CONNECTED
    # event for the same device_id while already in COUCH is exactly the
    # reconnect-on-a-new-node shape.
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert sm.mode == Mode.COUCH
    assert calls["couch"] == 1  # not re-activated
    assert reconnects == ["dev1"]
    await sm.aclose()


@pytest.mark.asyncio
async def test_launch_process_exit_after_startup_grace_tears_down(tmp_path):
    health = make_health(tmp_path)
    alive_flag = {"alive": True}

    async def is_launch_process_alive():
        return alive_flag["alive"]

    hooks, calls = make_hooks(is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.02, poll_interval_s=0.01
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    assert sm.mode == Mode.COUCH

    alive_flag["alive"] = False
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_process_not_visible_during_startup_grace_is_not_treated_as_exit(tmp_path):
    """Direct port of the STEAM_STARTUP_GRACE fix: a cold process start
    takes time to become visible; checking is_launch_process_alive() during
    that window must not cause an immediate, incorrect teardown.
    """
    health = make_health(tmp_path)

    async def is_launch_process_alive():
        return False  # "not visible yet" the whole test

    hooks, calls = make_hooks(is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=10, launch_startup_grace_s=1.0, poll_interval_s=0.01
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.05)

    assert sm.mode == Mode.COUCH
    assert calls["desk"] == 0
    await sm.aclose()


@pytest.mark.asyncio
async def test_no_controller_timeout_enters_couch_idle_instead_of_tearing_down(tmp_path):
    # Behavior change: owner absent + game still running used to force a
    # full teardown to desk after no_controller_timeout_s. Now it goes
    # couch-idle (screensaver + TV standby) and STAYS in Mode.COUCH, so a
    # reconnect resumes instantly instead of redoing the whole desk->couch
    # activation.
    health = make_health(tmp_path)
    idle_calls = {"enter": 0, "exit": 0}

    async def is_launch_process_alive():
        return True

    async def is_owner_present(device_id):
        return False  # owner never comes back

    async def enter_couch_idle():
        idle_calls["enter"] += 1

    async def exit_couch_idle():
        idle_calls["exit"] += 1

    hooks, calls = make_hooks(
        is_launch_process_alive=is_launch_process_alive,
        is_owner_present=is_owner_present,
        enter_couch_idle=enter_couch_idle,
        exit_couch_idle=exit_couch_idle,
    )
    sm = StateMachine(
        hooks,
        health,
        disconnect_grace_s=10,
        launch_startup_grace_s=0.01,
        idle_after_s=0.03,
        poll_interval_s=0.01,
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.15)

    assert sm.mode == Mode.COUCH  # stayed in couch, not torn down
    assert calls["desk"] == 0
    assert idle_calls["enter"] == 1

    # Must not re-fire enter_couch_idle() on every subsequent poll tick.
    await asyncio.sleep(0.1)
    assert idle_calls["enter"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconnect_while_idle_wakes_up_and_resets_idle_state(tmp_path):
    health = make_health(tmp_path)
    idle_calls = {"enter": 0, "exit": 0}

    async def is_launch_process_alive():
        return True

    async def is_owner_present(device_id):
        return False

    async def enter_couch_idle():
        idle_calls["enter"] += 1

    async def exit_couch_idle():
        idle_calls["exit"] += 1

    hooks, calls = make_hooks(
        is_launch_process_alive=is_launch_process_alive,
        is_owner_present=is_owner_present,
        enter_couch_idle=enter_couch_idle,
        exit_couch_idle=exit_couch_idle,
    )
    sm = StateMachine(
        hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.01,
        idle_after_s=0.03, poll_interval_s=0.01,
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.08)
    assert idle_calls["enter"] == 1

    # Owner reconnects (same device_id, already in couch mode) -- must wake.
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert idle_calls["exit"] == 1
    assert sm.mode == Mode.COUCH
    await sm.aclose()


@pytest.mark.asyncio
async def test_game_exit_while_idle_still_tears_down_to_desk(tmp_path):
    # Going idle must not disable the process-exit teardown check --
    # if the game itself exits while idle, we still need to leave couch mode.
    health = make_health(tmp_path)
    alive_flag = {"alive": True}

    async def is_launch_process_alive():
        return alive_flag["alive"]

    async def is_owner_present(device_id):
        return False

    hooks, calls = make_hooks(
        is_launch_process_alive=is_launch_process_alive, is_owner_present=is_owner_present,
    )
    sm = StateMachine(
        hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.01,
        idle_after_s=0.03, poll_interval_s=0.01,
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.08)  # past the idle threshold

    alive_flag["alive"] = False
    await asyncio.sleep(0.05)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_disconnect_stays_in_couch_when_game_still_running(tmp_path):
    # The headline feature: a controller disconnect must not tear down
    # couch mode while a launched game is still alive -- it should wait
    # for a reconnect instead.
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return True

    hooks, calls = make_hooks(
        has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive,
    )
    sm = StateMachine(hooks, health, disconnect_grace_s=0.03, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.COUCH
    assert calls["desk"] == 0
    await sm.aclose()


@pytest.mark.asyncio
async def test_disconnect_tears_down_when_no_game_configured(tmp_path):
    # Without has_launch_target/is_launch_process_alive hooks (nothing
    # configured to launch, e.g. a pure display/audio-switching setup),
    # a disconnect must still tear down after the grace period exactly
    # like before this feature existed.
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.03, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_disconnect_tears_down_when_game_configured_but_not_running(tmp_path):
    # A launcher IS configured, but the game already exited -- disconnect
    # should still tear down (there's nothing left to wait for), not stay
    # in couch mode forever.
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return False

    hooks, calls = make_hooks(
        has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive,
    )
    sm = StateMachine(hooks, health, disconnect_grace_s=0.03, poll_interval_s=10)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_wait_for_game_on_disconnect_false_restores_old_unconditional_teardown(tmp_path):
    # wait_for_game_on_disconnect=False must restore the simple "any
    # disconnect tears down to desk" behavior regardless of game status --
    # for users who'd rather not leave a game running unattended.
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return True  # game IS running

    hooks, calls = make_hooks(
        has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive,
    )
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.03, poll_interval_s=0.01,
        wait_for_game_on_disconnect=False,
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.08)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_screensaver_enabled_false_never_enters_idle(tmp_path):
    # screensaver_enabled=False must never engage the idle hook, but must
    # not tear down either -- just wait, fully awake, for a reconnect.
    health = make_health(tmp_path)
    idle_calls = {"enter": 0}

    async def is_launch_process_alive():
        return True

    async def is_owner_present(device_id):
        return False

    async def enter_couch_idle():
        idle_calls["enter"] += 1

    hooks, calls = make_hooks(
        is_launch_process_alive=is_launch_process_alive,
        is_owner_present=is_owner_present,
        enter_couch_idle=enter_couch_idle,
    )
    sm = StateMachine(
        hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.01,
        idle_after_s=0.03, poll_interval_s=0.01, screensaver_enabled=False,
    )

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.15)

    assert sm.mode == Mode.COUCH
    assert calls["desk"] == 0
    assert idle_calls["enter"] == 0
    await sm.aclose()


# --- Stale-session recovery after a mid-session daemon restart ---
# Direct regression coverage for the 2026-08-22 incident: restarting the
# daemon while a game was already running (and the controller happened to
# still be connected, now correctly never auto-trusted per
# activity_gate.py's fix) left the daemon with mode=desk internally while
# the hardware was still actually set for couch, with no path back to a
# real desk sync through normal use.

@pytest.mark.asyncio
async def test_stale_session_detected_at_startup_arms_recovery_watch(tmp_path):
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return True  # game already running the moment we check

    hooks, calls = make_hooks(has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(hooks, health, poll_interval_s=0.01)

    await sm.check_for_stale_session_at_startup()

    assert "stale_session_recovery" in sm._tasks
    await sm.aclose()


@pytest.mark.asyncio
async def test_no_stale_session_when_nothing_configured_to_launch(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()  # no has_launch_target/is_launch_process_alive hooks
    sm = StateMachine(hooks, health, poll_interval_s=0.01)

    await sm.check_for_stale_session_at_startup()

    assert "stale_session_recovery" not in sm._tasks
    await sm.aclose()


@pytest.mark.asyncio
async def test_no_stale_session_when_game_not_actually_running(tmp_path):
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return False  # configured, but not currently running

    hooks, calls = make_hooks(has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(hooks, health, poll_interval_s=0.01)

    await sm.check_for_stale_session_at_startup()

    assert "stale_session_recovery" not in sm._tasks
    await sm.aclose()


@pytest.mark.asyncio
async def test_stale_session_watch_forces_desk_resync_when_game_exits(tmp_path):
    health = make_health(tmp_path)
    alive_flag = {"alive": True}

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return alive_flag["alive"]

    hooks, calls = make_hooks(has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(hooks, health, poll_interval_s=0.01)

    await sm.check_for_stale_session_at_startup()
    assert sm.mode == Mode.DESK  # never claimed to be in couch mode
    assert calls["desk"] == 0  # not yet resynced -- game is still "running"

    alive_flag["alive"] = False  # the game exits
    await asyncio.sleep(0.05)

    # activate_desk() actually ran this time, unlike the internal belief
    # alone -- this is the force=True path bypassing the same-mode no-op.
    assert calls["desk"] == 1
    assert sm.mode == Mode.DESK
    await sm.aclose()


@pytest.mark.asyncio
async def test_stale_session_watch_stands_down_on_real_reconnect(tmp_path):
    # If the controller does a genuine, witnessed power-cycle while the
    # recovery watch is still waiting, the resulting real couch activation
    # must win -- the stale-session watch should quietly stand down rather
    # than fight it or double-fire later.
    health = make_health(tmp_path)

    async def has_launch_target():
        return True

    async def is_launch_process_alive():
        return True

    hooks, calls = make_hooks(has_launch_target=has_launch_target, is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(hooks, health, disconnect_grace_s=10, poll_interval_s=0.01)

    await sm.check_for_stale_session_at_startup()
    assert "stale_session_recovery" in sm._tasks

    # A real, trusted connect arrives (as if ActivityGate witnessed a
    # disconnect+reconnect) -- state_machine has no notion of "owner" yet,
    # so this is a normal fresh desk->couch activation.
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert sm.mode == Mode.COUCH
    assert calls["couch"] == 1
    assert "stale_session_recovery" not in sm._tasks

    await asyncio.sleep(0.05)  # let any stray poll tick happen, if it could
    assert calls["desk"] == 0  # recovery watch never force-resynced
    await sm.aclose()


@pytest.mark.asyncio
async def test_activation_error_reports_health_failed_and_stays_desk(tmp_path):
    health = make_health(tmp_path)

    async def failing_activate_couch(device_id):
        raise ActivationError("display", "couch output not found")

    hooks, calls = make_hooks(activate_couch=failing_activate_couch)
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert sm.mode == Mode.DESK
    status = health.get("display")
    assert status is not None and status.status.value == "failed"
    assert calls["launch"] == 0
    await sm.aclose()


@pytest.mark.asyncio
async def test_process_exit_teardown_completes_despite_transitions_self_cancel_step(tmp_path):
    """Direct regression test for the 2026-08-21 incident: _transition()
    unconditionally cancels self._tasks["owner_watch"] as its first line
    (needed so some *other* trigger tearing down doesn't leave a stale
    watcher running) -- but when the owner_watch loop's own process-exit
    check is what decided to tear down, that cancel targets its own task.
    Real log evidence: "launched process exited -> tearing down to desk"
    logged, then nothing else followed for over a minute -- no CEC/display/
    audio, no "transitioned to desk" -- because activate_desk() got aborted
    mid-flight by the self-cancellation, and only the unrelated disconnect-
    grace path eventually rescued it.
    """
    health = make_health(tmp_path)
    alive_flag = {"alive": True}
    desk_started = asyncio.Event()

    async def is_launch_process_alive():
        return alive_flag["alive"]

    async def slow_activate_desk():
        desk_started.set()
        await asyncio.sleep(0.05)  # stands in for real CEC/display/audio work
        calls["desk"] += 1

    hooks, calls = make_hooks(is_launch_process_alive=is_launch_process_alive, activate_desk=slow_activate_desk)
    sm = StateMachine(hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.01, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    alive_flag["alive"] = False
    await desk_started.wait()
    await asyncio.sleep(0.1)

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconnect_during_inflight_teardown_does_not_abort_it(tmp_path):
    """Direct regression test for the other half of the same 2026-08-21
    incident class: a controller reconnecting while disconnect_grace's
    teardown is already mid-flight (past the grace sleep, inside
    activate_desk()) must not truncate it. _on_connect() calls
    _cancel_task("disconnect_grace") to cancel a *pending* grace timer --
    but real hardware evidence showed a reconnect arriving mid-teardown cut
    the CEC standby retry loop off partway through instead, because that
    same task identity was still executing the transition itself.
    """
    health = make_health(tmp_path)
    desk_started = asyncio.Event()

    async def slow_activate_desk():
        desk_started.set()
        await asyncio.sleep(0.05)
        calls["desk"] += 1

    hooks, calls = make_hooks(activate_desk=slow_activate_desk)
    sm = StateMachine(hooks, health, disconnect_grace_s=0.02, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await desk_started.wait()  # teardown is now mid-flight, inside activate_desk()
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))  # races it
    await asyncio.sleep(0.1)

    assert calls["desk"] == 1  # in-flight teardown ran to completion, uninterrupted
    await sm.aclose()


@pytest.mark.asyncio
async def test_owner_watch_crash_reports_health_failed_instead_of_dying_silently(tmp_path):
    """Direct regression test for the 2026-08 architecture audit's
    supervision gap: before supervise() was wired into _spawn_task, a bug
    in is_launch_process_alive() (or any owner_watch hook) would propagate
    out of the loop, silently killing the whole background task via
    asyncio's default "Task exception was never retrieved" -- no
    health.failed(), nothing in the event log, and both auto-teardown
    paths (process-exit, no-controller-timeout) permanently disabled for
    the rest of that couch session with zero visible signal anything was
    wrong.
    """
    health = make_health(tmp_path)

    async def broken_is_launch_process_alive():
        raise RuntimeError("boom")

    hooks, calls = make_hooks(is_launch_process_alive=broken_is_launch_process_alive)
    sm = StateMachine(hooks, health, disconnect_grace_s=10, launch_startup_grace_s=0.01, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await asyncio.sleep(0.08)

    status = health.get("owner_watch")
    assert status is not None
    assert status.status == Status.FAILED
    assert "boom" in status.detail
    await sm.aclose()


@pytest.mark.asyncio
async def test_concurrent_transitions_are_serialized(tmp_path):
    """Regression guard for v1's KWin desktop/activity race: two mode-flips
    arriving close together must not interleave activate_couch/activate_desk
    calls — the lock in _transition() must make this impossible by
    construction, not by luck of scheduling.
    """
    health = make_health(tmp_path)
    order = []

    async def activate_couch(device_id):
        order.append("couch_start")
        await asyncio.sleep(0.02)
        order.append("couch_end")

    async def activate_desk():
        order.append("desk_start")
        await asyncio.sleep(0.02)
        order.append("desk_end")

    hooks, calls = make_hooks(activate_couch=activate_couch, activate_desk=activate_desk)
    sm = StateMachine(hooks, health, disconnect_grace_s=0.01, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.DISCONNECTED))
    await asyncio.sleep(0.1)

    # No interleaving: each activation's start/end must be adjacent.
    for i in range(0, len(order), 2):
        assert order[i].split("_")[0] == order[i + 1].split("_")[0]
    await sm.aclose()


@pytest.mark.asyncio
async def test_force_enter_couch_activates_with_synthetic_owner(tmp_path):
    # The wizard/API "switch to couch" action has no real controller event
    # behind it -- force_enter_couch() must still activate couch mode,
    # falling back to a synthetic owner id so activate_couch()/the
    # owner-watch loop have something to key off of.
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.force_enter_couch()

    assert sm.mode == Mode.COUCH
    assert sm.owner == "manual"
    assert calls["couch"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_force_enter_couch_is_a_noop_already_in_couch(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    assert calls["couch"] == 1

    await sm.force_enter_couch()
    assert calls["couch"] == 1  # not re-activated
    assert sm.owner == "dev1"  # real owner untouched by the synthetic fallback
    await sm.aclose()


@pytest.mark.asyncio
async def test_manually_entered_couch_never_goes_idle_with_no_real_controller(tmp_path):
    # Direct regression test for the real 2026-08-22 bug: switching to
    # couch mode manually (no controller ever connected) silently went
    # couch-idle -- powering the TV/receiver back off -- the moment
    # idle_after_s elapsed, because the synthetic "manual" owner was
    # checked for presence exactly like a real controller and was of
    # course never "present." A synthetic owner must never drive the
    # absence/idle-timeout branch at all.
    health = make_health(tmp_path)
    idle_calls = {"enter": 0}

    async def is_owner_present(device_id):
        return False  # a synthetic id is never present

    async def enter_couch_idle():
        idle_calls["enter"] += 1

    hooks, calls = make_hooks(is_owner_present=is_owner_present, enter_couch_idle=enter_couch_idle)
    sm = StateMachine(
        hooks,
        health,
        disconnect_grace_s=0.05,
        poll_interval_s=0.01,
        # Low, not default (10s): this test must actually reach the
        # presence-check branch within its sleep window, or it'd pass
        # trivially (idle never firing just because the grace period
        # hadn't elapsed yet) without proving the real fix works -- see
        # the sibling test below, which sets the same low grace and DOES
        # expect idle to fire once a real device is the owner.
        launch_startup_grace_s=0.01,
        idle_after_s=0.03,
        screensaver_enabled=True,
    )

    await sm.force_enter_couch()
    await asyncio.sleep(0.15)  # well past idle_after_s

    assert idle_calls["enter"] == 0
    assert sm.mode == Mode.COUCH
    await sm.aclose()


@pytest.mark.asyncio
async def test_real_controller_connecting_into_manual_session_adopts_ownership(tmp_path):
    # The other half of the fix: a real controller connecting into a
    # manually-started session should be adopted as the real owner --
    # turning presence-based idle tracking (and the manual-exit shortcut
    # watcher, via on_reconnect_while_couch) on for a session that started
    # with neither.
    health = make_health(tmp_path)
    reconnect_calls = []

    async def on_reconnect_while_couch(device_id):
        reconnect_calls.append(device_id)

    hooks, calls = make_hooks(on_reconnect_while_couch=on_reconnect_while_couch)
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.force_enter_couch()
    assert sm.owner == "manual"
    assert calls["couch"] == 1

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))

    assert sm.owner == "dev1"
    assert calls["couch"] == 1  # not re-activated -- already in couch
    assert reconnect_calls == ["dev1"]
    await sm.aclose()


@pytest.mark.asyncio
async def test_idle_tracking_applies_after_real_controller_adopts_a_manual_session(tmp_path):
    health = make_health(tmp_path)
    idle_calls = {"enter": 0}

    async def is_owner_present(device_id):
        return False  # dev1 has disconnected/gone quiet

    async def enter_couch_idle():
        idle_calls["enter"] += 1

    hooks, calls = make_hooks(is_owner_present=is_owner_present, enter_couch_idle=enter_couch_idle)
    sm = StateMachine(
        hooks,
        health,
        disconnect_grace_s=0.05,
        poll_interval_s=0.01,
        launch_startup_grace_s=0.01,
        idle_after_s=0.03,
        screensaver_enabled=True,
    )

    await sm.force_enter_couch()
    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    assert sm.owner == "dev1"

    await asyncio.sleep(0.15)

    assert idle_calls["enter"] == 1
    await sm.aclose()


@pytest.mark.asyncio
async def test_second_real_controller_does_not_displace_an_existing_real_owner(tmp_path):
    # The promotion path must only ever apply when the CURRENT owner is
    # synthetic -- a second real controller connecting while a real owner
    # already holds the session must still just be ignored (unchanged
    # single-owner lock semantics).
    health = make_health(tmp_path)
    hooks, calls = make_hooks()
    sm = StateMachine(hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01)

    await sm.handle_device_event(DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED))
    await sm.handle_device_event(DeviceEvent(device_id="dev2", kind=StableKind.CONNECTED))

    assert sm.owner == "dev1"
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_corrects_from_live_display_state(tmp_path):
    # Mid-session-restart scenario, NOT a fresh boot (system_uptime_s well
    # past the fresh-boot threshold): COUCH_PORT enabled / DESK_PORT
    # disabled on the real hardware (e.g. daemon restarted mid-couch-
    # session), but self.mode still holds its hardcoded DESK default. No
    # controller event or wizard call is involved -- reconciliation alone
    # must fix it, and must NOT touch the hardware (a real session may
    # still be in progress).
    health = make_health(tmp_path)

    async def detect_live_mode():
        return Mode.COUCH

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 99999.0
    )

    assert sm.mode == Mode.DESK  # the old hardcoded default, pre-reconciliation
    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.COUCH
    assert sm.owner is None  # reconciliation never assigns an owner
    assert calls["couch"] == 0  # never replays activation -- hardware is already right
    assert calls["desk"] == 0
    assert health.get("state_machine").status == Status.OK
    assert health.get("state_machine").reason == "mode=couch"
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_keeps_default_when_inconclusive(tmp_path):
    health = make_health(tmp_path)

    async def detect_live_mode():
        return None  # kscreen-doctor unreachable

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 99999.0
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK
    assert health.get("state_machine") is None  # not populated on an inconclusive read
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_noop_without_detect_hook(tmp_path):
    health = make_health(tmp_path)
    hooks, calls = make_hooks()  # detect_live_mode defaults to None
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 99999.0
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK
    assert health.get("state_machine") is None
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_forces_desk_on_fresh_boot(tmp_path):
    # Regression test for the 2026-09-02 incident: a fresh boot with
    # leftover couch-shaped display state (KWin/GPU driver restoring its
    # last output layout across the reboot, not a real session) must
    # actively force the hardware back to desk, not just quietly agree
    # with it the way the mid-session-restart branch correctly does.
    health = make_health(tmp_path)

    async def detect_live_mode():
        return Mode.COUCH

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 5.0
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK  # never flipped to couch this time
    assert calls["desk"] == 1  # the real teardown ran -- hardware actually corrected
    assert calls["couch"] == 0
    assert health.get("state_machine").status == Status.OK
    assert health.get("state_machine").reason == "mode=desk"
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_fresh_boot_noop_when_already_desk(tmp_path):
    # Fresh boot, but live state already agrees with the default -- no
    # need to replay a teardown for a display that's already correct.
    health = make_health(tmp_path)

    async def detect_live_mode():
        return Mode.DESK

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 5.0
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 0
    assert calls["couch"] == 0
    await sm.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("uptime_s", [5.0, 99999.0], ids=["fresh_boot", "restart"])
async def test_reconcile_startup_mode_mixed_layout_switches_displays_only(tmp_path, uptime_s):
    # 2026-10-21: after a reboot KWin enabled the TV next to the desk (new
    # output identity) and the desk flickered; this used to be logged as
    # "inconclusive" and left alone. Both-enabled is never a couch session,
    # so the displays go to desk -- but only the displays: a full
    # activate_desk would also exit the game.
    health = make_health(tmp_path)

    async def detect_live_mode():
        return MIXED_LAYOUT

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: uptime_s
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK
    assert calls["desk_display"] == 1
    assert calls["desk"] == 0
    assert calls["couch"] == 0
    assert health.get("state_machine").reason == "mode=desk"
    await sm.aclose()


@pytest.mark.asyncio
async def test_reconcile_startup_mode_fresh_boot_inconclusive_does_not_force(tmp_path):
    # Fresh boot, but detect_live_mode couldn't determine anything -- too
    # little signal to force a teardown against.
    health = make_health(tmp_path)

    async def detect_live_mode():
        return None

    hooks, calls = make_hooks(detect_live_mode=detect_live_mode)
    sm = StateMachine(
        hooks, health, disconnect_grace_s=0.05, poll_interval_s=0.01, system_uptime_s=lambda: 5.0
    )

    await sm.reconcile_startup_mode()

    assert sm.mode == Mode.DESK
    assert calls["desk"] == 0
    assert health.get("state_machine") is None
    await sm.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("alive_seq,expected_mode,expected_desk", [([False], Mode.DESK, 1), ([True, True, True, True, False], Mode.DESK, 1)])
async def test_restart_mid_couch_rearms_launch_exit_watch(tmp_path, alive_seq, expected_mode, expected_desk):
    # 2026-11-11: daemon restarted while couch-configured (not a fresh boot);
    # mode is corrected to COUCH, and the launched game ending (or already
    # gone) must still tear down to desk without any controller event.
    seq = list(alive_seq)

    async def detect_live_mode():
        return Mode.COUCH

    async def is_launch_process_alive():
        return seq.pop(0) if len(seq) > 1 else seq[0]

    async def has_launch_target():
        return True

    health = make_health(tmp_path)
    hooks, calls = make_hooks(
        detect_live_mode=detect_live_mode,
        is_launch_process_alive=is_launch_process_alive,
        has_launch_target=has_launch_target,
    )
    sm = StateMachine(hooks, health, disconnect_grace_s=10, poll_interval_s=0.01)
    sm._fresh_boot = False
    await sm.reconcile_startup_mode()
    assert sm.mode == Mode.COUCH
    for _ in range(100):
        if sm.mode == expected_mode:
            break
        await asyncio.sleep(0.01)
    assert sm.mode == expected_mode
    assert calls["desk"] == expected_desk
    await sm.aclose()


@pytest.mark.asyncio
async def test_restart_mid_couch_stays_while_game_runs(tmp_path):
    async def detect_live_mode():
        return Mode.COUCH

    async def is_launch_process_alive():
        return True

    health = make_health(tmp_path)
    hooks, calls = make_hooks(detect_live_mode=detect_live_mode, is_launch_process_alive=is_launch_process_alive)
    sm = StateMachine(hooks, health, disconnect_grace_s=10, poll_interval_s=0.01)
    sm._fresh_boot = False
    await sm.reconcile_startup_mode()
    await asyncio.sleep(0.1)
    assert sm.mode == Mode.COUCH
    assert calls["desk"] == 0
    await sm.aclose()
