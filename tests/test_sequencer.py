"""The step order and the failure policy of the core sequencer, with fake
actions (core/CONTRACT.md, sections Sequences and Failure policy)."""
from pathlib import Path

import pytest

from joystick_notify.core.health import Health, Status
from joystick_notify.core.sequencer import Action, Probes, Sequencer
from joystick_notify.core.state_machine import ActivationError, Mode, StateMachine

CALLS = ("enter", "stop_watchers", "exit", "exit_late", "idle_enter", "idle_exit", "reconnect")


def make(calls, name, phase, *, required=True, fail=()):
    class Fake(Action):
        pass

    def method(call):
        async def fn(self, *args):
            calls.append(f"{name}.{call}")
            if call in fail:
                raise OSError(f"{name}.{call}")

        return fn

    for call in CALLS:
        setattr(Fake, call, method(call))
    action = Fake()
    action.name, action.phase, action.required = name, phase, required
    return action


def all_phases(calls, **kwargs):
    # Given to the sequencer in a wrong order on purpose: the core orders them.
    return [
        make(calls, "app", "app", required=False, **kwargs.get("app", {})),
        make(calls, "sound", "sound", **kwargs.get("sound", {})),
        make(calls, "lock", "prepare", **kwargs.get("lock", {})),
        make(calls, "notify", "prepare", **kwargs.get("notify", {})),
        make(calls, "controls", "controls", **kwargs.get("controls", {})),
        make(calls, "screen", "screen", **kwargs.get("screen", {})),
    ]


@pytest.fixture
def health(tmp_path):
    return Health(path=Path(tmp_path) / "health.json")


@pytest.mark.asyncio
async def test_entry_order(health):
    calls = []
    seq = Sequencer(all_phases(calls), health)
    await seq.enter_setup("pad")
    assert calls == ["lock.enter", "notify.enter", "screen.enter", "sound.enter", "controls.enter"]
    await seq.enter_app()
    assert calls[5:] == ["app.enter"]


@pytest.mark.asyncio
async def test_exit_order(health):
    calls = []
    await Sequencer(all_phases(calls), health).exit()
    assert calls == [
        "app.stop_watchers", "controls.stop_watchers", "sound.stop_watchers", "screen.stop_watchers",
        "lock.stop_watchers", "notify.stop_watchers",
        "app.exit", "controls.exit", "screen.exit", "sound.exit", "lock.exit", "notify.exit",
        "app.exit_late", "controls.exit_late", "screen.exit_late", "sound.exit_late",
        "lock.exit_late", "notify.exit_late",
    ]


@pytest.mark.asyncio
async def test_idle_and_reconnect_order(health):
    calls = []
    seq = Sequencer(all_phases(calls), health)
    await seq.idle_enter()
    assert calls == [f"{n}.idle_enter" for n in ("lock", "notify", "screen", "sound", "controls", "app")]
    del calls[:]
    await seq.idle_exit()
    assert calls == [f"{n}.idle_exit" for n in ("app", "controls", "sound", "screen", "lock", "notify")]
    del calls[:]
    await seq.reconnect("pad")
    assert calls == [f"{n}.reconnect" for n in ("lock", "notify", "screen", "sound", "controls", "app")]


@pytest.mark.asyncio
async def test_error_in_a_required_action_stops_the_entry(health):
    calls = []
    seq = Sequencer(all_phases(calls, screen={"fail": ("enter",)}), health)
    with pytest.raises(OSError):
        await seq.enter_setup("pad")
    assert calls == ["lock.enter", "notify.enter", "screen.enter"]


@pytest.mark.asyncio
async def test_error_in_an_action_that_is_not_required_is_reported_and_the_entry_continues(health):
    calls = []
    actions = all_phases(calls, notify={"fail": ("enter",)}, app={"fail": ("enter",)})
    next(a for a in actions if a.name == "notify").required = False
    seq = Sequencer(actions, health)
    await seq.enter_setup("pad")
    assert calls[-1] == "controls.enter"
    assert health.get("state_machine").status == Status.FAILED
    assert health.get("state_machine").reason == "notify failed"
    await seq.enter_app()
    assert health.get("state_machine").reason == "app failed"


@pytest.mark.asyncio
async def test_activation_error_names_the_health_component(health):
    class Display(Action):
        name, phase, required = "display", "app", False

        async def enter(self, device_id):
            raise ActivationError("display", "no output")

    await Sequencer([Display()], health).enter_app()
    assert health.get("display").reason == "no output"


@pytest.mark.asyncio
async def test_each_exit_step_runs_after_an_error_and_the_first_error_is_raised(health):
    calls = []
    seq = Sequencer(
        all_phases(calls, controls={"fail": ("stop_watchers",)}, app={"fail": ("exit",)}, screen={"fail": ("exit_late",)}),
        health,
    )
    with pytest.raises(OSError, match="controls.stop_watchers"):
        await seq.exit()
    assert len(calls) == 18


@pytest.mark.parametrize(
    "name,phase,required",
    [("", "screen", True), ("x", "video", True), ("x", "app", True)],
)
def test_a_wrong_action_is_refused(health, name, phase, required):
    calls = []
    with pytest.raises(ValueError):
        Sequencer([make(calls, name, phase, required=required)], health)


def test_two_actions_with_the_same_name_are_refused(health):
    calls = []
    with pytest.raises(ValueError):
        Sequencer([make(calls, "x", "screen"), make(calls, "x", "sound")], health)


@pytest.mark.asyncio
async def test_state_machine_runs_the_sequences_with_the_user_hooks(health):
    calls = []

    async def user_hooks(point):
        calls.append(point)

    seq = Sequencer(all_phases(calls), health, Probes(user_hooks=user_hooks))
    sm = StateMachine(seq.hooks(), health)
    await sm.force_enter_couch()
    assert sm.mode == Mode.COUCH
    assert calls == [
        "prestart", "lock.enter", "notify.enter", "screen.enter", "sound.enter", "controls.enter",
        "app.enter", "poststart",
    ]
    del calls[:]
    await sm.force_exit_to_desk()
    assert sm.mode == Mode.DESK
    assert calls[0] == "preexit" and calls[-1] == "postexit" and len(calls) == 20
    await sm.aclose()


@pytest.mark.asyncio
async def test_failed_entry_runs_the_full_exit(health):
    calls = []
    seq = Sequencer(all_phases(calls, sound={"fail": ("enter",)}), health)
    sm = StateMachine(seq.hooks(), health)
    await sm.force_enter_couch()
    assert sm.mode == Mode.DESK
    assert "controls.enter" not in calls and "app.enter" not in calls
    assert [c for c in calls if c.endswith(".exit")] == [
        "app.exit", "controls.exit", "screen.exit", "sound.exit", "lock.exit", "notify.exit",
    ]
    await sm.aclose()
