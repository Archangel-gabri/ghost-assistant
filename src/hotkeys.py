"""
hotkeys.py — keys that work while the video call owns the keyboard.

During an interview the overlay never has focus: Zoom or the browser does. An
application-wide Qt shortcut is therefore useless, so keys are grabbed on the X11
root window and delivered to the GUI thread through a queue drained by a timer.

Without python-xlib, without DISPLAY, or on a pure Wayland session, start() simply
reports that it is unavailable and the interface keeps its on-screen buttons.
"""

import logging
import os
import queue
import threading
import time
from typing import Callable, Optional

try:
    from Xlib import X, XK as _xk
    from Xlib.display import Display as _Display
    from Xlib.error import DisplayError as _DisplayError
    from Xlib.error import XError as _XError
    _HAVE_XLIB = True
except ImportError:
    _HAVE_XLIB = False

logger = logging.getLogger("hotkeys")

_MODIFIERS = {"ctrl": "control", "control": "control", "shift": "shift",
              "alt": "alt", "mod1": "alt", "super": "super", "meta": "super",
              "cmd": "super", "win": "super"}

# Caps Lock and Num Lock must not change what a bound key does.
_IGNORED_MASKS = (0, X.Mod2Mask, X.LockMask, X.Mod2Mask | X.LockMask) if _HAVE_XLIB else ()


DEFAULT_COMBOS = {
    "ask": "Ctrl+Return",
    "screenshot": "Ctrl+Shift+S",
    "hide": "Ctrl+Shift+H",
    "mode": "Ctrl+Shift+A",
}


def configured_combos(config: dict) -> dict:
    """The actions Ghost reacts to: defaults, overridden by the `hotkeys` block."""
    combos = dict(DEFAULT_COMBOS)
    for action, combo in ((config or {}).get("hotkeys") or {}).items():
        if action in combos and isinstance(combo, str) and combo.strip():
            combos[action] = combo.strip()
    return combos


def available() -> bool:
    """X11 key grabbing is possible on this session."""
    return bool(_HAVE_XLIB and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))


class Hotkeys:
    """Root-window key grabs with the callbacks delivered on the caller's thread."""

    def __init__(self, display_name: Optional[str] = None):
        self._display_name = display_name
        self._bindings: dict = {}
        self._keycodes: list = []
        self._display: Optional[object] = None
        self._thread: Optional[threading.Thread] = None
        self._events: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._started = False
        self._failed = []

    # ---- configuration ----

    def bind(self, combo: str, callback: Callable[[], None]) -> bool:
        """Bind "Ctrl+Shift+S" (or any modifier combination) to a zero-argument call."""
        parsed = self._parse(combo)
        if parsed is None:
            logger.warning("hotkey rejected: %s", combo)
            return False
        keysym, mask = parsed
        if not self._started:
            self._keycodes.append((combo, keysym, mask, callback))
            return True
        return self._grab(combo, keysym, mask, callback)

    @staticmethod
    def _parse(combo: str):
        if not _HAVE_XLIB or not combo:
            return None
        mask = 0
        keysym = None
        for part in str(combo).split("+"):
            raw = part.strip()
            token = raw.lower()
            if not token:
                continue
            if token in _MODIFIERS:
                mask |= {"control": X.ControlMask, "shift": X.ShiftMask,
                         "alt": X.Mod1Mask, "super": X.Mod4Mask}[_MODIFIERS[token]]
                continue
            # keysym names are case-sensitive and mixed: "s", "Return", "F15".
            for spelling in (raw, token, raw.upper(), raw.capitalize()):
                keysym = _xk.string_to_keysym(spelling)
                if keysym:
                    break
        if not keysym:
            keysym = _xk.string_to_keysym(str(combo).strip())
        if not keysym:
            return None
        return keysym, mask

    # ---- lifecycle ----

    def start(self) -> bool:
        """Open a private X connection and grab every configured combo."""
        if not available():
            return False
        try:
            self._display = _Display(self._display_name)
        except (_DisplayError, Exception):        # noqa: BLE001 - session may have no X socket
            self._display = None
            return False
        if self._display is None:
            return False
        self._started = True
        for combo, keysym, mask, callback in self._keycodes:
            self._grab(combo, keysym, mask, callback)
        self._keycodes.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ghost-hotkeys")
        self._thread.start()
        logger.info("global hotkeys grabbed: %s", ", ".join(self._names()))
        return True

    def stop(self) -> None:
        self._stop.set()
        thread, display = self._thread, self._display
        self._thread = self._display = None
        self._started = False
        self._bindings.clear()
        if display is not None:
            try:
                display.ungrab_key(X.AnyKeycode, display.screen().root)
            except Exception:                     # noqa: BLE001 - ungrab is best effort
                pass
            try:
                display.close()
            except Exception:                     # noqa: BLE001
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1)
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                break

    def drain(self, limit: int = 8) -> int:
        """Run queued keypresses. Call from the GUI thread (a QTimer does this)."""
        ran = 0
        while ran < limit:
            try:
                callback = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception as error:            # noqa: BLE001 - one bad handler must not kill keys
                logger.error("hotkey handler failed: %s", type(error).__name__)
            ran += 1
        return ran

    @property
    def names(self) -> list:
        return self._names()

    # ---- internals ----

    def _names(self) -> list:
        return sorted({combo for combo, _callback in self._bindings.values()})

    def _grab(self, combo, keysym, mask, callback) -> bool:
        display = self._display
        if display is None:
            self._keycodes.append((combo, keysym, mask, callback))
            return True
        try:
            keycode = display.keysym_to_keycode(keysym)
            if not keycode:
                logger.warning("keysym has no keycode on this keyboard: %s", combo)
                return False
            root = display.screen().root
            grabbed = 0
            for extra in _IGNORED_MASKS:
                try:
                    root.grab_key(keycode, mask | extra, True,
                                  X.GrabModeAsync, X.GrabModeAsync)
                    grabbed += 1
                except _XError:
                    continue
            display.sync()
            if not grabbed:
                logger.warning("hotkey already taken by another app: %s", combo)
                return False
            self._bindings[(keycode, mask)] = (combo, callback)
            return True
        except Exception as error:                # noqa: BLE001 - no X server, dead session
            logger.warning("hotkey grab failed (%s): %s", combo, type(error).__name__)
            return False

    def _loop(self) -> None:
        display = self._display
        wanted = X.ControlMask | X.ShiftMask | X.Mod1Mask | X.Mod4Mask
        while not self._stop.is_set():
            try:
                while display.pending_events():
                    event = display.next_event()
                    if event.type != X.KeyPress:
                        continue
                    bound = self._bindings.get((event.detail, event.state & wanted))
                    if bound:
                        self._events.put(bound[1])
            except Exception as error:            # noqa: BLE001 - X connection died with the session
                logger.warning("hotkey loop stopped: %s", type(error).__name__)
                return
            time.sleep(0.02)
