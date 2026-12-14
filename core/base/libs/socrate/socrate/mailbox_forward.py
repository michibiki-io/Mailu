"""Authenticated routing records carried by the Postfix queue."""

import base64
import hmac
import json
from dataclasses import dataclass


ROUTE_DOMAIN = "mailbox-forward.mailu.invalid"
SUBMISSION_PORT = 10027
KEY_NAME = "FORWARD_MAIL"
KEY_PATH = "/etc/postfix/mailbox-forward.key"
TAG_SIZE = 16


class InvalidRouteSignature(ValueError):
    """The queue record could not be authenticated with the instance key."""


@dataclass(frozen=True)
class ForwardingRoute:
    mailbox: str
    recipient: str
    local_delivery: str = ""

    def queue_address(self, key):
        payload = json.dumps(
            [self.mailbox, self.recipient, self.local_delivery], separators=(",", ":")
        ).encode("ascii")
        tag = hmac.digest(key, b"route\0" + payload, "sha256")[:TAG_SIZE]
        token = base64.b32encode(tag + payload).decode("ascii").rstrip("=").lower()
        return f"{token}@{ROUTE_DOMAIN}"

    @classmethod
    def from_queue_address(cls, address, key):
        token, domain = address.rsplit("@", 1)
        if domain.lower() != ROUTE_DOMAIN:
            raise ValueError("unexpected forwarding route domain")
        raw = base64.b32decode(token + "=" * (-len(token) % 8), casefold=True)
        tag, payload = raw[:TAG_SIZE], raw[TAG_SIZE:]
        expected = hmac.digest(key, b"route\0" + payload, "sha256")[:TAG_SIZE]
        if not hmac.compare_digest(tag, expected):
            raise InvalidRouteSignature("invalid forwarding route signature")
        return cls(*json.loads(payload))
