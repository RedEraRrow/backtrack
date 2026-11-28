"""A joined window over the session socket: it counts as a window, gets the
host's snapshots, sends commands back, and is forgotten when it goes."""
import json
import shutil
import socket
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from backtrack.playback import ipc


def _wait(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class SessionServerTest(unittest.TestCase):
    def setUp(self):
        # Its own sessions directory: a server started here would otherwise
        # advertise itself among the real ones, where a running window offers
        # it to join.
        from backtrack import config as cfg
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(setattr, cfg, 'CONFIG_DIR', cfg.CONFIG_DIR)
        cfg.CONFIG_DIR = Path(tmp)
        self.commands = []
        self.server = ipc.SessionServer(
            uuid.uuid4().hex[:8],
            snapshot_provider=lambda: {"title": "Song"},
            command_handler=lambda name, args: self.commands.append((name, args)),
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def _connect(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.server.socket_path)
        self.addCleanup(s.close)
        return s

    def test_a_joined_window_is_counted(self):
        self.assertEqual(self.server.peer_count(), 0)
        self._connect()
        self.assertTrue(_wait(lambda: self.server.peer_count() == 1))
        self._connect()
        self.assertTrue(_wait(lambda: self.server.peer_count() == 2))

    def test_it_gets_snapshots_and_sends_commands(self):
        s = self._connect()
        s.sendall(b'{"t": "cmd", "name": "pause", "args": {}}\n')
        self.assertTrue(_wait(lambda: self.commands == [("pause", {})]))
        s.settimeout(3)
        self.assertEqual(json.loads(s.recv(4096).split(b"\n")[0])["data"], {"title": "Song"})

    def test_one_that_leaves_is_forgotten(self):
        s = self._connect()
        self.assertTrue(_wait(lambda: self.server.peer_count() == 1))
        s.close()
        self.assertTrue(_wait(lambda: self.server.peer_count() == 0))

    def test_an_unknown_message_is_ignored(self):
        s = self._connect()
        s.sendall(b'{"t": "hello", "role": "something"}\n')
        s.sendall(b'{"t": "cmd", "name": "stop", "args": {}}\n')
        self.assertTrue(_wait(lambda: self.commands == [("stop", {})]))
        self.assertEqual(self.server.peer_count(), 1)


if __name__ == "__main__":
    unittest.main()
