"""The actions of a couch session: one class for each concern, each with
its phase (core/CONTRACT.md). The core sequencer owns the order between
the actions. Each action holds its own session state. No action calls a
different action.

`build(...)` gives the list of actions and the probes for the sequencer.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable

from ..config import store as config_store
from ..config.schema import CecConfig, JoystickNotifyConfig
from ..core.health import Health
from ..core.sequencer import Action, Probes
from ..core.state_machine import ActivationError
from ..core.supervisor import supervise
from ..devices import cec as cec_discover
from ..devices.detect import owner_present
from ..manual_exit import ManualExitWatcher
from . import audio as audio_actions
from . import cec_control
from . import cec_follower
from . import display as display_actions
from . import hooks as hooks_actions
from . import launchers
from . import layout_guard
from . import notifications as notifications_actions
from . import screen_lock as screen_lock_actions


class _Base(Action):
    def __init__(self, config: JoystickNotifyConfig, health: Health, config_path: Path | None) -> None:
        # `config` is the configuration of the daemon start. `_fresh()` reads
        # config.toml again, so a value saved in the wizard applies on the
        # next mode change, not after a daemon restart (the wizard saves
        # through its own config object).
        self.config = config
        self.health = health
        self.config_path = config_path

    def _fresh(self) -> JoystickNotifyConfig:
        return config_store.load_or_last_good(self.config_path)


class ScreenLockAction(_Base):
    """First on entry, so nothing that follows is hidden behind a lock screen."""

    name = "screen lock"
    phase = "prepare"

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.cookie: str | None = None
        # The screen was locked when couch mode started: the exit locks it
        # again, so it never leaves the desk unlocked.
        self.relock = False

    async def enter(self, device_id: str) -> None:
        if self.config.screen_lock.enabled:
            self.relock = await screen_lock_actions.get_active()
        self.cookie = await screen_lock_actions.activate_couch(self.config.screen_lock, self.health)

    async def exit(self) -> None:
        try:
            await screen_lock_actions.activate_desk(self.config.screen_lock, self.health, self.cookie)
        finally:
            self.cookie = None
            if self.relock:
                self.relock = False
                await screen_lock_actions.lock(self.health)

    async def idle_enter(self) -> None:
        # Engaging the screensaver locks the screen, which "keep the screen
        # unlocked in couch mode" forbids -- skip it, the TV standby still
        # blanks the picture.
        if not self._fresh().screen_lock.enabled:
            await screen_lock_actions.activate_screensaver(self.health)

    async def idle_exit(self) -> None:
        await screen_lock_actions.deactivate_screensaver(self.health)


class NotificationsAction(_Base):
    name = "notifications"
    phase = "prepare"

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.cookie: str | None = None

    async def enter(self, device_id: str) -> None:
        self.cookie = await notifications_actions.activate_couch(self.config.notifications, self.health)

    async def exit(self) -> None:
        try:
            await notifications_actions.activate_desk(self.config.notifications, self.health, self.cookie)
        finally:
            self.cookie = None


class ScreenAction(_Base):
    """The picture is on the correct screen: CEC (TV power and input), the
    display layout, the layout guard and the CEC follower. They are one
    action because the order between CEC and the display depends on the TV
    state, which is a fact of this hardware and not of the mode logic."""

    name = "screen"
    phase = "screen"

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.cec_retry_task: asyncio.Task | None = None
        self.cec_wake_verify_task: asyncio.Task | None = None
        self.follower: cec_follower.CecFollower | None = None
        self.guard: layout_guard.LayoutGuard | None = None

    def _cec(self) -> CecConfig:
        return self._fresh().cec

    def _display(self):
        return self._fresh().display

    async def _adapter(self, cec: CecConfig) -> str | None:
        # Self-heal runs even with an explicit adapter configured: skipping
        # it there meant an unconfigured /dev/cec0 (2026-10-23) was never
        # repaired on the one install that sets cec.adapter.
        found = await cec_discover.ensure_adapter(self.health)
        return cec.adapter or found

    def _stop_guard(self) -> None:
        if self.guard is not None:
            self.guard.stop()
            self.guard = None

    def _start_guard(self) -> None:
        self._stop_guard()

        async def _enforce() -> None:
            await display_actions.enforce_couch_layout(self._display(), self.health)

        guard = layout_guard.LayoutGuard(_enforce)
        if guard.start():
            self.guard = guard

    def _stop_follower(self) -> None:
        if self.follower is not None:
            self.follower.stop()
            self.follower = None

    def _start_follower(self, adapter: str, cec: CecConfig) -> None:
        self._stop_follower()
        phys_addr = cec.active_source_phys_addr
        if not phys_addr:
            return

        async def _reassert() -> None:
            await cec_control.set_stream_path_and_active_source(adapter, phys_addr)
            # Puts the receiver back on the TV/ARC input as well.
            await cec_control.wake_non_tv_targets(adapter, phys_addr, cec.standby_targets)

        follower = cec_follower.CecFollower(
            adapter, phys_addr, _reassert, self.health, guard_s=cec.active_source_guard_s
        )
        if follower.start():
            self.follower = follower

    def _spawn_wake_verify(self, adapter: str, cec: CecConfig) -> None:
        # Runs concurrently with display/audio/launch, never blocking them
        # -- CEC wake confirmation can take up to
        # wake_verify_attempts * wake_verify_delay_s, and the couch
        # activation the user actually sees must not wait on it. Reports
        # the confirmed/unconfirmed outcome to the "cec" health component
        # once known, superseding the optimistic "wake + active-source
        # sent" set by the caller.
        async def _verify() -> None:
            unconfirmed = await cec_control.wake_and_verify(
                adapter,
                cec.standby_targets,
                self.health,
                attempts=cec.wake_verify_attempts,
                delay_s=cec.wake_verify_delay_s,
            )
            if unconfirmed:
                self.health.failed(
                    "cec",
                    f"wake unconfirmed for address(es) {unconfirmed}",
                    "target(s) may still be off after retries",
                )
            else:
                self.health.ok("cec", "wake confirmed for all targets")

        self.cec_wake_verify_task = supervise("cec_wake_verify", _verify(), self.health)

    async def _wake_and_select_input(self, adapter: str, cec: CecConfig) -> None:
        # The returned retry-loop task is kept, so the exit cancels it.
        self.cec_retry_task = await cec_control.wake_and_select_input(
            adapter,
            cec.active_source_phys_addr or None,
            self.health,
            wake_delay_s=cec.wake_delay_s,
            retries=cec.active_source_retries,
            retry_delay_s=cec.active_source_retry_delay_s,
            wake_targets=cec.standby_targets,
        )

    async def _standby(self) -> None:
        cec = self._cec()
        if cec.enabled and cec.power_off_on_teardown:
            adapter = await self._adapter(cec)
            if adapter is not None:
                await cec_control.standby_and_verify(
                    adapter,
                    cec.standby_targets,
                    self.health,
                    phys_addr=cec.active_source_phys_addr or None,
                    attempts=cec.standby_verify_attempts,
                    delay_s=cec.standby_verify_delay_s,
                )

    async def enter(self, device_id: str) -> None:
        cec = self._cec()
        adapter = None
        tv_on = False
        if cec.enabled:
            adapter = await self._adapter(cec)
            if adapter is None:
                self.health.failed("cec", "CEC enabled but no adapter found at activation time")
            else:
                tv_on = await cec_control.power_status(adapter, 0) == "on"
        if tv_on:
            # TV already on: give its HDMI input a signal BEFORE switching
            # to it. Switching first left the TV on an input with no signal
            # for ~5s, and the TV went to <Standby> (CEC monitor 2026-12-04).
            await display_actions.activate_couch(self._display(), self.health, settle_s=0.0)
        if adapter is not None:
            await self._wake_and_select_input(adapter, cec)
            self.health.ok("cec", "wake + active-source sent")
            self._start_follower(adapter, cec)
            self._spawn_wake_verify(adapter, cec)
        if not tv_on:
            await display_actions.activate_couch(self._display(), self.health)
        self._start_guard()

    async def stop_watchers(self) -> None:
        self._stop_guard()
        self._stop_follower()
        if self.cec_retry_task is not None:
            self.cec_retry_task.cancel()
            self.cec_retry_task = None
        if self.cec_wake_verify_task is not None:
            self.cec_wake_verify_task.cancel()
            self.cec_wake_verify_task = None

    async def exit(self) -> None:
        if await display_actions.activate_desk(self._display(), self.health) is False:
            raise ActivationError("display", f"desk output {self._display().desk_port} did not come up")

    async def exit_late(self) -> None:
        # TV standby is best effort and can take a long time (up to
        # standby_verify_attempts * standby_verify_delay_s for each target,
        # ~30 s live on 2026-08-22). The switch that matters each time
        # (monitor, audio, lock) must not wait for it.
        await self._standby()

    async def idle_enter(self) -> None:
        # Owner absent, game still running: TV standby, WITHOUT a change of
        # the display layout. A reconnect then resumes at once.
        if self.follower is not None:
            self.follower.power_on = False
        await self._standby()

    async def idle_exit(self) -> None:
        cec = self._cec()
        if cec.enabled:
            adapter = await self._adapter(cec)
            if adapter is not None:
                await self._wake_and_select_input(adapter, cec)
                if self.follower is not None and self.follower.running:
                    self.follower.power_on = True
                    self.follower.restart_guard()
                else:
                    self._start_follower(adapter, cec)
                self._spawn_wake_verify(adapter, cec)

    async def live_mode(self):
        return await display_actions.detect_active_mode(self._display())

    async def fix_mixed_layout(self) -> None:
        await display_actions.activate_desk(self._display(), self.health)


class SoundAction(_Base):
    name = "sound"
    phase = "sound"

    async def enter(self, device_id: str) -> None:
        await audio_actions.activate_couch(self._fresh().audio, self.health)

    async def exit(self) -> None:
        await audio_actions.activate_desk(self._fresh().audio, self.health)


class ControlsAction(_Base):
    """The manual-exit shortcut on the controller."""

    name = "controls"
    phase = "controls"

    def __init__(self, *args, watcher: ManualExitWatcher) -> None:
        super().__init__(*args)
        self.watcher = watcher

    async def enter(self, device_id: str) -> None:
        if self.config.shortcuts.exit_couch_enabled:
            await self.watcher.start(device_id)

    async def stop_watchers(self) -> None:
        await self.watcher.stop()

    async def reconnect(self, device_id: str) -> None:
        # A short disconnect does not end couch mode, but the watcher ended
        # (OSError on the dead node). Start it on the node of the reconnect.
        if self.config.shortcuts.exit_couch_enabled:
            await self.watcher.start(device_id)


class AppAction(_Base):
    """The launched app (Steam Big Picture or a command)."""

    name = "launch"
    phase = "app"
    required = False

    async def enter(self, device_id: str) -> None:
        if self.config.on_connect.run:
            await launchers.launch(self.config.on_connect.run)

    async def exit(self) -> None:
        # In phase `app`, thus BEFORE the display switch: Big Picture that
        # runs across a display-mode change lost the HDMI signal (live
        # 2026-08-22, see launchers.launch_steam_bigpicture()).
        on_connect = self.config.on_connect
        if on_connect.run or on_connect.teardown_command:
            await launchers.exit_launched(
                on_connect.run,
                on_connect.teardown_command,
                steam_background=on_connect.steam_background,
            )

    async def exit_late(self) -> None:
        # After the desk display and audio switch: see
        # launchers.start_steam_background().
        on_connect = self.config.on_connect
        if (
            on_connect.steam_background
            and on_connect.run == "steam-bigpicture"
            and not on_connect.teardown_command
        ):
            await launchers.start_steam_background()

    async def alive(self) -> bool:
        if self.config.on_connect.run:
            return await launchers.is_launch_process_alive(self.config.on_connect.run)
        return True

    async def configured(self) -> bool:
        return bool(self.config.on_connect.run)


def build(
    config: JoystickNotifyConfig,
    health: Health,
    manual_exit_watcher: ManualExitWatcher,
    config_path: Path | None = None,
    owner_is_live: Callable[[str], bool] | None = None,
) -> tuple[list[Action], Probes]:
    args = (config, health, config_path)
    screen = ScreenAction(*args)
    app = AppAction(*args)

    async def is_owner_present(device_id: str) -> bool:
        return owner_present(device_id, owner_is_live)

    async def user_hooks(point: str) -> None:
        # Fresh from disk at each point: a hook changed in the wizard
        # applies to the next mode change.
        hooks_cfg = config_store.load_or_last_good(config_path).hooks
        commands = getattr(hooks_cfg, point)
        if commands:
            mode = "couch" if point in ("prestart", "poststart") else "desk"
            failed = await hooks_actions.run_phase(point, commands, mode, hooks_cfg.timeout_s)
            if failed:
                health.failed("hooks", f"{len(failed)} {point} hook(s) failed", "; ".join(failed)[:300])
            else:
                health.ok("hooks", f"{point} ok")

    actions: list[Action] = [
        ScreenLockAction(*args),
        NotificationsAction(*args),
        screen,
        SoundAction(*args),
        ControlsAction(*args, watcher=manual_exit_watcher),
        app,
    ]
    probes = Probes(
        app_alive=app.alive,
        has_app=app.configured,
        owner_present=is_owner_present,
        live_mode=screen.live_mode,
        fix_mixed_layout=screen.fix_mixed_layout,
        user_hooks=user_hooks,
    )
    return actions, probes
