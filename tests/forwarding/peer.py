"""Isolated SMTP relay and LMTP mailbox sink for the delivery checks."""

import base64
import json
import os
import ssl
from email import policy
from email.parser import BytesParser
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread


STATE = Path("/state")
ENABLED = os.environ.get("FORWARD_AS_MAILBOX", "").lower() in ("yes", "true")
SHARED_SUBMISSION = os.environ.get("FORMS_SUBMISSION_TEST") == "true"
SUBMISSION_RECIPIENTS = {b"form-test@outside.example", b"workload-test@outside.example"}
APPROVED = {b"drop@mail.example", b"keep@mail.example", b"failure@mail.example", b"routed@mail.example",
            b"local@mail.example", b"from@mail.example", b"self@mail.example"}
TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
TLS.load_cert_chain("/tls/cert.pem", "/tls/key.pem")


class Peer(StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line + b"\r\n")

    def handle(self):
        self.request.settimeout(20)
        relay = self.server.server_address[1] == 2526
        tls = authed = False
        sender, recipients = b"", []
        self.reply(b"220 mail.example forwarding test peer")
        while line := self.rfile.readline():
            verb, _, argument = line.rstrip(b"\r\n").partition(b" ")
            if verb.upper() in (b"EHLO", b"LHLO", b"HELO"):
                self.reply(b"250-mail.example")
                if relay:
                    self.reply(b"250-AUTH PLAIN" if tls else b"250-STARTTLS")
                self.reply(b"250 8BITMIME")
            elif verb.upper() == b"STARTTLS" and relay and not tls:
                self.reply(b"220 Start TLS")
                self.rfile.close()
                self.wfile.close()
                self.request = TLS.wrap_socket(self.request, server_side=True)
                self.setup()
                tls = True
            elif verb.upper() == b"AUTH" and tls:
                _, _, token = argument.partition(b" ")
                authed = base64.b64decode(token) == b"\0relay\0fixture-only-password"
                self.reply(b"235 Authenticated" if authed else b"535 Authentication failed")
            elif verb.upper() == b"MAIL":
                sender = argument.partition(b"<")[2].partition(b">")[0]
                recipients = []
                self.reply(b"250 Sender")
            elif verb.upper() == b"RCPT":
                recipients.append(argument.partition(b"<")[2].partition(b">")[0])
                self.reply(b"250 Recipient")
            elif verb.upper() == b"DATA":
                self.read_data(sender, recipients, relay, tls, authed)
            elif verb.upper() == b"RSET":
                sender, recipients = b"", []
                self.reply(b"250 Reset")
            elif verb.upper() == b"QUIT":
                self.reply(b"221 Bye")
                return
            else:
                self.reply(b"502 Command not supported")

    def read_data(self, sender, recipients, relay, tls, authed):
        self.reply(b"354 End with a dot")
        parts = []
        for line in self.rfile:
            if line == b".\r\n":
                break
            parts.append(line[1:] if line.startswith(b"..") else line)
        else:
            return
        data = b"".join(parts)
        message = BytesParser(policy=policy.default).parsebytes(data)
        status = 250
        if relay:
            if not authed or not tls:
                status = 530
            elif (ENABLED and not (SHARED_SUBMISSION and set(recipients) <= SUBMISSION_RECIPIENTS)
                  and any(recipient != b"legacy@outside.example" for recipient in recipients)):
                from_fields = message.get_all("From", [])
                if sender not in APPROVED or len(from_fields) != 1 or str(from_fields[0]).encode() != sender:
                    status = 535
            if status == 250 and ENABLED:
                if b"permanent@outside.example" in recipients:
                    status = 550
                elif b"temp@outside.example" in recipients and not (STATE / "recover").exists():
                    status = 451
        for recipient in recipients:
            record = dict(sender=sender.decode(), recipient=recipient.decode(), relay=relay, tls=tls,
                          authed=authed, status=status, message=base64.b64encode(data).decode())
            with (STATE / "deliveries").open("a") as events:
                events.write(json.dumps(record) + "\n")
        for _ in range(1 if relay else len(recipients)):
            self.reply(str(status).encode() + b" Fixture response")


with ThreadingTCPServer(("", 2525), Peer) as lmtp, ThreadingTCPServer(("", 2526), Peer) as smtp:
    Thread(target=lmtp.serve_forever, daemon=True).start()
    smtp.serve_forever()
