import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.launch import health, launch_server, same_home, stop_server


class LauncherTests(unittest.TestCase):
    def test_launch_survives_returns_reuses_and_stops_gracefully(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            try:
                first = launch_server(directory, port, open_browser=False)
                second = launch_server(directory, port, open_browser=False)
                self.assertTrue(first['running'])
                self.assertFalse(first['reused'])
                self.assertTrue(second['reused'])
                self.assertEqual(first['pid'], second['pid'])
                self.assertTrue(same_home(health(port), directory))
                with self.assertRaisesRegex(RuntimeError, '资料目录'):
                    launch_server(Path(directory) / 'another-home', port, open_browser=False)
                self.assertTrue(stop_server(directory, port)['stopped'])
                self.assertIsNone(health(port))
            finally:
                stop_server(directory, port)

    def test_unrecognized_health_response_is_not_trusted(self):
        for value in [[], 'other-service', {'app': 'other'}, {'app': 'my-context', 'home': 7, 'pid': 1}]:
            with self.subTest(value=value), patch('scripts.launch.request', return_value=value):
                self.assertIsNone(health(8765))

    def test_busy_other_service_is_never_opened_or_replaced(self):
        with tempfile.TemporaryDirectory() as directory, patch('scripts.launch.health', return_value=None), patch('scripts.launch.port_busy', return_value=True), patch('scripts.launch.subprocess.Popen') as popen, patch('scripts.launch.webbrowser.open') as browser:
            with self.assertRaisesRegex(RuntimeError, '占用'):
                launch_server(directory, 8765)
            popen.assert_not_called()
            browser.assert_not_called()
