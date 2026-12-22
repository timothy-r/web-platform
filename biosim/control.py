"""Run and control a single BioSim process inside its Compose container."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock


class CommandConflict(Exception):
    pass


class SimulationProcess:
    def __init__(self, command):
        self.command = command
        self.frame_status = Path(os.environ["BIOSIM4_LIVE_FRAME_DIR"]) / "status.json"
        self.process = None
        self.control = None
        self.command_pending = None
        self.state = "idle"
        self.lock = Lock()

    def status(self, action=None):
        with self.lock:
            step_already_queued = action == "step" and self.command_pending == b"S"
            self._read_command_result(0)
            self._check_exit()
            if action == "start":
                if self.process is not None and self.state in ("stopped", "finished"):
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired as error:
                        raise TimeoutError("BioSim is still shutting down") from error
                    self._check_exit()
                if self.process is None:
                    self._start()
                elif self.state == "paused" or self.command_pending:
                    self._request(b"R", "running")
            elif action == "pause" and self.process is not None:
                self._request(b"P", "paused")
            elif action == "resume" and self.process is not None:
                self._request(b"R", "running")
            elif action == "step" and not step_already_queued:
                if self.state != "paused" or self.process is None:
                    raise CommandConflict("Pause the simulation before stepping")
                self._request(b"S")
            elif action == "stop" and self.process is not None and self.command_pending != b"T":
                if self.state in ("running", "paused"):
                    self._request(b"T", "stopped")
            elif action == "restart":
                self._stop()
                self._start()

            self._check_exit()
            status = {"state": self.state}
            pending = {b"S": "step", b"T": "stop"}.get(self.command_pending)
            if pending:
                status["pendingCommand"] = pending
            return status

    def _check_exit(self):
        if self.process is not None and (exit_code := self.process.poll()) is not None:
            self.process = None
            try:
                if exit_code == 0:
                    self._read_command_result(0)
                    if self.state != "stopped":
                        self.state = "finished"
                else:
                    self.state = "failed"
            finally:
                self._close_control()

    def _close_control(self):
        if self.control is not None:
            self.control.close()
            self.control = None
        self.command_pending = None

    def _read_command_result(self, timeout):
        if not self.command_pending:
            return True
        readable, _, _ = select.select([self.control], [], [], timeout)
        if not readable:
            return False
        reply = self.control.recv(1)
        self.command_pending = None
        if reply == b"P":
            self.state = "paused"
        elif reply == b"R":
            self.state = "running"
        elif reply == b"F":
            self.state = "finished"
        elif reply == b"T":
            self.state = "stopped"
        elif reply == b"I":
            raise CommandConflict("Pause the simulation before stepping")
        elif reply in (b"", b"C"):
            self._close_control()
            self._check_exit()
        else:
            raise OSError("BioSim rejected the simulation command")
        return True

    def _request(self, command, target_state=None):
        # A timed-out HTTP request can still have a command awaiting a step boundary.
        if not self._read_command_result(3):
            raise TimeoutError("BioSim has not processed the previous command")
        self._check_exit()
        if self.process is None or self.state == target_state or self.state in ("stopped", "finished"):
            return
        if self.control is None:
            raise OSError("BioSim's control socket is unavailable")
        self.control.sendall(command)
        self.command_pending = command
        if not self._read_command_result(3) and command not in (b"S", b"T"):
            raise TimeoutError("BioSim has not reached a step boundary")

    def _start(self):
        try:
            self.frame_status.unlink(missing_ok=True)
            parent, child = socket.socketpair()
            try:
                with child:
                    self.process = subprocess.Popen(
                        self.command,
                        env={**os.environ, "BIOSIM4_CONTROL_FD": str(child.fileno())},
                        pass_fds=(child.fileno(),),
                        start_new_session=True,
                    )
            except BaseException:
                parent.close()
                raise
            self.control = parent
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
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL)
            self.process.wait()
        self.process = None
        self._close_control()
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
        if action == self.path or action not in ("start", "pause", "resume", "step", "stop", "restart"):
            self.send_error(404)
            return
        if self.headers.get("X-BioSim-Control") != "1":
            self.send_error(403)
            return
        self._status(action)

    def _status(self, action=None):
        try:
            status = self.server.simulation.status(action)
        except CommandConflict as error:
            self.send_error(409, str(error))
            return
        except TimeoutError as error:
            self.log_error("Simulation control timed out: %s", error)
            self.send_error(503, "Simulation command is awaiting a step boundary")
            return
        except OSError as error:
            self.log_error("Simulation control failed: %s", error)
            self.send_error(500, "Simulation control failed")
            return

        body = json.dumps(status).encode("utf-8")
        action_pending = action is not None and status.get("pendingCommand") == action
        self.send_response(202 if action_pending else 200)
        if action_pending:
            self.send_header("Location", "/api/simulation")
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
