import importlib.util
from pathlib import Path
import socket
import struct
import threading
import unittest

spec = importlib.util.spec_from_file_location(
    "submission_milter", Path(__file__).resolve().parents[2] / "core/postfix/submission_milter.py")
milter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(milter)


class MilterTest(unittest.TestCase):
    def test_sender_domains(self):
        self.assertEqual(milter.envelope_domain(b'<"User Name"@MAIL.example>'), "mail.example")
        self.assertEqual(milter.header_domain("Contact <mail@例え.example>".encode()),
                         "xn--r8jz45g.example")
        self.assertIsNone(milter.envelope_domain(b"<>"))
        for value in (b"group: one@mail.example;", b"one@mail.example, two@mail.example",
                      b"one@mail.example;", b"one@[192.0.2.1]"):
            self.assertIsNone(milter.header_domain(value), value)

    def test_transactions(self):
        domains = iter([None] + [{"mail.example"}] * 4)
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(2)
            thread = threading.Thread(target=milter.inspect, args=(peer, lambda: next(domains)), daemon=True)
            thread.start()

            def send(frame):
                client.sendall(len(frame).to_bytes(4, "big") + frame)
                size = int.from_bytes(milter.read_exact(client, 4), "big")
                return milter.read_exact(client, size)

            self.assertEqual(send(b"O" + struct.pack("!III", 6, 0xff, 0xff)),
                             b"O" + struct.pack("!III", 6, 0, 0x10))
            self.assertEqual(send(b"M<one@mail.example>\0"), b"t")
            self.assertEqual(send(b"M<one@external.example>\0"), b"r")
            self.assertEqual(send(b"M<one@mail.example>\0"), b"c")
            self.assertEqual(send(b"T"), b"c")
            self.assertEqual(send(b"LFrom\0one@mail.example\0"), b"c")
            self.assertEqual(send(b"LfRoM\0one@mail.example\0"), b"r")
            self.assertEqual(send(b"M<one@mail.example>\0"), b"c")
            self.assertEqual(send(b"N"), b"r")
            self.assertEqual(send(b"M<one@mail.example>\0"), b"c")
            self.assertEqual(send(b"LFrom\0one@mail.example\0"), b"c")
            self.assertEqual(send(b"N"), b"c")
            client.shutdown(socket.SHUT_WR)
            thread.join(2)
            self.assertFalse(thread.is_alive())
