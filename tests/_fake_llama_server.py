"""A stand-in for llama.cpp's llama-server, for tests/test_local_llm_server.py.

Takes the arguments the engine passes, writes a log as the real one does
(``-lv 4``: "offloaded N/M layers to GPU"), and answers /health and an
OpenAI-style streamed chat as the real server does: Server-Sent Events,
``text/event-stream`` with no charset, a last chunk with ``usage``.

What it says is decided by the last user message:
  "TOO LONG"   -> 400, the context-size error the real server gives
  "SLOW <n>"   -> n words, one every 50 ms (to be stopped part-way)
  anything else -> "Thanks — £8,400 is fine."
FAKE_LAYERS in the environment sets the log's layer count (default 43).
With ``--api-key K`` every route but /health wants ``Authorization: Bearer K``
and answers anything else 401, as the real server does.
"""
import json
import os
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def arg(name, default=None):
    a = sys.argv
    return a[a.index(name) + 1] if name in a else default


PORT = int(arg("--port", "8080"))
API_KEY = arg("--api-key")
LOG = arg("--log-file")
DEVICE = os.environ.get("FAKE_DEVICE", "cuda")
if LOG:
    with open(LOG, "w", encoding="utf-8") as f:
        # Both builds say "offloaded 43/43 layers to GPU"; only a card has a CUDA buffer.
        f.write("\x1b[32mI \x1b[0mload_tensors: offloading 41 repeating layers to GPU\n")
        f.write("\x1b[32mI \x1b[0mload_tensors: offloaded 43/43 layers to GPU\n")
        if DEVICE == "cuda":
            f.write("\x1b[32mI \x1b[0mload_tensors:        CUDA0 model buffer size =  2696.06 MiB\n")
        else:
            f.write("\x1b[32mI \x1b[0mload_tensors:   CPU_REPACK model buffer size =  2116.41 MiB\n")
        f.write(f"args: {json.dumps(sys.argv[1:])}\n")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/health":
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self._refused():
            return
        elif self.path == "/slots":                      # the real one lists what each slot holds
            self._json(200, [{"id": 0, "is_processing": False}])
        else:
            self.send_error(404)

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refused(self) -> bool:
        """llama-server's own check, when it was given --api-key."""
        if API_KEY is None or self.headers.get("Authorization", "") == f"Bearer {API_KEY}":
            return False
        self._json(401, {"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}})
        return True

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self._refused():
            return
        if self.path.startswith("/slots/0?action="):       # llama-server's slot save and restore
            folder, name = arg("--slot-save-path"), req.get("filename", "")
            if not folder or "/" in name or "\\" in name:
                return self._json(400, {"error": {"message": "slot save path not set or bad name"}})
            path = os.path.join(folder, name)
            if self.path.endswith("action=save"):
                with open(path, "wb") as f:
                    f.write(b"KV" * 100)
                return self._json(200, {"id_slot": 0, "filename": name, "n_saved": 5624})
            if not os.path.exists(path):
                return self._json(400, {"error": {"message": "failed to restore: file not found"}})
            return self._json(200, {"id_slot": 0, "filename": name, "n_restored": 5624})
        last = req["messages"][-1]["content"]
        if "TOO LONG" in last:
            body = json.dumps({"error": {"code": 400, "type": "exceed_context_size_error",
                                         "message": "the request exceeds the available context size"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if last.startswith("SLOW"):
            words, pause = [f" word{i}" for i in range(int(last.split()[1]))], 0.05
        else:
            words, pause = ["Thanks", " —", " £8,400", " is", " fine."], 0.0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")       # no charset, as the real one
        self.end_headers()
        try:
            for w in words:
                chunk = {"choices": [{"index": 0, "delta": {"content": w}, "finish_reason": None}]}
                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(pause)
            done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self.wfile.write(f"data: {json.dumps(done)}\n\n".encode())
            usage = {"choices": [], "usage": {"prompt_tokens": 1234, "completion_tokens": len(words)}}
            self.wfile.write(f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass                    # the engine closed the connection: that is "stop"


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # The library also looks this computer's network name up here, which can
        # be slow (thought to be why these tests took 12 minutes on GitHub's
        # Macs on 22 December 2026, and 12 seconds here); nothing reads the name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


Server(("127.0.0.1", PORT), Handler).serve_forever()
