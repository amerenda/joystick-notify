"""Generic controller enumeration — the kernel-level layer that makes an
*unknown* controller work at all (profiles.py is cosmetic on top of this).

Two independent event sources feed the same `RawEvent` shape into the
debounce chokepoint:

1. `UdevWatcher` — observes the `input`/`hid` subsystems via pyudev, gated
   primarily on `ID_INPUT_JOYSTICK=1` (the kernel already classifies
   gamepads generically, protocol-agnostic). This is what v1's
   `udev/99-joystick-notify.rules` did via a spawned shell script per
   event; here it's one long-running observer feeding one in-memory
   pipeline instead.
2. `HidrawLivenessWatcher` — direct port of v1's
   `scripts/controller-liveness-watch.py`. Some receivers (confirmed
   2026-08-17 against the Steam Controller Puck receiver via live
   `udevadm monitor`) emit **zero** uevents on power-on/off — the receiver
   stays enumerated on USB the whole time and silently starts/stops
   relaying HID reports. No udev rule, however written, can catch that;
   only watching for actual HID report data flow on the `/dev/hidraw*`
   node can. Both sources feed the same debouncer, which already dedupes
   redundant events from overlapping sources within its window.

The important distinction from plans/joystick-notify-v2.md's tray-health
section: "no controller currently connected" is a normal idle Health.ok()
state. Only a broken *detection path itself* (pyudev context init failure,
permission denied reading /dev/input or /dev/hidraw*) is Health.failed() —
callers must not conflate the two.
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import time
from dataclasses import dataclass
from typing import Callable

from ..core.debounce import RawEvent, RawKind
from ..core.health import Health
from ..core.supervisor import supervise
from .profiles import GENERIC_PROFILE, match_profile

logger = logging.getLogger(__name__)

HID_ROOT = "/sys/bus/hid/devices"
_NAME_PATTERNS = ("Controller", "Gamepad", "8BitDo")
_EXCLUDE_PATTERNS = ("LED", "Light", "Lighting")
# A real controller's evdev node always sits under a physical bus path
# (usb/.../input/inputNN, a bluetooth path, etc.) -- only a kernel-uinput-
# created device (no physical hardware at all) sits directly under
# /devices/virtual/input/inputNN. Confirmed live 2026-09-12: MoonDeckBuddy
# relays the Steam Deck's controller to the host as exactly such a virtual
# uinput gamepad (device_id resolved to the bare devpath, e.g.
# "/devices/virtual/input/input53", since it has no HID_UNIQ/vid:pid at
# all) and it still carried ID_INPUT_JOYSTICK=1 -- so it passed every other
# check here and triggered a full couch-mode activation (CEC wake, display/
# audio switch) for what should have been an unlock-only Sunshine/Moonlight
# stream. See Areas/Archlinux/notes/joystick-notify-sunshine-reenable-
# phase3-notes.md (2026-09-12) in the Obsidian vault for the full incident.
_VIRTUAL_DEVPATH_PREFIX = "/devices/virtual/"

# Identity for a HID interface that reports no HID_UNIQ. The Steam Controller
# Puck's per-slot hidraw interfaces are exactly that (only its keyboard/mouse
# interfaces carry the dongle serial). Without this fallback the id was the
# sysfs node name ("0003:28DE:1304.000A"), a counter that changes on every
# re-enumeration and that device_present() can never match, so the owner was
# reported absent while the controller was in use. HID_PHYS ("usb-<port
# path>/inputN") is fixed by the physical port and interface number.
PHYS_ID_PREFIX = "phys:"


def stable_device_id(properties: dict) -> str | None:
    """Prefer HID_UNIQ (Bluetooth MAC, or a vendor's own unique string) as
    the stable identifier — generalizes v1's lock_owner scheme. Falls back
    to `usb:{vid}:{pid}` for wired/dongle devices with no HID_UNIQ at all
    (v1 discovered the Steam Controller's HID_UNIQ has no colon, which
    broke *Bluetooth-shaped matching* against it — but as a device_id on
    its own, a bare HID_UNIQ or a vid:pid pair both work fine, matching was
    the only thing that was wrong).
    """
    uniq = properties.get("HID_UNIQ")
    if uniq:
        return uniq
    phys = properties.get("HID_PHYS")
    if phys:
        return f"{PHYS_ID_PREFIX}{phys}"
    vid = properties.get("ID_VENDOR_ID")
    pid = properties.get("ID_MODEL_ID")
    if vid and pid:
        return f"usb:{vid}:{pid}"
    devpath = properties.get("DEVPATH")
    if devpath:
        return devpath
    return None


def parse_hid_id(hid_id: str) -> tuple[str, str] | None:
    """Parses the raw sysfs `HID_ID` field (format `bus:vendor:product`,
    each hex, e.g. `0003:00002DC8:00006012`) into lowercase 4-hex-digit
    vendor/product strings matching profiles.py's expected format. This is
    the *only* vendor/product signal present in a raw `/sys/bus/hid/devices/
    */uevent` file — `ID_VENDOR_ID`/`ID_MODEL_ID` are udev-database-computed
    properties that only exist on a live pyudev Monitor event, never in the
    static sysfs uevent file. Confirmed via live testing 2026-08-20: this
    gap silently classified every hidraw-liveness-detected controller as
    "generic", which is exactly backwards — hidraw-liveness is precisely
    the path used for the bounciest hardware (Steam Puck, 8BitDo dongle)
    that most needs correct per-class debounce timing.
    """
    parts = hid_id.split(":")
    if len(parts) != 3:
        return None
    _bus, vendor_hex, product_hex = parts
    try:
        vendor = f"{int(vendor_hex, 16) & 0xFFFF:04x}"
        product = f"{int(product_hex, 16) & 0xFFFF:04x}"
    except ValueError:
        return None
    return vendor, product


def vendor_product(properties: dict) -> tuple[str, str]:
    """Vendor/product lookup that works for both live pyudev Monitor
    properties (ID_VENDOR_ID/ID_MODEL_ID) and raw sysfs uevent dicts
    (HID_ID only) — see parse_hid_id() docstring."""
    vendor_id = (properties.get("ID_VENDOR_ID") or "").lower()
    product_id = (properties.get("ID_MODEL_ID") or "").lower()
    if vendor_id and product_id:
        return vendor_id, product_id
    parsed = parse_hid_id(properties.get("HID_ID", ""))
    if parsed:
        return parsed
    return vendor_id, product_id


def device_name(properties: dict) -> str:
    """HID-subsystem events carry the device name under `HID_NAME`;
    input-subsystem (evdev child) events carry the same string under the
    generic `NAME` key instead and never set `HID_NAME` at all. Checking
    only `HID_NAME` (the original port) silently failed name-pattern
    matching for every input-subsystem event — confirmed via live testing
    2026-08-20 against a real 8BitDo Ultimate 2."""
    return properties.get("HID_NAME") or properties.get("NAME", "")


def is_candidate_hid(properties: dict) -> bool:
    """ID_INPUT_JOYSTICK is the primary, protocol-agnostic signal (only
    present on live pyudev events, never in a raw sysfs uevent read). HID
    name-pattern matching and the Valve vendor-ID check are v1's original
    heuristics (controller-liveness-watch.py's is_candidate()), kept as a
    secondary net for HID-subsystem events that don't carry
    ID_INPUT_JOYSTICK at all — which is every event read from a raw sysfs
    uevent file, i.e. the entire hidraw-liveness detection path.

    Checked before anything else: a virtual (uinput) devpath is never a
    real controller, regardless of what properties it otherwise carries —
    see _VIRTUAL_DEVPATH_PREFIX's docstring.
    """
    if properties.get("DEVPATH", "").startswith(_VIRTUAL_DEVPATH_PREFIX):
        return False
    if properties.get("ID_INPUT_JOYSTICK") == "1":
        return True
    vendor_id, _ = vendor_product(properties)
    if vendor_id == "28de":  # Valve
        return True
    name = device_name(properties)
    if not name:
        return False
    if any(x in name for x in _EXCLUDE_PATTERNS):
        return False
    return any(p in name for p in _NAME_PATTERNS)


def device_present(device_id: str, hid_root: str = HID_ROOT, usb_root: str = "/sys/bus/usb/devices") -> bool:
    """Point-in-time presence check for a specific device_id, used by
    state_machine's owner-watch loop as defense-in-depth alongside the
    debounced connect/disconnect events (matches v1's `id_present`, which
    the no-controller-timeout logic in watcher-process.sh checked directly
    rather than relying solely on already-processed events).
    """
    if device_id.startswith("usb:"):
        _, vid, pid = device_id.split(":", 2)
        vid, pid = vid.lower(), pid.lower()
        for dev_dir in glob.glob(os.path.join(usb_root, "*")):
            vid_file = os.path.join(dev_dir, "idVendor")
            pid_file = os.path.join(dev_dir, "idProduct")
            if not (os.path.exists(vid_file) and os.path.exists(pid_file)):
                continue
            try:
                with open(vid_file) as f:
                    dev_vid = f.read().strip().lower()
                with open(pid_file) as f:
                    dev_pid = f.read().strip().lower()
            except OSError:
                continue
            if dev_vid == vid and dev_pid == pid:
                return True
        return False

    if device_id.startswith(PHYS_ID_PREFIX):
        # A phys id names a dongle slot, which exists whether or not a
        # controller is talking through it, so this only proves the dongle
        # is plugged in. Whether the controller itself is alive is the
        # hidraw liveness watcher's call (HidrawLivenessWatcher.is_live).
        wanted = f"HID_PHYS={device_id[len(PHYS_ID_PREFIX):]}"
    else:
        wanted = f"HID_UNIQ={device_id}"
    for uevent_path in glob.glob(os.path.join(hid_root, "*", "uevent")):
        try:
            with open(uevent_path) as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        if wanted in lines:
            return True
    return False


def owner_present(
    device_id: str,
    is_live: Callable[[str], bool] | None = None,
    hid_root: str = HID_ROOT,
    usb_root: str = "/sys/bus/usb/devices",
) -> bool:
    """Is the session owner's controller still there? Either hidraw reports
    are flowing for it, or sysfs still lists it. A phys id (a dongle slot)
    is only ever vouched for by live reports: the dongle staying plugged in
    says nothing about the controller behind it.
    """
    if is_live is not None and is_live(device_id):
        return True
    if device_id.startswith(PHYS_ID_PREFIX):
        return False
    return device_present(device_id, hid_root, usb_root)


def find_evdev_path_for_device(device_id: str) -> str | None:
    """Resolves an already-identified stable device_id (see
    stable_device_id()) back to its /dev/input/eventN node — for a
    component that needs to read raw button events from one *specific,
    already-known* device, not classify an unknown one. Currently only used
    by manual_exit.py's couch-mode-exit shortcut watcher, which only ever
    watches the current owner.

    Reuses the same HID-parent identity merge as UdevWatcher._on_udev_event
    (an evdev child node carries ID_INPUT_JOYSTICK but never HID_UNIQ; the
    stable identity lives on its HID-subsystem parent) so this resolves the
    same device_id the rest of the pipeline already uses.
    """
    try:
        import pyudev
    except ImportError:
        return None
    try:
        context = pyudev.Context()
    except Exception:
        return None
    for device in context.list_devices(subsystem="input"):
        devnode = device.device_node
        if not devnode or not os.path.basename(devnode).startswith("event"):
            continue
        properties = dict(device.properties)
        hid_parent = device.find_parent("hid")
        if hid_parent is not None:
            merged = dict(hid_parent.properties)
            merged.update(properties)
            properties = merged
        if stable_device_id(properties) == device_id:
            return devnode
        # A phys id names the HID interface itself; the evdev child carries
        # its parent's HID_PHYS after the merge above.
        if device_id.startswith(PHYS_ID_PREFIX) and properties.get("HID_PHYS") == device_id[len(PHYS_ID_PREFIX):]:
            return devnode
    return None


def profile_for(properties: dict):
    vendor_id, product_id = vendor_product(properties)
    return match_profile(vendor_id=vendor_id, product_id=product_id, hid_name=device_name(properties))


@dataclass
class DeviceInfo:
    device_id: str
    hid_name: str
    profile_id: str
    device_class: str
    source: str


class UdevWatcher:
    """Long-running pyudev observer feeding RawEvents into a callback. Real
    hardware/udev dependent — exercised on real hardware, not in the unit
    test suite (see tests/test_debounce.py and test_state_machine.py for
    the parts of this pipeline that ARE unit-testable without hardware).

    pyudev.MonitorObserver delivers every event on its own background
    thread, never the asyncio event loop's thread — confirmed the hard way
    2026-08-20: calling `feed()` (which does `asyncio.ensure_future`)
    directly from that callback crashed with "no current event loop in
    thread 'Thread-1'" the first time a real udev event arrived during
    live testing. `_on_udev_event` must only ever hand off to the loop via
    `call_soon_threadsafe` — never call `self._feed` directly.
    """

    def __init__(self, feed: Callable[[RawEvent], None], health: Health) -> None:
        self._feed = feed
        self._health = health
        self._observer = None
        self._context = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # DEVPATH -> (device_id, device_class) resolved at ADD time, reused
        # on the matching REMOVE for the same devpath instead of
        # re-resolving from a tree that may be mid-teardown by then. Live
        # testing 2026-08-20 found the HID-parent walk (see _on_udev_event)
        # can fail on REMOVE even when it succeeded on the matching ADD —
        # the parent's sysfs entry is sometimes already gone by the time
        # an input-subsystem child's remove event is delivered, splitting
        # one physical disconnect back into two device_ids. Caching by the
        # event's own DEVPATH (stable across one connect session, since add
        # and remove for the same instance reference the same sysfs path)
        # closes that gap without needing the parent to still exist.
        self._resolved_by_devpath: dict[str, tuple[str, str]] = {}

    def start(self) -> None:
        try:
            import pyudev
        except ImportError as e:
            self._health.failed("devices", "pyudev not installed", str(e))
            return

        try:
            self._loop = asyncio.get_event_loop()
            self._context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(self._context)
            monitor.filter_by(subsystem="input")
            monitor.filter_by(subsystem="hid")
            self._observer = pyudev.MonitorObserver(monitor, callback=self._on_udev_event)
            self._observer.start()
            self._health.ok("devices", "udev observer running")
        except Exception as e:
            # Permission denied on netlink socket, no udev running, etc. —
            # this is the "detection subsystem itself is broken" case from
            # the plan's tray table, distinct from "nothing connected."
            self._health.failed("devices", "udev observer failed to start", str(e))
            logger.exception("devices: udev observer failed to start")

    def _on_udev_event(self, device) -> None:
        # Runs on pyudev's MonitorObserver thread — see class docstring.
        # Keep this callback free of anything that touches the event loop
        # except the single call_soon_threadsafe handoff at the end.
        properties = dict(device.properties)
        devpath = properties.get("DEVPATH", "")
        action = properties.get("ACTION", "")

        cached = self._resolved_by_devpath.get(devpath) if devpath else None
        if cached is not None:
            # Reuse the identity resolved when THIS SAME devpath was added
            # — see _resolved_by_devpath's docstring in __init__ for why
            # re-deriving on REMOVE is unreliable.
            device_id, device_class = cached
            logger.debug("devices[%s]: reused cached identity for devpath %s", device_id, devpath)
        else:
            # A single physical controller fires TWO independent udev
            # events on connect: one from the "hid" subsystem (carries
            # HID_UNIQ/HID_NAME — the good identity) and one from the
            # "input" subsystem for its child evdev node (carries
            # ID_INPUT_JOYSTICK but never HID_UNIQ). Walk up to the HID
            # parent and merge its identity fields in, so both events for
            # the same physical device resolve to one device_id — confirmed
            # via live testing 2026-08-20 (8BitDo showed up as both
            # "950F5726DC" and "usb:2dc8:6012" before this fix).
            if properties.get("SUBSYSTEM") != "hid":
                hid_parent = device.find_parent("hid")
                if hid_parent is not None:
                    merged = dict(hid_parent.properties)
                    merged.update(properties)
                    properties = merged
                else:
                    logger.debug("devices: no HID parent found for devpath %s (non-hid subsystem event)", devpath)

            if not is_candidate_hid(properties):
                return
            device_id = stable_device_id(properties)
            if not device_id:
                return
            device_class = profile_for(properties).device_class

        if action == "add":
            kind = RawKind.ADD
        elif action == "remove":
            kind = RawKind.REMOVE
        else:
            # "change" deliberately does NOT count as a connect. Root
            # cause of a real incident 2026-08-30: pacman's own
            # 35-systemd-udev-reload.hook fires `udevadm trigger -c
            # change` -- a SYSTEM-WIDE "change" event for every device on
            # the box -- as a PostTransaction hook on ANY package install/
            # upgrade/remove that ships files under
            # /usr/lib/udev/rules.d/* (this package included, but not
            # exclusively -- any such package on the system, ansible-
            # deployed or not). With "change" treated as a fresh connect,
            # this handler saw the udev retrigger for an already-connected
            # controller (HID_UNIQ 950F5726DC, an 8BitDo pad -- the same
            # device this file's own test fixtures already use, from the
            # unrelated two-devpaths-one-controller fix) and reported it
            # as a brand new physical connect, firing a full couch-mode
            # activation -- screen unlock + real CEC wake to the TV --
            # with no controller having actually been touched. No test in
            # this file ever exercised the "change" branch and no comment
            # justified it; it was carried unchanged from the very first
            # v2 prototype commit. Genuine connects reliably fire "add"
            # (every existing test here uses "add"); only that should ever
            # start a new device's identity resolution.
            return

        if devpath:
            if kind == RawKind.ADD:
                self._resolved_by_devpath[devpath] = (device_id, device_class)
            else:
                self._resolved_by_devpath.pop(devpath, None)

        event = RawEvent(device_id=device_id, kind=kind, device_class=device_class, source="udev")
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._feed, event)

    def stop(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer = None


# Confirmed via a live captured hidraw dump 2026-08-22 on a Steam
# Controller Puck: a bare 2-byte report (0x79 + a toggling status byte)
# fires on the dock's hidraw interface every time the controller is
# placed in or removed from the charging cradle -- completely independent
# of whether it's actually powered on. Docking to charge alone was enough
# to false-trigger couch mode before this filter existed (reported live
# 2026-08-22: "steam controller was offline, I connected it to the puck
# to charge it, and it triggered couch mode"). The same report ID also
# appears once at the very start of a REAL power-on, but in the same
# capture it was immediately followed (same instant) by the actual
# telemetry stream on different report IDs -- so filtering out 0x79
# specifically costs no perceptible responsiveness for a real connect, it
# just stops a bare dock-status blip from being mistaken for one on its
# own.
_STEAM_PUCK_STATUS_ONLY_REPORT_IDS = frozenset({0x79})


def _is_status_only_report(data: bytes, device_class: str) -> bool:
    if device_class != "steam_puck":
        return False
    return len(data) == 2 and data[0] in _STEAM_PUCK_STATUS_ONLY_REPORT_IDS


DEFAULT_FLOOD_READS_PER_S = 1500.0
MAX_REPORTS_PER_WAKEUP = 64
FLOOD_LOG_EVERY = 100


class HidrawLivenessWatcher:
    """Direct port of v1's controller-liveness-watch.py: watches actual HID
    report data flow on /dev/hidraw* for receivers that produce no uevents
    at all on power toggle. Runs as an asyncio task polling+selecting on
    the candidate fds, rather than a separate systemd unit as in v1 — one
    daemon, one event loop.
    """

    def __init__(
        self,
        feed: Callable[[RawEvent], None],
        health: Health | None = None,
        *,
        rescan_interval_s: float = 5.0,
        remove_timeout_s: float = 6.0,
        flood_reads_per_s: float = DEFAULT_FLOOD_READS_PER_S,
        flood_backoff_s: float = 2.0,
    ) -> None:
        self._feed = feed
        self._health = health
        self._rescan_interval_s = rescan_interval_s
        self._remove_timeout_s = remove_timeout_s
        # Reads are counted per report, not per wakeup (see _on_readable).
        # The cap is a runaway guard, not a rate limit on real hardware:
        # the Steam Controller Puck streams ~400 reports/s while a
        # controller is on, even idle, which the original 200/s cap
        # mistook for a flood every ~2.5s (issue #54). Found live
        # 2026-08-30: a misbehaving/flooding receiver (level-triggered
        # `loop.add_reader` fires again the instant a read drains less than
        # what's pending) drove 7.2M reads / 22.7GB in under an hour with
        # no ceiling at all, pegging the event loop and ballooning the
        # daemon's read-cache footprint. Exceeding the cap backs the fd off
        # (removes it from the selector, without closing it) for
        # `flood_backoff_s` instead of tearing down device tracking --
        # a real device recovering from a bad burst should resume normally,
        # not get treated as removed.
        self._flood_reads_per_s = flood_reads_per_s
        self._flood_backoff_s = flood_backoff_s
        self._read_window_start: dict[int, float] = {}
        self._read_window_count: dict[int, int] = {}
        self._flood_trips: dict[int, int] = {}
        self._task: asyncio.Task | None = None
        self._fds: dict[int, tuple[str, str, str]] = {}  # fd -> (path, device_id, device_class)
        self._last_seen: dict[str, float] = {}
        self._reported_live: set[str] = set()
        # device_id -> device_class for devices currently reported live, so
        # the REMOVE event (fired from the timeout loop below, which only
        # has device_id) still carries the right class instead of silently
        # falling back to RawEvent's "generic" default.
        self._device_class_by_id: dict[str, str] = {}

    @staticmethod
    def _read_uevent(path: str) -> dict:
        values: dict[str, str] = {}
        try:
            with open(os.path.join(path, "uevent")) as f:
                for line in f:
                    if "=" in line:
                        key, _, value = line.rstrip("\n").partition("=")
                        values[key] = value
        except OSError:
            pass
        return values

    def _find_candidate_nodes(self):
        for hid_path in sorted(glob.glob(os.path.join(HID_ROOT, "*"))):
            uevent = self._read_uevent(hid_path)
            if not is_candidate_hid(uevent):
                continue
            device_id = stable_device_id(uevent) or os.path.basename(hid_path)
            profile = profile_for(uevent)
            for node in sorted(glob.glob(os.path.join(hid_path, "hidraw", "hidraw*"))):
                yield "/dev/" + os.path.basename(node), device_id, profile.device_class

    def start(self) -> None:
        if self._health is not None:
            self._task = supervise("hidraw_liveness", self._run(), self._health)
        else:
            self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        loop = asyncio.get_event_loop()
        last_scan = 0.0
        try:
            while True:
                now = time.monotonic()
                if now - last_scan >= self._rescan_interval_s:
                    last_scan = now
                    self._rescan(loop)

                if not self._fds:
                    await asyncio.sleep(1.0)
                else:
                    await asyncio.sleep(0.5)

                now = time.monotonic()
                for device_id in list(self._reported_live):
                    if now - self._last_seen.get(device_id, 0.0) > self._remove_timeout_s:
                        self._reported_live.discard(device_id)
                        device_class = self._device_class_by_id.pop(device_id, "generic")
                        self._feed(RawEvent(device_id=device_id, kind=RawKind.REMOVE, device_class=device_class, source="hidraw_liveness"))
        except asyncio.CancelledError:
            pass
        finally:
            for fd in list(self._fds):
                self._safe_remove_reader(loop, fd)

    def _rescan(self, loop: asyncio.AbstractEventLoop) -> None:
        wanted = {path: (device_id, device_class) for path, device_id, device_class in self._find_candidate_nodes()}
        open_paths = {path for path, _, _ in self._fds.values()}

        for path, (device_id, device_class) in wanted.items():
            if path in open_paths:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            self._fds[fd] = (path, device_id, device_class)
            loop.add_reader(fd, self._on_readable, fd)

        for fd, (path, _device_id, _device_class) in list(self._fds.items()):
            if path not in wanted:
                self._safe_remove_reader(loop, fd)
                del self._fds[fd]
                self._read_window_start.pop(fd, None)
                self._read_window_count.pop(fd, None)
                self._flood_trips.pop(fd, None)

    def _safe_remove_reader(self, loop: asyncio.AbstractEventLoop, fd: int) -> None:
        try:
            loop.remove_reader(fd)
            os.close(fd)
        except OSError:
            pass

    def is_live(self, device_id: str) -> bool:
        """True while reports for `device_id` are flowing: the same signal
        that raises its ADD and, by going quiet, its REMOVE."""
        return device_id in self._reported_live

    def seconds_since_activity(self, device_id: str) -> float | None:
        seen = self._last_seen.get(device_id)
        return None if seen is None else time.monotonic() - seen

    def _on_readable(self, fd: int) -> None:
        path, device_id, device_class = self._fds.get(fd, (None, None, None))
        if device_id is None:
            return

        # The selector is level-triggered: draining only one report per
        # wakeup at ~400 reports/s means ~400 wakeups/s of pure overhead
        # and, worse, a flood counter that measures the wakeups rather than
        # the device. Drain what is pending (bounded, so one chatty node
        # can't starve the loop) and let the flood guard count reports.
        for _ in range(MAX_REPORTS_PER_WAKEUP):
            try:
                data = os.read(fd, 4096)
            except (BlockingIOError, InterruptedError):  # drained
                return
            except OSError as e:
                self._drop_node(fd, device_id, path, str(e))
                return
            if not data:
                self._drop_node(fd, device_id, path, "end of file")
                return
            self._handle_report(device_id, device_class, data)
            if self._over_flood_threshold(fd, device_id, device_class, path):
                return

    def _drop_node(self, fd: int, device_id: str, path: str, reason: str) -> None:
        """The device behind this fd is gone. Close it now: the selector
        reports a dead node as readable without end (one full CPU core), and
        a replug that gets the same /dev/hidrawN would look "already open"
        to _rescan(), so the new device was never read."""
        logger.info("devices[%s]: hidraw node %s is gone (%s), closing it", device_id, path, reason)
        self._safe_remove_reader(asyncio.get_event_loop(), fd)
        self._fds.pop(fd, None)
        self._read_window_start.pop(fd, None)
        self._read_window_count.pop(fd, None)
        self._flood_trips.pop(fd, None)

    def _handle_report(self, device_id: str, device_class: str, data: bytes) -> None:
        if _is_status_only_report(data, device_class):
            if logger.isEnabledFor(logging.DEBUG):
                # data.hex() is only worth building once we know it'll
                # actually be logged -- as a plain call argument it would
                # otherwise be evaluated on every single report regardless
                # of level, which is wasted work at any real report volume.
                logger.debug(
                    "devices[%s]: ignoring status-only report %s (dock presence/charge toggle, not real activity)",
                    device_id, data.hex(),
                )
            return
        self._mark_seen(device_id, device_class)

    def _mark_seen(self, device_id: str, device_class: str) -> None:
        self._last_seen[device_id] = time.monotonic()
        if device_id not in self._reported_live:
            self._reported_live.add(device_id)
            self._device_class_by_id[device_id] = device_class
            self._feed(RawEvent(device_id=device_id, kind=RawKind.ADD, device_class=device_class, source="hidraw_liveness"))

    def _over_flood_threshold(self, fd: int, device_id: str, device_class: str, path: str) -> bool:
        """Per-fd sliding-window report-rate cap -- see __init__'s comment
        for the live incident this closes. Returns True (and backs the fd
        off) if reading should stop for now. Called once per report read.

        A device that trips this is by definition sending data, so it is
        marked live before backing off: otherwise the backoff window itself
        would count as silence toward the REMOVE timeout and an
        owner-absence verdict (issue #55).
        """
        now = time.monotonic()
        window_start = self._read_window_start.get(fd)
        if window_start is None or now - window_start >= 1.0:
            self._read_window_start[fd] = now
            self._read_window_count[fd] = 0

        count = self._read_window_count.get(fd, 0) + 1
        self._read_window_count[fd] = count
        if count <= self._flood_reads_per_s:
            return False

        trips = self._flood_trips.get(fd, 0) + 1
        self._flood_trips[fd] = trips
        # One warning, then a summary every 100th trip: a node that keeps
        # tripping must not turn the journal into the flood.
        if trips == 1 or trips % FLOOD_LOG_EVERY == 0:
            logger.warning(
                "devices[%s]: hidraw node %s exceeded %d reports/s, backing off %.1fs "
                "(flooding or misbehaving device? trip %d)",
                device_id, path, int(self._flood_reads_per_s), self._flood_backoff_s, trips,
            )
        self._mark_seen(device_id, device_class)
        self._back_off_reader(fd)
        return True

    def _back_off_reader(self, fd: int) -> None:
        loop = asyncio.get_event_loop()
        try:
            loop.remove_reader(fd)
        except OSError:
            pass
        loop.call_later(self._flood_backoff_s, self._resume_reader, fd)

    def _resume_reader(self, fd: int) -> None:
        # The device may have gone away (and the fd been closed by a
        # _rescan() in the meantime) while backed off -- fd is a raw OS
        # int the kernel is free to reuse for an unrelated open() the
        # instant it's closed, so re-adding a reader on it here would be
        # arming the selector against whatever that fd number now points
        # to. Only resume if _rescan() still considers this fd live.
        if fd not in self._fds:
            return
        self._read_window_start.pop(fd, None)
        self._read_window_count.pop(fd, None)
        loop = asyncio.get_event_loop()
        loop.add_reader(fd, self._on_readable, fd)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
