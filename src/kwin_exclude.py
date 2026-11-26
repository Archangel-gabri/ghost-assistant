"""
kwin_exclude.py — keep the overlay out of screen sharing and screenshots on KDE.

KWin 6 has a per-window "exclude from capture" flag: screencasts (a call's screen
share through the portal) and screenshots skip such a window while the person in
front of the screen still sees it. A one-shot KWin script sets the flag on our own
window, found by process id, so no window rule has to be written into the
desktop's settings.

Measured on Plasma 6.8.3 (2026-11-26): with the flag a Spectacle frame had no
overlay at the place of its run button; with the flag cleared the button was
there. The flag has to be set again whenever the window is shown, because an
override-redirect window is a new KWin object after every map.
"""

import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("kwin-exclude")

SCRIPT = """\
for (const w of workspace.windowList()) {
    if (w.pid === %(pid)d) {
        w.excludeFromCapture = %(flag)s;
    }
}
"""


def supported() -> bool:
    """A KDE session with a session bus; elsewhere there is no KWin to ask."""
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
    return "KDE" in desktop and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))


def script_text(pid: int, flag: bool) -> str:
    return SCRIPT % {"pid": int(pid), "flag": "true" if flag else "false"}


def _run_script(path: str, name: str) -> None:
    """loadScript → run → unloadScript over the session bus."""
    from jeepney import DBusAddress, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    scripting = DBusAddress("/Scripting", bus_name="org.kde.KWin",
                            interface="org.kde.kwin.Scripting")
    connection = open_dbus_connection(bus="SESSION")
    try:
        reply = connection.send_and_get_reply(
            new_method_call(scripting, "loadScript", "ss", (path, name)), timeout=3)
        script_id = reply.body[0]
        if script_id < 0:
            raise RuntimeError("KWin refused the script")
        script = DBusAddress(f"/Scripting/Script{script_id}", bus_name="org.kde.KWin",
                             interface="org.kde.kwin.Script")
        connection.send_and_get_reply(new_method_call(script, "run"), timeout=3)
        time.sleep(0.3)                          # let KWin evaluate before the unload
        connection.send_and_get_reply(
            new_method_call(scripting, "unloadScript", "s", (name,)), timeout=3)
    finally:
        connection.close()


def set_excluded(flag: bool = True, pid: Optional[int] = None,
                 runner: Optional[Callable[[str, str], None]] = None) -> bool:
    """Set the flag on our windows. False when KWin could not be asked."""
    pid = os.getpid() if pid is None else pid
    runner = runner or _run_script
    directory = Path(tempfile.mkdtemp(prefix="ghost-kwin-",
                                      dir=os.environ.get("XDG_RUNTIME_DIR") or None))
    path = directory / "exclude.js"
    try:
        path.write_text(script_text(pid, flag), encoding="utf-8")
        runner(str(path), f"ghost-exclude-{pid}")
        return True
    except Exception as error:                   # noqa: BLE001 - hiding must never break the overlay
        logger.warning("KWin did not take the capture flag: %s", type(error).__name__)
        return False
    finally:
        path.unlink(missing_ok=True)
        try:
            directory.rmdir()
        except OSError:
            pass


def set_excluded_async(flag: bool = True) -> threading.Thread:
    """Off the GUI thread: D-Bus round trips must not stall the overlay."""
    thread = threading.Thread(target=set_excluded, args=(flag,), daemon=True,
                              name="ghost-kwin-exclude")
    thread.start()
    return thread
