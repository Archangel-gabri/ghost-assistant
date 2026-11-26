"""
icons.py — minimalist line icons (SF Symbols / iOS style), rendered from inline
SVG so there are no external assets and the color/size match the glass theme.
"""

from functools import lru_cache
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPixmap, QPainter
from PySide6.QtSvg import QSvgRenderer

# 24×24 viewBox, 1.6px rounded strokes. {c} = stroke colour, {f} = fill.
_SVG = {
    "folder": '<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4l2 2.2H19.5A1.5 1.5 0 0 1 21 9.7v8.3A1.5 1.5 0 0 1 19.5 19.5H4.5A1.5 1.5 0 0 1 3 18Z" fill="none" stroke="{c}" stroke-width="1.6" stroke-linejoin="round"/>',
    "camera": '<rect x="3" y="7" width="18" height="13" rx="2.4" fill="none" stroke="{c}" stroke-width="1.6"/><path d="M8.5 7l1.3-2.2h4.4L15.5 7" fill="none" stroke="{c}" stroke-width="1.6" stroke-linejoin="round"/><circle cx="12" cy="13.3" r="3.3" fill="none" stroke="{c}" stroke-width="1.6"/>',
    "gear": '<circle cx="12" cy="12" r="3" fill="none" stroke="{c}" stroke-width="1.6"/><path d="M12 3.5v2.2M12 18.3v2.2M20.5 12h-2.2M5.7 12H3.5M18 6l-1.6 1.6M7.6 16.4 6 18M18 18l-1.6-1.6M7.6 7.6 6 6" stroke="{c}" stroke-width="1.6" stroke-linecap="round"/>',
    "play": '<path d="M8 5.5v13l11-6.5Z" fill="{f}" stroke="{f}" stroke-width="1.4" stroke-linejoin="round"/>',
    "stop": '<rect x="6.5" y="6.5" width="11" height="11" rx="2.6" fill="{f}"/>',
    "eye": '<path d="M2.5 12S6 5.9 12 5.9 21.5 12 21.5 12 18 18.1 12 18.1 2.5 12 2.5 12Z" fill="none" stroke="{c}" stroke-width="1.6" stroke-linejoin="round"/><circle cx="12" cy="12" r="3.1" fill="none" stroke="{c}" stroke-width="1.6"/>',
    "eye-off": '<path d="M4 4l16 16" stroke="{c}" stroke-width="1.6" stroke-linecap="round"/><path d="M9.6 6.3A9.6 9.6 0 0 1 12 6c6 0 9.5 6 9.5 6a17 17 0 0 1-2.7 3.4M6.4 8.1A17.6 17.6 0 0 0 2.5 12S6 18 12 18a9.4 9.4 0 0 0 3.3-.6" fill="none" stroke="{c}" stroke-width="1.6" stroke-linecap="round"/>',
    "chevron-down": '<path d="M7 9.5l5 5 5-5" fill="none" stroke="{c}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
    "arrow-up": '<path d="M12 19V5.6M6.2 11.4 12 5.6l5.8 5.8" fill="none" stroke="{c}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>',
    "mic": '<rect x="9" y="3.5" width="6" height="11" rx="3" fill="none" stroke="{c}" stroke-width="1.6"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.5" stroke="{c}" stroke-width="1.6" stroke-linecap="round" fill="none"/>',
}


def _icon_folder() -> str:
    """A private folder of ours: the runtime dir, else ~/.cache — never a shared /tmp."""
    import os
    import stat
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = runtime if runtime else os.path.join(os.path.expanduser("~"), ".cache")
    folder = os.path.join(base, "ghost-icons")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"{folder} is not a directory of ours")
    return folder


def icon_file(name: str, color: str = "#1d1d1f") -> str:
    """The same icon as an SVG file, for style sheets that only take a url()."""
    import hashlib
    import os
    import tempfile
    body = _SVG[name].replace("{c}", color).replace("{f}", color)
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>'
    folder = _icon_folder()
    path = os.path.join(folder, hashlib.sha1(svg.encode()).hexdigest()[:16] + ".svg")
    if not os.path.isfile(path) or os.path.islink(path):
        handle, temporary = tempfile.mkstemp(dir=folder, suffix=".svg")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(svg)
        os.replace(temporary, path)            # atomic: no half-written or planted file
    return path


@lru_cache(maxsize=64)
def icon(name: str, color: str = "#1d1d1f", size: int = 20) -> QIcon:
    """Return a crisp QIcon for the given name/colour."""
    body = _SVG[name].replace("{c}", color).replace("{f}", color)
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'{body}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pm = QPixmap(size * 2, size * 2)          # 2× for retina crispness
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    renderer.render(p)
    p.end()
    pm.setDevicePixelRatio(2.0)
    return QIcon(pm)
