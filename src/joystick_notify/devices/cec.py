"""CEC adapter discovery: kernel /dev/cec* enumeration + not-yet-attached
USB Pulse-Eight-protocol dongle scanning, and parsing of `cec-ctl -S`
output. Pure parsing functions are unit-testable without hardware; the
`discover_*` functions touch the filesystem and are exercised for real
only on a box with actual CEC hardware.

`parse_own_physical_address()` is a direct, deliberately-conservative port
of v1's `get_cec_phys_addr` (lib/cec-control.sh): take the FIRST "Physical
Address" line in `cec-ctl -d <dev> -S` output. v1 found the hard way
(2026-08-16) that `--skip-info` hides this and that scanning the topology
dump for "the first Playback Device" breaks as soon as a second Playback
Device exists on the bus (e.g. an Nvidia Shield behind a receiver) — this
exact bug silently pointed Active Source at someone else's address. The
first "Physical Address" line is always the adapter's own Driver Info
block, printed before any other device's System Information block.

`parse_topology()` is new for v2 (v1 never needed a full topology parse —
CEC_STANDBY_TARGETS was hardcoded by hand). Treat its exact field-matching
as best-effort pending verification against real `cec-ctl -S` output
during the wizard's dogfooding pass — don't take its shape as gospel the
way the physical-address parsing above can be.
"""
from __future__ import annotations

import asyncio
import glob
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from ..core.health import Health, default_state_dir

logger = logging.getLogger(__name__)


@dataclass
class TopologyDevice:
    logical_address: int
    device_type: str
    phys_addr: str | None = None
    osd_name: str | None = None


def discover_adapters() -> list[str]:
    return sorted(glob.glob("/dev/cec*"))


def discover_unattached_pulse8_dongles() -> list[str]:
    """Scan for a Pulse-Eight-protocol USB-CEC dongle that's plugged in but
    not yet bound to /dev/cec*. Generalizes v1's
    udev/pulse8-cec-autoattach.rules (scoped to Alex's exact dongle) to any
    compatible device by udev ID_SERIAL match, covering the many
    Pulse-Eight-protocol clones too — see plans/joystick-notify-v2.md's CEC
    detection strategy, step 2.
    """
    candidates = sorted(glob.glob("/dev/serial/by-id/*Pulse-Eight*"))
    if candidates:
        return candidates
    # Fall back to any unclassified ttyACM node — offering it to the wizard
    # as "maybe a CEC adapter, try attaching?" rather than silently missing
    # it. Genuinely best-effort: confirm the match still holds during
    # dogfooding rather than trusting this heuristic blind.
    return sorted(glob.glob("/dev/ttyACM*"))


def parse_own_physical_address(cec_ctl_dash_s_output: str) -> str | None:
    for raw_line in cec_ctl_dash_s_output.splitlines():
        line = raw_line.strip()
        if not line.startswith("Physical Address"):
            continue
        if ":" not in line:
            # The Capabilities block also lists "Physical Address" as a bare
            # capability-name bullet with no value — must not match that.
            continue
        value = line.split(":", 1)[1].strip()
        if value:
            return value.split()[0]
    return None


_DEVICE_HEADER_RE = re.compile(r"System Information for device (\d+)\s*\(([^)]+)\)", re.IGNORECASE)
_PHYS_ADDR_RE = re.compile(r"Physical Address\s*:\s*(\S+)")
_OSD_NAME_RE = re.compile(r"OSD Name\s*:\s*(.+)")


def parse_topology(cec_ctl_dash_s_output: str) -> list[TopologyDevice]:
    """Best-effort parse of the per-device blocks in `cec-ctl -S`'s
    topology dump — see module docstring for the verification caveat."""
    lines = cec_ctl_dash_s_output.splitlines()
    devices: list[TopologyDevice] = []
    current: TopologyDevice | None = None

    for line in lines:
        header = _DEVICE_HEADER_RE.search(line)
        if header:
            if current is not None:
                devices.append(current)
            current = TopologyDevice(logical_address=int(header.group(1)), device_type=header.group(2).strip())
            continue
        if current is None:
            continue
        phys = _PHYS_ADDR_RE.search(line)
        if phys:
            current.phys_addr = phys.group(1)
            continue
        osd = _OSD_NAME_RE.search(line)
        if osd:
            current.osd_name = osd.group(1).strip()

    if current is not None:
        devices.append(current)
    return devices


def _selfheal_state_path() -> Path:
    return default_state_dir() / "cec-selfheal-last"


async def _systemd_tracks(adapter: str) -> bool:
    """True when systemd's device unit for `adapter` (e.g. dev-cec0.device)
    is active. /dev/cec0 can exist while its unit is inactive: a udev
    "change" event that doesn't re-apply TAG+="systemd" deactivates it, and
    cec0-configure.service (BindsTo=dev-cec0.device) stops with it, leaving
    the adapter at phys f.f.f.f with no logical address (2026-10-23: the TV
    woke from Image View On but ignored our Set Stream Path, so the Shield
    kept the input). Any failure to ask systemd counts as tracked, so a box
    without systemctl never triggers a pointless self-heal.
    """
    unit = f"dev-{Path(adapter).name}.device"
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "is-active", "--quiet", unit,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return True
    return await proc.wait() == 0


async def _run_watchdog(health: Health, cooldown_s: float, reason: str) -> bool:
    """Runs the root-owned cec-watchdog.sh, rate-limited via a state file
    mtime so repeated controller reconnects (or a human actively debugging
    the adapter) don't each trigger a fresh reattach/USB-bus-reset
    escalation. Returns False (with the "cec" component marked failed) when
    on cooldown or the script couldn't be run.
    """
    state_path = _selfheal_state_path()
    now = time.time()
    try:
        last = state_path.stat().st_mtime
    except OSError:
        last = 0.0
    if now - last < cooldown_s:
        health.failed("cec", f"{reason}, self-heal on cooldown", f"retry after {cooldown_s - (now - last):.0f}s")
        return False

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.touch()

    try:
        # Absolute path required: the sudoers NOPASSWD carve-out
        # (packaging/joystick-notify.sudoers) matches on the exact command
        # path, not whatever "cec-watchdog.sh" resolves to via $PATH.
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "/usr/lib/joystick-notify/cec-watchdog.sh",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    except FileNotFoundError:
        health.failed("cec", "self-heal failed", "cec-watchdog.sh not found")
        return False
    return True


async def ensure_adapter(health: Health, *, cooldown_s: float = 120.0) -> str | None:
    """Synchronous self-heal, ported from v1's cec_ensure_adapter_best_effort
    (lib/cec-control.sh): if /dev/cec* is missing right when a wake/standby
    is needed, or present but untracked by systemd (see _systemd_tracks),
    run the root-owned cec-watchdog.sh (packaging/bin/cec-watchdog.sh,
    triggered here through the sudoers NOPASSWD carve-out) rather than
    waiting for its periodic timer.
    """
    adapters = discover_adapters()
    if adapters:
        if await _systemd_tracks(adapters[0]):
            health.ok("cec", "adapter present")
            return adapters[0]
        logger.warning("cec: %s present but its systemd device unit is inactive (adapter unconfigured), self-healing", adapters[0])
        if not await _run_watchdog(health, cooldown_s, "adapter unconfigured"):
            return adapters[0]
        for _ in range(5):
            if await _systemd_tracks(adapters[0]):
                health.ok("cec", "adapter reconfigured via self-heal")
                return adapters[0]
            await asyncio.sleep(1)
        health.failed("cec", "self-heal failed, adapter still unconfigured")
        return adapters[0]

    if not await _run_watchdog(health, cooldown_s, "adapter missing"):
        return None

    for _ in range(5):
        await asyncio.sleep(1)
        adapters = discover_adapters()
        if adapters:
            health.ok("cec", "adapter recovered via self-heal")
            return adapters[0]

    health.failed("cec", "self-heal failed, adapter still missing")
    return None


def find_audio_system_target(topology: list[TopologyDevice]) -> TopologyDevice | None:
    """Auto-populate a receiver/AVR standby target from the topology dump —
    generalizes v1's hardcoded CEC_STANDBY_TARGETS="0 5" into something
    discovered per install."""
    for device in topology:
        if "audio" in device.device_type.lower():
            return device
    return None


# `cec-ctl -S` polls every logical address in turn and takes ~7.4s on the
# real Pulse-Eight dongle (measured live 2026-09-26; the wizard docs already
# cite ~7s). The old 5.0s limit killed every scan mid-flight, which the wizard
# then reported as "no devices found on the bus". Leave real headroom.
TOPOLOGY_TIMEOUT_S = 15.0


async def _run_cec_dash_s(adapter: str | None) -> str | None:
    """Shared `cec-ctl -S` invocation backing get_topology() and
    get_own_physical_address() -- both parse different sections of the
    exact same dump (see parse_own_physical_address's docstring: the
    adapter's own Driver Info block is always printed before the
    per-device System Information blocks parse_topology reads). Returns
    None on any failure (no cec-ctl, no adapter, timeout) rather than
    raising.
    """
    args = ["cec-ctl", "-S"]
    if adapter:
        args = ["cec-ctl", "-d", adapter, "-S"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=TOPOLOGY_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0:
        return None
    return out.decode(errors="replace")


async def get_topology(adapter: str | None) -> list[TopologyDevice]:
    """Runs `cec-ctl -S` and parses the topology dump for the wizard's CEC
    step -- real hardware I/O, exercised only on a box with actual CEC
    hardware. Returns [] on any failure (no cec-ctl, no adapter, timeout)
    rather than raising -- this is a best-effort auto-fill suggestion for
    the wizard, never something that should block rendering the page.
    """
    output = await _run_cec_dash_s(adapter)
    if output is None:
        return []
    return parse_topology(output)


async def get_own_physical_address(adapter: str | None) -> str | None:
    """Runs `cec-ctl -S` and parses the adapter's OWN physical address --
    the value it auto-claimed at boot via cec0-configure's
    --phys-addr-from-edid-poll, e.g. "4.0.0.0" for a dongle sitting
    inline in the actual video path. Nothing before this surfaced that
    value anywhere outside the boot-time log -- exists so the wizard's
    active-source picker can offer it as a one-click choice instead of
    Alex having to SSH in and read `cec-ctl -S` by hand. Deliberately a
    second `cec-ctl -S` call rather than sharing one with get_topology()'s
    caller -- two readers of the same /dev/cec* device concurrently is an
    unnecessary risk for an on-demand, several-seconds-either-way action.
    """
    output = await _run_cec_dash_s(adapter)
    if output is None:
        return None
    return parse_own_physical_address(output)
