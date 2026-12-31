import asyncio
from pathlib import Path

from joystick_notify.actions import cec_follower
from joystick_notify.actions.cec_follower import CecFollower, decide, pack_msg, unpack_msg
from joystick_notify.core.health import Health, Status


def test_ioctl_numbers_match_linux_cec_h():
    # _IOWR('a', 5/6, struct cec_msg) with sizeof(struct cec_msg) == 56,
    # _IOW('a', 9, __u32).
    assert cec_follower.CEC_TRANSMIT == 0xC0386105
    assert cec_follower.CEC_RECEIVE == 0xC0386106
    assert cec_follower.CEC_S_MODE == 0x40046109


def test_pack_unpack_round_trip():
    buf = pack_msg(b"\x04\x8f")
    assert len(buf) == cec_follower.CEC_MSG_SIZE
    assert unpack_msg(buf) == (b"\x04\x8f", 0)


def test_unpack_reports_tx_status_of_own_transmit():
    buf = pack_msg(b"\x40\x90\x00")
    buf[50] = 0x01  # tx_status OK
    assert unpack_msg(buf) == (b"\x40\x90\x00", 1)


def test_power_status_request_gets_on_reply_addressed_back_to_tv():
    # TV (0) asks Playback Device 1 (4): the reply goes 4 -> 0.
    d = decide(b"\x04\x8f", own_phys_addr="1.0.0.0", power_on=True, guard_active=False)
    assert d.reply == b"\x40\x90\x00"
    assert not d.reassert


def test_power_status_reply_is_standby_while_couch_idle():
    d = decide(b"\x04\x8f", own_phys_addr="1.0.0.0", power_on=False, guard_active=False)
    assert d.reply == b"\x40\x90\x01"


def test_broadcast_power_status_request_is_ignored():
    d = decide(b"\x0f\x8f", own_phys_addr="1.0.0.0", power_on=True, guard_active=False)
    assert d.reply is None


def test_foreign_active_source_in_guard_window_triggers_reassert():
    # Shield (logical 11) claims 3.1.0.0, as seen live 2026-12-04.
    d = decide(b"\xbf\x82\x31\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert d.reassert
    assert d.other_phys_addr == "3.1.0.0"


def test_foreign_active_source_after_guard_window_is_left_alone():
    d = decide(b"\xbf\x82\x31\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=False)
    assert not d.reassert


def test_own_active_source_does_not_trigger_reassert():
    d = decide(b"\x4f\x82\x10\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert not d.reassert


def test_poll_message_is_ignored():
    d = decide(b"\x04", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert d.reply is None and not d.reassert


def test_reassert_is_rate_limited(tmp_path):
    now = [100.0]
    calls = []

    async def reassert():
        calls.append(now[0])

    async def run():
        follower = CecFollower(
            "/dev/null", "1.0.0.0", reassert, Health(path=tmp_path / "h.json"), guard_s=30.0, clock=lambda: now[0]
        )
        follower.restart_guard()
        follower.handle(b"\xbf\x82\x31\x00")
        follower.handle(b"\xbf\x82\x31\x00")  # same instant: rate-limited
        now[0] += cec_follower.REASSERT_MIN_INTERVAL_S
        follower.handle(b"\xbf\x82\x31\x00")
        now[0] += 31.0  # guard window over
        follower.handle(b"\xbf\x82\x31\x00")
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert len(calls) == 2


def test_start_fails_cleanly_without_adapter(tmp_path):
    health = Health(path=tmp_path / "h.json")

    async def noop():
        return None

    async def run():
        follower = CecFollower(str(tmp_path / "no-cec-device"), "1.0.0.0", noop, health)
        assert follower.start() is False
        assert not follower.running
        follower.stop()  # no-op when never started

    asyncio.run(run())
    status = health.get(cec_follower.HEALTH_COMPONENT)
    assert status is not None and status.status == Status.FAILED


def test_receiver_routing_to_media_input_triggers_reassert():
    # Receiver (5) reports its route to 3.1.0.0 (Shield on its input 1).
    d = decide(b"\x5f\x81\x31\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert d.reassert
    assert d.other_phys_addr == "3.1.0.0"


def test_routing_change_to_device_behind_switch_triggers_reassert():
    d = decide(b"\x0f\x80\x10\x00\x31\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert d.reassert
    assert d.other_phys_addr == "3.1.0.0"


def test_routing_to_top_level_address_is_left_alone():
    # 3.0.0.0 is the receiver's own TV/ARC input: our request's result.
    d = decide(b"\x5f\x81\x30\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=True)
    assert not d.reassert


def test_routing_outside_guard_window_is_left_alone():
    d = decide(b"\x5f\x81\x31\x00", own_phys_addr="1.0.0.0", power_on=True, guard_active=False)
    assert not d.reassert
