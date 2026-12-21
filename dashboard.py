"""Local read-only viewer for a simulator snapshot. No server secrets or API tokens."""

import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Viewer(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            data = Path(__file__).with_name("dashboard.html").read_bytes()
            mime = "text/html"
        elif self.path == "/snapshot":
            try:
                data = Path(sys.argv[1]).read_bytes()
            except FileNotFoundError:
                data = b"{}"
            mime = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("python dashboard.py path/to/run.json")
    print("Dashboard at http://127.0.0.1:8765")
    ThreadingHTTPServer(("127.0.0.1", 8765), Viewer).serve_forever()
