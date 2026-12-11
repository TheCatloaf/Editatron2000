from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit
import mimetypes

WEB_DIR = Path(__file__).parent / "web"
INDEX_FILE = WEB_DIR / "editor.html"
NOT_FOUND_FILE = WEB_DIR / "404.html"

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        request_path = unquote(urlsplit(self.path).path)

        if request_path == "/":
            file_path = INDEX_FILE
        else:
            # Map paths such as /css/style.css to web/css/style.css
            relative_path = request_path.lstrip("/")
            file_path = (WEB_DIR / relative_path).resolve()

            # Prevent requests from escaping the web directory
            if not file_path.is_relative_to(WEB_DIR.resolve()):
                self.send_error(403, "Forbidden")
                return

        if file_path.is_file():
            self.send_file(file_path, status=200)
        elif NOT_FOUND_FILE.is_file():
            self.send_file(NOT_FOUND_FILE, status=404)
        else:
            self.send_error(404, "Not found")

    def send_file(self, file_path, status):
        content = file_path.read_bytes()
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

server = HTTPServer(("127.0.0.1", 8000), Handler)
print("Serving at http://127.0.0.1:8000")
server.serve_forever()
