"""Exercise Mailu's Postfix queues against a TLS/authenticated SMTP relay."""

import base64
import json
import smtplib
import socket
import sys
import time
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path


STATE = Path("/state")
SOURCE = "alice@sender.example"


def wait_for(predicate, timeout=55):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.25)
    raise AssertionError("timed out waiting for delivery")


def smtp_ready():
    try:
        for peer in (("admin", 8080), ("antispam", 11332), ("relay", 2526)):
            with socket.create_connection(peer, timeout=2):
                pass
        with smtplib.SMTP("smtp", 25, timeout=2) as smtp:
            return smtp.noop()[0] == 250
    except OSError:
        return False


def inject(subject, recipients, sender=SOURCE, reply_to=None, original=None, attachment="check.txt", login=None):
    if original is None:
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = SOURCE if sender == "" else sender
        message["To"] = "outer-header@sender.example"
        message["Cc"] = "untouched@sender.example"
        message["Subject"] = subject
        message["Message-ID"] = f"<{subject}@sender.example>"
        if reply_to:
            message["Reply-To"] = reply_to
        message.set_content("plain body")
        message.add_alternative('<img src="cid:fixture">', subtype="html")
        message.get_payload()[-1].add_related(b"image-bytes", maintype="image", subtype="png", cid="<fixture>")
        message.add_attachment(b"attachment-bytes", maintype="application", subtype="octet-stream", filename=attachment)
        original = message.as_bytes()
    with smtplib.SMTP("smtp", 10025 if login else 25, timeout=20) as smtp:
        if login:
            smtp.ehlo()
            assert smtp.docmd("XCLIENT", f"ADDR={smtp.sock.getsockname()[0]} LOGIN={login}")[0] == 220
            smtp.ehlo()
        smtp.sendmail(sender, recipients, original)


def matching(**wanted):
    if not (STATE / "deliveries").exists():
        return []
    records = []
    for line in (STATE / "deliveries").read_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # a fixture peer is still appending the last line
        event["wire"] = base64.b64decode(event["message"])
        event["mail"] = BytesParser(policy=policy.default).parsebytes(event["wire"])
        event["subject"] = str(event["mail"]["Subject"])
        if all(event[key] == value for key, value in wanted.items()):
            records.append(event)
    return records


def check_copy(event, mailbox, recipient, reply_to, dkim=True):
    mail = event["mail"]
    assert event["sender"] == str(mail["From"]) == mailbox, event
    assert event["recipient"] == str(mail["To"]) == recipient, event
    assert mail["Reply-To"].addresses[0].addr_spec == reply_to, event
    assert "Cc" not in mail and "Bcc" not in mail, event
    if dkim:
        assert any("d=mail.example" in str(signature) for signature in mail.get_all("DKIM-Signature", [])), event
    assert event["tls"] and event["authed"], event
    parts = list(mail.walk())
    assert any(part.get_content_type() == "text/plain" and "plain body" in part.get_content() for part in parts)
    assert any(part.get_content_type() == "text/html" and "cid:fixture" in part.get_content() for part in parts)
    assert any(part["Content-ID"] == "<fixture>" and part.get_payload(decode=True) == b"image-bytes" for part in parts)
    assert any(part.get_filename() == "check.txt" and part.get_payload(decode=True) == b"attachment-bytes" for part in parts)


def legacy():
    inject("legacy", ["drop@mail.example"])
    forwarded = wait_for(lambda: matching(subject="legacy", relay=True, recipient="answer@outside.example", status=250))[0]
    assert forwarded["sender"].upper().startswith("SRS0="), forwarded
    assert str(forwarded["mail"]["From"]) == SOURCE, forwarded
    assert str(forwarded["mail"]["To"]) == "outer-header@sender.example", forwarded
    assert not matching(subject="legacy", relay=False)
    inject("srs-return", [forwarded["sender"]], sender="")
    returned = wait_for(lambda: matching(subject="srs-return", relay=True, recipient=SOURCE, status=250))[0]
    assert returned["sender"] == "", returned


def enabled():
    with smtplib.SMTP("smtp", 25, timeout=10) as smtp:
        smtp.ehlo()
        assert smtp.mail(SOURCE)[0] == 250
        assert smtp.rcpt("candidate@mailbox-forward.mailu.invalid")[0] >= 500
    try:
        inject("reject", ["alias@mail.example"], attachment="check.bin")
    except smtplib.SMTPDataError as error:
        assert 500 <= error.smtp_code < 600 and b"Forbidden attachment extension" in error.smtp_error, error
    else:
        raise AssertionError("inbound filter accepted a forbidden attachment")
    inject("keep", ["alias@mail.example"], reply_to="José <thread@reply.example>")
    first = wait_for(lambda: matching(subject="keep", relay=True, recipient="answer@outside.example", status=250))[0]
    check_copy(first, "keep@mail.example", "answer@outside.example", "thread@reply.example")
    assert first["mail"]["Reply-To"].addresses[0].display_name == "José"
    wait_for(lambda: matching(subject="keep", relay=True, recipient="temp@outside.example", status=451))
    for recipient in ("keep@mail.example", "local@mail.example"):
        stored = wait_for(lambda: matching(subject="keep", relay=False, recipient=recipient))[0]
        assert str(stored["mail"]["From"]) == SOURCE, stored
        assert str(stored["mail"]["Cc"]) == "untouched@sender.example", stored
    (STATE / "recover").touch()
    recovered = wait_for(lambda: matching(subject="keep", relay=True, recipient="temp@outside.example", status=250))[0]
    check_copy(recovered, "keep@mail.example", "temp@outside.example", "thread@reply.example")
    assert len(matching(subject="keep", relay=False, recipient="keep@mail.example")) == 1
    assert len(matching(subject="keep", relay=False, recipient="local@mail.example")) == 1

    inject("drop", ["drop+tag@alternate.example"])
    for recipient in ("answer@outside.example", "second@outside.example"):
        copy = wait_for(lambda: matching(subject="drop", relay=True, recipient=recipient, status=250))[0]
        check_copy(copy, "drop@mail.example", recipient, SOURCE)
    assert not matching(subject="drop", relay=False)
    inject("drop", ["drop+tag@alternate.example"], original=copy["wire"])
    wait_for(lambda: matching(subject="drop", relay=False, recipient="drop+tag@mail.example"))
    assert len(matching(subject="drop", relay=True)) == 2

    inject("shared", ["alias@mail.example", "drop@mail.example"])
    for mailbox in ("keep@mail.example", "drop@mail.example"):
        shared = wait_for(lambda: matching(subject="shared", relay=True, recipient="answer@outside.example",
                                           status=250, sender=mailbox))[0]
        check_copy(shared, mailbox, "answer@outside.example", SOURCE)

    inject("self", ["self+tag@mail.example"])
    copy = wait_for(lambda: matching(subject="self", relay=True, recipient="answer@outside.example", status=250))[0]
    check_copy(copy, "self@mail.example", "answer@outside.example", SOURCE)

    raw_header = (
        "From: alice@sender.example\r\nTo: drop@mail.example\r\n"
        "Subject: Mail café\r\nMessage-ID: <raw@sender.example>\r\n\r\nbody\r\n"
    ).encode()
    inject("raw", ["drop@mail.example"], original=raw_header)
    raw_copy = wait_for(lambda: matching(subject="Mail café", relay=True, recipient="answer@outside.example", status=250))[0]
    assert raw_copy["sender"] == "drop@mail.example"

    inject("permanent", ["failure@mail.example"])
    wait_for(lambda: matching(subject="permanent", relay=True, status=550))
    wait_for(lambda: matching(relay=False, recipient="failure@mail.example", sender=""))
    assert len(matching(subject="permanent", relay=True)) == 1

    inject("routed", ["routed@mail.example"])
    routed = wait_for(lambda: matching(subject="routed", relay=True, status=250))[0]
    check_copy(routed, "routed@mail.example", "relay-test@routed.example", SOURCE)

    inject("direct", ["direct@mail.example"])
    direct = wait_for(lambda: matching(subject="direct", relay=True, status=250))[0]
    assert direct["sender"].upper().startswith("SRS0=") and str(direct["mail"]["From"]) == SOURCE

    inject("normal", ["other@outside.example"], sender="from@mail.example", login="local@mail.example")
    normal = wait_for(lambda: matching(subject="normal", relay=True, status=250))[0]
    assert normal["sender"] == str(normal["mail"]["From"]) == "from@mail.example"
    assert str(normal["mail"]["To"]) == "outer-header@sender.example"

    time.sleep(4)
    assert not matching(subject="reject")
    assert len(matching(subject="drop", relay=False)) == 1
    assert len(matching(subject="drop", relay=True)) == 2
    assert len(matching(subject="shared", relay=True, recipient="answer@outside.example")) == 2
    assert len(matching(subject="self", relay=True)) == 1
    assert len(matching(subject="permanent", relay=True)) == 1
    assert len(matching(relay=False, recipient="failure@mail.example", sender="")) == 1


wait_for(smtp_ready, timeout=120)
mode = sys.argv[1]
if mode == "true":
    enabled()
elif mode == "hold":
    inject("hold", ["keep@mail.example"])
    wait_for(lambda: matching(subject="hold", relay=False, recipient="keep@mail.example"))
    assert not matching(subject="hold", relay=True)
elif mode == "drain":
    drained = wait_for(lambda: matching(subject="hold", relay=True, recipient="answer@outside.example", status=250))[0]
    check_copy(drained, "keep@mail.example", "answer@outside.example", SOURCE)
    wait_for(lambda: matching(subject="hold", relay=True, recipient="temp@outside.example", status=250))
    assert len(matching(subject="hold", relay=False, recipient="keep@mail.example")) == 1
    inject("after-disable", ["drop@mail.example"])
    legacy_copy = wait_for(lambda: matching(subject="after-disable", relay=True, status=535))[0]
    assert legacy_copy["sender"].upper().startswith("SRS0="), legacy_copy
else:
    legacy()
print(f"Mailbox forwarding relay checks passed ({mode})")
