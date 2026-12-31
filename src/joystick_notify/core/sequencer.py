"""The step order of each mode change. Contract: CONTRACT.md in this folder.

The core owns the order as fixed lists of phases. An action is one object
outside the core: it names its phase and holds its own session state. No
action calls a different action. `Sequencer.hooks()` gives the state machine
its `ActionHooks`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Sequence

from .health import Health
from .state_machine import ActionHooks, ActivationError

logger = logging.getLogger(__name__)

# Entry, in this order. The mode changes to couch after SETUP_PHASES.
SETUP_PHASES = ("prepare", "screen", "sound", "controls")
APP_PHASE = "app"
ENTER_ORDER = SETUP_PHASES + (APP_PHASE,)
# Exit step 1: each action stops its watchers and background tasks.
STOP_ORDER = tuple(reversed(ENTER_ORDER))
# Exit step 2 (`exit`) and step 3 (`exit_late`: slow, after each `exit`).
EXIT_ORDER = ("app", "controls", "screen", "sound", "prepare")
IDLE_ENTER_ORDER = ENTER_ORDER
IDLE_EXIT_ORDER = tuple(reversed(ENTER_ORDER))


class Action:
    """Base class of an action. Override only the calls that the action uses.

    `exit`, `stop_watchers` and `exit_late` must be safe with no `enter`
    before them and when they run two times.
    """

    name: str = ""
    phase: str = ""
    # Entry only. True: an error stops the entry and starts the full exit.
    # False: the error is reported and the entry continues.
    required: bool = True

    async def enter(self, device_id: str) -> None:
        pass

    async def stop_watchers(self) -> None:
        pass

    async def exit(self) -> None:
        pass

    async def exit_late(self) -> None:
        pass

    async def idle_enter(self) -> None:
        pass

    async def idle_exit(self) -> None:
        pass

    async def reconnect(self, device_id: str) -> None:
        pass


@dataclass
class Probes:
    """Facts and calls that the state machine needs from outside the core."""

    # The launched app runs. With no app configured: True.
    app_alive: Optional[Callable[[], Awaitable[bool]]] = None
    has_app: Optional[Callable[[], Awaitable[bool]]] = None
    owner_present: Optional[Callable[[str], Awaitable[bool]]] = None
    # Mode.DESK, Mode.COUCH, MIXED_LAYOUT, or None (not readable).
    live_mode: Optional[Callable[[], Awaitable[object]]] = None
    # Startup, MIXED_LAYOUT: switch only the displays to the desk layout.
    fix_mixed_layout: Optional[Callable[[], Awaitable[None]]] = None
    # Runs the user commands of one point: prestart, poststart, preexit, postexit.
    user_hooks: Optional[Callable[[str], Awaitable[None]]] = None


class Sequencer:
    def __init__(self, actions: Sequence[Action], health: Health, probes: Probes | None = None) -> None:
        names: set[str] = set()
        for action in actions:
            if not action.name or action.name in names:
                raise ValueError(f"action name {action.name!r} is empty or used two times")
            names.add(action.name)
            if action.phase not in ENTER_ORDER:
                raise ValueError(f"action {action.name}: unknown phase {action.phase!r}")
            if action.phase == APP_PHASE and action.required:
                raise ValueError(f"action {action.name}: an action of phase {APP_PHASE!r} cannot be required")
        self._actions = list(actions)
        self._health = health
        self._probes = probes or Probes()
        self._device_id = ""

    def _in(self, order: Sequence[str]) -> list[Action]:
        # Actions of one phase keep the sequence in which the shell gave them.
        return [a for phase in order for a in self._actions if a.phase == phase]

    def _report(self, action: Action, exc: Exception) -> None:
        if isinstance(exc, ActivationError):
            self._health.failed(exc.component, exc.reason, exc.detail)
        else:
            self._health.failed("state_machine", f"{action.name} failed", str(exc))

    async def _enter(self, phases: Sequence[str], device_id: str) -> None:
        for action in self._in(phases):
            try:
                await action.enter(device_id)
            except Exception as e:
                if action.required:
                    raise
                logger.exception("sequencer: entry action %r failed, continuing", action.name)
                self._report(action, e)

    async def enter_setup(self, device_id: str) -> None:
        self._device_id = device_id
        await self._enter(SETUP_PHASES, device_id)

    async def enter_app(self) -> None:
        await self._enter((APP_PHASE,), self._device_id)

    async def exit(self) -> None:
        """Each step runs, also after an error in an earlier step. The first
        error is raised at the end: the state machine then knows that the
        exit is incomplete and can repeat it."""
        errors: list[Exception] = []

        async def step(action: Action, call: str) -> None:
            try:
                await getattr(action, call)()
            except Exception as e:
                logger.exception("sequencer: exit step %s.%s failed, continuing", action.name, call)
                errors.append(e)

        for action in self._in(STOP_ORDER):
            await step(action, "stop_watchers")
        for action in self._in(EXIT_ORDER):
            await step(action, "exit")
        for action in self._in(EXIT_ORDER):
            await step(action, "exit_late")
        if errors:
            raise errors[0]

    async def idle_enter(self) -> None:
        for action in self._in(IDLE_ENTER_ORDER):
            await action.idle_enter()

    async def idle_exit(self) -> None:
        for action in self._in(IDLE_EXIT_ORDER):
            await action.idle_exit()

    async def reconnect(self, device_id: str) -> None:
        for action in self._in(ENTER_ORDER):
            await action.reconnect(device_id)

    def hooks(self) -> ActionHooks:
        p = self._probes
        return ActionHooks(
            run_hooks=p.user_hooks,
            activate_couch=self.enter_setup,
            activate_desk=self.exit,
            launch=self.enter_app,
            is_launch_process_alive=p.app_alive,
            is_owner_present=p.owner_present,
            on_reconnect_while_couch=self.reconnect,
            has_launch_target=p.has_app,
            enter_couch_idle=self.idle_enter,
            exit_couch_idle=self.idle_exit,
            detect_live_mode=p.live_mode,
            activate_desk_display=p.fix_mixed_layout,
        )
