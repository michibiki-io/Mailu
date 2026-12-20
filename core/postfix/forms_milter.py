"""Relay Rspamd frames, withholding envelope edit capabilities and commands."""

import select
import socket
import sys


def read_exact(peer, size):
    data = bytearray()
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def relay(client, scanner):
    while True:
        for peer in select.select([client, scanner], [], [], 60)[0] or [None]:
            if peer is None:
                return
            header = read_exact(peer, 4)
            size = int.from_bytes(header, "big")
            if len(header) != 4 or not 0 < size <= 1024 * 1024:
                return
            frame = read_exact(peer, size)
            if len(frame) != size:
                return
            if peer is scanner and frame[:1] in (b"+", b"2", b"-", b"e"):
                continue
            if frame[:1] == b"O" and size >= 13:
                # SMFIF_ADDRCPT, DELRCPT, CHGFROM, ADDRCPT_PAR
                actions = int.from_bytes(frame[5:9], "big") & ~0xCC
                frame = frame[:5] + actions.to_bytes(4, "big") + frame[9:]
            target = client if peer is scanner else scanner
            target.sendall(header + frame)


if __name__ == "__main__":
    # Postfix spawn connects stderr to the protocol stream too.
    try:
        with socket.socket(fileno=0) as client, socket.create_connection((sys.argv[1], 11332), 10) as scanner:
            client.settimeout(10)
            relay(client, scanner)
    except OSError:
        sys.exit(1)
