"""Stand-in model server for the supervisor tests: after DELAY seconds, answers /health with 200.

Usage: python fake_server.py PORT DELAY
"""

import http.server
import sys
import time


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def log_message(self, format, *args):  # noqa: A002  the signature of the base class
        pass


if __name__ == "__main__":
    time.sleep(float(sys.argv[2]))  # the "model loading" time
    http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
