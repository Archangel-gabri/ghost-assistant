"""
kwin_capture.py — a screenshot that actually sees the screen under Wayland.

KDE's compositor owns the framebuffer: an X11 grab (mss) returns a black frame for
everything it does not own, so on a Wayland session the 📸 button would send the
model a black picture. KWin exposes org.kde.KWin.ScreenShot2 over D-Bus and hands
back a file descriptor with PNG bytes.

jeepney is optional: without it, or without KWin, the caller falls back to mss.
"""

import logging
import os
import shutil
import time
from typing import Callable, Optional

logger = logging.getLogger("kwin_capture")

SERVICE = "org.kde.KWin"
PATH = "/org/kde/KWin/ScreenShot2"
INTERFACE = "org.kde.KWin.ScreenShot2"
MAX_BYTES = 32 * 1024 * 1024


def supported() -> bool:
    """Wayland session with a KWin that offers the screenshot interface."""
    if not os.environ.get("WAYLAND_DISPLAY"):
        return False
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "kde" not in desktop and "plasma" not in desktop:
        return False
    return bool(shutil.which("python3"))


def _jeepney_capture(area) -> Optional[bytes]:
    """CaptureArea writes PNG into a pipe we hand over; the reply is metadata only."""
    try:
        from jeepney import DBusAddress, new_method_call
        from jeepney.io.blocking import open_dbus_connection
    except ImportError:
        logger.info("jeepney is not installed — Wayland screenshots unavailable")
        return None
    read_fd, write_fd = os.pipe()
    connection = None
    try:
        connection = open_dbus_connection(bus="SESSION", enable_fds=True)
        proxy = DBusAddress(PATH, bus_name=SERVICE, interface=INTERFACE)
        x, y, width, height = (int(value) for value in area)
        request = new_method_call(proxy, "CaptureArea", "iiuua{sv}h",
                                 (x, y, width, height, {}, write_fd))
        reply = connection.send_and_get_reply(request, timeout=10)
        if reply.header.message_type.name != "method_return":
            detail = reply.body[0] if reply.body else "no detail"
            logger.warning("KWin refused the screenshot: %s", detail)
            return None
        os.close(write_fd)
        write_fd = -1
        payload = _drain(read_fd)
        if len(payload) > MAX_BYTES:
            logger.warning("KWin screenshot exceeded %s bytes", MAX_BYTES)
            return None
        return payload or None
    except Exception as error:                       # noqa: BLE001 - any D-Bus failure means "use mss"
        logger.warning("KWin screenshot failed: %s", type(error).__name__)
        return None
    finally:
        for descriptor in (write_fd, read_fd):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        if connection is not None:
            try:
                connection.close()
            except Exception:                        # noqa: BLE001
                pass


def _drain(read_fd: int, budget_ms: int = 6000) -> bytes:
    """Read until EOF or the budget runs out; KWin closes the pipe when done."""
    import select

    chunks = []
    total = 0
    deadline = time.monotonic() + budget_ms / 1000.0
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        ready, _, _ = select.select([read_fd], [], [], remaining)
        if not ready:
            logger.warning("KWin screenshot pipe stayed silent for %d ms", budget_ms)
            break
        piece = os.read(read_fd, 1 << 20)
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
        if total > MAX_BYTES:
            break
    return b"".join(chunks)


def capture_area(area, transport: Optional[Callable] = None) -> Optional[bytes]:
    """PNG bytes of a screen rectangle, or None when this path cannot be used.

    An injected transport (tests, another compositor) is called whatever the
    session says; the built-in D-Bus transport first checks the session.
    """
    if transport is None and not supported():
        return None
    return (transport or _jeepney_capture)(tuple(area))


def looks_empty(png: bytes, samples: int = 400) -> bool:
    """A frame with no detail: what an X11 grab of a Wayland screen returns."""
    if not png:
        return True
    try:
        import io

        from PIL import Image

        image = Image.open(io.BytesIO(png)).convert("RGB")
    except Exception:                                # noqa: BLE001 - unreadable is as good as empty
        return True
    width, height = image.size
    if width < 4 or height < 4:
        return True
    step_x = max(1, width // 20)
    step_y = max(1, height // 20)
    seen = 0
    distinct = set()
    for y in range(0, height, step_y):
        for x in range(0, width, step_x):
            distinct.add(image.getpixel((x, y)))
            seen += 1
            if seen >= samples:
                break
        if seen >= samples:
            break
    return len(distinct) <= 1
