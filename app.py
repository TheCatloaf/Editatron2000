from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import shutil
from urllib.parse import unquote, urlsplit
import json
import mimetypes
import threading
import time

import websocket
from websocket import WebSocketError
from collab import Room, ResyncNeeded, SAFE_FILE

WEB_DIR = Path(__file__).parent / "web"
current_project = "work/project"
PROJECT_DIR = Path(__file__).parent / current_project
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

    __slots__ = ("rfile", "wfile", "id", "out", "alive", "current_file")

    def __init__(self, handler, session_id):
        self.rfile, self.wfile = handler.rfile, handler.wfile
        self.id = session_id
        self.out = threading.Lock()
        self.alive = True
        self.current_file = None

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
        elif kind == "watch":
            self.server.watch_project(self.connection)
        else:
            self.connection.send({"type": "error", "error": f"unknown type {kind!r}"})


class Server:
    """Static files + /ws upgrade + the registry of live file rooms."""

    def __init__(self, project_dir=PROJECT_DIR, watch=True):
        self.rooms = {}
        self.rooms_lock = threading.Lock()
        self.project_dir = Path(project_dir).resolve()
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.project_members = set()
        self.project_lock = threading.Lock()
        self.mutation_lock = threading.Lock()
        self.project_snapshot = self.scan_project()
        if watch:
            threading.Thread(target=self.watch_filesystem, daemon=True).start()

    # -- rooms ------------------------------------------------------------

    def room(self, name):
        """Room for a validated relative path in the current project."""
        if not SAFE_FILE.match(name):
            return None
        path = self.project_path(name)
        if path is None or not path.is_file():
            return None
        with self.rooms_lock:
            room = self.rooms.get(name)
            if room is None:
                room = Room(name, path)
                self.rooms[name] = room
            return room

    def project_path(self, name):
        if not isinstance(name, str) or not SAFE_FILE.fullmatch(name):
            return None
        path = self.project_dir
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                return None
        resolved = path.resolve()
        return resolved if resolved.is_relative_to(self.project_dir) else None

    def drop(self, connection):
        connection.alive = False
        if connection.current_file:
            room = self.rooms.get(connection.current_file)
            if room:
                with room.lock:
                    room.members.discard(connection)
        connection.current_file = None
        with self.project_lock:
            self.project_members.discard(connection)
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
        previous = connection.current_file
        if previous and previous != name:
            previous_room = self.rooms.get(previous)
            if previous_room:
                with previous_room.lock:
                    previous_room.members.discard(connection)
        with room.lock:
            room.members.add(connection)
        connection.current_file = name
        connection.send(room.load_doc())
        print(f"[ws] {connection.id} loaded {name} rev {room.rev}")

    def handle_change(self, connection, message):
        name = message.get("file", "")
        if name != connection.current_file:
            connection.send({"type": "error", "error": "file is not the current file"})
            return
        room = self.room(name)
        if not room:
            connection.send({"type": "error", "error": f"unknown file {name!r}"})
            return
        seq = message.get("seq", 0)
        try:
            with room.lock:
                if message.get("base") != room.rev:
                    current = room.load_doc()
                    current["rebase"] = True
                    connection.send(current)
                    print(f"[ws] {connection.id} stale base on {name}: {message.get('base')} != {room.rev}")
                    return
                entry = room.apply(connection.id, seq, message.get("hunks", []), now_ms())
        except ResyncNeeded as exc:
            current = room.load_doc()
            current["rebase"] = True
            connection.send(current)
            print(f"[ws] {connection.id} resync on {name}: {exc}")
            return
        self.broadcast(room, entry)

    def handle_undo(self, connection, name, redo=False):
        if name != connection.current_file:
            connection.send({"type": "error", "error": "file is not the current file"})
            return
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

    def list_project_files(self):
        files = []
        for root, dirs, names in os.walk(self.project_dir, followlinks=False):
            root_path = Path(root)
            dirs[:] = sorted(
                name for name in dirs
                if not (root_path / name).is_symlink()
            )
            for name in sorted(names):
                path = root_path / name
                relative = path.relative_to(self.project_dir).as_posix()
                if path.is_file() and self.project_path(relative):
                    files.append(relative)
        return sorted(files)

    def list_project_directories(self):
        directories = []
        for root, dirs, _ in os.walk(self.project_dir, followlinks=False):
            root_path = Path(root)
            dirs[:] = sorted(
                name for name in dirs
                if not (root_path / name).is_symlink()
            )
            for name in dirs:
                path = root_path / name
                relative = path.relative_to(self.project_dir).as_posix()
                if self.project_path(relative):
                    directories.append(relative)
        return sorted(directories)

    def mutate_project(self, action, name, new_name=None):
        """Create, move, or remove one validated project file or directory."""
        with self.mutation_lock:
            path = self.project_path(name)
            if path is None:
                raise ValueError("invalid project path")

            if action in ("create_file", "create_folder"):
                if path.exists():
                    raise FileExistsError(name)
                if not path.parent.is_dir():
                    raise FileNotFoundError(path.parent)
                if action == "create_file":
                    path.open("x").close()
                    event = {"type": "file_added", "file": name}
                else:
                    path.mkdir()
                    event = {"type": "project_changed"}
            elif action == "rename":
                destination = self.project_path(new_name)
                if destination is None:
                    raise ValueError("invalid destination path")
                if destination == path:
                    raise ValueError("source and destination are identical")
                if not path.exists():
                    raise FileNotFoundError(name)
                if not path.is_file() and not path.is_dir():
                    raise ValueError("only files and folders can be renamed")
                if destination.exists():
                    raise FileExistsError(new_name)
                if not destination.parent.is_dir():
                    raise FileNotFoundError(destination.parent)
                path.rename(destination)
                self._rename_rooms(name, new_name)
                event = {
                    "type": "file_renamed",
                    "old_file": name,
                    "file": new_name,
                }
            elif action == "delete":
                if not path.exists():
                    raise FileNotFoundError(name)
                if not path.is_file() and not path.is_dir():
                    raise ValueError("only files and folders can be deleted")
                removed_files = [name] if path.is_file() else [
                    f"{name}/{file.relative_to(path).as_posix()}"
                    for file in path.rglob("*")
                    if file.is_file() and not file.is_symlink()
                ]
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                self._remove_rooms(name)
                for file in removed_files:
                    self.broadcast_project({"type": "file_removed", "file": file})
                event = {"type": "project_changed"}
            else:
                raise ValueError("unknown project action")

            self.project_snapshot = self.scan_project()
            self.broadcast_project(event)
            if event["type"] != "project_changed":
                self.broadcast_project({"type": "project_changed"})
            return {"files": self.list_project_files(), "directories": self.list_project_directories()}

    def _rename_rooms(self, old_name, new_name):
        with self.rooms_lock:
            moved = []
            for name, room in list(self.rooms.items()):
                if name == old_name or name.startswith(old_name + "/"):
                    replacement = new_name + name[len(old_name):]
                    with room.lock:
                        room.name = replacement
                        room.path = self.project_path(replacement)
                        for connection in room.members:
                            connection.current_file = replacement
                    moved.append((name, replacement, room))
            for old, new, room in moved:
                del self.rooms[old]
                self.rooms[new] = room

    def _remove_rooms(self, name):
        with self.rooms_lock:
            removed = []
            for room_name, room in list(self.rooms.items()):
                if room_name == name or room_name.startswith(name + "/"):
                    with room.lock:
                        members = list(room.members)
                        room.members.clear()
                        for connection in members:
                            connection.current_file = None
                    removed.append(room_name)
            for room_name in removed:
                del self.rooms[room_name]

    def scan_project(self):
        snapshot = {}
        for name in self.list_project_files():
            path = self.project_path(name)
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[name] = (stat.st_mtime_ns, stat.st_size)
        return snapshot

    def watch_project(self, connection):
        with self.project_lock:
            self.project_members.add(connection)
        connection.send({
            "type": "project_files",
            "files": self.list_project_files(),
            "directories": self.list_project_directories(),
        })

    def broadcast_project(self, event):
        with self.project_lock:
            members = list(self.project_members)
        for connection in members:
            if connection.alive:
                connection.send(event)

    def watch_filesystem(self):
        while True:
            time.sleep(1)
            with self.mutation_lock:
                current = self.scan_project()
                previous = self.project_snapshot
                self.project_snapshot = current
            for name in sorted(current.keys() - previous.keys()):
                self.broadcast_project({"type": "file_added", "file": name})
            for name in sorted(previous.keys() - current.keys()):
                self.broadcast_project({"type": "file_removed", "file": name})
            for name in sorted(current.keys() & previous.keys()):
                if current[name] != previous[name]:
                    if self.refresh_external_file(name):
                        self.broadcast_project({"type": "file_changed", "file": name})

    def refresh_external_file(self, name):
        with self.rooms_lock:
            room = self.rooms.get(name)
        if not room:
            return False
        try:
            text = room.path.read_text()
        except OSError:
            return False
        with room.lock:
            if text == room.doc:
                return False
            room.initial = text
            room.doc = text
            room.rev += 1
            room.history.clear()
            room.undo_runs.clear()
            room.redo_runs.clear()
        return True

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
        elif request_path == "/api/files":
            payload = json.dumps({
                "files": self.server_impl.list_project_files(),
                "directories": self.server_impl.list_project_directories(),
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.server_impl.serve_static(self, request_path)

    def do_POST(self):
        if urlsplit(self.path).path != "/api/files":
            self.send_error(404, "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16_384:
                raise ValueError("invalid request size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("request must be an object")
            result = self.server_impl.mutate_project(
                payload.get("action"),
                payload.get("name"),
                payload.get("new_name"),
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        except FileNotFoundError:
            self.send_json({"error": "project path or parent does not exist"}, status=404)
            return
        except FileExistsError:
            self.send_json({"error": "project path already exists"}, status=409)
            return
        except OSError as exc:
            self.send_json({"error": str(exc)}, status=500)
            return
        self.send_json(result)

    def send_json(self, value, status=200):
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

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
