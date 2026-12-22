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


class InvalidSettings(ValueError):
    pass


ALTRUISM_FIELDS = {
    "firstKinGeneration": (int, 1, 2**32 - 1),
    "similarityThreshold": ((int, float), 0, 1),
    "passesPerSacrifice": (int, 1, 65535),
}


def parse_settings(body):
    if not isinstance(body, dict) or body.keys() != {"runId", "altruism"}:
        raise InvalidSettings("Supply the run ID and the Altruism settings to change")
    run_id, changes = body["runId"], body["altruism"]
    if not isinstance(run_id, str) or not isinstance(changes, dict) or not changes:
        raise InvalidSettings("Supply the run ID and at least one Altruism setting")
    for name, value in changes.items():
        if name not in ALTRUISM_FIELDS:
            raise InvalidSettings(f"Unknown Altruism setting: {name}")
        allowed, minimum, maximum = ALTRUISM_FIELDS[name]
        if isinstance(value, bool) or not isinstance(value, allowed) or not minimum <= value <= maximum:
            raise InvalidSettings(f"{name} must be between {minimum} and {maximum}")
    return run_id, changes


class SimulationProcess:
    def __init__(self, command):
        self.command = command
        self.frame_status = Path(os.environ["BIOSIM4_LIVE_FRAME_DIR"]) / "status.json"
        self.process = None
        self.control = None
        self.command_pending = None
        self.settings_request = None
        self.settings_change = None
        self.settings_error = None
        self.restart_pending = False
        self.restart_stop_sent = False
        self.restart_error = None
        self.state = "idle"
        self.lock = Lock()

    def status(self, action=None, settings=None):
        with self.lock:
            if self.restart_pending:
                if action not in (None, "restart"):
                    raise CommandConflict("Wait for the restart to finish")
                self._advance_restart()
                return self._status_response()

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
            elif action == "settings":
                self._change_settings(*settings)
            elif action == "restart":
                self.restart_error = None
                if self.process is None:
                    self._start()
                else:
                    self.restart_pending = True
                    self.restart_stop_sent = self.command_pending == b"T"
                    self._advance_restart()

            self._check_exit()
            return self._status_response()

    def _status_response(self):
        status = {"state": self.state}
        pending = {b"S": "step", b"T": "stop", b"A": "settings"}.get(self.command_pending)
        if self.restart_pending:
            pending = "restart"
        if pending:
            status["pendingCommand"] = pending
        if self.settings_change:
            status["settingsChange"] = self.settings_change
        if self.settings_error:
            status["settingsError"] = self.settings_error
        if self.restart_error:
            status["restartError"] = self.restart_error
        return status

    def poll_restart(self):
        # Progress a queued restart even if the client disconnects after receiving its acknowledgement.
        if self.lock.acquire(blocking=False):
            try:
                if self.restart_pending:
                    self._advance_restart()
            finally:
                self.lock.release()

    def _advance_restart(self):
        try:
            self._read_command_result(0)
            self._check_exit()
            if self.process is None:
                self.restart_pending = False
                if self.state == "failed":
                    self.restart_error = "BioSim exited before it could stop cooperatively."
                else:
                    self._start()
            elif not self.restart_stop_sent and self.command_pending is None and self.state in ("running", "paused"):
                self._send_command(b"T")
                self.restart_stop_sent = True
        except (CommandConflict, OSError) as error:
            self.restart_pending = False
            self.restart_error = str(error)

    def _change_settings(self, run_id, changes):
        if self.process is None or self.state not in ("running", "paused"):
            raise CommandConflict("Start a simulation before changing settings")
        try:
            current_run_id = json.loads(self.frame_status.read_text())["runId"]
        except FileNotFoundError:
            raise CommandConflict("Wait for the simulation to publish its first frame") from None
        if run_id != current_run_id:
            raise CommandConflict("This settings edit targets an earlier run")
        if self.command_pending == b"A":
            raise CommandConflict("A settings change is already queued")

        payload = " ".join(str(changes.get(field, -1)) for field in ALTRUISM_FIELDS)
        self.settings_request = {"runId": run_id, "changes": changes}
        self.settings_error = None
        self._request(f"A{payload}\n".encode("ascii"))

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
        was_settings = self.command_pending == b"A"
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
        elif reply == b"A":
            fields = bytearray()
            for _ in range(128):
                byte = self.control.recv(1)
                if byte == b"\n":
                    break
                if not byte:
                    raise OSError("Incomplete BioSim settings acknowledgement")
                fields.extend(byte)
            else:
                raise OSError("Oversized BioSim settings acknowledgement")
            revision, generation, step = map(int, fields.split())
            self.settings_change = {**self.settings_request, "revision": revision,
                                    "effectiveAt": {"generation": generation, "step": step}}
        elif reply == b"V":
            self.settings_error = "BioSim rejected the Altruism settings"
        elif reply in (b"", b"C"):
            if was_settings:
                self.settings_error = "The run ended before the settings could be scheduled"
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
        if self.process is None or self.state in ("stopped", "finished"):
            if command.startswith(b"A"):
                raise CommandConflict("The run ended before the settings could be scheduled")
            return
        if self.state == target_state:
            return
        self._send_command(command)
        if not self._read_command_result(3) and self.command_pending not in (b"S", b"T", b"A"):
            raise TimeoutError("BioSim has not reached a step boundary")

    def _send_command(self, command):
        if self.control is None:
            raise OSError("BioSim's control socket is unavailable")
        self.control.sendall(command)
        self.command_pending = command[:1]

    def _start(self):
        self.restart_error = None
        self.settings_request = None
        self.settings_change = None
        self.settings_error = None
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
            self.restart_pending = False
            self._stop()


class ControlHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/simulation":
            self.send_error(404)
            return
        self._status()

    def do_POST(self):
        action = self.path.removeprefix("/api/simulation/")
        if action == self.path or action not in ("start", "pause", "resume", "step", "stop", "restart", "settings"):
            self.send_error(404)
            return
        if self.headers.get("X-BioSim-Control") != "1":
            self.send_error(403)
            return
        self._status(action)

    def _status(self, action=None):
        try:
            settings = None
            if action == "settings":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError
                    body = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeError):
                    raise InvalidSettings("Supply a JSON settings request of up to 1024 bytes") from None
                settings = parse_settings(body)
            status = self.server.simulation.status(action, settings)
        except InvalidSettings as error:
            self.send_error(400, str(error))
            return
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
                if not shutdown.is_set():
                    server.simulation.poll_restart()
        finally:
            server.simulation.close()


if __name__ == "__main__":
    main()
