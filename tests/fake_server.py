"""Stand-in model server for the supervisor tests: after DELAY seconds, answers /health with 200.

Usage: python fake_server.py PORT DELAY [-c CONTEXT]

With $FAKE_MAX_CONTEXT set, a CONTEXT above it runs out of GPU memory while loading, as llama.cpp does.
"""

import http.server
import os
import sys
import time


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def log_message(self, format, *args):  # noqa: A002  the signature of the base class
        pass


if __name__ == "__main__":
    print(f"Runs in {os.getcwd()}, home {os.environ.get('HOME')}", flush=True)
    time.sleep(float(sys.argv[2]))  # the "model loading" time
    context = int(sys.argv[sys.argv.index("-c") + 1]) if "-c" in sys.argv else 0
    if context > int(os.environ.get("FAKE_MAX_CONTEXT", context)):
        print(f"ggml_backend_cuda_buffer_type_alloc_buffer: allocating {context} MiB: cudaMalloc failed: out of memory")
        sys.exit(1)
    http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
