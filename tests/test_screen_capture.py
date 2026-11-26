"""Where the picture comes from: KWin's compositor under Wayland, mss elsewhere."""

import io
import random
import sys
from pathlib import Path

from PIL import Image

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import kwin_capture  # noqa: E402
from screen_monitor import ScreenGrabber  # noqa: E402

WIDTH, HEIGHT = 800, 600


class FakeCapture:
    """Stands in for mss: one monitor, a noisy frame, nothing else."""

    def __init__(self, width=WIDTH, height=HEIGHT):
        self.monitors = [{"left": 0, "top": 0, "width": width, "height": height}]
        self.width, self.height = width, height
        rng = random.Random(7)
        self.pixel = bytes(rng.randrange(256) for _ in range(width * height * 4))

    def grab(self, monitor):
        return type("Raw", (), {"width": self.width, "height": self.height,
                                "bgra": self.pixel})()

    def close(self):
        pass


def png_bytes(size=(WIDTH, HEIGHT), kind="noise") -> bytes:
    image = Image.new("RGB", size, (0, 0, 0) if kind == "black" else (20, 40, 60))
    if kind == "noise":
        rng = random.Random(11)
        pixels = image.load()
        for y in range(0, size[1], 7):
            for x in range(0, size[0], 7):
                pixels[x, y] = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _grabber(tmp_path, transport=None, **kwargs):
    """`transport` is the injected KWin answer; kwargs go to the grabber itself."""
    grabber = ScreenGrabber(output_path=str(tmp_path / "shot.png"), max_side=WIDTH, **kwargs)
    grabber._sct = FakeCapture()
    if transport is not None:
        grabber._wayland_transport = transport
    return grabber


def test_kwin_pixels_are_used_when_the_compositor_offers_them(tmp_path):
    seen = []

    def transport(area):
        seen.append(area)
        return png_bytes()

    grabber = _grabber(tmp_path, wayland="kwin", wayland_transport=transport)
    grabber.set_exclude_rect((100, 100, 200, 80))
    path = grabber.grab_force()
    image = Image.open(path).convert("RGB")
    assert seen == [(0, 0, WIDTH, HEIGHT)]
    assert grabber.backend == "kwin"
    assert image.getpixel((150, 120)) == (255, 255, 255), "the overlay must be cut out"
    assert image.getpixel((50, 50)) != (255, 255, 255)
    grabber.close()


def test_a_black_kwin_frame_falls_back_to_the_x11_grab(tmp_path):
    calls = []

    def transport(area):
        calls.append(area)
        return png_bytes(kind="black")

    grabber = _grabber(tmp_path, wayland="kwin", wayland_transport=transport)
    grabber.grab_force()
    assert len(calls) == 1
    assert grabber.backend == "mss", "a frame without detail is not a screenshot"
    grabber.close()


def test_a_refusal_from_kwin_is_not_fatal(tmp_path):
    def transport(area):
        raise RuntimeError("not authorized")

    grabber = _grabber(tmp_path, wayland="kwin", wayland_transport=transport)
    path = grabber.grab_force()
    assert Image.open(path).size == (WIDTH, HEIGHT)
    assert grabber.backend == "mss"
    grabber.close()


def test_without_a_wayland_session_nothing_is_asked(tmp_path, monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    calls = []

    def transport(area):
        calls.append(area)
        return png_bytes()

    grabber = _grabber(tmp_path, wayland="auto", wayland_transport=transport)
    grabber.grab_force()
    assert calls == []
    assert grabber.backend == "mss"
    grabber.close()


def test_an_explicit_choice_still_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    calls = []

    def transport(area):
        calls.append(area)
        return png_bytes()

    grabber = _grabber(tmp_path, wayland="kwin", wayland_transport=transport)
    grabber.grab_force()
    assert len(calls) == 1, "screenshot.wayland: kwin forces the compositor path"
    assert grabber.backend == "kwin"
    grabber.close()


def test_mss_is_left_alone_when_the_owner_asks_for_it(tmp_path):
    calls = []
    grabber = _grabber(tmp_path, wayland="mss", wayland_transport=lambda area: calls.append(1))
    grabber.grab_force()
    assert calls == []
    assert grabber.backend == "mss"
    grabber.close()


def test_a_flat_frame_is_recognised_as_no_picture():
    assert kwin_capture.looks_empty(png_bytes(kind="black"))
    assert not kwin_capture.looks_empty(png_bytes())
    assert kwin_capture.looks_empty(b"")
    assert kwin_capture.looks_empty(b"not an image at all")


def test_the_compositor_path_needs_a_wayland_kde_session(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert kwin_capture.supported()
    monkeypatch.delenv("WAYLAND_DISPLAY")
    assert not kwin_capture.supported()
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    assert not kwin_capture.supported()


def test_the_built_in_transport_stays_home_without_a_wayland_kde_session(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert kwin_capture.capture_area((0, 0, 10, 10)) is None, \
        "no D-Bus call when there is no KWin to ask"
    assert kwin_capture.capture_area((0, 0, 10, 10), transport=lambda area: png_bytes())
