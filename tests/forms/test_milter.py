import importlib.util
from pathlib import Path
import socket
import threading
import unittest


class MilterTest(unittest.TestCase):
    def test_filter(self):
        spec = importlib.util.spec_from_file_location(
            "forms_milter", Path(__file__).resolve().parents[2] / "core/postfix/forms_milter.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        client, left = socket.socketpair()
        right, scanner = socket.socketpair()
        with client, left, right, scanner:
            scanner.settimeout(2)
            client.settimeout(2)
            thread = threading.Thread(target=guard.relay, args=(left, right), daemon=True)
            thread.start()
            negotiate = b'\x00\x00\x00\x0dO' + (6).to_bytes(4, 'big')
            client.sendall(negotiate + b'\x00\x00\x00\xff' + bytes(4))
            self.assertEqual(scanner.recv(17), negotiate + b'\x00\x00\x00\x33' + bytes(4))
            for command in (b'+', b'-', b'2', b'e', b'c'):
                scanner.sendall(bytes(3) + b'\x01' + command)
            self.assertEqual(client.recv(5), bytes(3) + b'\x01c')
            client.shutdown(socket.SHUT_WR)
            thread.join(2)
            self.assertFalse(thread.is_alive())
