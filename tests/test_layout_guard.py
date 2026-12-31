import asyncio
from pathlib import Path

from joystick_notify.actions import display
from joystick_notify.actions.layout_guard import LayoutGuard
from joystick_notify.config.schema import DisplayConfig
from joystick_notify.core.health import Health


def _out(name, connected=True, enabled=False, priority=2):
    return {"name": name, "connected": connected, "enabled": enabled, "priority": priority}


def test_drift_none_when_only_couch_output_primary():
    kjson = {"outputs": [_out("HDMI-A-1", enabled=True, priority=1), _out("DP-2", priority=1), _out("HDMI-A-2")]}
    assert display.couch_layout_drift(kjson, "HDMI-A-1") is None


def test_drift_lists_other_enabled_outputs():
    # The 2026-12-07 Game Mode state: all three on, CEC link primary.
    kjson = {"outputs": [
        _out("HDMI-A-1", enabled=True, priority=2),
        _out("HDMI-A-2", enabled=True, priority=1),
        _out("DP-2", enabled=True, priority=0),
    ]}
    assert display.couch_layout_drift(kjson, "HDMI-A-1") == ["HDMI-A-2", "DP-2"]


def test_drift_when_couch_output_not_primary_only():
    kjson = {"outputs": [_out("HDMI-A-1", enabled=True, priority=2)]}
    assert display.couch_layout_drift(kjson, "HDMI-A-1") == []


def test_drift_none_when_couch_output_disconnected():
    kjson = {"outputs": [_out("HDMI-A-1", connected=False), _out("DP-2", enabled=True, priority=1)]}
    assert display.couch_layout_drift(kjson, "HDMI-A-1") is None


def _enforce(monkeypatch, tmp_path, kjson):
    calls = []

    async def fake_json():
        return kjson

    async def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        return 0, ""

    monkeypatch.setattr(display, "get_kscreen_json", fake_json)
    monkeypatch.setattr(display, "_run", fake_run)
    config = DisplayConfig()
    config.couch_port = "HDMI-A-1"
    config.couch_mode = "3840x2160@120"
    ran = asyncio.run(display.enforce_couch_layout(config, Health(path=Path(tmp_path) / "h.json")))
    return ran, calls


def test_enforce_restores_couch_only_layout(monkeypatch, tmp_path):
    kjson = {"outputs": [
        _out("HDMI-A-1", enabled=True, priority=2),
        _out("HDMI-A-2", enabled=True, priority=1),
        _out("DP-2", enabled=True, priority=0),
    ]}
    ran, calls = _enforce(monkeypatch, tmp_path, kjson)
    assert ran
    assert calls == [[
        "kscreen-doctor",
        "output.HDMI-A-1.enable",
        "output.HDMI-A-1.priority.1",
        "output.HDMI-A-1.mode.3840x2160@120",
        "output.HDMI-A-1.position.0,0",
        "output.HDMI-A-2.disable",
        "output.DP-2.disable",
    ]]


def test_enforce_does_nothing_when_layout_is_right(monkeypatch, tmp_path):
    kjson = {"outputs": [_out("HDMI-A-1", enabled=True, priority=1), _out("DP-2", priority=1)]}
    ran, calls = _enforce(monkeypatch, tmp_path, kjson)
    assert not ran and calls == []


def test_enforce_does_nothing_when_tv_off(monkeypatch, tmp_path):
    kjson = {"outputs": [_out("HDMI-A-1", connected=False), _out("DP-2", enabled=True, priority=1)]}
    ran, calls = _enforce(monkeypatch, tmp_path, kjson)
    assert not ran and calls == []


def test_guard_runs_enforce_once_after_a_burst():
    calls = []

    async def enforce():
        calls.append(1)

    async def run():
        guard = LayoutGuard(enforce, settle_s=0.05)
        for _ in range(5):
            guard.schedule()
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        guard.stop()

    asyncio.run(run())
    assert calls == [1]


def test_guard_stop_cancels_pending_enforce():
    calls = []

    async def enforce():
        calls.append(1)

    async def run():
        guard = LayoutGuard(enforce, settle_s=0.05)
        guard.schedule()
        guard.stop()
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert calls == []


def test_guard_start_failure_is_not_fatal():
    def broken():
        raise OSError("netlink unavailable")

    async def enforce():
        return None

    async def run():
        guard = LayoutGuard(enforce, monitor_factory=broken)
        assert guard.start() is False
        assert not guard.running
        guard.stop()

    asyncio.run(run())


def test_guard_reacts_to_monitor_events():
    import os

    calls = []

    async def enforce():
        calls.append(1)

    class FakeMonitor:
        def __init__(self):
            self.r, self.w = os.pipe()
            self.events = []

        def start(self):
            pass

        def fileno(self):
            return self.r

        def poll(self, timeout=0):
            if self.events:
                os.read(self.r, 1)
                return self.events.pop(0)
            return None

    mon = FakeMonitor()

    async def run():
        guard = LayoutGuard(enforce, settle_s=0.02, monitor_factory=lambda: mon)
        assert guard.start()
        mon.events.append("change")
        os.write(mon.w, b"x")
        await asyncio.sleep(0.1)
        guard.stop()

    asyncio.run(run())
    os.close(mon.r)
    os.close(mon.w)
    assert calls == [1]
