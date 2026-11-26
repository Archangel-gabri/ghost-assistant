"""
screen_monitor.py — a picture of the task, without the assistant in it.

Two things a naive full-monitor grab gets wrong during an interview: the PNG of a
whole screen is slow to encode and heavy to upload, and Ghost's own overlay sits
inside the frame, so the model reads its previous hint as if the interviewer had
written it. Frames are therefore downscaled, cheaply compressed, and the overlay
region is blanked before anything leaves the machine.
"""

import io
import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

import imagehash
import mss
from PIL import Image

import kwin_capture

logger = logging.getLogger("screen_monitor")

MAX_SIDE = 1568          # vision endpoints downscale anyway; a raw 4K frame helps nobody
COMPRESS_LEVEL = 1       # optimize=True cost hundreds of milliseconds per frame


class ScreenGrabber:
    """Captures a monitor, skips unchanged frames, keeps its own window out of the picture."""

    THUMB_SIZE = (128, 128)

    def __init__(self, output_path: str = "temp_screen.png", monitor_idx: int = 0,
                 hash_threshold: int = 5, max_side: int = MAX_SIDE,
                 compress_level: int = COMPRESS_LEVEL, wayland: str = "auto",
                 wayland_transport=None, spectacle: Optional[str] = None):
        self.output_path = Path(output_path)
        self.monitor_idx = monitor_idx
        self.hash_threshold = hash_threshold
        self.max_side = max(256, int(max_side))
        self.compress_level = max(0, min(9, int(compress_level)))
        self._last_hash: Optional[imagehash.ImageHash] = None
        self._exclude: Optional[tuple] = None
        self._sct = None            # opened on the first grab, not on construction
        self.wayland = str(wayland or "auto").lower()
        self._wayland_transport = wayland_transport
        # Spectacle as the second Wayland route; the worker turns it on, tests do not.
        self._spectacle = spectacle
        self.backend = None         # "kwin", "spectacle" or "mss", set by the first grab

    # ---- own-window exclusion ----

    def set_exclude_rect(self, rect: Optional[tuple]) -> None:
        """Blank this (x, y, width, height) screen region before saving: (x, y, w, h)."""
        if rect is None:
            self._exclude = None
            return
        try:
            x, y, width, height = (int(value) for value in rect)
        except (TypeError, ValueError):
            self._exclude = None
            return
        if width > 0 and height > 0:
            self._exclude = (x, y, width, height)

    def _blank_excluded(self, img: Image.Image, origin_x: int, origin_y: int) -> Image.Image:
        if self._exclude is None:
            return img
        x, y, width, height = self._exclude
        left = max(0, x - origin_x)
        top = max(0, y - origin_y)
        right = min(img.width, left + width)
        bottom = min(img.height, top + height)
        if right - left < 4 or bottom - top < 4:
            return img
        from PIL import ImageDraw
        ImageDraw.Draw(img).rectangle((left, top, right, bottom), fill=(255, 255, 255))
        return img

    # ---- capture ----

    def _capture(self):
        if self._sct is None:
            self._sct = mss.mss()
        return self._sct

    def _wayland_image(self):
        """KWin's compositor pixels: the only ones that are not black under Wayland."""
        if self.wayland == "mss":
            return None
        if self.wayland != "kwin" and not kwin_capture.supported():
            return None
        region = self._region()
        if region is None:
            return None
        try:
            png = kwin_capture.capture_area(region, transport=self._wayland_transport)
        except Exception as error:               # noqa: BLE001 - a picture must not break an interview
            logger.warning("compositor screenshot failed: %s", type(error).__name__)
            png = None
        backend = "kwin"
        if png is None or kwin_capture.looks_empty(png):
            if self.wayland == "kwin":
                logger.warning("KWin screenshot came back empty")
            # KWin hands us nothing (or a blank frame) but lets Spectacle take the screen.
            png = self._spectacle_png()
            backend = "spectacle"
        if png is None:
            return None
        if kwin_capture.looks_empty(png):
            logger.warning("%s screenshot came back without detail", backend)
            return None
        img = Image.open(io.BytesIO(png)).convert("RGB")
        if backend == "spectacle":
            img = self._crop_to_region(img, region)
        img = self._blank_excluded(img, region[0], region[1])
        if max(img.size) > self.max_side:
            img.thumbnail((self.max_side, self.max_side), Image.LANCZOS)
        left, top, width, height = region
        self.backend = backend
        return img, {"left": left, "top": top, "width": width, "height": height}

    def _spectacle_png(self) -> Optional[bytes]:
        """The whole desktop through Spectacle, which KWin trusts with the screen."""
        if self._spectacle is None or shutil.which(self._spectacle) is None:
            return None
        directory = Path(tempfile.mkdtemp(prefix="ghost-shot-"))
        out = directory / "frame.png"
        try:
            subprocess.run([self._spectacle, "--background", "--nonotify", "--fullscreen",
                            "--output", str(out)], timeout=15, check=False,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not (out.exists() and out.stat().st_size):
                time.sleep(0.05)
            return out.read_bytes() if out.exists() and out.stat().st_size else None
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("Spectacle screenshot failed: %s", type(error).__name__)
            return None
        finally:
            out.unlink(missing_ok=True)
            try:
                directory.rmdir()
            except OSError:
                pass

    def _crop_to_region(self, img: Image.Image, region) -> Image.Image:
        """Spectacle shoots every monitor; keep the configured one."""
        sct = self._capture()
        everything = sct.monitors[0]
        left, top, width, height = region
        if (width, height) == (everything["width"], everything["height"]):
            return img
        scale = img.width / max(1, everything["width"])
        box = (int((left - everything["left"]) * scale), int((top - everything["top"]) * scale),
               int((left - everything["left"] + width) * scale),
               int((top - everything["top"] + height) * scale))
        return img.crop(box)

    def _region(self):
        sct = self._capture()
        try:
            monitor = sct.monitors[self.monitor_idx]
        except (IndexError, KeyError):
            return None
        return (monitor["left"], monitor["top"], monitor["width"], monitor["height"])

    def _capture_image(self) -> tuple:
        wayland = self._wayland_image()
        if wayland is not None:
            return wayland
        sct = self._capture()
        monitor = sct.monitors[self.monitor_idx]
        raw = sct.grab(monitor)
        img = Image.frombytes("RGB", (raw.width, raw.height), raw.bgra, "raw", "BGRX")
        img = self._blank_excluded(img, monitor["left"], monitor["top"])
        if max(img.size) > self.max_side:
            img.thumbnail((self.max_side, self.max_side), Image.LANCZOS)
        if kwin_capture.supported() and kwin_capture.looks_empty(_as_png(img)):
            # A black frame would make the model describe nothing with confidence.
            raise RuntimeError("the screen came back black: X11 cannot see a Wayland desktop")
        if self.backend is None:
            self.backend = "mss"
        return img, monitor

    def _save(self, img: Image.Image) -> Path:
        img.save(self.output_path, "PNG", compress_level=self.compress_level)
        return self.output_path

    def _compute_hash(self, img: Image.Image) -> imagehash.ImageHash:
        thumb = img.copy()
        thumb.thumbnail(self.THUMB_SIZE, Image.LANCZOS)
        return imagehash.average_hash(thumb)

    def grab(self, force: bool = False) -> Optional[Path]:
        """Capture the screen; None when nothing changed since the last frame."""
        img, _monitor = self._capture_image()
        current_hash = self._compute_hash(img)
        if not force and self._last_hash is not None:
            if abs(current_hash - self._last_hash) <= self.hash_threshold:
                return None
        self._last_hash = current_hash
        return self._save(img)

    def grab_force(self) -> Path:
        img, _monitor = self._capture_image()
        self._last_hash = self._compute_hash(img)
        return self._save(img)

    def close(self) -> None:
        sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:                     # noqa: BLE001 - already gone with the session
                pass


def _as_png(img: Image.Image) -> bytes:
    buffer = io.BytesIO()
    img.save(buffer, "PNG", compress_level=1)
    return buffer.getvalue()
