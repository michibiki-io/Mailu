"""Validate SMTP workload senders before Postfix accepts mail into the queue."""

import http.client
import json
import socket
import struct
import sys
from email.errors import HeaderParseError
from email.headerregistry import Address, HeaderRegistry

import idna


MAX_FRAME_SIZE = 1024 * 1024
HEADERS = HeaderRegistry()


def normalize_domain(domain):
    return idna.encode(domain.lower()).decode("ascii")


def managed_domains(host):
    conn = http.client.HTTPConnection(host, 8080, timeout=3)
    try:
        conn.request("GET", "/internal/workload-submission/domains")
        response = conn.getresponse()
        if response.status == 200:
            body = response.read(MAX_FRAME_SIZE + 1)
            if len(body) <= MAX_FRAME_SIZE:
                data = json.loads(body)
                if isinstance(data, list) and all(isinstance(item, str) for item in data):
                    return {normalize_domain(item) for item in data}
    except (ValueError, OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


def envelope_domain(value):
    try:
        mailbox = value.decode().removeprefix("<").removesuffix(">")
        if not mailbox:
            return None
        addr = Address(addr_spec=mailbox)
        return normalize_domain(addr.domain)
    except (ValueError, HeaderParseError, IndexError):
        return None


def header_domain(value):
    try:
        header = HEADERS("From", value.decode())
        if (len(header.addresses) == 1 and not header.defects
                and all(group.display_name is None for group in header.groups)):
            return normalize_domain(header.addresses[0].domain)
    except (ValueError, HeaderParseError, IndexError):
        pass
    return None


def read_exact(peer, size):
    data = bytearray()
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def inspect(peer, lookup):
    domains = set()
    from_seen = False
    while len(header := read_exact(peer, 4)) == 4:
        size = int.from_bytes(header, "big")
        if not 0 < size <= MAX_FRAME_SIZE:
            return
        frame = read_exact(peer, size)
        if len(frame) != size:
            return
        command, value = frame[:1], frame[1:]
        reply = b"c"
        if command in (b"D", b"A", b"K"):  # Macro, abort, and disconnect without quit.
            continue
        if command == b"Q":
            return
        if command == b"O":
            if len(value) != 12:
                return
            version, _, protocol = struct.unpack("!III", value)
            # Inspect headers and commands; Postfix can skip body callbacks.
            reply = b"O" + struct.pack("!III", min(version, 6), 0, protocol & 0x10)
        elif command == b"M":
            from_seen = False
            domains = lookup()
            sender = envelope_domain(value.split(b"\0", 1)[0])
            if domains is None:
                reply = b"t"
            elif sender not in domains:
                reply = b"r"
        elif command == b"L":
            name, _, contents = value.partition(b"\0")
            if name.lower() == b"from":
                if domains is None:
                    reply = b"t"
                elif from_seen or header_domain(contents.removesuffix(b"\0")) not in domains:
                    reply = b"r"
                from_seen = True
        elif command == b"N" and not from_seen:
            reply = b"r"
        peer.sendall(len(reply).to_bytes(4, "big") + reply)


if __name__ == "__main__":
    try:
        with socket.socket(fileno=0) as conn:
            # Postfix owns the SMTP session and closes this stream when it ends.
            inspect(conn, lambda: managed_domains(sys.argv[1]))
    except OSError:
        sys.exit(1)
