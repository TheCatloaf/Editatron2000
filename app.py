from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit
import json
import mimetypes
import threading
import time

import websocket
from websocket import WebSocketError
from collab import Room, ResyncNeeded, SAFE_FILE

WEB_DIR = Path(__file__).parent / "web"
DATA_DIR = Path(__file__).parent / "data"          # live shared files
INDEX_FILE = WEB_DIR / "editor.html"
NOT_FOUND_FILE = WEB_DIR / "404.html"

_counter = [0]
_counter_lock = threading.Lock()


def now_ms():
    return int(time.time() * 1000)


def next_session_id():
    with _counter_lock:
        _counter[0] += 1
        return f"c{_counter[0]}"


class Connection:
    """One live WebSocket: write serialization per socket, send/pong/close."""

    __slots__ = ("rfile", "wfile", "id", "out", "alive", "files")

    def __init__(self, handler, session_id):
        self.rfile, self.wfile = handler.rfile, handler.wfile
        self.id = session_id
        self.out = threading.Lock()
        self.alive = True
        self.files = []              # room names this socket has loaded

    def send(self, message):
        """Thread-safe JSON send."""
        payload = json.dumps(message, separators=(",", ":"))
        with self.out:
            if self.alive:
                websocket.send_text(self.wfile, payload)

    def send_pong(self, payload=b""):
        with self.out:
            if self.alive:
                websocket.send_pong(self.wfile, payload)

    def close(self, code=1000, reason=b""):
        with self.out:
            if self.alive:
                websocket.send_close(self.wfile, code, reason)
                self.alive = False


class Session:
    """Per-connection receive loop: dispatches messages into rooms."""

    def __init__(self, connection, server):
        self.connection = connection
        self.server = server

    def handle(self):
        self.connection.send({"type": "welcome", "session": self.connection.id})
        try:
            while self.connection.alive:
                try:
                    opcode, payload = websocket.read_message(self.connection.rfile)
                except (WebSocketError, ConnectionError, OSError):
                    break
                if opcode == websocket.OP_CLOSE:
                    break
                if opcode == websocket.OP_PING:
                    self.connection.send_pong(payload)
                elif opcode == websocket.OP_TEXT:
                    self.dispatch(payload)
        finally:
            self.connection.alive = False
            self.server.drop(self.connection)

    def dispatch(self, payload):
        try:
            message = json.loads(payload)
            if not isinstance(message, dict):
                raise ValueError
        except ValueError:
            self.connection.send({"type": "error", "error": "bad json"})
            return
        kind = message.get("type")
        if kind == "load":
            self.server.handle_load(self.connection, message.get("file", ""))
        elif kind == "change":
            self.server.handle_change(self.connection, message)
        elif kind == "undo":
            self.server.handle_undo(self.connection, message.get("file", ""), redo=False)
        elif kind == "redo":
            self.server.handle_undo(self.connection, message.get("file", ""), redo=True)
        else:
            self.connection.send({"type": "error", "error": f"unknown type {kind!r}"})


class Server:
    """Static files + /ws upgrade + the registry of live file rooms."""

    def __init__(self, data_dir=DATA_DIR):
        self.rooms = {}
        self.rooms_lock = threading.Lock()
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)

    # -- rooms ------------------------------------------------------------

    def room(self, name):
        """Room for `name` (lazy-created, file stored under data/<name>)."""
        if not SAFE_FILE.match(name):
            return None
        with self.rooms_lock:
            room = self.rooms.get(name)
            if room is None:
                room = Room(name, self.data_dir / name)
                self.rooms[name] = room
            return room

    def drop(self, connection):
        connection.alive = False
        for name in list(connection.files):
            room = self.rooms.get(name)
            if room:
                with room.lock:
                    room.members.discard(connection)
        connection.files = []
        print(f"[ws] {connection.id} disconnected")

    # -- message handlers ---------------------------------------------------
    #
    # All room mutation happens under the room lock. Send loops only take the
    # per-socket out lock, so a slow client never blocks another room's edit.

    def broadcast(self, room, entry):
        message = room.entry_json(entry)
        with room.lock:
            members = list(room.members)
        for connection in members:
            if connection.alive:
                connection.send(message)

    def handle_load(self, connection, name):
        room = self.room(name)
        if not room:
            connection.send({"type": "error", "error": f"unknown file {name!r}"})
            return
        with room.lock:
            room.members.add(connection)
        if name not in connection.files:
            connection.files.append(name)
        connection.send(room.load_doc())
        print(f"[ws] {connection.id} loaded {name} rev {room.rev}")

    def handle_change(self, connection, message):
        name = message.get("file", "")
        room = self.room(name)
        if not room:
            connection.send({"type": "error", "error": f"unknown file {name!r}"})
            return
        seq = message.get("seq", 0)
        try:
            with room.lock:
                entry = room.apply(connection.id, seq, message.get("hunks", []), now_ms())
        except ResyncNeeded as exc:
            current = room.load_doc()
            current["rebase"] = True
            connection.send(current)
            print(f"[ws] {connection.id} resync on {name}: {exc}")
            return
        self.broadcast(room, entry)

    def handle_undo(self, connection, name, redo=False):
        room = self.room(name)
        if not room:
            connection.send({"type": "error", "error": f"unknown file {name!r}"})
            return
        with room.lock:
            entry = room.undo(now_ms()) if not redo else room.redo(now_ms())
        if entry:
            self.broadcast(room, entry)
        else:
            connection.send({"type": "noop", "file": name})

    # -- http -------------------------------------------------------------

    def serve_static(self, handler, request_path):
        if request_path == "/":
            file_path = INDEX_FILE
        else:
            relative_path = request_path.lstrip("/")
            file_path = (WEB_DIR / relative_path).resolve()
            if not file_path.is_relative_to(WEB_DIR.resolve()):
                handler.send_error(403, "Forbidden")
                return
        if file_path.is_file():
            self.send_file(handler, file_path, status=200)
        elif NOT_FOUND_FILE.is_file():
            self.send_file(handler, NOT_FOUND_FILE, status=404)
        else:
            handler.send_error(404, "Not found")

    @staticmethod
    def send_file(handler, file_path, status):
        content = file_path.read_bytes()
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(content)))
        handler.end_headers()
        handler.wfile.write(content)


class Handler(BaseHTTPRequestHandler):
    server_version = "Editatron2000/0.1"
    protocol_version = "HTTP/1.1"   # WebKit/chrome expect 1.1 for upgrades
    server_impl = None  # set in main()

    def do_GET(self):
        request_path = unquote(urlsplit(self.path).path)
        if request_path == "/ws":
            self.handle_ws()
        else:
            self.server_impl.serve_static(self, request_path)

    def handle_ws(self):
        try:
            session_id = next_session_id()
            websocket.perform_handshake(self)
        except WebSocketError as exc:
            self.send_error(400, f"WebSocket handshake failed: {exc}")
            return
        connection = Connection(self, session_id)
        session = Session(connection, self.server_impl)
        session.handle()  # blocks until the socket closes

    def log_message(self, fmt, *args):
        # /ws connections log their own lifecycle; static hits stay quiet.
        if self.path != "/ws":
            BaseHTTPRequestHandler.log_message(self, fmt, *args)


def main():
    server_impl = Server()
    Handler.server_impl = server_impl
    httpd = ThreadingHTTPServer(("127.0.0.1", 8000), Handler)
    print("Serving at http://127.0.0.1:8000")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
