"""Races and half-finished transitions found in the 2026-12-29 audit
(WO-0656). Each test fails on the code before that change."""
import asyncio
import os
from pathlib import Path

import pytest

from joystick_notify import manual_exit
from joystick_notify.actions import cec_control, launchers, session_actions
from joystick_notify.config import store
from joystick_notify.core.debounce import DeviceEvent, StableKind
from joystick_notify.devices.detect import HidrawLivenessWatcher
from joystick_notify.core.health import Health
from joystick_notify.core.state_machine import ActionHooks, ActivationError, Mode, StateMachine


def connected(device_id):
    return DeviceEvent(device_id=device_id, kind=StableKind.CONNECTED)


def disconnected(device_id):
    return DeviceEvent(device_id=device_id, kind=StableKind.DISCONNECTED)


def make_sm(tmp_path, log, **overrides):
    def record(name):
        async def _hook(*_args):
            log.append(name)

        return _hook

    async def run_hooks(phase):
        log.append(phase)

    hooks = {"activate_couch": record("couch"), "activate_desk": record("desk"), "run_hooks": run_hooks}
    return StateMachine(
        ActionHooks(**{**hooks, **overrides}),
        Health(path=Path(tmp_path) / "health.json"),
        disconnect_grace_s=0.05,
        launch_startup_grace_s=0,
        idle_after_s=0.03,
        poll_interval_s=0.01,
        system_uptime_s=lambda: 99999.0,
    )


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("error", [ActivationError("display", "no power"), ValueError("unexpected")])
async def test_failed_couch_entry_is_undone_and_frees_the_owner(tmp_path, error):
    log = []
    fail = [True]

    async def couch(_device_id):
        log.append("couch")
        if fail.pop() if fail else False:
            raise error

    sm = make_sm(tmp_path, log, activate_couch=couch)
    await sm.handle_device_event(connected("A"))
    assert log == ["prestart", "couch", "preexit", "desk", "postexit"]
    assert sm.mode == Mode.DESK and sm.owner is None

    await sm.handle_device_event(connected("B"))
    assert sm.mode == Mode.COUCH and sm.owner == "B"
    await sm.aclose()


async def test_failed_desk_exit_ends_in_desk_and_can_be_repeated(tmp_path):
    log = []
    fail = [True]

    async def desk():
        log.append("desk")
        if fail:
            fail.pop()
            raise ValueError("unexpected")

    sm = make_sm(tmp_path, log, activate_desk=desk)
    await sm.handle_device_event(connected("A"))
    await sm.force_exit_to_desk()
    assert sm.mode == Mode.DESK
    await sm.force_exit_to_desk()
    assert log.count("desk") == 2
    await sm.force_exit_to_desk()  # complete now: nothing left to do
    assert log.count("desk") == 2
    await sm.aclose()


async def test_failed_desk_exit_at_boot_does_not_stop_the_daemon(tmp_path):
    async def desk():
        raise ActivationError("display", "desk output did not come up")

    async def live_mode():
        return Mode.COUCH

    sm = make_sm(tmp_path, [], activate_desk=desk, detect_live_mode=live_mode)
    sm._fresh_boot = True
    await sm.reconcile_startup_mode()
    assert sm.mode == Mode.DESK
    await sm.aclose()


async def test_desk_request_during_couch_entry_is_not_lost(tmp_path):
    log = []
    started = asyncio.Event()

    async def couch(_device_id):
        started.set()
        await asyncio.sleep(0.03)

    sm = make_sm(tmp_path, log, activate_couch=couch)
    entry = asyncio.create_task(sm.handle_device_event(connected("A")))
    await started.wait()
    await sm.force_exit_to_desk()
    await entry
    assert sm.mode == Mode.DESK and "desk" in log
    await sm.aclose()


@pytest.mark.parametrize("gone_again", [False, True])
async def test_connect_during_desk_exit_starts_couch_afterwards(tmp_path, gone_again):
    log = []
    started = asyncio.Event()

    async def desk():
        started.set()
        await asyncio.sleep(0.03)
        log.append("desk")

    sm = make_sm(tmp_path, log, activate_desk=desk)
    await sm.handle_device_event(connected("A"))
    log.clear()
    leaving = asyncio.create_task(sm.force_exit_to_desk())
    await started.wait()
    connect = asyncio.create_task(sm.handle_device_event(connected("A")))
    await asyncio.sleep(0)
    if gone_again:
        await sm.handle_device_event(disconnected("A"))
    await asyncio.gather(leaving, connect)
    assert ("couch" in log) is not gone_again
    assert sm.mode == (Mode.DESK if gone_again else Mode.COUCH)
    await sm.aclose()


async def test_reconnect_while_tv_goes_to_standby_wakes_it(tmp_path):
    log = []

    async def yes(*_args):
        return True

    async def no(_device_id):
        return False

    async def enter_idle():
        log.append("standby-start")
        await asyncio.sleep(0.1)
        log.append("standby-end")

    async def exit_idle():
        log.append("wake")

    sm = make_sm(
        tmp_path, log, is_launch_process_alive=yes, has_launch_target=yes, is_owner_present=no,
        enter_couch_idle=enter_idle, exit_couch_idle=exit_idle,
    )
    await sm.handle_device_event(connected("A"))
    await until(lambda: "standby-start" in log)
    await sm.handle_device_event(connected("A"))
    assert log[-1] == "wake" and "standby-end" not in log
    await sm.aclose()


async def test_wake_is_sent_again_while_the_tv_is_not_on(monkeypatch, tmp_path):
    sent = []

    async def fake_run(cmd, timeout=5.0):
        if "--image-view-on" in cmd:
            sent.append(cmd)
        return 0, f"pwr-state: {'on' if sent else 'standby'}"

    monkeypatch.setattr(cec_control, "_run", fake_run)
    health = Health(path=Path(tmp_path) / "health.json")
    assert await cec_control.wake_and_verify(None, [0], health, attempts=3, delay_s=0) == []
    assert len(sent) == 1


async def test_button_release_does_not_stop_a_running_exit(monkeypatch, tmp_path):
    import evdev

    class Pad:
        def __init__(self, _path):
            pass

        def close(self):
            pass

        async def async_read_loop(self):
            for name in manual_exit.DEFAULT_BUTTONS:
                yield type("E", (), {"type": evdev.ecodes.EV_KEY, "code": getattr(evdev.ecodes, name), "value": 1})
            await exiting.wait()
            yield type("E", (), {"type": evdev.ecodes.EV_KEY, "code": evdev.ecodes.BTN_TL, "value": 0})
            await asyncio.Event().wait()

    log = []
    exiting = asyncio.Event()

    async def run_hooks(phase):
        log.append(phase)
        if phase == "preexit":
            exiting.set()
            await asyncio.sleep(0.03)

    monkeypatch.setattr(manual_exit, "find_evdev_path_for_device", lambda _id: "/dev/input/event7")
    monkeypatch.setattr(evdev, "InputDevice", Pad)

    async def desk():
        await watcher.stop()  # as the daemon does, from inside the exit
        await asyncio.sleep(0)
        log.append("desk")

    sm = make_sm(tmp_path, log, run_hooks=run_hooks, activate_desk=desk)
    watcher = manual_exit.ManualExitWatcher(sm.force_exit_to_desk, hold_seconds=0.01)
    await sm.handle_device_event(connected("A"))
    await watcher.start("A")
    await until(lambda: "postexit" in log or (exiting.is_set() and not sm._lock.locked()))
    assert log[-3:] == ["preexit", "desk", "postexit"]
    assert sm.mode == Mode.DESK
    await sm.aclose()


async def test_replugged_hidraw_node_with_the_same_name_is_read_again(tmp_path):
    node = str(tmp_path / "hidraw3")
    os.mkfifo(node)
    fed = []
    watcher = HidrawLivenessWatcher(fed.append)
    watcher._find_candidate_nodes = lambda: [(node, "A", "generic")]
    loop = asyncio.get_running_loop()
    watcher._rescan(loop)
    writer = os.open(node, os.O_WRONLY)
    os.write(writer, b"x")
    await until(lambda: fed)

    os.close(writer)
    os.unlink(node)
    os.mkfifo(node)
    await asyncio.sleep(0.02)
    assert not watcher._fds  # closed at once, no busy loop
    watcher._rescan(loop)
    os.close(os.open(node, os.O_WRONLY | os.O_NONBLOCK))  # raises ENXIO without a reader
    for fd in list(watcher._fds):
        watcher._safe_remove_reader(loop, fd)


@pytest.mark.parametrize("gamepadui", [True, False])
async def test_unknown_big_picture_window_ends_the_session_only_without_gamepadui(monkeypatch, gamepadui):
    async def no_window():
        return False

    running = [gamepadui]
    monkeypatch.setattr(launchers, "_is_steam_running", lambda: True)
    monkeypatch.setattr(launchers, "_is_gamepadui_running", lambda: running[0])
    monkeypatch.setattr(launchers, "_big_picture_window_open", no_window)
    launchers._big_picture_state.launched()
    launchers._big_picture_state.launched_at -= launchers.BIG_PICTURE_APPEAR_TIMEOUT_S + 1
    assert await launchers.is_launch_process_alive("steam-bigpicture") is gamepadui
    assert await launchers.is_launch_process_alive("steam-bigpicture") is gamepadui
    running[0] = False
    assert await launchers.is_launch_process_alive("steam-bigpicture") is False
    launchers._big_picture_state.reset()


def test_gamepadui_is_read_from_the_steam_process(tmp_path):
    for pid, args in (("10", b"/x/steam\0-gamepadui\0"), ("11", b"/usr/bin/grep\0-gamepadui\0")):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "comm").write_text(os.path.basename(args.split(b"\0")[0].decode()) + "\n")
        (tmp_path / pid / "cmdline").write_bytes(args)
    assert launchers._is_gamepadui_running(str(tmp_path))
    (tmp_path / "10" / "cmdline").write_bytes(b"/x/steam\0-silent\0")
    assert not launchers._is_gamepadui_running(str(tmp_path))


def test_damaged_config_gives_the_last_good_one(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[display]\ndesk_port = "DP-2"\n')
    assert store.load_or_last_good(path).display.desk_port == "DP-2"
    path.write_text("[display\n")
    assert store.load_or_last_good(path).display.desk_port == "DP-2"
    with pytest.raises(ValueError):
        other = tmp_path / "other.toml"
        other.write_text("[display\n")
        store.load_or_last_good(other)


async def test_failed_step_does_not_stop_the_desk_exit(monkeypatch, tmp_path):
    from joystick_notify import daemon
    from joystick_notify.config.schema import JoystickNotifyConfig

    done = []

    def step(name, result=None, error=None):
        async def _step(*_args, **_kwargs):
            done.append(name)
            if error:
                raise error
            return result

        return _step

    monkeypatch.setattr(session_actions.launchers, "exit_launched", step("exit", error=OSError("x")))
    monkeypatch.setattr(session_actions.display_actions, "activate_desk", step("display", result=False))
    monkeypatch.setattr(session_actions.audio_actions, "activate_desk", step("audio", error=OSError("x")))
    monkeypatch.setattr(session_actions.screen_lock_actions, "activate_desk", step("lock"))
    monkeypatch.setattr(session_actions.notifications_actions, "activate_desk", step("notifications"))
    config = JoystickNotifyConfig()
    config.on_connect.run = "steam-bigpicture"
    config.cec.enabled = False
    path = tmp_path / "config.toml"
    store.save(config, path)
    health = Health(path=Path(tmp_path) / "health.json")
    hooks = daemon.build_hooks(config, health, manual_exit.ManualExitWatcher(step("x")), path)
    with pytest.raises(OSError):
        await hooks.activate_desk()
    assert done == ["exit", "display", "audio", "lock", "notifications"]
