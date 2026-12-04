"""Run and control a single BioSim process inside its Compose container."""

import json
import os
import signal
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock


class SimulationProcess:
    def __init__(self, command):
        self.command = command
        self.frame_status = Path(os.environ["BIOSIM4_LIVE_FRAME_DIR"]) / "status.json"
        self.process = None
        self.state = "idle"
        self.lock = Lock()

    def status(self, action=None):
        with self.lock:
            self._check_exit()
            if action == "start":
                if self.state == "paused":
                    if self._signal(signal.SIGCONT):
                        self.state = "running"
                elif self.process is None:
                    self._start()
            elif action == "pause" and self.state == "running":
                if self._signal(signal.SIGSTOP):
                    # Wait for the stop to take effect before acknowledging Pause.
                    _, status = os.waitpid(self.process.pid, os.WUNTRACED)
                    if os.WIFSTOPPED(status):
                        self.state = "paused"
                    else:
                        self.process.returncode = os.waitstatus_to_exitcode(status)
            elif action == "restart":
                self._stop()
                self._start()

            self._check_exit()
            return {"state": self.state}

    def _check_exit(self):
        if self.process is not None and (exit_code := self.process.poll()) is not None:
            self.state = "finished" if exit_code == 0 else "failed"
            self.process = None

    def _start(self):
        try:
            self.frame_status.unlink(missing_ok=True)
            self.process = subprocess.Popen(self.command, start_new_session=True)
        except OSError:
            self.state = "failed"
            raise
        self.state = "running"

    def _signal(self, number):
        try:
            os.killpg(self.process.pid, number)
            return True
        except ProcessLookupError:
            return False

    def _stop(self):
        if self.process is None:
            return
        self._signal(signal.SIGTERM)
        if self.state == "paused":
            self._signal(signal.SIGCONT)
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL)
            self.process.wait()
        self.process = None
        self.state = "idle"

    def close(self):
        with self.lock:
            self._stop()


class ControlHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/simulation":
            self.send_error(404)
            return
        self._status()

    def do_POST(self):
        action = self.path.removeprefix("/api/simulation/")
        if action == self.path or action not in ("start", "pause", "restart"):
            self.send_error(404)
            return
        if self.headers.get("X-BioSim-Control") != "1":
            self.send_error(403)
            return
        self._status(action)

    def _status(self, action=None):
        try:
            status = self.server.simulation.status(action)
        except OSError as error:
            self.log_error("Simulation control failed: %s", error)
            self.send_error(500, "Simulation control failed")
            return

        body = json.dumps(status).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code="-", size="-"):
        if self.command != "GET" or code != 200:
            super().log_request(code, size)


def main():
    shutdown = Event()
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    signal.signal(signal.SIGINT, lambda *_: shutdown.set())
    with ThreadingHTTPServer(("0.0.0.0", 8000), ControlHandler) as server:
        server.simulation = SimulationProcess(sys.argv[1:])
        server.timeout = 0.25
        try:
            while not shutdown.is_set():
                server.handle_request()
        finally:
            server.simulation.close()


if __name__ == "__main__":
    main()
