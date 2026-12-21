"""Check a real submission listener from a synthetic workload namespace."""

import json
from pathlib import Path
import smtplib
import socket
import ssl
import sys
import time


if len(sys.argv) > 1 and sys.argv[1] == "tunnel-reject":
    cert = ssl.create_default_context(cafile="/client/receiver-ca")
    for untrusted in (False, True):
        if untrusted:
            cert.load_cert_chain("/client/untrusted-cert", "/client/untrusted-key")
        try:
            with socket.create_connection(("workload-smtp-tunnel", 10465), timeout=5) as raw:
                with cert.wrap_socket(raw, server_hostname="workload-smtp-tunnel") as secured:
                    assert secured.recv(64) == b"", "unauthorized tunnel received the SMTP banner"
        except (ssl.SSLError, ConnectionResetError):
            pass
    sys.exit()


if len(sys.argv) > 1 and sys.argv[1] in {"tunnel-reject-cn", "tunnel-recovered"}:
    rejected = sys.argv[1] == "tunnel-reject-cn"
    if rejected:
        # Prove that the receiver loaded the fixture and would accept a
        # connection that trusts its CA and permits a CN fallback.
        cert = ssl.create_default_context(cafile="/client/receiver-ca")
        cert.hostname_checks_common_name = True
        cert.load_cert_chain("/client/tunnel-client-cert", "/client/tunnel-client-key")
        host = "workload-smtp-tunnel"
        for attempt in range(20):
            try:
                with socket.create_connection((host, 10465), timeout=2) as raw:
                    with cert.wrap_socket(raw, server_hostname=host) as secured:
                        assert "subjectAltName" not in secured.getpeercert()
                        assert secured.recv(64).startswith(b"220 ")
                break
            except ConnectionRefusedError:
                if attempt == 19:
                    raise
                time.sleep(0.25)
    for attempt in range(20):
        with socket.create_connection(("workload-smtp", 10028), timeout=3) as raw:
            try:
                banner = raw.recv(64)
            except ConnectionResetError:
                banner = b""
        if rejected:
            assert banner == b"", "sender accepted a receiver with only a matching CN"
            break
        if banner.startswith(b"220 "):
            break
        if attempt == 19:
            raise AssertionError("sender did not recover after restoring the correct DNS SAN")
        time.sleep(0.25)
    sys.exit()


def connect():
    return smtplib.SMTP("workload-smtp", 10028, timeout=20)


context = ssl.create_default_context(cafile="/client/smtp-ca")
wrong_name = ssl.create_default_context(cafile="/client/smtp-ca")
try:
    with connect() as smtp:
        smtp._host = "wrong.example"
        smtp.starttls(context=wrong_name)
except ssl.SSLCertVerificationError:
    pass
else:
    raise AssertionError("inner STARTTLS accepted the wrong Postfix name")

with connect() as smtp:
    smtp.ehlo()
    assert smtp.mail("workload@mail.example")[0] == 530
    smtp.starttls(context=context)
    assert smtp.ehlo()[0] == 250
    for command, arguments in (("AUTH", "PLAIN"), ("XCLIENT", "ADDR=192.0.2.1"),
                               ("XFORWARD", "ADDR=192.0.2.1")):
        reply = smtp.docmd(command, arguments)
        assert reply[0] >= 500, (command, reply)
    for address in ("sender@outside.example", "sender@alternate.example", "sender@routed.example", ""):
        reply = smtp.mail(address)
        assert reply[0] >= 500, (address, reply)
    for headers in ("From: outside@outside.example\r\n",
                    "From: one@mail.example\r\nFrom: two@mail.example\r\n", ""):
        assert smtp.mail("workload@mail.example")[0] == 250
        assert smtp.rcpt("workload-test@outside.example")[0] == 250
        reply = smtp.data(headers + "Subject: test\r\n\r\nFixture message.")
        assert reply[0] >= 500, (headers, reply)
    smtp.sendmail("workload@mail.example", ["workload-test@outside.example"],
                  "From: Workload <sender@mail.example>\r\nSubject: test\r\n\r\nFixture message.")

events = Path("/state/deliveries")
for _ in range(60):
    records = list(map(json.loads, events.read_text().splitlines())) if events.exists() else []
    if len(records) >= 3:
        break
    time.sleep(1)
assert len(records) == 3, records
assert any(row["relay"] and row["status"] == 250 and row["recipient"] == "workload-test@outside.example"
           for row in records)

# SMTP listener and sender both bind loopback, even from another Mailu service.
for host in ("smtp", "forms"):
    try:
        with socket.create_connection((host, 10028), timeout=3):
            raise AssertionError(f"unexpected direct access to {host}:10028")
    except (ConnectionRefusedError, TimeoutError):
        pass
