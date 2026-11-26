"""The command socket that any desktop shortcut can drive Ghost with."""

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from control import ControlSocket, send_command  # noqa: E402
from ghostctl import main as ghostctl_main  # noqa: E402


@pytest.fixture
def commands():
    return {"ran": [], "asked": [], "snapped": [], "hidden": [], "modes": []}


@pytest.fixture
def socket_path(tmp_path):
    return tmp_path / "ghost-test.sock"


def make(control_commands, path):
    return ControlSocket({
        "ask": lambda text=None: control_commands["asked"].append(text) or "asked",
        "snap": lambda: control_commands["snapped"].append(1),
        "hide": lambda: control_commands["hidden"].append(1),
        "mode": lambda mode: control_commands["modes"].append(mode),
        "status": lambda: {"mode": "auto", "turns": 2},
    }, path=str(path))


def send_only(path, request):
    """Fire the command and walk away: the answer is the GUI's business."""
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(3.0)
    connection.connect(str(path))
    with connection:
        connection.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")


def talk(path, request, timeout=3.0):
    """Read-only commands answer straight away."""
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    connection.connect(str(path))
    with connection:
        connection.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        return connection.recv(65536)


def ask_from_another_thread(path, request, results):
    """A real caller waits for the answer, so the GUI must pump in another thread."""
    thread = threading.Thread(target=lambda: results.append(send_command(request, path=str(path))),
                              daemon=True)
    thread.start()
    return thread


def drain_until(app, count=1, timeout=3.0):
    """Pump the GUI-side queue until `count` commands have run."""
    drained = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and drained < count:
        drained += app.drain()
        if drained < count:
            time.sleep(0.02)
    return drained >= count


def test_a_command_runs_only_when_the_gui_thread_drains(socket_path, commands):
    app = make(commands, socket_path)
    try:
        assert app.start() == socket_path
        send_only(socket_path, {"cmd": "snap"})
        assert commands["snapped"] == [], "the accepting thread must not touch the GUI"
        assert drain_until(app)
        assert commands["snapped"] == [1]
    finally:
        app.close()


def test_the_caller_gets_an_answer_with_the_result(socket_path, commands):
    app = make(commands, socket_path)
    try:
        app.start()
        results = []
        caller = ask_from_another_thread(socket_path, {"cmd": "ask", "arg": "про опыт"}, results)
        assert drain_until(app), "the answer is written only after the GUI ran the command"
        caller.join(3)
        assert results[0]["ok"] is True
        assert results[0]["result"] == "asked"
        assert commands["asked"] == ["про опыт"]
    finally:
        app.close()


def test_status_is_answered_without_waiting_for_the_gui(socket_path, commands):
    app = make(commands, socket_path)
    try:
        app.start()
        reply = json.loads(talk(socket_path, {"cmd": "status"}))
        assert reply == {"ok": True, "mode": "auto", "turns": 2}
        assert app.drain() == 0, "status never queues work for the GUI"
    finally:
        app.close()


def test_an_unknown_command_names_the_available_ones(socket_path, commands):
    app = make(commands, socket_path)
    try:
        app.start()
        reply = json.loads(talk(socket_path, {"cmd": "teleport"}))
        assert reply["ok"] is False
        assert "snap" in reply["commands"]
    finally:
        app.close()


def test_a_failing_handler_reports_instead_of_killing_the_loop(socket_path):
    def boom(_=None):
        raise RuntimeError("panel is gone")

    app = ControlSocket({"snap": boom, "hide": lambda: "ok"}, path=str(socket_path))
    try:
        app.start()
        send_only(socket_path, {"cmd": "snap"})
        drain_until(app)
        results = []
        caller = ask_from_another_thread(socket_path, {"cmd": "hide"}, results)
        assert drain_until(app)
        caller.join(3)
        assert results[0] == {"ok": True, "result": "ok"}
        assert app.drain() == 0, "the loop survived the failing handler"
    finally:
        app.close()


def test_a_second_instance_does_not_steal_the_socket(socket_path, commands):
    first = make(commands, socket_path)
    second = make(commands, socket_path)
    try:
        assert first.start() == socket_path
        assert second.start() is None, "two Ghosts must not fight over one shortcut"
        send_only(socket_path, {"cmd": "snap"})
        drain_until(first)
        assert commands["snapped"] == [1]
    finally:
        first.close()
        second.close()


def test_a_stale_socket_file_from_a_crash_is_replaced(socket_path, commands):
    socket_path.write_text("")           # a dead process left the file behind
    app = make(commands, socket_path)
    try:
        assert app.start() == socket_path
        send_only(socket_path, {"cmd": "snap"})
        drain_until(app)
        assert commands["snapped"] == [1]
    finally:
        app.close()
    assert not socket_path.exists(), "closing must leave no dead socket behind"


def test_garbage_on_the_wire_gets_a_clean_rejection(socket_path, commands):
    app = make(commands, socket_path)
    try:
        app.start()
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(3)
        connection.connect(str(socket_path))
        with connection:
            connection.sendall(b"not json at all\n")
            reply = json.loads(connection.recv(4096))
        assert reply["ok"] is False
    finally:
        app.close()


def test_send_command_wraps_connection_failures(socket_path, commands):
    result = send_command({"cmd": "snap"}, path=str(socket_path))
    assert result["ok"] is False
    assert "error" in result

    app = make(commands, socket_path)
    try:
        app.start()
        results = []
        caller = ask_from_another_thread(socket_path, {"cmd": "hide"}, results)
        assert drain_until(app)
        caller.join(3)
        assert results and results[0]["ok"] is True
        assert commands["hidden"] == [1]
    finally:
        app.close()


def test_ghostctl_turns_words_into_commands(socket_path, commands, capsys):
    app = make(commands, socket_path)
    try:
        app.start()
        gui = threading.Thread(target=lambda: drain_until(app, count=2, timeout=4), daemon=True)
        gui.start()
        assert ghostctl_main(["--socket", str(socket_path), "mode", "manual"]) == 0
        assert ghostctl_main(["--socket", str(socket_path), "ask", "про", "миграции"]) == 0
        gui.join(5)
        assert commands["modes"] == ["manual"]
        assert commands["asked"] == ["про миграции"]
        assert '"ok": true' in capsys.readouterr().out

        assert ghostctl_main(["--socket", str(socket_path), "mode", "sideways"]) == 1
        assert ghostctl_main(["--socket", str(socket_path), "snap", "лишний"]) == 1
    finally:
        app.close()


def test_ghostctl_reports_a_closed_laptop_honestly(tmp_path, capsys):
    assert ghostctl_main(["--socket", str(tmp_path / "nothing.sock"), "snap"]) == 1
    assert "error" in capsys.readouterr().out


# ── hardening (26.11.2026) ──

def test_without_a_runtime_dir_the_socket_goes_to_a_private_directory(monkeypatch, tmp_path):
    from control import default_socket_path

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = default_socket_path()
    assert not str(path).startswith("/tmp/ghost"), "never the shared /tmp"
    assert path.parent == tmp_path / ".cache" / "ghost"


def test_an_endless_reply_is_cut_instead_of_filling_memory(tmp_path):
    from control import MAX_REPLY_BYTES

    path = tmp_path / "flood.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def flood():
        connection, _ = server.accept()
        with connection:
            connection.recv(1024)
            try:
                connection.sendall(b"x" * (MAX_REPLY_BYTES * 3))     # no newline, ever
            except OSError:
                pass

    thread = threading.Thread(target=flood, daemon=True)
    thread.start()
    try:
        reply = send_command({"cmd": "status"}, path=str(path), timeout=3.0)
        assert reply == {"ok": False, "error": "reply too large"}
    finally:
        server.close()
        thread.join(timeout=3)


def test_a_second_launch_shows_the_running_ghost_instead_of_a_copy(socket_path, capsys):
    import main

    state = {"hidden": True, "shown": 0}

    def toggle():
        state["hidden"] = not state["hidden"]
        state["shown"] += 1

    app = ControlSocket({"status": lambda: {"hidden": state["hidden"]}, "hide": toggle},
                        path=str(socket_path))
    assert app.start() == socket_path
    results = []
    thread = threading.Thread(
        target=lambda: results.append(main.show_running_ghost({"overlay": {"control_socket": str(socket_path)}})),
        daemon=True)
    thread.start()
    try:
        assert drain_until(app, count=1)
        thread.join(timeout=3)
        assert results == [True]
        assert state == {"hidden": False, "shown": 1}
        assert "уже запущен" in capsys.readouterr().err
    finally:
        app.close()


def test_nothing_running_means_a_normal_start(socket_path):
    import main

    assert main.show_running_ghost({"overlay": {"control_socket": str(socket_path)}}) is False
