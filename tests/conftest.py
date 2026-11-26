"""Shared test isolation."""

import pytest


@pytest.fixture(autouse=True)
def _private_runtime_dir(monkeypatch, tmp_path_factory):
    """Tests never touch the real Ghost socket in the user's runtime directory.

    A running Ghost owns $XDG_RUNTIME_DIR/ghost-<uid>.sock; a test window that
    bound or unlinked it would break the owner's hotkeys mid-interview.
    """
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path_factory.mktemp("runtime")))
