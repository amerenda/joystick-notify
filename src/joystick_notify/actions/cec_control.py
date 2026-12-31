"""HDMI-CEC wake/standby orchestration via cec-ctl subprocess calls — ports
lib/cec-control.sh's logic, with the retry loop's cancellation done via a
real asyncio.Task instead of v1's LAST_MODE_FILE polling trick.

v1's cec_wake_and_select_input_best_effort fired its Active-Source
re-assert retries as a detached `&` background job that had to
cooperatively check a file on every iteration to know whether teardown had
already happened (Pattern A from the audit — the exact bug that could
re-wake the TV with no display behind it, fixed 2026-08-19). Here,
`wake_and_select_input()` returns the `asyncio.Task` running that retry
loop; the caller (state_machine's couch->desk transition) cancels it
directly. Cancellation becomes a language feature, not a file both sides
have to remember to check.
"""
from __future__ import annotations

import asyncio
import logging
import re

from ..core.health import Health
from ..core.supervisor import supervise

logger = logging.getLogger(__name__)

CEC_CTL_TIMEOUT_S = 5.0


def _adapter_args(adapter: str | None) -> list[str]:
    return ["-d", adapter] if adapter else []


async def _run(cmd: list[str], timeout: float = CEC_CTL_TIMEOUT_S) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        return -1, "cec-ctl not found"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timeout"
    return proc.returncode, out.decode(errors="replace")


async def image_view_on(adapter: str | None) -> None:
    # cec-ctl has no separate "power-on" opcode; Image View On (One Touch
    # Play) is the standard wake command and is sufficient on its own
    # (confirmed against real hardware 2026-08-16 in v1: TV replied
    # REPORT_POWER_STATUS pwr-state=to-on after --image-view-on alone).
    await _run(["cec-ctl", *_adapter_args(adapter), "--to", "0", "--image-view-on"])


async def set_stream_path_and_active_source(adapter: str | None, phys_addr: str) -> None:
    args = _adapter_args(adapter)
    await _run(["cec-ctl", *args, "--to", "0", "--set-stream-path", f"phys-addr={phys_addr}"])
    await _run(["cec-ctl", *args, "--to", "0", "--active-source", f"phys-addr={phys_addr}"])


async def wake_non_tv_targets(adapter: str | None, phys_addr: str, targets: list[int]) -> None:
    """Explicitly wakes any non-TV standby target (e.g. an AVR/receiver at
    logical address 5) via <System Audio Mode Request>, which — unlike
    <Active Source>/<Set Stream Path> — a powered-down Audio System device
    is spec-required to power on in response to. <Image View On> only
    targets the TV (logical address 0); before this, nothing ever
    explicitly asked a receiver to wake, it was just assumed to infer a
    wake from seeing Active Source broadcasts. Confirmed live 2026-08-29:
    a real receiver, put into standby by our own standby_and_verify(),
    never came back on its own from Active Source/Set Stream Path alone.
    Mirrors standby_and_verify()'s already-configurable `targets` list
    (config.cec.standby_targets) so the same wizard-populated topology
    drives both directions instead of wake staying TV-only forever.

    Sent even when the receiver is already on: the same request also
    switches the receiver to the TV/ARC input (system audio mode). Without
    it a receiver left on another input stays silent (2026-12-04).
    """
    args = _adapter_args(adapter)
    for target in targets:
        if target == 0:
            continue  # TV already handled by image_view_on()
        await _run(["cec-ctl", *args, "--to", str(target), "--system-audio-mode-request", f"phys-addr={phys_addr}"])


async def wake_and_select_input(
    adapter: str | None,
    phys_addr: str | None,
    health: Health,
    *,
    wake_delay_s: float = 0.0,
    retries: int = 2,
    retry_delay_s: float = 4.0,
    wake_targets: list[int] | None = None,
) -> asyncio.Task | None:
    """Sends the initial wake + input select synchronously, then spawns and
    returns a Task running the re-assert retry loop (reclaims input from
    competing CEC devices, e.g. an Nvidia Shield waking and sending its own
    Active Source on cold start). The caller owns cancelling this Task on
    teardown — see state_machine.py's `_transition()`, which cancels the
    "owner_watch" task on every transition; daemon.py wires this the same
    way for the CEC retry task specifically.

    A TV that already reports power "on" gets no <Image View On>: couch
    entry then only switches the input (no off/on cycle, no wake of
    devices that are already up).
    """
    if await power_status(adapter, 0) == "on":
        logger.info("cec: TV already on, input switch only")
    else:
        await image_view_on(adapter)
        if wake_delay_s > 0:
            await asyncio.sleep(wake_delay_s)
    if not phys_addr:
        logger.info("cec: input switch skipped (no physical address configured)")
        return None
    if wake_targets:
        await wake_non_tv_targets(adapter, phys_addr, wake_targets)
    await set_stream_path_and_active_source(adapter, phys_addr)

    if retries <= 0:
        return None

    async def _retry_loop() -> None:
        try:
            for attempt in range(1, retries + 1):
                await asyncio.sleep(retry_delay_s)
                logger.info("cec: active-source re-assert (retry %d/%d) phys-addr=%s", attempt, retries, phys_addr)
                await set_stream_path_and_active_source(adapter, phys_addr)
        except asyncio.CancelledError:
            return

    return supervise("cec_retry_loop", _retry_loop(), health)


_PWR_STATE_RE = re.compile(r"pwr-state\s*:\s*([a-zA-Z-]+)", re.IGNORECASE)


def parse_power_status(output: str) -> str:
    match = _PWR_STATE_RE.search(output)
    if not match:
        return "unknown"
    state = match.group(1).lower()
    if "standby" in state:
        return "standby"
    if state in ("on", "to-on"):
        return "on"
    return "unknown"


async def power_status(adapter: str | None, logical_addr: int) -> str:
    rc, out = await _run(["cec-ctl", *_adapter_args(adapter), "--to", str(logical_addr), "--give-device-power-status"])
    if rc != 0:
        return "unknown"
    return parse_power_status(out)


async def wake_and_verify(
    adapter: str | None,
    targets: list[int],
    health: Health,
    *,
    attempts: int = 5,
    delay_s: float = 2.0,
) -> list[int]:
    """Mirrors standby_and_verify()'s confirm-before-reporting pattern for
    the wake direction. image_view_on()/wake_non_tv_targets() are
    fire-and-forget CEC broadcasts with no acknowledgement that the target
    actually powered on -- confirmed live 2026-09-12 (the MoonDeckBuddy
    incident): health.json's "cec" component reported ok ("wake +
    active-source sent") for an event where the TV never actually turned
    on, because nothing checked. Polls power_status() the same way
    standby_and_verify() does, just for "on" instead of "standby". Returns
    the list of addresses that never confirmed; the caller (daemon.py)
    reports this to the SAME "cec" health component wake_and_select_input()
    already uses (unlike standby_and_verify's separate "cec_standby" --
    a wake failing during couch activation is a real, user-visible problem
    for the session that just started, not best-effort teardown cleanup).
    """
    pending = list(dict.fromkeys(targets))
    for attempt in range(1, attempts + 1):
        if not pending:
            break
        await asyncio.sleep(delay_s)
        still_pending = []
        for addr in pending:
            status = await power_status(adapter, addr)
            if status == "on":
                logger.info("cec: wake confirmed for logical addr %d (attempt %d/%d)", addr, attempt, attempts)
            else:
                logger.info(
                    "cec: wake not yet confirmed for logical addr %d (attempt %d/%d, status=%s)",
                    addr, attempt, attempts, status,
                )
                still_pending.append(addr)
        pending = still_pending
        if 0 in pending and attempt < attempts:
            # One lost frame, or a TV that was still going to standby when
            # the first wake came, must not leave the TV off.
            await image_view_on(adapter)

    unconfirmed = pending
    if unconfirmed:
        logger.warning("cec: wake unconfirmed for address(es) %s, target(s) may still be off", unconfirmed)
    else:
        logger.info("cec: wake confirmed for all targets")
    return unconfirmed


async def standby_and_verify(
    adapter: str | None,
    targets: list[int],
    health: Health,
    *,
    phys_addr: str | None = None,
    attempts: int = 3,
    delay_s: float = 2.0,
) -> list[int]:
    """Send Standby to every target and confirm each one actually reports
    standby before returning — a fire-and-forget standby command can
    silently no-op (v1's rationale, unchanged: a receiver asleep-but-not-
    really, a dropped CEC frame, a device that ignores broadcast standby).
    Returns the list of addresses that never confirmed.

    Broadcasts Standby (to logical address 15/"all") once per attempt,
    rather than unicasting it to each target individually -- root-caused
    live 2026-08-22 against the real receiver on this bus: a unicast
    <Standby> addressed directly to it Tx's OK at the CEC bus level (frame
    ACKed) but is silently ignored at the application layer, forever,
    while the *exact same* command broadcast to "all" was honored within
    about a second. Broadcasting also means every target is checked every
    round instead of exhausting one target's whole retry budget before
    even starting the next -- previously a receiver stuck at "unconfirmed"
    for its full attempts*delay_s window meant the TV's own check didn't
    even start until that was over; now both progress together, and the
    loop exits as soon as everyone still pending has confirmed rather than
    always running every target through the full attempt count.

    Also reclaims Active Source (Set Stream Path + Active Source, same as
    wake_and_select_input()) immediately before every single broadcast,
    not just once up front. Root-caused live 2026-08-22 against the real
    TV after this had been a 100%-reproducible failure for days: it
    silently no-ops <Standby> from a device it no longer considers the
    Active Source. With a second CEC playback device on this bus
    (confirmed via `cec-ctl -S`: an Nvidia Shield) that can reclaim Active
    Source on its own at any point during a session, reclaiming only once
    at the start of this function isn't safe -- a later attempt could be
    sent after ownership has already been stolen back. Skipped when
    `phys_addr` isn't configured (matches wake_and_select_input(), which
    already tolerates no phys-addr override being set).

    Reports to a SEPARATE "cec_standby" Health component, not "cec" --
    confirmed live 2026-08-22 that a TV simply not responding to standby
    (a real, fairly common CEC quirk, not a sign anything's broken) was
    overwriting the SAME "cec" component check_startup_health()/
    ensure_adapter() use for "is the adapter/driver actually present,"
    making the daemon look unhealthy overall for a downstream device
    being uncooperative. Reported as ok(), not degraded() -- per
    feedback, this isn't a daemon health problem the way a missing
    adapter or driver is, so it shouldn't read as "unhealthy" in the
    aggregate status/tray/doctor picture. Still logged at WARNING (see
    below) so it stays visible for troubleshooting "why is my TV still
    on," just not as a health alarm.
    """
    BROADCAST_ADDR = 15
    pending = list(dict.fromkeys(targets))  # de-duplicated, order preserved
    if not pending:
        # `targets` only drives *verification* -- the broadcast is addressed
        # to everyone regardless. An empty list (e.g. cleared in the wizard
        # by accident, or a failed topology scan) used to skip the whole
        # loop below, so power_off_on_teardown=true silently sent no standby
        # at all and logged nothing (confirmed live 2026-09-26: TV stayed on
        # after couch -> desk). Still send it once; just nothing to confirm.
        logger.warning(
            "cec: no standby_targets configured -- sending standby broadcast anyway, but it can't be verified"
        )
        if phys_addr:
            await set_stream_path_and_active_source(adapter, phys_addr)
        await _run(["cec-ctl", *_adapter_args(adapter), "--to", str(BROADCAST_ADDR), "--standby"])
        return []
    for attempt in range(1, attempts + 1):
        if not pending:
            break
        if phys_addr:
            await set_stream_path_and_active_source(adapter, phys_addr)
        await _run(["cec-ctl", *_adapter_args(adapter), "--to", str(BROADCAST_ADDR), "--standby"])
        await asyncio.sleep(delay_s)
        still_pending = []
        for addr in pending:
            status = await power_status(adapter, addr)
            if status == "standby":
                logger.info("cec: standby confirmed for logical addr %d (attempt %d/%d)", addr, attempt, attempts)
            else:
                logger.info(
                    "cec: standby not yet confirmed for logical addr %d (attempt %d/%d, status=%s)",
                    addr, attempt, attempts, status,
                )
                still_pending.append(addr)
        pending = still_pending

    unconfirmed = pending
    if unconfirmed:
        # The per-attempt lines above are only ever INFO -- without this,
        # the final degraded outcome (the thing anyone troubleshooting
        # "TV didn't turn off" actually needs to see) had no log line of
        # its own at all, only a Health.degraded() call with no matching
        # entry in the event log.
        logger.warning("cec: standby unconfirmed for address(es) %s, device(s) may still be on", unconfirmed)
        health.ok(
            "cec_standby",
            f"standby sent but unconfirmed for address(es) {unconfirmed} "
            "(device(s) may still be on -- not treated as a daemon health issue)",
        )
    else:
        health.ok("cec_standby", "standby confirmed for all targets")
    return unconfirmed
