"""Resolve the opt-in workload SMTP listener independently of other SMTP services."""

import logging
import ssl
from pathlib import Path


DIRECT_PERMISSION = Path("/etc/mailu/workload-submission/allow-direct")
SERVER_CERT = "/submission/server.pem"
SERVER_KEY = "/submission/server.key"


def submission_listener(environment):
    if environment.get("WORKLOAD_SUBMISSION_ENABLED", "").lower() != "true":
        return None

    mode = environment.get("WORKLOAD_SUBMISSION_MODE", "tunnel")
    try:
        if mode == "direct":
            if DIRECT_PERMISSION.read_bytes().removesuffix(b"\n") != b"allow-direct=true":
                raise ValueError("invalid direct permission")
            listener = "10028"
        elif mode == "tunnel":
            listener = "127.0.0.1:10028"
        else:
            raise ValueError("unknown submission mode")
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(SERVER_CERT, SERVER_KEY, password="")
    except (OSError, ValueError):
        logging.error("WORKLOAD_SUBMISSION_CONFIG_ERROR: invalid mode, direct permission, or server credentials")
        return None
    return listener
