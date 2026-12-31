"""Couch-mode CEC follower on the kernel CEC API (/dev/cecN).

cec_control.py only transmits, through short cec-ctl runs. With no
follower on the adapter, the kernel answers each message it does not
handle itself with <Feature Abort> -- including the TV's <Give Device Power
Status>, so the TV saw this PC as a source with no power state. Nothing
listened for other devices' <Active Source> either: a media player that
woke a few seconds after couch entry took the TV input after the bounded
re-assert retries were done (CEC monitor, 2026-12-04).

CecFollower holds the adapter in initiator+follower mode for the couch
session and:
- answers <Give Device Power Status> with "on", or "standby" while the
  couch session is idle (`power_on = False`);
- in the guard window after start (or after `restart_guard()`), answers an
  <Active Source> from another physical address, or a <Routing Change> /
  <Routing Information> to a device behind a switch (an address like
  3.1.0.0), by running `reassert()` (the daemon sends this PC's <Set Stream
  Path> + <Active Source> and the receiver's <System Audio Mode Request>),
  at most once every REASSERT_MIN_INTERVAL_S. A receiver that came back on
  routed to its media input (3.1.0.0) this way (2026-12-04). Routing to a
  top-level address (3.0.0.0: the receiver's own TV/ARC input) is left
  alone, so the receiver's answer to our request does not loop.
It leaves all other messages alone.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import math
import os
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..core.health import Health

logger = logging.getLogger(__name__)

# struct cec_msg (linux/cec.h): __u64 tx_ts, __u64 rx_ts, __u32 len,
# __u32 timeout, __u32 sequence, __u32 flags, __u8 msg[16], then 7 __u8
# fields (reply, rx_status, tx_status, tx_arb_lost_cnt, tx_nack_cnt,
# tx_low_drive_cnt, tx_error_cnt). 55 bytes, 56 with the u64 alignment.
_MSG_FMT = "=QQIIII16s7B"
_MSG_FIELDS = struct.calcsize(_MSG_FMT)
CEC_MSG_SIZE = 56
_TX_STATUS = 9  # index of tx_status in the unpacked tuple

_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("a") << 8) | nr


CEC_TRANSMIT = _ioc(_IOC_READ | _IOC_WRITE, 5, CEC_MSG_SIZE)
CEC_RECEIVE = _ioc(_IOC_READ | _IOC_WRITE, 6, CEC_MSG_SIZE)
CEC_S_MODE = _ioc(_IOC_WRITE, 9, 4)
CEC_MODE_INITIATOR = 0x1
CEC_MODE_FOLLOWER = 0x1 << 4

CEC_MSG_ROUTING_CHANGE = 0x80
CEC_MSG_ROUTING_INFORMATION = 0x81
CEC_MSG_ACTIVE_SOURCE = 0x82
CEC_MSG_GIVE_DEVICE_POWER_STATUS = 0x8F
CEC_MSG_REPORT_POWER_STATUS = 0x90
POWER_ON = 0x00
POWER_STANDBY = 0x01
BROADCAST = 0xF

REASSERT_MIN_INTERVAL_S = 2.0
HEALTH_COMPONENT = "cec_follower"


def pack_msg(payload: bytes) -> bytearray:
    """A zeroed struct cec_msg with `payload` as msg[0..len)."""
    if len(payload) > 16:
        raise ValueError("CEC message longer than 16 bytes")
    fields = struct.pack(_MSG_FMT, 0, 0, len(payload), 0, 0, 0, payload.ljust(16, b"\0"), 0, 0, 0, 0, 0, 0, 0)
    return bytearray(fields.ljust(CEC_MSG_SIZE, b"\0"))


def unpack_msg(buf: bytes) -> tuple[bytes, int]:
    """Returns (msg bytes, tx_status). tx_status != 0 marks the result of
    one of our own transmits, not a received message."""
    fields = struct.unpack(_MSG_FMT, bytes(buf[:_MSG_FIELDS]))
    length = min(fields[2], 16)
    return fields[6][:length], fields[_TX_STATUS]


def format_phys_addr(hi: int, lo: int) -> str:
    return f"{hi >> 4}.{hi & 0xF}.{lo >> 4}.{lo & 0xF}"


def _behind_switch(hi: int) -> bool:
    """True for an address below a first-level device (x.y.0.0, y != 0)."""
    return (hi & 0xF) != 0


@dataclass
class Decision:
    reply: bytes | None = None
    reassert: bool = False
    other_phys_addr: str | None = None


def decide(msg: bytes, *, own_phys_addr: str, power_on: bool, guard_active: bool) -> Decision:
    """Pure message handling, separate from the device I/O for tests."""
    if len(msg) < 2:
        return Decision()  # a poll message has no opcode
    initiator = msg[0] >> 4
    destination = msg[0] & 0xF
    opcode = msg[1]
    if opcode == CEC_MSG_GIVE_DEVICE_POWER_STATUS and destination != BROADCAST:
        state = POWER_ON if power_on else POWER_STANDBY
        return Decision(reply=bytes([(destination << 4) | initiator, CEC_MSG_REPORT_POWER_STATUS, state]))
    if not guard_active:
        return Decision()
    if opcode == CEC_MSG_ACTIVE_SOURCE and len(msg) >= 4:
        other = format_phys_addr(msg[2], msg[3])
        if other != own_phys_addr:
            return Decision(reassert=True, other_phys_addr=other)
    if opcode == CEC_MSG_ROUTING_INFORMATION and len(msg) >= 4:
        target = (msg[2], msg[3])
    elif opcode == CEC_MSG_ROUTING_CHANGE and len(msg) >= 6:
        target = (msg[4], msg[5])
    else:
        return Decision()
    other = format_phys_addr(*target)
    if other != own_phys_addr and _behind_switch(target[0]):
        return Decision(reassert=True, other_phys_addr=other)
    return Decision()


class CecFollower:
    def __init__(
        self,
        adapter: str,
        phys_addr: str,
        reassert: Callable[[], Awaitable[None]],
        health: Health,
        *,
        guard_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.adapter = adapter
        self.phys_addr = phys_addr
        self.power_on = True
        self._reassert = reassert
        self._health = health
        self._guard_s = guard_s
        self._clock = clock
        self._guard_until = 0.0
        self._last_reassert = -math.inf
        self._fd: int | None = None
        self._tasks: set[asyncio.Task] = set()

    @property
    def running(self) -> bool:
        return self._fd is not None

    def start(self) -> bool:
        try:
            fd = os.open(self.adapter, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            logger.warning("cec: follower could not open %s: %s", self.adapter, exc)
            self._health.failed(HEALTH_COMPONENT, f"cannot open {self.adapter}", str(exc))
            return False
        try:
            fcntl.ioctl(fd, CEC_S_MODE, struct.pack("=I", CEC_MODE_INITIATOR | CEC_MODE_FOLLOWER))
        except OSError as exc:
            os.close(fd)
            logger.warning("cec: follower mode refused on %s: %s", self.adapter, exc)
            self._health.failed(HEALTH_COMPONENT, "follower mode refused", str(exc))
            return False
        self._fd = fd
        self.restart_guard()
        asyncio.get_running_loop().add_reader(fd, self._on_readable)
        logger.info("cec: follower started on %s (phys-addr=%s, guard %.0fs)", self.adapter, self.phys_addr, self._guard_s)
        self._health.ok(HEALTH_COMPONENT, "answering power status, guarding active source")
        return True

    def restart_guard(self) -> None:
        self._guard_until = self._clock() + self._guard_s

    def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            asyncio.get_running_loop().remove_reader(fd)
        except RuntimeError:
            pass  # no running loop (daemon shutdown)
        os.close(fd)
        logger.info("cec: follower stopped")

    def _on_readable(self) -> None:
        while self._fd is not None:
            buf = pack_msg(b"")
            try:
                fcntl.ioctl(self._fd, CEC_RECEIVE, buf, True)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return
                logger.warning("cec: follower receive failed, stopping: %s", exc)
                self._health.failed(HEALTH_COMPONENT, "receive failed", str(exc))
                self.stop()
                return
            msg, tx_status = unpack_msg(buf)
            if tx_status:
                continue  # result of our own transmit
            self.handle(msg)

    def handle(self, msg: bytes) -> None:
        decision = decide(
            msg,
            own_phys_addr=self.phys_addr,
            power_on=self.power_on,
            guard_active=self._clock() < self._guard_until,
        )
        if decision.reply is not None:
            self._transmit(decision.reply)
        if decision.reassert:
            now = self._clock()
            if now - self._last_reassert < REASSERT_MIN_INTERVAL_S:
                return
            self._last_reassert = now
            logger.info(
                "cec: input moved to %s, re-asserting %s", decision.other_phys_addr, self.phys_addr
            )
            task = asyncio.get_running_loop().create_task(self._reassert())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _transmit(self, payload: bytes) -> None:
        if self._fd is None:
            return
        try:
            fcntl.ioctl(self._fd, CEC_TRANSMIT, pack_msg(payload), True)
        except OSError as exc:
            logger.info("cec: follower reply failed: %s", exc)
