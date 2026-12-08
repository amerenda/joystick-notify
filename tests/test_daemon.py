import asyncio
from pathlib import Path

import pytest

from joystick_notify.config import store as config_store
from joystick_notify.config.schema import JoystickNotifyConfig
from joystick_notify.daemon import _forward_to_state_machine, build_hooks, check_startup_health, main, run_doctor
from joystick_notify.debounce import DeviceEvent, StableKind
from joystick_notify.health import Health, Status
from joystick_notify.manual_exit import ManualExitWatcher
from joystick_notify.wizard.auth import check_bearer_token, load_api_token


@pytest.fixture(autouse=True)
def _no_real_cec_selfheal(monkeypatch):
    # _cec_adapter() always runs ensure_adapter(), which shells out to
    # systemctl and sudo; keep these tests off the host's real CEC state.
    async def fake_ensure_adapter(health, **kwargs):
        return "/dev/cec0"

    monkeypatch.setattr("joystick_notify.daemon.cec_discover.ensure_adapter", fake_ensure_adapter)


def test_main_install_api_token_persists_hash_and_exits(tmp_path, monkeypatch):
    # Out-of-band provisioning path used by ansible's sunshine role --
    # must exit immediately without starting the full daemon.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    rc = main(["--install-api-token", "a-token-from-bws"])

    assert rc == 0
    loaded = load_api_token(tmp_path / "joystick-notify" / "api_token.json")
    assert loaded is not None
    assert check_bearer_token("Bearer a-token-from-bws", loaded) is True


def test_check_startup_health_fails_when_binaries_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    config = JoystickNotifyConfig()
    health = Health(path=Path(tmp_path) / "health.json")
    ok = check_startup_health(config, health)
    assert ok is False
    assert health.get("deps").status == Status.FAILED


def test_check_startup_health_ok_when_binaries_present_and_cec_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
    config = JoystickNotifyConfig()
    config.cec.enabled = False
    health = Health(path=Path(tmp_path) / "health.json")
    ok = check_startup_health(config, health)
    assert ok is True
    assert health.get("cec").status == Status.OK
    assert health.get("cec").reason == "CEC disabled in config"


def test_check_startup_health_fails_when_cec_enabled_but_no_adapter(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("joystick_notify.daemon.cec_discover.discover_adapters", lambda: [])
    config = JoystickNotifyConfig()
    config.cec.enabled = True
    health = Health(path=Path(tmp_path) / "health.json")
    ok = check_startup_health(config, health)
    assert ok is False
    assert health.get("cec").status == Status.FAILED


def test_check_startup_health_degrades_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
    config = JoystickNotifyConfig()
    config.configured = False
    health = Health(path=Path(tmp_path) / "health.json")
    check_startup_health(config, health)
    assert health.get("wizard").status == Status.DEGRADED


def test_run_doctor_returns_nonzero_on_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda name: None)
    config = JoystickNotifyConfig()
    health = Health(path=Path(tmp_path) / "health.json")
    rc = run_doctor(config, health)
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL" in out


def test_run_doctor_returns_zero_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
    config = JoystickNotifyConfig()
    config.cec.enabled = False
    health = Health(path=Path(tmp_path) / "health.json")
    rc = run_doctor(config, health)
    assert rc == 0


class _FakeStateMachine:
    def __init__(self):
        self.events = []

    async def handle_device_event(self, event):
        self.events.append(event)


def test_forward_to_state_machine_skips_event_when_auto_switch_disabled(tmp_path):
    config_path = Path(tmp_path) / "config.toml"
    config = JoystickNotifyConfig()
    config.auto_switch_enabled = False
    config_store.save(config, config_path)

    sm = _FakeStateMachine()
    event = DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED)
    asyncio.run(_forward_to_state_machine(sm, event, config_path))

    assert sm.events == []


def test_forward_to_state_machine_forwards_event_when_auto_switch_enabled(tmp_path):
    config_path = Path(tmp_path) / "config.toml"
    config = JoystickNotifyConfig()
    config.auto_switch_enabled = True
    config_store.save(config, config_path)

    sm = _FakeStateMachine()
    event = DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED)
    asyncio.run(_forward_to_state_machine(sm, event, config_path))

    assert sm.events == [event]


def test_forward_to_state_machine_reflects_toggle_change_on_the_very_next_event(tmp_path):
    # The whole point of re-reading config.toml per-event instead of a
    # value cached at daemon startup: a toggle from the tray or the wizard
    # (two separate processes with no shared memory) must apply on the
    # very next controller event, not require a daemon restart.
    config_path = Path(tmp_path) / "config.toml"
    config = JoystickNotifyConfig()
    config.auto_switch_enabled = True
    config_store.save(config, config_path)

    sm = _FakeStateMachine()
    event = DeviceEvent(device_id="dev1", kind=StableKind.CONNECTED)
    asyncio.run(_forward_to_state_machine(sm, event, config_path))
    assert len(sm.events) == 1

    config.auto_switch_enabled = False
    config_store.save(config, config_path)
    asyncio.run(_forward_to_state_machine(sm, event, config_path))
    assert len(sm.events) == 1  # not forwarded the second time


@pytest.mark.asyncio
async def test_activate_desk_exits_launched_process_via_builtin_default(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    exit_calls = []

    async def fake_exit_launched(preset_or_command, teardown_command, **kwargs):
        exit_calls.append((preset_or_command, teardown_command))

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(daemon_module.launchers, "exit_launched", fake_exit_launched)
    monkeypatch.setattr(daemon_module.display_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)

    config = JoystickNotifyConfig()
    config.on_connect.run = "steam-bigpicture"
    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)

    hooks = build_hooks(config, health, watcher, tmp_path / "config.toml")
    await hooks.activate_desk()

    assert exit_calls == [("steam-bigpicture", "")]


@pytest.mark.asyncio
async def test_activate_desk_uses_custom_teardown_command_when_set(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    exit_calls = []

    async def fake_exit_launched(preset_or_command, teardown_command, **kwargs):
        exit_calls.append((preset_or_command, teardown_command))

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(daemon_module.launchers, "exit_launched", fake_exit_launched)
    monkeypatch.setattr(daemon_module.display_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)

    config = JoystickNotifyConfig()
    config.on_connect.run = "my-custom-game"
    config.on_connect.teardown_command = "my-custom-game --quit"
    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)

    hooks = build_hooks(config, health, watcher, tmp_path / "config.toml")
    await hooks.activate_desk()

    assert exit_calls == [("my-custom-game", "my-custom-game --quit")]


@pytest.mark.asyncio
async def test_activate_desk_skips_exit_launched_when_nothing_configured(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    exit_calls = []

    async def fake_exit_launched(preset_or_command, teardown_command, **kwargs):
        exit_calls.append((preset_or_command, teardown_command))

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(daemon_module.launchers, "exit_launched", fake_exit_launched)
    monkeypatch.setattr(daemon_module.display_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)

    config = JoystickNotifyConfig()  # no on_connect.run, no teardown_command
    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)

    hooks = build_hooks(config, health, watcher, tmp_path / "config.toml")
    await hooks.activate_desk()

    assert exit_calls == []


@pytest.mark.asyncio
async def test_activate_couch_rereads_cec_enabled_from_disk_not_startup_cache(tmp_path, monkeypatch):
    """Regression test for the reported bug: unchecking "Enable CEC" in the
    wizard and saving updates config.toml, but the daemon's `config` object
    (closed over by build_hooks() at startup) used to keep the value it had
    when the daemon started. Couch activation must reflect the config file
    as it is *right now*, not as it was when build_hooks() was called.
    """
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    cec_calls = []

    async def fake_wake_and_select_input(*args, **kwargs):
        cec_calls.append((args, kwargs))
        return None

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_select_input", fake_wake_and_select_input)

    config_path = tmp_path / "config.toml"

    # Simulate the daemon having started with CEC enabled...
    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.shortcuts.exit_couch_enabled = False
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)
    hooks = build_hooks(config, health, watcher, config_path)

    # ...then the wizard saves CEC disabled, through its own separate
    # config object -- the daemon's in-memory `config` above is untouched.
    disk_config = config_store.load(config_path)
    disk_config.cec.enabled = False
    config_store.save(disk_config, config_path)

    await hooks.activate_couch("device-1")

    assert cec_calls == []


@pytest.mark.asyncio
async def test_activate_couch_picks_up_cec_enabled_toggled_on_without_restart(tmp_path, monkeypatch):
    """Mirror of the disable case: CEC enabled via the wizard after daemon
    startup (in-memory config still has it disabled) must take effect on
    the very next couch activation, matching auto_switch_enabled's reload.
    """
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    cec_calls = []

    async def fake_wake_and_select_input(*args, **kwargs):
        cec_calls.append((args, kwargs))
        return None

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_select_input", fake_wake_and_select_input)

    config_path = tmp_path / "config.toml"

    # Daemon started with CEC disabled...
    config = JoystickNotifyConfig()
    config.cec.enabled = False
    config.shortcuts.exit_couch_enabled = False
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)
    hooks = build_hooks(config, health, watcher, config_path)

    # ...then the wizard enables it, through its own separate config object.
    disk_config = config_store.load(config_path)
    disk_config.cec.enabled = True
    disk_config.cec.adapter = "/dev/cec0"
    disk_config.cec.active_source_phys_addr = "3.2.0.0"
    config_store.save(disk_config, config_path)

    await hooks.activate_couch("device-1")

    assert len(cec_calls) == 1
    args, kwargs = cec_calls[0]
    assert args[0] == "/dev/cec0"
    assert args[1] == "3.2.0.0"


@pytest.mark.asyncio
async def test_activate_couch_spawns_wake_verify_task_that_updates_health(tmp_path, monkeypatch):
    """Regression test for the 2026-09-12 MoonDeckBuddy incident:
    activate_couch() used to report health.ok("cec", "wake + active-source
    sent") unconditionally, with nothing ever checking whether the target
    actually woke. A background verify task must now run concurrently
    (not blocking the rest of activation) and update the "cec" component
    once it resolves.
    """
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    async def fake_wake_and_select_input(*args, **kwargs):
        return None

    verify_calls = []

    async def fake_wake_and_verify(adapter, targets, health, **kwargs):
        verify_calls.append((adapter, targets, kwargs))
        return []  # confirmed

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_select_input", fake_wake_and_select_input)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_verify", fake_wake_and_verify)

    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.cec.standby_targets = [0, 5]
    config.shortcuts.exit_couch_enabled = False
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)
    hooks = build_hooks(config, health, watcher, config_path)

    await hooks.activate_couch("device-1")
    await asyncio.sleep(0)  # let the spawned verify task run to completion

    assert len(verify_calls) == 1
    adapter, targets, _kwargs = verify_calls[0]
    assert adapter == "/dev/cec0"
    assert targets == [0, 5]
    assert health.get("cec").reason == "wake confirmed for all targets"


@pytest.fixture(autouse=True)
def _no_real_layout_guard(monkeypatch):
    """activate_couch() starts a udev-backed layout guard. Replace it with a
    no-op so no test listens to real DRM events or runs kscreen-doctor;
    tests that check the guard patch it again."""
    from joystick_notify import daemon as daemon_module

    class _Noop:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return False

        def stop(self):
            pass

    monkeypatch.setattr(daemon_module.layout_guard, "LayoutGuard", _Noop)


@pytest.fixture(autouse=True)
def _no_real_cec_power_query(monkeypatch):
    """activate_couch() asks the TV for its power status. Keep every test
    off a real CEC bus; tests that need a state patch it again."""
    from joystick_notify import daemon as daemon_module

    async def unknown(adapter, logical_addr):
        return "unknown"

    monkeypatch.setattr(daemon_module.cec_control, "power_status", unknown)


def _order_hooks(tmp_path, monkeypatch, tv_state):
    from joystick_notify import daemon as daemon_module

    order = []

    async def _noop(*args, **kwargs):
        return None

    async def fake_power_status(adapter, logical_addr):
        return tv_state

    async def fake_display(config, health, **kwargs):
        order.append(("display", kwargs.get("settle_s", 5.0)))

    async def fake_wake(*args, **kwargs):
        order.append(("cec",))
        return None

    async def fake_verify(adapter, targets, health, **kwargs):
        return []

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", fake_display)
    monkeypatch.setattr(daemon_module.cec_control, "power_status", fake_power_status)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_select_input", fake_wake)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_verify", fake_verify)

    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.shortcuts.exit_couch_enabled = False
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)
    health = Health(path=Path(tmp_path) / "health.json")
    hooks = build_hooks(config, health, ManualExitWatcher(lambda: None, health), config_path)
    return hooks, order


@pytest.mark.asyncio
async def test_activate_couch_turns_display_on_before_input_switch_when_tv_on(tmp_path, monkeypatch):
    hooks, order = _order_hooks(tmp_path, monkeypatch, "on")
    await hooks.activate_couch("device-1")
    assert order == [("display", 0.0), ("cec",)]


@pytest.mark.asyncio
async def test_activate_couch_wakes_tv_before_display_when_tv_off(tmp_path, monkeypatch):
    hooks, order = _order_hooks(tmp_path, monkeypatch, "standby")
    await hooks.activate_couch("device-1")
    assert order == [("cec",), ("display", 5.0)]


@pytest.mark.asyncio
async def test_layout_guard_starts_in_couch_and_stops_on_desk(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    events = []

    class FakeGuard:
        def __init__(self, enforce, **kwargs):
            events.append("init")

        def start(self):
            events.append("start")
            return True

        def stop(self):
            events.append("stop")

    for mod, name in [
        (daemon_module.screen_lock_actions, "activate_couch"),
        (daemon_module.screen_lock_actions, "activate_desk"),
        (daemon_module.display_actions, "activate_couch"),
        (daemon_module.display_actions, "activate_desk"),
        (daemon_module.audio_actions, "activate_couch"),
        (daemon_module.audio_actions, "activate_desk"),
        (daemon_module.notifications_actions, "activate_couch"),
        (daemon_module.notifications_actions, "activate_desk"),
    ]:
        monkeypatch.setattr(mod, name, _noop)
    monkeypatch.setattr(daemon_module.layout_guard, "LayoutGuard", FakeGuard)

    config = JoystickNotifyConfig()
    config.cec.enabled = False
    config.shortcuts.exit_couch_enabled = False
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)
    health = Health(path=Path(tmp_path) / "health.json")
    hooks = build_hooks(config, health, ManualExitWatcher(lambda: None, health), config_path)

    await hooks.activate_couch("device-1")
    assert events == ["init", "start"]
    await hooks.activate_desk()
    assert events[-1] == "stop"


@pytest.mark.asyncio
async def test_couch_follower_starts_on_entry_and_stops_on_desk(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    async def fake_wake_and_verify(adapter, targets, health, **kwargs):
        return []

    events = []

    class FakeFollower:
        def __init__(self, adapter, phys_addr, reassert, health, *, guard_s=30.0):
            events.append(("init", adapter, phys_addr, guard_s))
            self.running = False
            self.power_on = True

        def start(self):
            self.running = True
            events.append(("start",))
            return True

        def stop(self):
            self.running = False
            events.append(("stop",))

        def restart_guard(self):
            events.append(("guard",))

    for mod, name in [
        (daemon_module.screen_lock_actions, "activate_couch"),
        (daemon_module.screen_lock_actions, "activate_desk"),
        (daemon_module.display_actions, "activate_couch"),
        (daemon_module.display_actions, "activate_desk"),
        (daemon_module.audio_actions, "activate_couch"),
        (daemon_module.audio_actions, "activate_desk"),
        (daemon_module.notifications_actions, "activate_couch"),
        (daemon_module.notifications_actions, "activate_desk"),
        (daemon_module.cec_control, "wake_and_select_input"),
        (daemon_module.cec_control, "standby_and_verify"),
    ]:
        monkeypatch.setattr(mod, name, _noop)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_verify", fake_wake_and_verify)
    monkeypatch.setattr(daemon_module.cec_follower, "CecFollower", FakeFollower)

    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.cec.active_source_phys_addr = "1.0.0.0"
    config.shortcuts.exit_couch_enabled = False
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)
    hooks = build_hooks(config, health, watcher, config_path)

    await hooks.activate_couch("device-1")
    assert events[:2] == [("init", "/dev/cec0", "1.0.0.0", 30.0), ("start",)]
    await hooks.activate_desk()
    assert events[-1] == ("stop",)


@pytest.mark.asyncio
async def test_activate_couch_reports_cec_failed_when_wake_unconfirmed(tmp_path, monkeypatch):
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    async def fake_wake_and_select_input(*args, **kwargs):
        return None

    async def fake_wake_and_verify(adapter, targets, health, **kwargs):
        return [0]  # TV never confirmed

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_select_input", fake_wake_and_select_input)
    monkeypatch.setattr(daemon_module.cec_control, "wake_and_verify", fake_wake_and_verify)

    config = JoystickNotifyConfig()
    config.cec.enabled = True
    config.cec.adapter = "/dev/cec0"
    config.shortcuts.exit_couch_enabled = False
    config_path = tmp_path / "config.toml"
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)
    hooks = build_hooks(config, health, watcher, config_path)

    await hooks.activate_couch("device-1")
    await asyncio.sleep(0)

    status = health.get("cec")
    assert status.status == Status.FAILED
    assert "unconfirmed" in status.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("locked_at_entry", [True, False])
async def test_exit_relocks_only_when_couch_started_from_a_locked_screen(tmp_path, monkeypatch, locked_at_entry):
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    async def fake_get_active():
        return locked_at_entry

    locks = []

    async def fake_lock(health):
        locks.append(True)
        return True

    for module in (daemon_module.display_actions, daemon_module.audio_actions):
        monkeypatch.setattr(module, "activate_couch", _noop)
        monkeypatch.setattr(module, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "get_active", fake_get_active)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "lock", fake_lock)

    config = JoystickNotifyConfig()
    config.screen_lock.enabled = True
    config.shortcuts.exit_couch_enabled = False
    config_store.save(config, tmp_path / "config.toml")
    health = Health(path=Path(tmp_path) / "health.json")
    hooks = build_hooks(config, health, ManualExitWatcher(lambda: None, health), tmp_path / "config.toml")

    await hooks.activate_couch("device-1")
    await hooks.activate_desk()
    await hooks.activate_desk()  # a second exit must not lock again

    assert locks == ([True] if locked_at_entry else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_unlocked", [True, False])
async def test_couch_idle_engages_screensaver_only_when_screen_may_lock(tmp_path, monkeypatch, keep_unlocked):
    """The screensaver locks the screen, so couch idle must skip it while
    screen_lock.enabled (keep unlocked in couch mode) is on."""
    from joystick_notify import daemon as daemon_module

    engaged = []

    async def fake_screensaver(health):
        engaged.append(True)
        return True

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_screensaver", fake_screensaver)

    config = JoystickNotifyConfig()
    config.screen_lock.enabled = keep_unlocked
    config.shortcuts.exit_couch_enabled = False
    config_store.save(config, tmp_path / "config.toml")
    health = Health(path=Path(tmp_path) / "health.json")
    hooks = build_hooks(config, health, ManualExitWatcher(lambda: None, health), tmp_path / "config.toml")

    await hooks.enter_couch_idle()

    assert engaged == ([] if keep_unlocked else [True])


@pytest.mark.asyncio
async def test_activate_couch_uses_display_and_audio_saved_after_startup(tmp_path, monkeypatch):
    """Saving couch_port in the wizard must apply to the next couch
    transition; the daemon used to keep the display section it loaded at
    startup (couch_port == desk_port) until restarted."""
    from joystick_notify import daemon as daemon_module

    async def _noop(*args, **kwargs):
        return None

    seen = {}

    async def fake_display(display, health):
        seen["couch_port"] = display.couch_port

    async def fake_audio(audio, health):
        seen["couch_sink"] = audio.couch_sink

    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_couch", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_couch", fake_display)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_couch", fake_audio)

    config_path = tmp_path / "config.toml"
    config = JoystickNotifyConfig()
    config.cec.enabled = False
    config.shortcuts.exit_couch_enabled = False
    config.display.desk_port = config.display.couch_port = "HDMI-A-2"
    config_store.save(config, config_path)

    health = Health(path=Path(tmp_path) / "health.json")
    hooks = build_hooks(config, health, ManualExitWatcher(lambda: None, health), config_path)

    disk = config_store.load(config_path)
    disk.display.couch_port = "HDMI-A-1"
    disk.audio.couch_sink = "hdmi-sink"
    config_store.save(disk, config_path)

    await hooks.activate_couch("device-1")

    assert seen == {"couch_port": "HDMI-A-1", "couch_sink": "hdmi-sink"}


@pytest.mark.asyncio
@pytest.mark.parametrize("steam_background,teardown,expected", [(True, "", 1), (False, "", 0), (True, "custom.sh", 0)])
async def test_activate_desk_restarts_steam_in_background_when_enabled(tmp_path, monkeypatch, steam_background, teardown, expected):
    from joystick_notify import daemon as daemon_module

    order = []

    async def fake_exit_launched(preset_or_command, teardown_command, **kwargs):
        order.append("exit")

    async def fake_start_background():
        order.append("background")

    async def fake_display_desk(*args, **kwargs):
        order.append("display")

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(daemon_module.launchers, "exit_launched", fake_exit_launched)
    monkeypatch.setattr(daemon_module.launchers, "start_steam_background", fake_start_background)
    monkeypatch.setattr(daemon_module.display_actions, "activate_desk", fake_display_desk)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)

    config = JoystickNotifyConfig()
    config.on_connect.run = "steam-bigpicture"
    config.on_connect.teardown_command = teardown
    config.on_connect.steam_background = steam_background
    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)

    hooks = build_hooks(config, health, watcher, tmp_path / "config.toml")
    await hooks.activate_desk()

    assert order.count("background") == expected
    if expected:
        # Steam shut down first, desk display back, then the restart.
        assert order.index("exit") < order.index("display") < order.index("background")


@pytest.mark.asyncio
@pytest.mark.parametrize("steam_background", [True, False])
async def test_activate_desk_passes_steam_background_to_exit_launched(tmp_path, monkeypatch, steam_background):
    from joystick_notify import daemon as daemon_module

    seen = []

    async def fake_exit_launched(preset_or_command, teardown_command, **kwargs):
        seen.append(kwargs.get("steam_background"))

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(daemon_module.launchers, "exit_launched", fake_exit_launched)
    monkeypatch.setattr(daemon_module.launchers, "start_steam_background", _noop)
    monkeypatch.setattr(daemon_module.display_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.audio_actions, "activate_desk", _noop)
    monkeypatch.setattr(daemon_module.screen_lock_actions, "activate_desk", _noop)

    config = JoystickNotifyConfig()
    config.on_connect.run = "steam-bigpicture"
    config.on_connect.steam_background = steam_background
    health = Health(path=Path(tmp_path) / "health.json")
    watcher = ManualExitWatcher(lambda: None, health)

    hooks = build_hooks(config, health, watcher, tmp_path / "config.toml")
    await hooks.activate_desk()

    assert seen == [steam_background]
