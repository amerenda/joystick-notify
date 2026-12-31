"""The full step order of each mode change, with each action call replaced
by a recorder. The expected lists are the order of main 3c8f9fc (before the
core split, WO-0604). A change of one of these lists is a change of the
contract (src/joystick_notify/core/CONTRACT.md).
"""
from pathlib import Path

import pytest

from joystick_notify.actions import audio, cec_control, cec_follower, display, launchers
from joystick_notify.actions import layout_guard, notifications, screen_lock
from joystick_notify.config import store as config_store
from joystick_notify.config.schema import JoystickNotifyConfig
from joystick_notify.daemon import build_hooks
from joystick_notify.devices import cec as cec_discover


class FakeWatcher:
    def __init__(self, calls):
        self._calls = calls

    async def start(self, device_id):
        self._calls.append("controls.start")

    async def stop(self):
        self._calls.append("controls.stop")


def _hooks(tmp_path, monkeypatch, *, tv="standby", lock_enabled=True, was_locked=True):
    calls: list[str] = []

    def rec(name, result=None):
        async def fn(*args, **kwargs):
            calls.append(name)
            return result

        return fn

    class FakeFollower:
        def __init__(self, *args, **kwargs):
            self.running = True
            self.power_on = True

        def start(self):
            calls.append("follower.start")
            return True

        def stop(self):
            calls.append("follower.stop")

        def restart_guard(self):
            calls.append("follower.restart_guard")

    class FakeGuard:
        def __init__(self, enforce):
            pass

        def start(self):
            calls.append("guard.start")
            return True

        def stop(self):
            calls.append("guard.stop")

    monkeypatch.setattr(cec_discover, "ensure_adapter", rec("cec.adapter", "/dev/cec0"))
    monkeypatch.setattr(screen_lock, "get_active", rec("lock.get_active", was_locked))
    monkeypatch.setattr(screen_lock, "activate_couch", rec("lock.couch", "cookie"))
    monkeypatch.setattr(screen_lock, "activate_desk", rec("lock.desk"))
    monkeypatch.setattr(screen_lock, "lock", rec("lock.lock"))
    monkeypatch.setattr(screen_lock, "activate_screensaver", rec("lock.screensaver_on"))
    monkeypatch.setattr(screen_lock, "deactivate_screensaver", rec("lock.screensaver_off"))
    monkeypatch.setattr(notifications, "activate_couch", rec("notifications.couch", "cookie"))
    monkeypatch.setattr(notifications, "activate_desk", rec("notifications.desk"))
    monkeypatch.setattr(cec_control, "power_status", rec("cec.power_status", tv))
    monkeypatch.setattr(cec_control, "wake_and_select_input", rec("cec.wake"))
    monkeypatch.setattr(cec_control, "wake_and_verify", rec("cec.wake_verify", []))
    monkeypatch.setattr(cec_control, "standby_and_verify", rec("cec.standby"))
    monkeypatch.setattr(cec_follower, "CecFollower", FakeFollower)
    monkeypatch.setattr(layout_guard, "LayoutGuard", FakeGuard)
    monkeypatch.setattr(display, "activate_couch", rec("display.couch"))
    monkeypatch.setattr(display, "activate_desk", rec("display.desk"))
    monkeypatch.setattr(audio, "activate_couch", rec("audio.couch"))
    monkeypatch.setattr(audio, "activate_desk", rec("audio.desk"))
    monkeypatch.setattr(launchers, "launch", rec("app.launch"))
    monkeypatch.setattr(launchers, "exit_launched", rec("app.exit"))
    monkeypatch.setattr(launchers, "start_steam_background", rec("app.background"))

    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.cec.active_source_phys_addr = "1.0.0.0"
    config.on_connect.run = "steam-bigpicture"
    config.on_connect.steam_background = True
    config.screen_lock.enabled = lock_enabled
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)
    from joystick_notify import daemon

    health = daemon.Health(path=Path(tmp_path) / "health.json")
    return build_hooks(config, health, FakeWatcher(calls), config_path), calls


def _without_background_tasks(calls):
    # cec.wake_verify runs as its own task, at no fixed place in the order.
    return [c for c in calls if c != "cec.wake_verify"]


ENTER_TV_OFF = [
    "lock.get_active", "lock.couch", "notifications.couch",
    "cec.adapter", "cec.power_status", "cec.wake", "follower.start", "display.couch", "guard.start",
    "audio.couch", "controls.start",
]
ENTER_TV_ON = [
    "lock.get_active", "lock.couch", "notifications.couch",
    "cec.adapter", "cec.power_status", "display.couch", "cec.wake", "follower.start", "guard.start",
    "audio.couch", "controls.start",
]
EXIT = [
    "controls.stop", "guard.stop", "follower.stop",
    "app.exit", "display.desk", "audio.desk", "lock.desk", "lock.lock", "notifications.desk",
    "app.background", "cec.adapter", "cec.standby",
]


@pytest.mark.asyncio
async def test_entry_order_with_the_tv_off(tmp_path, monkeypatch):
    hooks, calls = _hooks(tmp_path, monkeypatch, tv="standby")
    await hooks.activate_couch("device-1")
    assert _without_background_tasks(calls) == ENTER_TV_OFF
    del calls[:]
    await hooks.launch()
    assert calls == ["app.launch"]
    await hooks.activate_desk()


@pytest.mark.asyncio
async def test_entry_order_with_the_tv_on(tmp_path, monkeypatch):
    hooks, calls = _hooks(tmp_path, monkeypatch, tv="on")
    await hooks.activate_couch("device-1")
    assert _without_background_tasks(calls) == ENTER_TV_ON
    await hooks.activate_desk()


@pytest.mark.asyncio
async def test_exit_order(tmp_path, monkeypatch):
    hooks, calls = _hooks(tmp_path, monkeypatch)
    await hooks.activate_couch("device-1")
    del calls[:]
    await hooks.activate_desk()
    assert _without_background_tasks(calls) == EXIT


@pytest.mark.asyncio
async def test_exit_order_with_no_entry_before_it(tmp_path, monkeypatch):
    # A fresh boot and the stale-session recovery run the exit with no entry.
    hooks, calls = _hooks(tmp_path, monkeypatch)
    await hooks.activate_desk()
    assert calls == [
        "controls.stop", "app.exit", "display.desk", "audio.desk", "lock.desk", "notifications.desk",
        "app.background", "cec.adapter", "cec.standby",
    ]


@pytest.mark.asyncio
async def test_idle_order(tmp_path, monkeypatch):
    hooks, calls = _hooks(tmp_path, monkeypatch, lock_enabled=False)
    await hooks.activate_couch("device-1")
    del calls[:]
    await hooks.enter_couch_idle()
    assert calls == ["lock.screensaver_on", "cec.adapter", "cec.standby"]
    del calls[:]
    await hooks.exit_couch_idle()
    assert _without_background_tasks(calls) == [
        "cec.adapter", "cec.wake", "follower.restart_guard", "lock.screensaver_off",
    ]
    del calls[:]
    await hooks.on_reconnect_while_couch("device-1")
    assert calls == ["controls.start"]
    await hooks.activate_desk()


@pytest.mark.asyncio
async def test_idle_keeps_the_screen_unlocked_when_the_screen_lock_option_is_on(tmp_path, monkeypatch):
    hooks, calls = _hooks(tmp_path, monkeypatch, lock_enabled=True)
    await hooks.enter_couch_idle()
    assert calls == ["cec.adapter", "cec.standby"]
