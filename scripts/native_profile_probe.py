import base64
import dataclasses
import logging
import runpy
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from threading import Event, Thread

received = Event()

class Receiver(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        print(f"Profiler POST {self.path} ({len(payload)} bytes)", flush=True)
        if self.path == "/push.v1.PusherService/Push" and payload:
            print("PROFILE", self.headers.get("Content-Encoding"), base64.b64encode(payload).decode(), flush=True)
            received.set()
        self.send_response(200)
        self.end_headers()

server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
Thread(target=server.serve_forever, daemon=True).start()

assert version("pyroscope-io") == "1.0.1"
assert not sys._is_gil_enabled()
smoke = runpy.run_path("scripts/floor_smoke.py")
main = smoke["main"]
original_emit_span = smoke["_emit_span"]
original_config = smoke["FastAPIConfig"]
logging.basicConfig(level=logging.INFO)

def profiling_config(**kwargs):
    config = original_config(**kwargs)
    return dataclasses.replace(config, pyroscope_additional_params={"gil_only": False, "enable_logging": True})

def sample() -> None:
    original_emit_span()
    assert not sys._is_gil_enabled(), "GIL enabled during profiling"
    stop = time.monotonic() + 24
    while not received.is_set() and time.monotonic() < stop:
        sum(i * i for i in range(10_000))

main.__globals__["PYROSCOPE_ENDPOINT"] = f"http://127.0.0.1:{server.server_port}"
main.__globals__["_emit_span"] = sample
main.__globals__["FastAPIConfig"] = profiling_config
sys.argv = ["floor_smoke.py", "fastapi"]
try:
    main()
    assert received.is_set(), "no profile uploaded to the loopback receiver"
finally:
    server.shutdown()
