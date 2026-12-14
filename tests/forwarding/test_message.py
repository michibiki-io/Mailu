"""Focused tests for Mailu's mailbox-forwarding worker."""

import importlib.util
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from socrate.mailbox_forward import ForwardingRoute


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("mailbox_forward_worker", ROOT / "core/postfix/mailbox_forward.py")
WORKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WORKER)
KEY = b"local fixture key"
ROUTE = ForwardingRoute("noreply@mail.example", "external@destination.example", "noreply+detail@mail.example")
HEAD = (
    b"From: Original <alice@sender.example>\n"
    b"To: hostile@example.net\n"
    b"Cc: unrelated@example.org\n"
    b"Bcc: hidden@example.org\n"
    b"Resent-To: prior@example.net\n"
    b"DKIM-Signature: old\n"
    b"ARC-Seal: old\n"
    b"Authentication-Results: old\n"
    b"Received: from prior.example by mx.example\n"
    b"Message-ID: <original@sender.example>\n"
    b"Subject: Unchanged subject\n"
    b"MIME-Version: 1.0\n"
    b'Content-Type: multipart/related; boundary="example"\n'
)
BODY = (
    b"--example\nContent-Type: text/html\n\n<p>hello<img src='cid:img'></p>\n"
    b"--example\nContent-Type: image/png\nContent-ID: <img>\n"
    b"Content-Transfer-Encoding: base64\n\nAAECAw==\n"
    b"--example\nContent-Type: application/octet-stream\n"
    b'Content-Disposition: attachment; filename="report.bin"\n'
    b"Content-Transfer-Encoding: base64\n\nAAEC/w==\n--example--\n"
)


def original(reply_to=b""):
    return HEAD + reply_to + b"\n" + BODY


class ForwardingMessageTests(unittest.TestCase):
    def test_only_outer_headers_rebuilt(self):
        raw, require_utf8 = WORKER.prepare_message(original(b"Reply-To: Answer <thread@reply.example>\n"), ROUTE, KEY)
        self.assertFalse(require_utf8)
        self.assertEqual(raw.partition(b"\r\n\r\n")[2], BODY.replace(b"\n", b"\r\n"))
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(str(mail["From"]), ROUTE.mailbox)
        self.assertEqual(str(mail["To"]), ROUTE.recipient)
        self.assertEqual(mail["Reply-To"].addresses[0].addr_spec, "thread@reply.example")
        self.assertEqual(str(mail["Subject"]), "Unchanged subject")
        for field in ("Cc", "Bcc", "Resent-To", "DKIM-Signature", "ARC-Seal", "Authentication-Results"):
            self.assertNotIn(field, mail)
        self.assertEqual(mail.get_all("Received"), ["from prior.example by mx.example"])
        self.assertEqual(list(mail.iter_attachments())[-1].get_payload(decode=True), b"\0\1\2\xff")

    def test_reply_to_fallback(self):
        for unusable in (b"", b"Reply-To:\n", b"Reply-To: missing-domain\n",
                         b"Reply-To: a@x.example\nReply-To: b@y.example\n"):
            with self.subTest(unusable=unusable):
                raw, _ = WORKER.prepare_message(original(unusable), ROUTE, KEY)
                mail = BytesParser(policy=policy.default).parsebytes(raw)
                self.assertEqual(mail["Reply-To"].addresses[0].addr_spec, "alice@sender.example")
        invalid = original(b"Reply-To: missing-domain\n").replace(b"Original <alice@sender.example>", b"broken")
        raw, _ = WORKER.prepare_message(invalid, ROUTE, KEY)
        self.assertNotIn("Reply-To", BytesParser(policy=policy.default).parsebytes(raw))

    def test_empty_body(self):
        raw, _ = WORKER.prepare_message(b"From: original@source.example\nSubject: empty\n", ROUTE, KEY)
        self.assertTrue(raw.endswith(b"\r\n\r\n"))

    def test_international_display_name_does_not_require_smtputf8(self):
        data = original().replace(b"Original <", b"=?utf-8?q?Jos=C3=A9?= <")
        raw, require_utf8 = WORKER.prepare_message(data, ROUTE, KEY)
        self.assertTrue(raw.isascii())
        self.assertFalse(require_utf8)
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(mail["Reply-To"].addresses[0].display_name, "José")
        self.assertEqual(mail["Reply-To"].addresses[0].addr_spec, "alice@sender.example")

    def test_international_reply_address_uses_smtputf8(self):
        raw, require_utf8 = WORKER.prepare_message(original("Reply-To: 日本語 <返信@reply.example>\n".encode()), ROUTE, KEY)
        self.assertTrue(require_utf8)
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(str(mail["Reply-To"]), "日本語 <返信@reply.example>")

    def test_authenticated_route_and_loop_history(self):
        address = ROUTE.queue_address(KEY)
        self.assertEqual(ForwardingRoute.from_queue_address(address.upper(), KEY), ROUTE)
        with self.assertRaises(ValueError):
            ForwardingRoute.from_queue_address(address, b"different key")
        raw, _ = WORKER.prepare_message(original(), ROUTE, KEY)
        wire = raw.replace(b"\r\n", b"\n")
        other = ForwardingRoute("other@mail.example", ROUTE.recipient)
        twice_forwarded, _ = WORKER.prepare_message(wire, other, KEY)
        self.assertIsNone(WORKER.prepare_message(twice_forwarded.replace(b"\r\n", b"\n"), ROUTE, KEY))
        self.assertIsNotNone(WORKER.prepare_message(wire.replace(b"hello", b"different"), ROUTE, KEY))

    def test_mismatched_instance_key_defers_the_branch(self):
        argv = ["mailbox_forward.py", "--sender=original@source.example",
                f"--route={ROUTE.queue_address(KEY)}", "--front=front", "--relay-configured=yes"]
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "forwarding.key"
            key_path.write_text(b"different instance key".hex())
            with patch.object(WORKER, "KEY_PATH", key_path), patch.object(WORKER.sys, "argv", argv):
                with patch("builtins.print"):
                    self.assertEqual(WORKER.main(), WORKER.os.EX_TEMPFAIL)

    @patch.object(WORKER, "_submit")
    def test_null_sender_and_local_fallback(self, submit):
        raw = original()
        self.assertEqual(WORKER.deliver(ROUTE, KEY, "", raw, "front", True), 0)
        submit.assert_called_once_with(
            WORKER.smtplib.LMTP, "front", 2525, "", ROUTE.local_delivery, raw.replace(b"\n", b"\r\n")
        )
        submit.reset_mock()
        retained = ForwardingRoute(ROUTE.mailbox, ROUTE.recipient)
        self.assertEqual(WORKER.deliver(retained, KEY, "", raw, "front", True), 0)
        submit.assert_not_called()

    @patch.object(WORKER.smtplib, "SMTP")
    @patch.object(WORKER.smtplib, "LMTP")
    def test_raw_eight_bit_header_does_not_require_smtputf8(self, lmtp, smtp):
        raw = original().replace(b"Unchanged subject", "Raw é subject".encode())
        self.assertEqual(WORKER.deliver(ROUTE, KEY, "sender@from.example", raw, "front", True), 0)
        self.assertNotIn("SMTPUTF8", smtp.return_value.sendmail.call_args.kwargs["mail_options"])
        self.assertEqual(WORKER.deliver(ROUTE, KEY, "", raw, "front", True), 0)
        self.assertEqual(lmtp.return_value.sendmail.call_args.kwargs["mail_options"], ["BODY=8BITMIME"])

    @patch.object(WORKER, "_submit")
    def test_missing_relay_defers(self, submit):
        with patch("builtins.print"):
            status = WORKER.deliver(ROUTE, KEY, "sender@from.example", original(), "front", False)
        self.assertEqual(status, WORKER.os.EX_TEMPFAIL)
        submit.assert_not_called()
