"""
control.py — a command socket for hotkeys that the compositor will not give us.

On Wayland an X11 client cannot grab global keys: the compositor owns the keyboard.
So Ghost also listens on a Unix socket, and any desktop shortcut (KDE global
shortcut, Hyprland bind, a key remap, a stream-deck button) can run

    python3 src/ghostctl.py ask "почему реплики, а не шардинг"
    python3 src/ghostctl.py snap
    python3 src/ghostctl.py hide
    python3 src/ghostctl.py mode manual
    python3 src/ghostctl.py status

Commands are executed on the GUI thread; the accepting thread only queues them.
"""

import json
import logging
import os
import queue
import socket
import struct
import threading
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("control")

MAX_COMMAND_BYTES = 16 * 1024
MAX_REPLY_BYTES = 64 * 1024


def default_socket_path() -> Path:
    # Never a shared /tmp: another user could squat the name there. Without a
    # runtime dir the socket lives in a private directory of our own.
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    directory = Path(runtime) if runtime else Path.home() / ".cache" / "ghost"
    return directory / f"ghost-{os.getuid()}.sock"


def _peer_uid(connection: socket.socket) -> Optional[int]:
    """The uid on the other end of an AF_UNIX connection (Linux), else None."""
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    except OSError:
        return None
    return struct.unpack("3i", raw)[1]


class ControlSocket:
    """Line-oriented JSON commands over an AF_UNIX socket."""

    _READ_ONLY = frozenset({"status"})

    def __init__(self, commands: dict, path: Optional[str] = None):
        self._commands: dict[str, Callable] = dict(commands)
        self._path = Path(path) if path else default_socket_path()
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._pending: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._started = False

    # ---- lifecycle ----

    def start(self) -> Optional[Path]:
        """Bind and accept. None when another Ghost already owns the socket."""
        if self._started:
            return self._path
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            return None
        if self._someone_is_listening():
            logger.info("another Ghost instance owns %s", self._path)
            return None
        self._unlink_stale()
        try:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(self._path))
            server.listen(4)
            server.settimeout(0.2)
        except OSError as error:
            logger.warning("control socket unavailable: %s", type(error).__name__)
            return None
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass
        self._server = server
        self._started = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True,
                                        name="ghost-control")
        self._thread.start()
        logger.info("control socket: %s", self._path)
        return self._path

    def close(self) -> None:
        self._stop.set()
        while True:
            try:
                _callback, _argument, reply = self._pending.get_nowait()
            except queue.Empty:
                break
            try:
                reply.close()
            except OSError:
                pass
        server, thread = self._server, self._thread
        self._server = self._thread = None
        self._started = False
        if server is not None:
            # close() alone does not wake a thread blocked in accept(); shutdown()
            # does, so quitting never waits for the accept timeout.
            try:
                server.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                server.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1)
        if self._path is not None:
            try:
                self._path.unlink(missing_ok=True)
            except OSError:
                pass

    @property
    def path(self) -> Optional[Path]:
        return self._path if self._started else None

    # ---- execution ----

    def drain(self, limit: int = 8) -> int:
        """Run queued commands on the calling (GUI) thread. Returns how many ran."""
        ran = 0
        while ran < limit:
            try:
                callback, argument, reply = self._pending.get_nowait()
            except queue.Empty:
                break
            message = self._invoke(callback, argument)
            self._answer(reply, message)
            ran += 1
        return ran

    @staticmethod
    def _invoke(callback, argument):
        try:
            result = callback(argument) if argument is not None else callback()
        except Exception as error:                       # noqa: BLE001 - one handler must not kill the loop
            return {"ok": False, "error": type(error).__name__}
        if isinstance(result, dict):
            return {"ok": True, **result}
        return {"ok": True, "result": result if result is not None else True}

    @staticmethod
    def _answer(reply: socket.socket, message: dict) -> None:
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")[:MAX_REPLY_BYTES]
        try:
            reply.sendall(payload + b"\n")
        except OSError:
            pass
        finally:
            try:
                reply.close()
            except OSError:
                pass

    # ---- transport ----

    def _accept_loop(self) -> None:
        server = self._server
        while server is not None and not self._stop.is_set():
            try:
                connection, _address = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._handle(connection)

    def _handle(self, connection: socket.socket) -> None:
        """Read one command. The reply closes the socket — queued or not."""
        connection.settimeout(1.0)
        peer = _peer_uid(connection)
        if peer is not None and peer != os.getuid():
            self._answer(connection, {"ok": False, "error": "not the owner of this Ghost"})
            return
        try:
            raw = connection.recv(MAX_COMMAND_BYTES)
        except OSError:
            raw = b""
        if not raw:
            self._answer(connection, {"ok": False, "error": "empty request"})
            return
        line = raw.split(b"\n", 1)[0]
        try:
            request = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            self._answer(connection, {"ok": False, "error": "malformed command"})
            return
        if not isinstance(request, dict):
            self._answer(connection, {"ok": False, "error": "command must be an object"})
            return
        name = str(request.get("cmd", ""))
        callback = self._commands.get(name)
        if callback is None:
            self._answer(connection, {"ok": False, "error": f"unknown command: {name}",
                                      "commands": sorted(self._commands)})
            return
        argument = request.get("arg")
        if name in self._READ_ONLY:
            # Cheap and side-effect free: answer from this thread so a busy GUI
            # cannot make the caller hang.
            self._answer(connection, self._invoke(callback, argument))
            return
        # The caller waits for the GUI thread: ownership of the socket moves
        # to the queue, and `drain()` closes it after the answer.
        self._pending.put((callback, argument, connection))

    def _someone_is_listening(self) -> bool:
        if not self._path.exists():
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.3)
        try:
            probe.connect(str(self._path))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def _unlink_stale(self) -> None:
        try:
            if self._path.exists():
                self._path.unlink()
        except OSError:
            pass


def send_command(request: dict, path: Optional[str] = None, timeout: float = 2.0) -> dict:
    """Client side, used by ghostctl."""
    target = Path(path) if path else default_socket_path()
    try:
        if target.stat().st_uid != os.getuid():
            return {"ok": False, "error": "the socket belongs to another user"}
    except OSError as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(str(target))
        peer = _peer_uid(connection)
        if peer is not None and peer != os.getuid():
            return {"ok": False, "error": "the socket belongs to another user"}
        connection.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
        received = bytearray()
        while b"\n" not in received and len(received) <= MAX_REPLY_BYTES:
            piece = connection.recv(MAX_REPLY_BYTES + 1 - len(received))
            if not piece:
                break
            received += piece
        if b"\n" not in received and len(received) > MAX_REPLY_BYTES:
            return {"ok": False, "error": "reply too large"}
        payload = bytes(received).split(b"\n", 1)[0]
        if not payload:
            return {"ok": False, "error": "no reply from Ghost"}
        return json.loads(payload.decode("utf-8", "replace"))
    except (OSError, ValueError) as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}
    finally:
        connection.close()
