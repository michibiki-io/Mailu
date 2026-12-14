"""Select mailbox-configured external branches during alias expansion."""

import os

import idna
from socrate.mailbox_forward import ForwardingRoute, KEY_NAME, ROUTE_DOMAIN

from mailu import models


def _ascii_domain(address):
    localpart, domain = address.rsplit("@", 1)
    return f"{localpart}@{idna.encode(domain).decode('ascii')}"


def forwarding_destinations(user, local_address, destinations, keep):
    internal = []
    local_addresses = set()
    external = []
    for destination in destinations:
        localpart, domain = models.Email.resolve_domain(destination)
        if domain.lower().rstrip(".") == ROUTE_DOMAIN:
            continue
        if models.Domain.query.get(domain):
            internal.append(destination)
            local_addresses.add(_ascii_domain(f"{localpart}@{domain}").lower())
        else:
            external.append(_ascii_domain(destination))

    if not external:
        return internal

    mailbox = _ascii_domain(user.email)
    retained_address = _ascii_domain(local_address)
    # Only one external branch may store a copy if forwarding is suppressed.
    has_local_copy = keep or bool(local_addresses.intersection((mailbox.lower(), retained_address.lower())))
    local_delivery = "" if has_local_copy else retained_address
    for recipient in dict.fromkeys(external):
        internal.append(ForwardingRoute(mailbox, recipient, local_delivery))
        local_delivery = ""
    return internal


def queue_destinations(destinations):
    for destination in destinations:
        if isinstance(destination, ForwardingRoute):
            key = bytes.fromhex(os.environ[f"{KEY_NAME}_KEY"])
            yield destination.queue_address(key)
        elif destination.rsplit("@", 1)[-1].lower().rstrip(".") != ROUTE_DOMAIN:
            yield _ascii_domain(destination)
