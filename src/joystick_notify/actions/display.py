"""kscreen-doctor wrapper with output-applied verification — ports
lib/display-control.sh. v1's 2026-07-30 incident (a switch logged as
"completed" but the output never actually enabled at the compositor level)
is why every apply here is followed by re-reading `kscreen-doctor -j` and
checking the *reported* enabled state, not just the subprocess exit code.

JSON parsing and DRM connector-status reading are pure/injectable
functions and are unit-tested directly (see tests/test_display.py).
Subprocess orchestration (the retry loops, `couch_mode`/`desk_mode`
activation) is real I/O, exercised only on a box with actual outputs —
consistent with "don't test anything live" for this build pass.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from ..config.schema import DisplayConfig
from ..core.health import Health
from ..core.state_machine import MIXED_LAYOUT, ActivationError, Mode

logger = logging.getLogger(__name__)

KSCREEN_TIMEOUT_S = 10.0


@dataclass
class OutputInfo:
    name: str
    enabled: bool
    connected: bool
    model: str = ""
    preferred_mode: str = ""


def merge_drm_connectors(
    outputs: list[OutputInfo], configured: tuple[str, ...] = (), sysfs_root: Path | str = "/sys/class/drm"
) -> list[OutputInfo]:
    """Add connectors kscreen-doctor does not list to `outputs`.

    A TV with no DDC (HDMI-A-1 here) is only on the bus while the EDID
    override runs, so outside couch mode kscreen omits it and the wizard
    had no way to pick it. Every DRM connector in sysfs, and any port already
    saved in the config, is offered too.
    """
    known = {o.name for o in outputs}
    extra: list[str] = []
    for path in sorted(Path(sysfs_root).glob("card*-*")):
        name = path.name.split("-", 1)[1]
        if name.startswith("Writeback"):
            continue
        extra.append(name)
    extra.extend(p for p in configured if p)
    merged = list(outputs)
    for name in extra:
        if name not in known:
            known.add(name)
            merged.append(OutputInfo(name=name, enabled=False, connected=False))
    return merged


def _mode_label(mode: dict) -> str:
    # Real kscreen-doctor -j output already provides a clean, pre-formatted
    # "name" per mode (e.g. "2560x1440@60") — use it directly rather than
    # reconstructing from raw width/height/refreshRate, which produces ugly
    # float-precision artifacts (refreshRate is often something like
    # 59.95100021362305, not a clean "60") and risks not matching the exact
    # string kscreen-doctor itself expects for `output.X.mode.<name>`.
    name = mode.get("name")
    if name:
        return name
    size = mode.get("size", {})
    refresh = mode.get("refreshRate", "")
    return f"{size.get('width', '?')}x{size.get('height', '?')}@{refresh}"


def parse_outputs(kscreen_json: dict) -> list[OutputInfo]:
    outputs = []
    for o in kscreen_json.get("outputs", []):
        # Real kscreen-doctor -j output (confirmed via live testing
        # 2026-08-21, KDE Plasma on archlinux) uses a `preferredModes`
        # list of mode ids, not the singular `preferredModeId` or a
        # per-mode `preferred` boolean this was originally written
        # against — neither of those fields were ever populated on real
        # data. Falls back to the currently-active mode (currentModeId)
        # when no preferred-mode info is available at all, so the wizard
        # still has a sane default to pre-fill rather than a blank field.
        preferred_ids = set(o.get("preferredModes") or [])
        preferred = ""
        current_mode_label = ""
        for mode in o.get("modes", []):
            if mode.get("id") == o.get("currentModeId"):
                current_mode_label = _mode_label(mode)
            if mode.get("id") in preferred_ids or mode.get("id") == o.get("preferredModeId") or mode.get("preferred"):
                preferred = _mode_label(mode)
        if not preferred:
            preferred = current_mode_label
        outputs.append(
            OutputInfo(
                name=o.get("name", ""),
                enabled=bool(o.get("enabled")),
                connected=bool(o.get("connected", True)),
                model=o.get("edid", {}).get("name", "") if isinstance(o.get("edid"), dict) else "",
                preferred_mode=preferred,
            )
        )
    return outputs


def output_enabled(kscreen_json: dict, port: str) -> bool:
    for o in kscreen_json.get("outputs", []):
        if o.get("name") == port:
            return bool(o.get("enabled"))
    return False


def connector_status(port: str, sysfs_root: Path | str = "/sys/class/drm") -> str:
    """Reads DRM connector status for the given port (e.g. HDMI-A-1).
    Returns "connected", "disconnected", or "unknown". `sysfs_root` is
    injectable so this is unit-testable against a fake directory tree.
    """
    root = Path(sysfs_root)
    if not root.exists():
        return "unknown"
    for card_dir in sorted(root.glob(f"card*-{port}")):
        status_file = card_dir / "status"
        if status_file.exists():
            try:
                return status_file.read_text().strip()
            except OSError:
                return "unknown"
    return "unknown"


async def _run(cmd: list[str], timeout: float = KSCREEN_TIMEOUT_S) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError as e:
        return -1, str(e)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "timeout"
    return proc.returncode, out.decode(errors="replace")


_DPMS_LINE_RE = re.compile(r"^dpms mode for screen (\S+):\s*(\w+)\s*$")


async def dpms_states() -> dict[str, str]:
    """Per-output DPMS power state ("on"/"off"), via `kscreen-doctor
    --dpms show` -- this is real physical-display-power state, distinct
    from an output's `enabled` field in `kscreen-doctor -j` (which is
    about the compositor's output topology/config, not backlight power,
    and doesn't include DPMS at all -- confirmed live 2026-09-03, no
    "dpms" key anywhere in the JSON).
    """
    rc, out = await _run(["kscreen-doctor", "--dpms", "show"])
    if rc != 0:
        return {}
    states: dict[str, str] = {}
    for line in out.splitlines():
        m = _DPMS_LINE_RE.match(line.strip())
        if m:
            states[m.group(1)] = m.group(2)
    return states


async def restore_dpms_off(previously_off: set[str]) -> None:
    """Sets DPMS back off for exactly the outputs named in
    `previously_off`, leaving every other (already-on) output untouched.

    Exists for callers like wizard/server.py's api_screen_unlock: KDE's
    `org.freedesktop.ScreenSaver.SimulateUserActivity` (used elsewhere in
    the couch/desk unlock/relock flow to re-arm the idle timer, see
    screen_lock.py) resets DPMS's own idle timer too, since "simulate
    user activity" is exactly the signal DPMS uses to decide whether to
    wake a blanked display -- so it will likely wake an intentionally
    powered-off desk monitor as a side effect of an otherwise-unrelated
    unlock call. `kscreen-doctor --dpms off` is a global toggle (no
    single-output "set this one off" command), so restoring just the
    previously-off subset means excluding every currently-on output from
    the blanket off via `--dpms-excluded`. No-op if `previously_off` is
    empty -- nothing was off, nothing to restore.
    """
    if not previously_off:
        return
    current = await dpms_states()
    keep_on = [name for name in current if name not in previously_off]
    cmd = ["kscreen-doctor", "--dpms", "off"]
    for name in keep_on:
        cmd += ["--dpms-excluded", name]
    await _run(cmd)


async def ensure_powered(port: str, *, attempts: int = 6, delay_s: float = 0.5) -> bool:
    """Makes sure that `port` has power (DPMS on), not only that KWin has it
    enabled. Returns False when it stays off.

    Found live 2026-12-28: the desk screen was locked and blanked by KDE
    when the controller connected. KWin kept DPMS off across the output
    switch, so the TV and later the desk monitor were "enabled" with no
    signal, and the HDMI audio sink never appeared. The SimulateUserActivity
    call in screen_lock.py is not sufficient when the switch follows it
    closely.

    Two "on" reads in sequence are necessary: a power-off that is still in
    progress can come after the first one. When the state cannot be read
    after `--dpms on`, the result is True: an unreadable state must not
    make a working switch fail.
    """
    on_reads = 0
    for attempt in range(1, attempts + 1):
        state = (await dpms_states()).get(port)
        if state == "on":
            on_reads += 1
            if on_reads == 2:
                return True
        else:
            on_reads = 0
            logger.warning(
                "display: %s has no power (dpms=%s, attempt %d/%d), sending dpms on",
                port, state or "unknown", attempt, attempts,
            )
            await _run(["kscreen-doctor", "--dpms", "on"])
        if attempt < attempts:
            await asyncio.sleep(delay_s)
    return state is None


async def get_kscreen_json() -> dict | None:
    rc, out = await _run(["kscreen-doctor", "-j"])
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


async def trigger_connector_rescan(port: str, sysfs_root: Path | str = "/sys/class/drm") -> None:
    """Ask the kernel to re-probe the connector via udev — helps when a
    receiver is slow to present EDID after CEC wakes it. Requires the root
    carve-out (packaging/systemd, narrowly-scoped sudoers/polkit rule for
    this one operation) — see plans/joystick-notify-v2.md decision #3.
    """
    root = Path(sysfs_root)
    for card_dir in sorted(root.glob(f"card*-{port}")):
        rc, out = await _run(["sudo", "-n", "udevadm", "trigger", "--action=change", str(card_dir)])
        if rc == 0:
            logger.info("display: triggered DRM rescan for %s", port)
        else:
            logger.warning("display: DRM rescan failed for %s (missing sudoers/polkit rule?): %s", port, out)
        return


async def _apply_and_verify(enable_port: str, mode: str, disable_port: str, *, max_attempts: int, retry_delay_s: float) -> bool:
    for attempt in range(1, max_attempts + 1):
        await asyncio.sleep(0.5)  # let GPU/driver settle before display changes (AMD RDNA3 workaround, carried from v1)
        rc, out = await _run(
            [
                "kscreen-doctor",
                f"output.{enable_port}.enable",
                f"output.{enable_port}.priority.1",
                f"output.{enable_port}.mode.{mode}",
                f"output.{enable_port}.position.0,0",
                f"output.{disable_port}.disable",
            ]
        )
        kjson = await get_kscreen_json()
        enabled = rc == 0 and kjson is not None and output_enabled(kjson, enable_port)
        if enabled and await ensure_powered(enable_port):
            logger.info("display: %s active (attempt %d/%d)", enable_port, attempt, max_attempts)
            return True
        if enabled:
            logger.warning("display: %s is enabled but has no power (attempt %d/%d)", enable_port, attempt, max_attempts)
        else:
            logger.warning("display: switch to %s did not take (attempt %d/%d, rc=%d): %s", enable_port, attempt, max_attempts, rc, out)
        if attempt < max_attempts:
            await asyncio.sleep(retry_delay_s)
    return False


def couch_layout_drift(kscreen_json: dict, couch_port: str) -> list[str] | None:
    """Outputs to disable so `couch_port` is the only, primary screen.

    Returns None when nothing needs to change, or when the couch output is
    not connected (TV off: nothing to restore to). Otherwise returns the
    other enabled outputs (possibly empty, when only the couch output
    itself is off or not primary). "Primary" counts only among enabled
    outputs: KDE keeps a stale priority 1 on disabled ones.
    """
    couch = None
    others = []
    for o in kscreen_json.get("outputs", []):
        if o.get("name") == couch_port:
            couch = o
        elif o.get("enabled"):
            others.append(o.get("name", ""))
    if couch is None or not couch.get("connected", False):
        return None
    if couch.get("enabled") and couch.get("priority") == 1 and not others:
        return None
    return others


async def enforce_couch_layout(config: DisplayConfig, health: Health) -> bool:
    """Puts the couch layout back when something outside joystick-notify
    changed it during couch mode: the couch output enabled, primary, at
    the couch mode and 0,0, every other output disabled. Returns True when
    it ran kscreen-doctor.

    Found live 2026-12-07: TV Game Mode changed the TV's EDID, KDE saw a
    new monitor and enabled every output (desk monitor, the CEC link,
    the TV), and the running game left the TV. "Connected" comes from
    kscreen-doctor, not from sysfs `status`: that read can reprobe the
    connector and blank the TV.
    """
    kjson = await get_kscreen_json()
    if kjson is None:
        return False
    extra = couch_layout_drift(kjson, config.couch_port)
    if extra is None:
        return False
    logger.warning(
        "display: couch layout changed outside joystick-notify (other outputs on: %s), restoring %s",
        ", ".join(extra) or "none", config.couch_port,
    )
    cmd = [
        "kscreen-doctor",
        f"output.{config.couch_port}.enable",
        f"output.{config.couch_port}.priority.1",
        f"output.{config.couch_port}.mode.{config.couch_mode}",
        f"output.{config.couch_port}.position.0,0",
        *[f"output.{name}.disable" for name in extra if name],
    ]
    rc, out = await _run(cmd)
    if rc == 0:
        health.ok("display", f"couch layout restored on {config.couch_port}")
    else:
        health.failed("display", "couch layout restore failed", out[:300])
    return True


async def detect_active_mode(config: DisplayConfig) -> Mode | str | None:
    """Startup reconciliation helper (see
    state_machine.StateMachine.reconcile_startup_mode): reads live
    kscreen-doctor output to determine which of the two configured ports is
    actually enabled right now, independent of whatever state_machine.mode
    defaulted to at construction. This is the fix for the 2026-08-31
    incident where a daemon restart mid-couch-session left state_machine.mode
    at its hardcoded DESK default while the TV was still plainly live and
    the desk monitor was black.

    Returns MIXED_LAYOUT when both or neither port is enabled -- a layout
    neither mode produces -- and None only when kscreen-doctor can't be
    read, so the caller never acts on a guess.
    """
    kjson = await get_kscreen_json()
    if kjson is None:
        return None
    couch_enabled = output_enabled(kjson, config.couch_port)
    desk_enabled = output_enabled(kjson, config.desk_port)
    if couch_enabled and not desk_enabled:
        return Mode.COUCH
    if desk_enabled and not couch_enabled:
        return Mode.DESK
    return MIXED_LAYOUT


async def activate_desk(config: DisplayConfig, health: Health) -> bool:
    """Returns False when the desk output did not come up, so the caller can
    finish the other steps first and then report the exit as incomplete."""
    ok = await _apply_and_verify(config.desk_port, config.desk_mode, config.couch_port, max_attempts=5, retry_delay_s=1.0)
    if ok:
        health.ok("display", f"desk output {config.desk_port} active")
    else:
        health.failed("display", f"failed to switch to desk output {config.desk_port}")
    return ok


async def activate_couch(config: DisplayConfig, health: Health, *, settle_s: float = 5.0) -> None:
    """Raises ActivationError if the couch output never comes up — the
    caller (state_machine) catches this and falls back to desk mode rather
    than leaving the system half-switched, matching v1's explicit
    "Returning to desk mode" behavior in display-control.sh.

    `settle_s` is the wait for a display that was just woken by CEC; the
    daemon passes 0 when the TV was already on.
    """
    if settle_s > 0:
        logger.info("display: waiting %.0fs for receiver to respond after CEC wake...", settle_s)
        await asyncio.sleep(settle_s)
    await trigger_connector_rescan(config.couch_port)

    max_attempts, retry_delay_s = 15, 2.0
    connected = False
    for attempt in range(1, max_attempts + 1):
        status = connector_status(config.couch_port)
        if status == "connected":
            logger.info("display: %s connected (attempt %d/%d)", config.couch_port, attempt, max_attempts)
            connected = True
            break
        if attempt < max_attempts:
            await trigger_connector_rescan(config.couch_port)
            logger.warning("display: %s is %s (attempt %d/%d), waiting for receiver EDID", config.couch_port, status, attempt, max_attempts)
            await asyncio.sleep(retry_delay_s)

    if not connected:
        raise ActivationError(
            "display",
            f"couch output {config.couch_port} never reported connected",
            "TV/receiver may not be responding to CEC or presenting EDID",
        )

    ok = await _apply_and_verify(config.couch_port, config.couch_mode, config.desk_port, max_attempts=5, retry_delay_s=1.0)
    if not ok:
        raise ActivationError("display", f"kscreen-doctor failed to switch to couch output {config.couch_port}")

    health.ok("display", f"couch output {config.couch_port} active")
