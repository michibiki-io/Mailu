"""Postfix access policy protocol, one decision per original RCPT."""

import http.client
import json
import sys
from urllib.parse import urlencode


def check(host, recipient):
    conn = http.client.HTTPConnection(host, 8080, timeout=3)
    try:
        query = urlencode({"address": recipient})
        conn.request("GET", "/internal/forms/mailbox?" + query)
        response = conn.getresponse()
        if response.status == 200:
            active = json.load(response)
            if active is True:
                return "OK"
            if active is False:
                return "550 5.1.1 Recipient unavailable"
    except (ValueError, OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return "451 4.3.0 Recipient lookup failed"


if __name__ == "__main__":
    attributes = {}
    for line in sys.stdin:
        if line == "\n":
            action = check(sys.argv[1], attributes.get("recipient", ""))
            print(f"action={action}\n", flush=True)
            attributes.clear()
        else:
            key, _, value = line.rstrip("\n").partition("=")
            attributes[key] = value
