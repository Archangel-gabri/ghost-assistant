"""Shared test isolation."""

import pytest


@pytest.fixture(autouse=True)
def _private_runtime_dir(monkeypatch, tmp_path_factory):
    """Tests never touch the real Ghost socket or the saved settings of the user.

    A running Ghost owns $XDG_RUNTIME_DIR/ghost-<uid>.sock; a test window that
    bound or unlinked it would break the owner's hotkeys mid-interview.
    """
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path_factory.mktemp("runtime")))
    # Settings picked in the panel are saved there; tests start from a clean slate.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
    # No real compositor either: a test that wants Wayland says so itself.
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
