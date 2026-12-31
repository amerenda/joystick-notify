import asyncio

from joystick_notify.actions.cec_control import parse_power_status
from joystick_notify.devices.cec import (
    find_audio_system_target,
    get_own_physical_address,
    get_topology,
    parse_own_physical_address,
    parse_topology,
)
from joystick_notify.core.health import Health, Status
from pathlib import Path


DRIVER_INFO_SAMPLE = """\
Driver Info:
	API Version                 : 6.1.0
	Driver                      : cec-gpio
	Capabilities                : 0x0000043f
		Physical Address
		Logical Addresses
	Physical Address             : 4.0.0.0
	Logical Address Mask         : 0x0000
Topology:
	System Information for device 0 (TV):
		Physical Address                    : 0.0.0.0
		OSD Name                            : LG OLED
	System Information for device 5 (Audio System):
		Physical Address                    : 3.0.0.0
		OSD Name                            : Receiver
"""


def test_parse_own_physical_address_takes_first_match_not_topology():
    # Regression test for v1's real 2026-08-16 bug: a naive scan of the
    # whole output for any dotted-quad after "Playback" would have picked up
    # a different device entirely if one existed below. The first "Physical
    # Address" line (Driver Info block) must win.
    assert parse_own_physical_address(DRIVER_INFO_SAMPLE) == "4.0.0.0"


def test_parse_own_physical_address_skips_bare_capability_bullet():
    output = "Capabilities:\n\tPhysical Address\n\tLogical Addresses\nPhysical Address             : 2.0.0.0\n"
    assert parse_own_physical_address(output) == "2.0.0.0"


def test_parse_own_physical_address_none_when_absent():
    assert parse_own_physical_address("no relevant output here") is None


def test_parse_topology_extracts_devices():
    devices = parse_topology(DRIVER_INFO_SAMPLE)
    assert len(devices) == 2
    assert devices[0].logical_address == 0
    assert devices[0].device_type == "TV"
    assert devices[0].phys_addr == "0.0.0.0"
    assert devices[1].device_type == "Audio System"
    assert devices[1].phys_addr == "3.0.0.0"


def test_find_audio_system_target():
    devices = parse_topology(DRIVER_INFO_SAMPLE)
    target = find_audio_system_target(devices)
    assert target is not None
    assert target.logical_address == 5


def test_find_audio_system_target_none_when_no_receiver():
    devices = parse_topology("System Information for device 0 (TV):\n\tPhysical Address : 0.0.0.0\n")
    assert find_audio_system_target(devices) is None


def test_parse_power_status_standby():
    assert parse_power_status("pwr-state: standby") == "standby"


def test_parse_power_status_on():
    assert parse_power_status("pwr-state: on") == "on"


def test_parse_power_status_unknown_on_garbage():
    assert parse_power_status("no meaningful output") == "unknown"


class _FakeProc:
    def __init__(self, out: bytes, returncode: int = 0):
        self._out = out
        self.returncode = returncode

    async def communicate(self):
        return self._out, b""


def test_get_topology_parses_real_subprocess_output(monkeypatch):
    async def fake_exec(*args, **kwargs):
        assert args[0] == "cec-ctl"
        return _FakeProc(DRIVER_INFO_SAMPLE.encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    devices = asyncio.run(get_topology("/dev/cec0"))
    assert len(devices) == 2
    assert devices[0].device_type == "TV"


def test_get_topology_returns_empty_when_cec_ctl_missing(monkeypatch):
    async def fake_exec(*args, **kwargs):
        raise FileNotFoundError("cec-ctl not found")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(get_topology(None)) == []


def test_get_topology_returns_empty_on_nonzero_exit(monkeypatch):
    async def fake_exec(*args, **kwargs):
        return _FakeProc(b"some error", returncode=1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(get_topology("/dev/cec0")) == []


def test_get_own_physical_address_parses_driver_info_block(monkeypatch):
    # The wizard's active-source picker needs this to offer the adapter's
    # own claimed address as a one-click choice -- e.g. Alex's dongle
    # sits inline in the video path and auto-claims 4.0.0.0 at boot, but
    # nothing surfaced that value anywhere outside the boot-time log
    # before this.
    async def fake_exec(*args, **kwargs):
        assert args[0] == "cec-ctl"
        return _FakeProc(DRIVER_INFO_SAMPLE.encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(get_own_physical_address("/dev/cec0")) == "4.0.0.0"


def test_get_own_physical_address_none_when_cec_ctl_missing(monkeypatch):
    async def fake_exec(*args, **kwargs):
        raise FileNotFoundError("cec-ctl not found")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(get_own_physical_address(None)) is None


def test_standby_and_verify_logs_warning_when_unconfirmed(tmp_path, caplog):
    # Direct regression test: the final degraded outcome previously had no
    # log line of its own -- only the per-attempt INFO lines and a silent
    # Health.degraded() call -- so it never showed up in the event log at
    # a level anyone would notice while troubleshooting "TV didn't turn off."
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        return 0, "pwr-state: on"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        with caplog.at_level("WARNING", logger="joystick_notify.actions.cec_control"):
            asyncio.run(cec_control.standby_and_verify(None, [0, 5], health, attempts=1, delay_s=0))
        assert any("unconfirmed" in r.message for r in caplog.records)
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_reports_ok_on_separate_component_when_unconfirmed(tmp_path):
    # Direct regression test: this used to report health.degraded("cec", ...)
    # -- the SAME component name check_startup_health()/ensure_adapter()
    # use for "is the adapter/driver present" -- so a TV simply not
    # responding to standby (a real, common CEC quirk, not a daemon
    # problem) made the whole daemon look unhealthy. It's now a separate
    # "cec_standby" component, reported ok() rather than degraded() per
    # explicit feedback: this isn't the kind of thing that should read as
    # "unhealthy" the way a missing adapter/driver is.
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        # Simulate cec-ctl always reporting "on" (never confirms standby).
        return 0, "pwr-state: on"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.standby_and_verify(None, [0, 5], health, attempts=1, delay_s=0)
        )
        assert unconfirmed == [0, 5]
        assert health.get("cec") is None  # adapter-presence component untouched
        status = health.get("cec_standby")
        assert status is not None
        assert status.status == Status.OK
        assert "unconfirmed" in status.reason
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_reports_ok_on_separate_component_when_confirmed(tmp_path):
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.standby_and_verify(None, [0, 5], health, attempts=1, delay_s=0)
        )
        assert unconfirmed == []
        assert health.get("cec") is None
        status = health.get("cec_standby")
        assert status is not None
        assert status.status == Status.OK
        assert "confirmed" in status.reason
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_reclaims_active_source_before_every_attempt_when_phys_addr_set(tmp_path):
    # Direct regression test for the real root cause found live 2026-08-22:
    # this TV (and independently the receiver) silently no-op <Standby>
    # from a device they no longer consider the Active Source -- a plain
    # `--standby` Tx's OK at the bus level but produces zero power-state
    # change, while the exact same Standby immediately preceded by
    # reclaiming Active Source (Set Stream Path + Active Source) reliably
    # works. Reclaiming must happen before EVERY attempt, not just once,
    # since another CEC device on the bus (an Nvidia Shield here) can
    # reclaim Active Source again mid-session.
    from joystick_notify.actions import cec_control

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, "pwr-state: on"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        asyncio.run(
            cec_control.standby_and_verify(
                None, [0], health, phys_addr="3.2.0.0", attempts=2, delay_s=0
            )
        )
        # Each attempt: set-stream-path, active-source, standby, then the
        # power-status poll -- 4 commands per attempt, 2 attempts = 8.
        assert len(calls) == 8
        opcodes = [next(a for a in cmd if a.startswith("--") and a != "--to") for cmd in calls]
        assert opcodes == [
            "--set-stream-path", "--active-source", "--standby", "--give-device-power-status",
            "--set-stream-path", "--active-source", "--standby", "--give-device-power-status",
        ]
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_skips_reclaim_when_no_phys_addr_configured(tmp_path):
    from joystick_notify.actions import cec_control

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        asyncio.run(cec_control.standby_and_verify(None, [0], health, attempts=1, delay_s=0))
        # Just --standby then the power-status poll -- no reclaim commands.
        assert len(calls) == 2
        assert "--standby" in calls[0]
        assert "--give-device-power-status" in calls[1]
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_broadcasts_standby_instead_of_unicast_per_target(tmp_path):
    # Direct regression test for the real root cause found live 2026-08-22:
    # a real receiver on the bus Tx's-OK a unicast <Standby> addressed
    # directly to its own logical address but silently never acts on it,
    # while the exact same command broadcast to "all" (address 15) is
    # honored within about a second. Standby must always be broadcast, not
    # addressed to each target individually.
    from joystick_notify.actions import cec_control

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        asyncio.run(cec_control.standby_and_verify(None, [0, 5], health, attempts=1, delay_s=0))

        standby_calls = [c for c in calls if "--standby" in c]
        assert len(standby_calls) == 1  # one broadcast, not one per target
        assert standby_calls[0][standby_calls[0].index("--to") + 1] == "15"
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_checks_all_pending_targets_every_round_not_sequentially(tmp_path):
    # Direct regression test: the old per-target loop exhausted one
    # target's ENTIRE attempts*delay_s budget before even starting the
    # next -- a receiver stuck "unconfirmed" for its full window meant the
    # TV's own check didn't start until that was over. Both must be
    # checked within the same round, and a target that confirms early
    # must stop being polled while the other keeps retrying.
    from joystick_notify.actions import cec_control

    status_by_addr = {0: iter(["standby", "standby"]), 5: iter(["on", "on"])}
    poll_calls = []

    async def fake_run(cmd, timeout=5.0):
        if "--give-device-power-status" in cmd:
            addr = int(cmd[cmd.index("--to") + 1])
            poll_calls.append(addr)
            return 0, f"pwr-state: {next(status_by_addr[addr])}"
        return 0, ""

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.standby_and_verify(None, [0, 5], health, attempts=2, delay_s=0)
        )
        # Both targets checked in round 1 (neither confirmed yet), then
        # only addr 5 checked again in round 2 (0 already confirmed).
        assert poll_calls == [0, 5, 5]
        assert unconfirmed == [5]
    finally:
        cec_control._run = orig_run


def test_wake_non_tv_targets_sends_system_audio_mode_request_skips_tv():
    # Direct regression test for the real root cause found live 2026-08-29:
    # a receiver put into standby by standby_and_verify() never woke back
    # up from Active Source/Set Stream Path alone -- nothing ever sent it
    # an explicit wake. <System Audio Mode Request> is the spec-correct
    # message an Audio System device must power on in response to; the TV
    # (address 0) is skipped here since image_view_on() already covers it.
    from joystick_notify.actions import cec_control

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, ""

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        asyncio.run(cec_control.wake_non_tv_targets(None, "3.2.0.0", [0, 5]))
        sysaud_calls = [c for c in calls if "--system-audio-mode-request" in c]
        assert len(sysaud_calls) == 1
        assert sysaud_calls[0][sysaud_calls[0].index("--to") + 1] == "5"
        assert "phys-addr=3.2.0.0" in sysaud_calls[0]
    finally:
        cec_control._run = orig_run


def test_wake_and_select_input_wakes_non_tv_targets_before_active_source():
    from joystick_notify.actions import cec_control
    from joystick_notify.core.health import Health

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, ""

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path("/tmp") / "wake_test_health.json")
        asyncio.run(
            cec_control.wake_and_select_input(
                None, "3.2.0.0", health, retries=0, wake_targets=[0, 5]
            )
        )
        opcodes = [
            "--system-audio-mode-request" if "--system-audio-mode-request" in c else
            "--active-source" if "--active-source" in c else
            "--set-stream-path" if "--set-stream-path" in c else
            "--image-view-on" if "--image-view-on" in c else "?"
            for c in calls
        ]
        assert opcodes.index("--system-audio-mode-request") < opcodes.index("--active-source")
    finally:
        cec_control._run = orig_run


def _fake_run_with_power(states: dict[str, str], calls: list):
    """cec-ctl stand-in: answers --give-device-power-status per logical
    address from `states`, empty output for everything else."""
    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        if "--give-device-power-status" in cmd:
            addr = cmd[cmd.index("--to") + 1]
            return 0, f"pwr-state: {states.get(addr, 'standby')}"
        return 0, ""
    return fake_run


def test_wake_and_select_input_only_switches_input_when_tv_already_on(tmp_path):
    from joystick_notify.actions import cec_control
    from joystick_notify.core.health import Health

    calls = []
    orig_run = cec_control._run
    cec_control._run = _fake_run_with_power({"0": "on"}, calls)
    try:
        asyncio.run(
            cec_control.wake_and_select_input(
                None, "1.0.0.0", Health(path=tmp_path / "h.json"), retries=0, wake_delay_s=5.0
            )
        )
        assert not any("--image-view-on" in c for c in calls)
        assert any("--active-source" in c for c in calls)
    finally:
        cec_control._run = orig_run


def test_wake_and_select_input_wakes_tv_in_standby(tmp_path):
    from joystick_notify.actions import cec_control
    from joystick_notify.core.health import Health

    calls = []
    orig_run = cec_control._run
    cec_control._run = _fake_run_with_power({"0": "standby"}, calls)
    try:
        asyncio.run(
            cec_control.wake_and_select_input(None, "1.0.0.0", Health(path=tmp_path / "h.json"), retries=0)
        )
        flags = [next((f for f in ("--image-view-on", "--active-source") if f in c), None) for c in calls]
        assert flags.index("--image-view-on") < flags.index("--active-source")
    finally:
        cec_control._run = orig_run


def test_wake_non_tv_targets_selects_arc_input_on_receiver_already_on():
    # The request is also the receiver's input switch to TV/ARC: with it
    # skipped for a receiver that was already on, the receiver stayed on
    # its media input with no sound (2026-12-04).
    from joystick_notify.actions import cec_control

    calls = []
    orig_run = cec_control._run
    cec_control._run = _fake_run_with_power({"5": "on"}, calls)
    try:
        asyncio.run(cec_control.wake_non_tv_targets(None, "1.0.0.0", [0, 5]))
        sysaud = [c for c in calls if "--system-audio-mode-request" in c]
        assert len(sysaud) == 1 and "phys-addr=1.0.0.0" in sysaud[0]
    finally:
        cec_control._run = orig_run


def test_cec_config_default_active_source_guard():
    from joystick_notify.config.schema import CecConfig

    assert CecConfig().active_source_guard_s == 30.0


def test_wake_and_verify_returns_empty_when_confirmed(tmp_path):
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        return 0, "pwr-state: on"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.wake_and_verify(None, [0, 5], health, attempts=1, delay_s=0)
        )
        assert unconfirmed == []
    finally:
        cec_control._run = orig_run


def test_wake_and_verify_returns_unconfirmed_addresses_when_still_off(tmp_path):
    # Direct regression test for the 2026-09-12 MoonDeckBuddy incident:
    # image_view_on() is fire-and-forget, so a dropped/ignored wake frame
    # went completely undetected -- this is what lets the caller (daemon.py)
    # tell "we sent it and it worked" apart from "we sent it and the TV
    # never actually turned on."
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.wake_and_verify(None, [0, 5], health, attempts=1, delay_s=0)
        )
        assert unconfirmed == [0, 5]
    finally:
        cec_control._run = orig_run


def test_wake_and_verify_logs_warning_when_unconfirmed(tmp_path, caplog):
    from joystick_notify.actions import cec_control

    async def fake_run(cmd, timeout=5.0):
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        with caplog.at_level("WARNING", logger="joystick_notify.actions.cec_control"):
            asyncio.run(cec_control.wake_and_verify(None, [0], health, attempts=1, delay_s=0))
        assert any("unconfirmed" in r.message for r in caplog.records)
    finally:
        cec_control._run = orig_run


def test_wake_and_verify_checks_all_pending_targets_every_round_not_sequentially(tmp_path):
    from joystick_notify.actions import cec_control

    call_count = {0: 0, 5: 0}

    async def fake_run(cmd, timeout=5.0):
        addr = int(cmd[cmd.index("--to") + 1])
        call_count[addr] += 1
        # addr 0 confirms on the first poll, addr 5 only on the second.
        if addr == 0 or call_count[addr] >= 2:
            return 0, "pwr-state: on"
        return 0, "pwr-state: standby"

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        unconfirmed = asyncio.run(
            cec_control.wake_and_verify(None, [0, 5], health, attempts=2, delay_s=0)
        )
        assert unconfirmed == []
        assert call_count[0] == 1  # confirmed round 1, never polled again
        assert call_count[5] == 2
    finally:
        cec_control._run = orig_run


def test_standby_and_verify_still_broadcasts_when_targets_empty(tmp_path, caplog):
    # Regression for the 2026-09-26 incident: standby_targets=[] made the
    # verify loop a no-op, so no standby was ever sent and nothing was logged.
    from joystick_notify.actions import cec_control

    calls = []

    async def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        return 0, ""

    orig_run = cec_control._run
    cec_control._run = fake_run
    try:
        health = Health(path=Path(tmp_path) / "health.json")
        with caplog.at_level("WARNING"):
            result = asyncio.run(
                cec_control.standby_and_verify(None, [], health, phys_addr="3.2.0.0", attempts=3, delay_s=0)
            )
        assert result == []
        assert any("--standby" in c and "15" in c for c in calls)
        assert not any("--give-device-power-status" in c for c in calls)
        assert "no standby_targets configured" in caplog.text
    finally:
        cec_control._run = orig_run


def test_topology_timeout_exceeds_real_scan_duration():
    # `cec-ctl -S` measured ~7.4s live on the Pulse-Eight dongle; the old 5s
    # limit made every wizard scan fail with "no devices found".
    from joystick_notify.devices import cec

    assert cec.TOPOLOGY_TIMEOUT_S >= 10.0
