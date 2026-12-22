import os
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from biosim.control import CommandConflict, SimulationProcess


class CooperativeRestartTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, {"BIOSIM4_LIVE_FRAME_DIR": directory.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.simulation = SimulationProcess(["biosim4"])
        self.child = Mock()
        self.child.poll.return_value = None
        self.simulation.process = self.child
        self.simulation.state = "running"
        self.simulation.control, self.peer = socket.socketpair()
        self.addCleanup(self.peer.close)
        self.addCleanup(self.simulation.control.close)
        self.peer.settimeout(0.25)
        start = patch.object(self.simulation, "_start")
        self.start = start.start()
        self.addCleanup(start.stop)

    def test_waits_for_the_old_process_to_exit_after_it_acknowledges_stop(self):
        self.assertEqual(self.simulation.status("restart")["pendingCommand"], "restart")
        self.assertEqual(self.peer.recv(1), b"T")
        self.peer.sendall(b"T")
        self.simulation.poll_restart()
        self.assertEqual(self.simulation.status("restart"), {"state": "stopped", "pendingCommand": "restart"})
        with self.assertRaises(CommandConflict):
            self.simulation.status("start")
        self.start.assert_not_called()
        self.child.send_signal.assert_not_called()

        self.child.poll.return_value = 0
        self.simulation.poll_restart()
        self.simulation.poll_restart()
        self.start.assert_called_once_with()
        self.assertFalse(self.simulation.restart_pending)

    def test_waits_for_an_in_flight_pause_before_sending_stop(self):
        self.simulation.command_pending = b"P"
        self.assertEqual(self.simulation.status("restart")["pendingCommand"], "restart")
        self.assertEqual(self.simulation.command_pending, b"P")
        self.peer.sendall(b"P")
        self.simulation.poll_restart()
        self.assertEqual(self.peer.recv(1), b"T")
        self.assertEqual(self.simulation.state, "paused")
        self.start.assert_not_called()

    def test_a_crash_during_restart_is_reported(self):
        self.simulation.status("restart")
        self.assertEqual(self.peer.recv(1), b"T")
        self.child.poll.return_value = 1
        self.simulation.poll_restart()
        status = self.simulation.status()
        self.assertEqual(status["state"], "failed")
        self.assertIn("restartError", status)
        self.assertNotIn("pendingCommand", status)
        self.start.assert_not_called()

    def test_waits_for_exit_if_the_run_finishes_as_stop_arrives(self):
        self.simulation.status("restart")
        self.assertEqual(self.peer.recv(1), b"T")
        self.peer.sendall(b"C")
        self.simulation.poll_restart()
        self.assertTrue(self.simulation.restart_pending)
        self.start.assert_not_called()
        self.child.poll.return_value = 0
        self.simulation.poll_restart()
        self.start.assert_called_once_with()
