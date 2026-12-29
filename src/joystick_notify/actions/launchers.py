"""Launcher detection + launch presets. Generalizes v1's
scripts/launch-bigpicture.sh (which only ever did Steam Big Picture) into a
preset registry, per plans/joystick-notify-v2.md's action configuration
model: the wizard offers whichever launchers it actually finds installed,
defaulting to the proven Steam Big Picture path.

Out of scope for this pass, called out explicitly rather than silently
dropped: v1's `scripts/game-wrapper.sh` (the gamescope + KWin cursor-hide
wrapper set as `STEAM_COMPAT_COMMAND_PREFIX`, invoked by Steam per-game,
not by the daemon directly) has real per-game display/cursor logic that
belongs in its own installed helper script, not this module — porting it
faithfully is follow-up work, not part of the core daemon prototype.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)


def detect_launchers(home: Path | None = None) -> dict[str, bool]:
    home = home or Path.home()
    candidates = {
        "steam": [home / ".steam", home / ".local/share/Steam"],
        "lutris": [home / ".local/share/lutris", home / ".var/app/net.lutris.Lutris"],
        "heroic": [home / ".config/heroic", home / ".var/app/com.heroicgameslauncher.hgl"],
        "bottles": [home / ".local/share/bottles", home / ".var/app/com.usebottles.bottles"],
        "itch": [home / ".config/itch"],
    }
    return {name: any(p.exists() for p in paths) for name, paths in candidates.items()}


def _is_steam_running(proc_root: str = "/proc") -> bool:
    return bool(_get_steam_pids(proc_root=proc_root))


def _get_steam_pids(proc_root: str = "/proc") -> set[str]:
    """Matches the real Steam client process precisely -- deliberately NOT
    the generic substring-based get_matching_pids(["steam"]) used
    elsewhere, which also matches any unrelated process whose comm/cmdline
    merely contains "steam" somewhere. Confirmed live 2026-09-12: Steam's
    own error-dialog helper, steam_msg.sh (which Steam itself spawns when
    a launch fails -- e.g. the "Unable to open a connection to X" dialog),
    has "steam" in its path and was silently counted as "Steam still
    running" for over two hours after a single failed launch left its
    dialog un-dismissed on screen -- every subsequent
    _shutdown_steam_and_wait() call waited out the full
    STEAM_SHUTDOWN_TIMEOUT_S before giving up, and
    is_launch_process_alive()/startup reconciliation thought Steam was
    continuously running the whole time, none of it ever actually true.

    The real client's /proc/<pid>/comm is exactly "steam" (5 characters,
    never truncated), or its cmdline's argv[0] basename is exactly
    "steam" (its own launcher script/binary path) -- not merely
    containing the substring anywhere.
    """
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return set()
    matched: set[str] = set()
    for pid in pids:
        comm_path = os.path.join(proc_root, pid, "comm")
        try:
            with open(comm_path) as f:
                comm = f.read().strip()
        except OSError:
            comm = ""
        if comm == "steam":
            matched.add(pid)
            continue
        cmdline_path = os.path.join(proc_root, pid, "cmdline")
        try:
            with open(cmdline_path, "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            argv0 = ""
        if argv0 and os.path.basename(argv0) == "steam":
            matched.add(pid)
    return matched


def _is_gamepadui_running(proc_root: str = "/proc") -> bool:
    """True when the Steam client was started with -gamepadui (Big Picture)."""
    for pid in _get_steam_pids(proc_root=proc_root):
        try:
            with open(os.path.join(proc_root, pid, "cmdline"), "rb") as f:
                if b"-gamepadui" in f.read().split(b"\0"):
                    return True
        except OSError:
            continue
    return False


def is_process_running(name_patterns: list[str], proc_root: str = "/proc") -> bool:
    return bool(get_matching_pids(name_patterns, proc_root=proc_root))


def get_matching_pids(name_patterns: list[str], proc_root: str = "/proc") -> set[str]:
    """Scans /proc for processes whose comm or cmdline matches any of
    `name_patterns`, returning the matching PIDs themselves (not just
    whether any matched) so a caller can tell a *specific* process apart
    from a later, different process that happens to match the same name
    pattern. `proc_root` is injectable for unit testing against a fake
    directory tree rather than the real /proc.
    """
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return set()
    matched: set[str] = set()
    for pid in pids:
        comm_path = os.path.join(proc_root, pid, "comm")
        try:
            with open(comm_path) as f:
                comm = f.read().strip()
        except OSError:
            comm = ""
        if any(pattern in comm for pattern in name_patterns):
            matched.add(pid)
            continue
        cmdline_path = os.path.join(proc_root, pid, "cmdline")
        try:
            with open(cmdline_path, "rb") as f:
                cmdline = f.read().decode(errors="replace")
        except OSError:
            cmdline = ""
        if any(pattern in cmdline for pattern in name_patterns):
            matched.add(pid)
    return matched


async def _run_detached(cmd: list[str]) -> None:
    """Fire-and-forget from the caller's perspective (doesn't block the
    launch call), but NOT invisible in logs: a background task awaits the
    process and logs a nonzero exit with whatever it printed. Confirmed
    necessary via live testing 2026-08-21 -- discarding stdout/stderr to
    DEVNULL meant Steam's own "unable to open a connection to X" failure
    (a real launch failure, see session_env.py) was completely invisible
    in the daemon's logs; the only way we found out was watching the
    screen directly, which defeats the entire point of structured
    logging for something meant to run unattended.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        logger.error("launchers: command not found: %s", cmd[0])
        return
    asyncio.ensure_future(_log_outcome(cmd, proc))


async def _log_outcome(cmd: list[str], proc: asyncio.subprocess.Process) -> None:
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        logger.error(
            "launchers: %s exited %s: %s",
            cmd[0], proc.returncode, out.decode(errors="replace").strip()[:500],
        )
    else:
        logger.debug("launchers: %s exited 0", cmd[0])


STEAM_SHUTDOWN_POLL_S = 1.0
# Raised 10.0 -> 30.0 2026-09-07: the PID-tracking fix below (prior_pids)
# correctly stopped miscounting `-shutdown`'s own bootstrap process as
# "still running", but a live retest on archlinux's AMD RX 9070 XT /
# Mesa-RADV stack showed the *genuine* prior-session teardown itself
# taking ~12s+ end-to-end (GPU topology query, ProtonFixes checks, X
# init) -- comfortably past the old 10s timeout, so `steam -gamepadui`
# still fired while a real prior PID was legitimately still alive,
# reproducing the same collision (two ProtonFixes bootstraps ~4s apart in
# Steam's own console-linux.txt) even though the tracking logic itself
# was correct.
# Raised 30.0 -> 120.0 2026-09-07: 30s isn't enough for Steam Cloud sync
# to finish before `-shutdown`'s own exit -- observed live, the shutdown
# reliably outlasted 30s and the wait's own "proceeding anyway" warning
# fired both times, meaning save-sync is still running when Big Picture
# is force-relaunched (or Sunshine's undo hook gives up and returns) on
# top of it. Alex wants a clean shutdown over a fast one for this
# specifically. Tradeoff: since the wizard's launch/exit endpoints await
# this synchronously and Sunshine's apps.json prep-cmd/undo scripts
# curl-and-block on those endpoints, a slow-to-exit Steam now holds up
# Sunshine's own app-start/app-stop bookkeeping for up to 120s -- longer
# than before, but bounded, and correct teardown matters more here than
# a quick "stop" response.
STEAM_SHUTDOWN_TIMEOUT_S = 120.0


async def _shutdown_steam_and_wait(
    poll_s: float = STEAM_SHUTDOWN_POLL_S, timeout_s: float = STEAM_SHUTDOWN_TIMEOUT_S
) -> None:
    """Waits only for the steam PID(s) that existed *before* `-shutdown`
    was issued to exit -- not for "no process matching steam" in general.

    Root-caused live 2026-09-07 (Sunshine Steam Big Picture launch race):
    `steam -shutdown` itself makes Steam spawn a transient bootstrap
    process (update-UI, install verification) before it actually exits,
    and that bootstrap process's own comm/cmdline still matches "steam".
    The old any-process-matching check couldn't tell that self-inflicted
    bootstrap process apart from a genuinely stuck prior session, so on a
    slow bootstrap it would time out, conclude steam was "still running",
    and fire `steam -gamepadui` on top of it -- colliding with the
    bootstrap process and crashing the GPU/compositor instead of showing
    Big Picture. Tracking the specific prior PID(s) means a new PID
    spawned by `-shutdown` itself can never block this wait, no matter
    how long it stays alive.

    Logs the exact PID sets at debug level on every poll and in the final
    timeout warning -- added after a live retest of the above fix still
    raced (see STEAM_SHUTDOWN_TIMEOUT_S's own comment): without this, a
    repeat failure gives no way to tell "prior_pids genuinely didn't exit
    in time" apart from "the tracking logic itself is wrong" other than
    re-diagnosing from Steam's own logs from scratch.
    """
    prior_pids = _get_steam_pids()
    logger.debug("launchers: prior steam pids before -shutdown: %s", sorted(prior_pids))
    await _run_detached(["steam", "-shutdown"])
    # Elapsed time is tracked against the clock, not by accumulating
    # poll_s -- accumulation makes poll_s=0 (as tests use, for a fast
    # deterministic timeout case) loop forever, since 0 never advances
    # "elapsed" no matter how many iterations run.
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(poll_s)
        remaining = prior_pids & _get_steam_pids()
        if not remaining:
            return
        logger.debug("launchers: still waiting on prior steam pid(s) %s", sorted(remaining))
    logger.warning(
        "launchers: steam pid(s) %s still running %.0fs after -shutdown, proceeding anyway",
        sorted(prior_pids & _get_steam_pids()), timeout_s,
    )


async def launch_steam_bigpicture() -> None:
    """Always ends in a FRESH cold start into gamepadui -- never reuses an
    already-running instance via the old `-ifrunning` deep link. Root-
    caused live 2026-08-22: switching to couch mode while Big Picture was
    already running (left over from a previous session) sent a redundant
    `-ifrunning steam://open/bigpicture` deep link AFTER the couch
    display's resolution switch had already happened underneath Steam's
    still-live window -- it briefly showed Big Picture in a floating
    window, then the output lost signal entirely (a GPU/compositor race
    recreating a fullscreen-exclusive swapchain mid-modeset). A fresh
    cold start always queries the CURRENT display mode at its own
    startup, so it can never inherit a stale swapchain from before a mode
    switch -- reliable > fast, matching launch_startup_grace_s already
    tolerating a slower cold boot.
    """
    _big_picture_state.launched()
    if _is_steam_running():
        await _shutdown_steam_and_wait()
        # The wait above can take 120 s: count the window timeout from here.
        _big_picture_state.launched()
    await _run_detached(["steam", "-gamepadui"])


LAUNCH_PRESETS: dict[str, Callable[[], Awaitable[None]]] = {
    "steam-bigpicture": launch_steam_bigpicture,
}


async def run_custom_command(command: str) -> None:
    await _run_detached(["/bin/sh", "-c", command])


async def exit_launched(
    preset_or_command: str, teardown_command: str = "", *, steam_background: bool = False
) -> None:
    """Desk-mode teardown counterpart to launch() -- Sunshine-style paired
    command, not a fixed on/off switch: `teardown_command` is arbitrary,
    user-supplied, and always wins when set, for any preset or custom
    launch command. The one built-in default is the steam-bigpicture
    preset specifically when `teardown_command` is blank: Valve's own
    `-shutdown`, the same nice-exit launch_steam_bigpicture() already uses
    before its own cold restart -- we know exactly what "nicely" means for
    it, so requiring the user to type that out is just busywork. Any
    OTHER blank case (a custom launch command with no teardown_command
    set) intentionally does nothing -- leaving it running across the
    desk<->couch cycle is a valid, explicit choice, not a gap to warn
    about.

    `steam_background` (on_connect.steam_background): Steam stays
    running after the couch session, so the teardown only closes the Big
    Picture window (close_big_picture()) and never waits on `-shutdown`.
    Root-caused live 2026-11-18: after a 40 s session the `-shutdown`
    wait took 99 s, and the TV stayed on for all of it, because the
    display switch runs only after this returns.
    """
    if teardown_command:
        await run_custom_command(teardown_command)
        return
    if preset_or_command == "steam-bigpicture":
        _big_picture_state.reset()
        if steam_background:
            await close_big_picture()
            return
        if _is_steam_running():
            await _shutdown_steam_and_wait()


# Upper limit for the Big Picture window to close after
# `steam://close/bigpicture`. After it, close_big_picture() falls back to
# the full `-shutdown` wait: the window must be gone before the desk
# display switch (2026-08-22 HDMI signal loss, see
# launch_steam_bigpicture()).
BIG_PICTURE_CLOSE_TIMEOUT_S = 15.0
BIG_PICTURE_CLOSE_POLL_S = 0.5


async def close_big_picture(
    timeout_s: float = BIG_PICTURE_CLOSE_TIMEOUT_S, poll_s: float = BIG_PICTURE_CLOSE_POLL_S
) -> None:
    """Closes only the Big Picture window and leaves Steam running as the
    desktop client (on_connect.steam_background):
    - Steam not running, or the window already gone (the normal case: the
      teardown started because Big Picture closed) -> returns at once;
    - window open (Desk Mode button, exit shortcut, power-off, Sunshine
      stop) -> `steam steam://close/bigpicture`, then waits for the window
      to go;
    - xprop can't answer, or the window is still open after `timeout_s`
      -> the old `-shutdown` wait, so a fullscreen Big Picture never sees
      the desk modeset.
    """
    if not _is_steam_running():
        return
    window = await _big_picture_window_open()
    if window is False:
        logger.info("launchers: Big Picture already closed -- leaving Steam running")
        return
    if window is None:
        logger.warning("launchers: can't see the Big Picture window (xprop) -- falling back to steam -shutdown")
        await _shutdown_steam_and_wait()
        return
    await _run_detached(["steam", "steam://close/bigpicture"])
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        await asyncio.sleep(poll_s)
        if not _is_steam_running():
            return
        if await _big_picture_window_open() is False:
            logger.info("launchers: Big Picture closed -- leaving Steam running")
            return
    logger.warning(
        "launchers: Big Picture still open %.0fs after steam://close/bigpicture -- falling back to steam -shutdown",
        timeout_s,
    )
    await _shutdown_steam_and_wait()


async def start_steam_background() -> None:
    """Restarts Steam normally (desktop client) after a couch session
    so it keeps doing background work -- Vulkan shader pre-caching above
    all -- while the desk is in use, instead of leaving it closed until
    the next couch session (when that backlog would land right before a
    game). Called by the daemon at the END of the desk teardown, after the
    display switch, so the desktop client opens on the desk display at the
    desk mode and never has to survive a modeset (see
    launch_steam_bigpicture()).
    """
    if _is_steam_running():
        return
    await _run_detached(["steam"])


async def launch(preset_or_command: str) -> None:
    preset = LAUNCH_PRESETS.get(preset_or_command)
    if preset is not None:
        await preset()
        return
    if preset_or_command:
        await run_custom_command(preset_or_command)


async def is_launch_process_alive(preset_or_command: str) -> bool:
    """Used by state_machine's owner-watch loop. Only Steam's process name
    is known well enough to check reliably; an unrecognized preset/custom
    command returns True (can't determine — matches the state machine's
    'grace period, don't guess' philosophy rather than false-triggering a
    teardown for something we simply don't know how to check).
    """
    if preset_or_command == "steam-bigpicture":
        return await _is_big_picture_session_alive()
    return True


# Big Picture is a Steam *window*, not a process: with Steam running
# in the background all the time (autostarted at login so it
# can pre-cache shaders), "a steam process exists" no longer means "a
# couch session is live". The session is the "Steam Big Picture Mode"
# X11 window (XWayland, WM_CLASS steamwebhelper/steam -- confirmed live
# 2026-11-10 on archlinux, and it stays listed while a game runs on top
# of it). Leaving Big Picture keeps Steam itself running, so only the
# window tells the two apart.
BIG_PICTURE_WINDOW_TITLE = "Steam Big Picture Mode"
# A launch shuts down any running Steam (up to STEAM_SHUTDOWN_TIMEOUT_S)
# and cold-starts Big Picture; until its window has been seen once, a
# missing window means "still starting", not "closed".
BIG_PICTURE_APPEAR_TIMEOUT_S = 240.0
# Consecutive missing-window polls (after it was seen) before Big Picture
# counts as closed -- rides out a window being recreated.
BIG_PICTURE_GONE_POLLS = 2
XPROP_TIMEOUT_S = 3.0


class _BigPictureState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.launched_at: float | None = None
        self.seen = False
        self.misses = 0
        self.blind = False

    def launched(self) -> None:
        self.reset()
        self.launched_at = time.monotonic()


_big_picture_state = _BigPictureState()


async def _run_capture(cmd: list[str]) -> tuple[int, str] | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), XPROP_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    return proc.returncode, out.decode(errors="replace")


async def _big_picture_window_open() -> bool | None:
    """True/False from the X11 client list; None when xprop can't answer
    (not installed, no X connection) -- callers fall back to the process
    check rather than guessing."""
    root = await _run_capture(["xprop", "-root", "_NET_CLIENT_LIST"])
    if root is None or root[0] != 0:
        return None
    for wid in re.findall(r"0x[0-9a-fA-F]+", root[1].partition("#")[2]):
        res = await _run_capture(["xprop", "-id", wid, "_NET_WM_NAME"])
        if res is not None and res[0] == 0 and f'"{BIG_PICTURE_WINDOW_TITLE}"' in res[1]:
            return True
    return False


async def _is_big_picture_session_alive() -> bool:
    """A couch session launched as steam-bigpicture is alive while the Big
    Picture window is open:
    - no Steam process at all -> False (as before);
    - window open -> True;
    - window missing right after a launch -> True until it first appears
      (or BIG_PICTURE_APPEAR_TIMEOUT_S passes);
    - window seen earlier, now missing for BIG_PICTURE_GONE_POLLS polls in a
      row -> False (Big Picture was closed, even though Steam runs on);
    - never seen and not launching -> False: a background desktop Steam is
      not a session, so the startup stale-session check must not arm on it;
    - xprop unavailable -> the old process check.
    """
    state = _big_picture_state
    if not _is_steam_running():
        state.reset()
        return False
    window = await _big_picture_window_open()
    if window is None:
        return True
    if window:
        state.seen = True
        state.misses = 0
        state.launched_at = None
        state.blind = False
        return True
    if state.blind:
        return _is_gamepadui_running()
    if state.launched_at is not None and not state.seen:
        if time.monotonic() - state.launched_at < BIG_PICTURE_APPEAR_TIMEOUT_S:
            return True
        if _is_gamepadui_running():
            # Steam runs in Big Picture mode, only the window can't be found:
            # an update renamed it or moved it to Wayland. Ending the session
            # would throw the user out of a running game.
            state.blind = True
            logger.warning(
                "launchers: Steam runs with -gamepadui but no %r window was found in %.0fs (changed by a Steam "
                "update?) -- staying in couch mode until Steam exits",
                BIG_PICTURE_WINDOW_TITLE, BIG_PICTURE_APPEAR_TIMEOUT_S,
            )
            return True
        logger.warning(
            "launchers: no %r window %.0fs after launch -- treating Big Picture as closed",
            BIG_PICTURE_WINDOW_TITLE, BIG_PICTURE_APPEAR_TIMEOUT_S,
        )
        state.reset()
        return False
    if state.seen:
        state.misses += 1
        if state.misses < BIG_PICTURE_GONE_POLLS:
            return True
        logger.info("launchers: %r window gone -- Big Picture closed", BIG_PICTURE_WINDOW_TITLE)
        state.reset()
        return False
    return False
