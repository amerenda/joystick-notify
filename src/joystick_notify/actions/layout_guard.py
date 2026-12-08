"""Re-applies the mode's screen layout after display hotplugs.

The TV now connects straight to the GPU, so the TV renegotiating HDMI
(Game Mode, input change, power cycle) is a DRM hotplug that KDE answers
with its own output configuration -- on 2026-12-07 that turned the desk
monitor and the CEC link back on in the middle of a couch session.

LayoutGuard listens to DRM uevents (no polling) and, `settle_s` after the
last one (KDE applies its configuration first), runs the `enforce`
callback, which puts the mode's layout back if it drifted.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)


def _default_monitor() -> Any:
    import pyudev

    monitor = pyudev.Monitor.from_netlink(pyudev.Context())
    monitor.filter_by(subsystem="drm")
    return monitor


class LayoutGuard:
    def __init__(
        self,
        enforce: Callable[[], Awaitable[Any]],
        *,
        settle_s: float = 2.0,
        monitor_factory: Callable[[], Any] = _default_monitor,
    ) -> None:
        self._enforce = enforce
        self._settle_s = settle_s
        self._monitor_factory = monitor_factory
        self._monitor: Any = None
        self._fd: int | None = None
        self._pending: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._fd is not None

    def start(self) -> bool:
        try:
            monitor = self._monitor_factory()
            monitor.start()
            fd = monitor.fileno()
        except Exception as exc:  # pyudev/netlink failure: run without the guard
            logger.warning("display: layout guard could not start: %s", exc)
            return False
        self._monitor, self._fd = monitor, fd
        asyncio.get_running_loop().add_reader(fd, self._on_readable)
        logger.info("display: layout guard started")
        return True

    def stop(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            asyncio.get_running_loop().remove_reader(fd)
        except RuntimeError:
            pass  # no running loop (daemon shutdown)
        self._monitor = None
        logger.info("display: layout guard stopped")

    def _on_readable(self) -> None:
        got = False
        while self._monitor is not None:
            device = self._monitor.poll(timeout=0)
            if device is None:
                break
            got = True
        if got:
            self.schedule()

    def schedule(self) -> None:
        """(Re)starts the settle timer: one enforce after a burst of events."""
        if self._pending is not None:
            self._pending.cancel()
        self._pending = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        try:
            await asyncio.sleep(self._settle_s)
            await self._enforce()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("display: layout guard enforce failed")
