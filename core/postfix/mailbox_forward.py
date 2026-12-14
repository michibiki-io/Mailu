"""Deliver one queued mailbox-forwarding branch."""

import argparse
import hashlib
import hmac
import os
import re
import smtplib
import sys
from email import policy
from email.errors import HeaderParseError, NonASCIILocalPartDefect
from email.headerregistry import Address
from email.parser import BytesHeaderParser
from pathlib import Path

from socrate.mailbox_forward import ForwardingRoute, InvalidRouteSignature, KEY_PATH, SUBMISSION_PORT


HISTORY_HEADER = "X-Mailu-Forwarded"
REMOVED_HEADERS = {
    "from", "sender", "reply-to", "to", "cc", "bcc", "apparently-to",
    "return-path", "delivered-to", "x-original-to", "envelope-to",
    "authentication-results", "original-authentication-results",
    "x-authentication-results", "received-spf", "dkim-signature",
    "domainkey-signature", "arc-seal", "arc-message-signature",
    "arc-authentication-results", HISTORY_HEADER.lower(),
}


def _reply_addresses(headers, name):
    try:
        fields = [value for header, value in headers.raw_items() if header.lower() == name.lower()]
        if len(fields) != 1:
            return ()
        # The byte parser represents raw UTF-8 in header source with surrogates.
        value = fields[0].encode("utf-8", "surrogateescape").decode("utf-8")
        field = headers.policy.header_fetch_parse(name, value)
        if any(not isinstance(defect, NonASCIILocalPartDefect) for defect in field.defects):
            return ()
        if all(address.username and address.domain for address in field.addresses):
            return field.addresses
    except (ValueError, IndexError, HeaderParseError):
        pass
    return ()


def _address(envelope_address):
    localpart, domain = envelope_address.rsplit("@", 1)
    if localpart.startswith('"'):
        return Address(addr_spec=envelope_address)
    return Address(username=localpart, domain=domain)


def prepare_message(raw, route, key):
    # Postfix pipe supplies LF. Keep the MIME payload as bytes and only generate headers.
    head, _, body = raw.partition(b"\n\n")
    headers = BytesHeaderParser(policy=policy.SMTPUTF8).parsebytes(head + b"\n\n")
    identity = str(headers.get("Message-ID", "")).encode("utf-8", "surrogateescape")
    digest = hashlib.sha256(body.rstrip(b"\n")).digest()
    history_tag = hmac.digest(
        key, b"history\0" + route.mailbox.encode("utf-8") + b"\0" + identity + b"\0" + digest, "sha256"
    ).hex()
    history = [str(field).strip() for field in headers.get_all(HISTORY_HEADER, [])]
    history = [value for value in history if re.fullmatch(r"[a-f0-9]{64}", value)]
    if any(hmac.compare_digest(value, history_tag) for value in history):
        return None

    reply_to = _reply_addresses(headers, "Reply-To") or _reply_addresses(headers, "From")
    for name in headers.keys():
        if name.lower() in REMOVED_HEADERS or name.lower().startswith("resent-"):
            del headers[name]
    headers["From"] = _address(route.mailbox)
    headers["To"] = _address(route.recipient)
    if reply_to:
        headers["Reply-To"] = reply_to
    for value in [*history, history_tag]:
        headers[HISTORY_HEADER] = value
    addresses = [route.mailbox, route.recipient, *(address.addr_spec for address in reply_to)]
    require_utf8 = any(not address.isascii() for address in addresses)
    rendered = headers.as_bytes(policy=policy.SMTP.clone(utf8=require_utf8, refold_source="none"))
    return rendered + body.replace(b"\n", b"\r\n"), require_utf8


def _submit(client_type, host, port, sender, recipient, message, require_utf8=False):
    client = client_type(host, port, timeout=30)
    try:
        options = ["SMTPUTF8"] if require_utf8 or not (sender + recipient).isascii() else []
        if not message.isascii():
            options.append("BODY=8BITMIME")
        client.sendmail(sender, [recipient], message, mail_options=options)
    finally:
        # DATA's positive response is the acceptance boundary. QUIT can fail later.
        client.close()


def deliver(route, key, sender, raw, front, relay_configured):
    prepared = prepare_message(raw, route, key) if sender else None
    if prepared is None:
        if route.local_delivery:
            _submit(smtplib.LMTP, front, 2525, sender, route.local_delivery, raw.replace(b"\n", b"\r\n"))
    elif not relay_configured:
        print("4.3.5 FORWARD_AS_MAILBOX requires RELAYHOST")
        return os.EX_TEMPFAIL
    else:
        message, require_utf8 = prepared
        _submit(
            smtplib.SMTP, "127.0.0.1", SUBMISSION_PORT, route.mailbox, route.recipient, message, require_utf8
        )
    return os.EX_OK


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sender", required=True)
    parser.add_argument("--route", required=True)
    parser.add_argument("--front", required=True)
    parser.add_argument("--relay-configured", choices=("yes", "no"), required=True)
    args = parser.parse_args()

    try:
        key_text = Path(KEY_PATH).read_text()
    except FileNotFoundError:
        print("4.3.5 Mailbox forwarding requires a shared SECRET_KEY or SECRET_KEY_FILE in Postfix")
        return os.EX_TEMPFAIL
    except OSError:
        print("4.3.5 Mailbox forwarding key is unreadable")
        return os.EX_TEMPFAIL

    try:
        key = bytes.fromhex(key_text)
        route = ForwardingRoute.from_queue_address(args.route, key)
        return deliver(route, key, args.sender, sys.stdin.buffer.read(), args.front, args.relay_configured == "yes")
    except smtplib.SMTPRecipientsRefused as error:
        code, _ = next(iter(error.recipients.values()))
    except smtplib.SMTPResponseException as error:
        code = error.smtp_code
    except InvalidRouteSignature:
        print("4.3.5 Mailbox forwarding route signature does not match the instance key")
        return os.EX_TEMPFAIL
    except (ValueError, HeaderParseError):
        print("5.6.0 Invalid mailbox forwarding route or message headers")
        return os.EX_DATAERR
    except OSError:
        print("4.3.0 Mailbox forwarding delivery service unavailable")
        return os.EX_TEMPFAIL

    if 500 <= code < 600:
        print(f"5.3.0 Mailbox forwarding submission rejected ({code})")
        return os.EX_UNAVAILABLE
    print(f"4.3.0 Mailbox forwarding submission deferred ({code})")
    return os.EX_TEMPFAIL


if __name__ == "__main__":
    sys.exit(main())
