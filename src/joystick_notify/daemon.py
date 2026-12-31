"""Entrypoint: asyncio event loop wiring devices -> debounce -> state
machine -> actions (CEC/display/audio/launch), Health registry startup
checks, and `--doctor` — the one-shot self-test explicitly requested by
the v1 audit, calling the *exact same* check_startup_health() the running
daemon calls at boot, so the self-test can never silently drift out of
sync with what actually gets checked at runtime.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import shutil
import signal
import sys
from pathlib import Path
from typing import Callable

from .actions import session_actions
from .core.activity_gate import ActivityGate
from .config import store as config_store
from .config.schema import JoystickNotifyConfig
from .core.debounce import Debouncer, DeviceEvent
from .devices import cec as cec_discover
from .devices.detect import HidrawLivenessWatcher, UdevWatcher
from .core.event_log import headline
from .core.health import HEARTBEAT_INTERVAL_SECONDS, Health
from .manual_exit import ManualExitWatcher
from .session_env import ensure_session_environment
from .shutdown_watcher import ShutdownWatcher
from .core.supervisor import supervise
from .core.sequencer import Sequencer
from .core.state_machine import ActionHooks, Mode, StateMachine

logger = logging.getLogger(__name__)

REQUIRED_BINARIES = ["kscreen-doctor", "pactl"]


def check_startup_health(config: JoystickNotifyConfig, health: Health) -> bool:
    """The pre-flight check requested by the v1 audit: required binaries
    exist, CEC adapter presence (if CEC is enabled), config is loadable.
    Called by both --doctor and daemon startup — see module docstring.
    """
    ok = True
    for binary in REQUIRED_BINARIES:
        if shutil.which(binary) is None:
            health.failed("deps", f"{binary} not found")
            ok = False
    if ok:
        health.ok("deps", "all required binaries present")

    if config.cec.enabled:
        if shutil.which("cec-ctl") is None:
            health.failed("deps", "cec-ctl not found but CEC is enabled in config")
            ok = False
        elif not cec_discover.discover_adapters():
            health.failed("cec", "CEC enabled in config but no /dev/cec* device found")
            ok = False
        else:
            health.ok("cec", "adapter present")
    else:
        # No CEC configured is a complete, valid, first-class end state —
        # not degraded, not failed. See plans/joystick-notify-v2.md's CEC
        # detection strategy section.
        health.ok("cec", "CEC disabled in config")

    if not config.configured:
        health.degraded("wizard", "not yet configured — open the wizard to finish setup")

    return ok


async def _forward_to_state_machine(
    sm: StateMachine, event: DeviceEvent, config_path: Path | None
) -> None:
    """Auto-switch gate between the debounced/trusted device event stream
    and the state machine: re-reads config.auto_switch_enabled fresh from
    disk on every single event, rather than trusting a value cached at
    daemon startup. This is deliberate, not an oversight -- the daemon and
    wizard are separate concerns sharing one process, but the tray (a
    genuinely separate OS process) has no shared memory with either one,
    and toggling "auto-switch" needs to work identically from both the
    tray's right-click menu and the wizard's status page. Both already
    only ever talk to each other through config.toml, so re-reading it
    here (a small, cheap TOML parse) gets a toggle from either source
    applied on the very next controller event, with no IPC/socket needed.

    Disabling auto-switch only ever gates whether a NEW connect/disconnect
    event reaches the state machine -- it deliberately does not touch a
    couch session already in progress (owner-watch teardown, idle
    timeout, the manual-exit shortcut, or the wizard's manual mode-switch
    buttons all keep working exactly as before). "Stop reacting to the
    controller" is the whole and only meaning of the toggle.
    """
    if not config_store.load_or_last_good(config_path).auto_switch_enabled:
        logger.info(
            "daemon: auto-switch disabled, ignoring %s event for %s", event.kind.value, event.device_id
        )
        return
    await sm.handle_device_event(event)


def build_hooks(
    config: JoystickNotifyConfig,
    health: Health,
    manual_exit_watcher: ManualExitWatcher,
    config_path: Path | None = None,
    owner_is_live: Callable[[str], bool] | None = None,
) -> ActionHooks:
    """Gives the actions to the core sequencer. The step order is in
    core/sequencer.py, not here (core/CONTRACT.md)."""
    actions, probes = session_actions.build(config, health, manual_exit_watcher, config_path, owner_is_live)
    return Sequencer(actions, health, probes).hooks()


async def run_daemon(config_path: Path | None = None) -> None:
    config = config_store.load_or_last_good(config_path)
    health = Health()
    check_startup_health(config, health)

    # `sm` doesn't exist yet at the line below, but this callback isn't
    # actually invoked until a shortcut fires later, well after `sm` is
    # assigned — Python closures resolve free variables at call time, not
    # definition time, so this forward reference is safe.
    async def on_manual_exit() -> None:
        await sm.force_exit_to_desk()

    manual_exit_watcher = ManualExitWatcher(
        on_manual_exit,
        health,
        buttons=config.shortcuts.exit_couch_buttons,
        hold_seconds=config.shortcuts.exit_couch_hold_seconds,
    )

    # liveness_watcher is created below, once the debouncer it feeds exists;
    # the lambda is only called from the owner-watch loop, after that.
    hooks = build_hooks(
        config, health, manual_exit_watcher, config_path,
        owner_is_live=lambda device_id: liveness_watcher.is_live(device_id),
    )
    sm = StateMachine(
        hooks,
        health,
        disconnect_grace_s=config.timing.disconnect_grace_s,
        launch_startup_grace_s=config.timing.launch_startup_grace_s,
        idle_after_s=config.idle.idle_after_s,
        poll_interval_s=config.timing.poll_interval_s,
        wait_for_game_on_disconnect=config.idle.wait_for_game,
        screensaver_enabled=config.idle.screensaver_enabled,
    )

    # Correct self.mode against live display hardware before anything else
    # runs -- self.mode defaults to DESK regardless of reality, and a
    # daemon restart mid-couch-session must not leave the wizard
    # confidently wrong about which mode is actually active (see
    # StateMachine.reconcile_startup_mode's docstring).
    await sm.reconcile_startup_mode()

    # If the configured game is already running right now, that's direct
    # evidence of a restart mid-session (see StateMachine's docstring) --
    # arm a resync watch before any device events start flowing.
    await sm.check_for_stale_session_at_startup()

    # Mirror of reconcile_startup_mode() above: that one fixes a bad
    # display state discovered on the way up after a reboot, this one
    # prevents it from being left behind on the way down in the first
    # place. Opt-in (config.shutdown.enabled) -- see ShutdownConfig's
    # docstring for why a fresh/undeployed host must not silently start
    # intercepting shutdown.
    shutdown_watcher_task: asyncio.Task | None = None
    if config.shutdown.enabled:
        shutdown_watcher = ShutdownWatcher(
            sm.force_exit_to_desk,
            lambda: sm.mode == Mode.COUCH,
            health,
            teardown_timeout_s=config.shutdown.teardown_timeout_s,
        )
        shutdown_watcher_task = supervise("shutdown_watcher", shutdown_watcher.run(), health)

    async def to_state_machine(event: DeviceEvent) -> None:
        await _forward_to_state_machine(sm, event, config_path)

    # Debounce says a signal is stable; the gate says whether it's
    # trustworthy — a device present at startup (or plugged in only to
    # charge) must prove real activity before it can ever trigger a mode
    # switch. See activity_gate.py's module docstring for the real bug
    # this closes (2026-08-21: a stale Puck receiver connection triggered
    # couch mode on daemon startup with nobody touching it).
    gate = ActivityGate(to_state_machine, health)

    async def emit(event: DeviceEvent) -> None:
        await gate.handle(event)

    debouncer = Debouncer(
        emit,
        health,
        default_debounce_ms=config.timing.debounce_default_ms,
        per_class_debounce_ms=config.timing.debounce_per_class_ms,
    )

    udev_watcher = UdevWatcher(debouncer.feed, health)
    udev_watcher.start()
    liveness_watcher = HidrawLivenessWatcher(debouncer.feed, health)
    liveness_watcher.start()

    # The wizard is served from this same process (one package, one daemon
    # process — see plans/joystick-notify-v2.md, "Proposed file/repo
    # organization"): if the daemon isn't running, there's nothing
    # pretending to be configured, and the tray reflects that directly
    # rather than the wizard silently 404ing from a separate process.
    wizard_server = None
    wizard_task: asyncio.Task | None = None
    try:
        import uvicorn

        from .wizard import auth as wizard_auth
        from .wizard.server import create_app

        creds = wizard_auth.load_credentials()
        wizard_auth.validate_bind_address(config.wizard.bind_address, has_credentials=creds is not None)
        uvicorn_config = uvicorn.Config(
            create_app(sm, health), host=config.wizard.bind_address, port=config.wizard.port, log_level="warning"
        )
        wizard_server = uvicorn.Server(uvicorn_config)
        wizard_server.install_signal_handlers = lambda: None  # daemon owns SIGTERM/SIGINT, not uvicorn
        wizard_task = supervise("wizard", wizard_server.serve(), health)
        health.ok("wizard", f"listening on {config.wizard.bind_address}:{config.wizard.port}")
    except ValueError as e:
        # Refused bind (LAN address with no password configured) — loud,
        # not a silent fallback to loopback.
        health.failed("wizard", "refused to start", str(e))
        logger.error("daemon: wizard server refused to start: %s", e)
    except Exception as e:
        health.failed("wizard", "failed to start embedded wizard server", str(e))
        logger.exception("daemon: wizard server failed to start")

    stop_event = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass  # signal handlers unsupported on this platform (e.g. some test runners)

    headline(logger, "daemon: started, mode=%s configured=%s", sm.mode.value, config.configured)
    try:
        while not stop_event.is_set():
            health.heartbeat()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        headline(logger, "daemon: shutting down")
        udev_watcher.stop()
        await liveness_watcher.stop()
        await debouncer.aclose()
        await gate.aclose()
        await sm.aclose()
        await manual_exit_watcher.stop()
        if shutdown_watcher_task is not None:
            shutdown_watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await shutdown_watcher_task
        if wizard_server is not None:
            wizard_server.should_exit = True
        if wizard_task is not None:
            try:
                await asyncio.wait_for(wizard_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                wizard_task.cancel()


def run_doctor(config: JoystickNotifyConfig, health: Health) -> int:
    ok = check_startup_health(config, health)
    for name, status in sorted(health.all().items()):
        marker = {"ok": "OK", "degraded": "WARN", "failed": "FAIL"}[status.status.value]
        print(f"[{marker:4}] {name}: {status.reason}" + (f" ({status.detail})" if status.detail else ""))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ensure_session_environment()

    parser = argparse.ArgumentParser(prog="jn-daemon")
    parser.add_argument("--doctor", action="store_true", help="one-shot self-test; exit non-zero on failure")
    parser.add_argument(
        "--install-api-token",
        type=str,
        default=None,
        metavar="TOKEN",
        help="persist an externally-generated API token's hash (out-of-band provisioning, e.g. ansible) and exit",
    )
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    if args.install_api_token is not None:
        from .wizard.auth import install_api_token

        install_api_token(args.install_api_token)
        return 0

    log_format = "%(asctime)s %(name)s %(levelname)s %(message)s"
    logging.basicConfig(level=args.log_level, format=log_format)

    # Always write to a fixed, discoverable location regardless of how the
    # process is launched (systemd unit, manual shell, nohup'd background
    # process) -- requested directly after live troubleshooting made clear
    # that ad hoc log file locations chosen per-launch aren't discoverable.
    from .core.health import default_state_dir

    log_dir = default_state_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    # RotatingFileHandler, not a plain FileHandler: this is a long-running
    # systemd user service with no external log rotation configured for it
    # (unlike journald, which the ExecStart's stdout/stderr already flow
    # through) -- a plain FileHandler grows daemon.log forever.
    from logging.handlers import RotatingFileHandler

    file_handler = RotatingFileHandler(
        log_dir / "daemon.log", maxBytes=10 * 1024 * 1024, backupCount=3
    )
    file_handler.setFormatter(logging.Formatter(log_format))
    logging.getLogger().addHandler(file_handler)

    # Bounded, cross-process-readable event log (INFO+ only) for the
    # wizard's "what just happened" view -- see event_log.py.
    from .core.event_log import EventLogHandler

    logging.getLogger("joystick_notify").addHandler(EventLogHandler())

    config_path = Path(args.config) if args.config else None
    config = config_store.load_or_last_good(config_path)

    if args.doctor:
        return run_doctor(config, Health())

    try:
        asyncio.run(run_daemon(config_path))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
