import base64
from email.parser import BytesParser
from email.policy import default
import smtplib
import socket
import http.client
import ssl
import sys
import time
import json
from pathlib import Path

tls = ssl.create_default_context(cafile="/client/smtp-ca")
origin = "https://www.example.com"
path = (sys.argv[2] if len(sys.argv) > 2 else "") + "/forms/contact/api/v1/"
mode = sys.argv[1]

if mode in ("standard_prefix", "reserved_ancestor"):
    secure = mode == "reserved_ancestor"
    if secure:
        routes = [("/landing", 204), ("/mail/config-v1.1.xml", 200),
                  ("/mail/contact/api/v1/schema", 404)]
    else:
        routes = [("/healthcheck", 204)]
    for _ in range(30):
        try:
            for route, expected in routes:
                conn = (http.client.HTTPSConnection("webfront", context=tls, timeout=5) if secure
                        else http.client.HTTPConnection("webfront", timeout=5))
                conn.request("GET", route)
                response = conn.getresponse()
                print(response.status, route, flush=True)
                conn.close()
                assert response.status == expected, (route, response.status)
            sys.exit()
        except OSError:
            time.sleep(1)
    raise AssertionError("front failed")


def request(op="schema", method="GET", https=True, payload=None, **headers):
    if mode in ("external", "disabled", "existing_location", "existing_prefix", "existing_regex"):
        if https:
            headers.update({"X-Real-IP": "192.0.2.12", "X-Forwarded-Proto": "https"})
        https = False
    conn = (http.client.HTTPSConnection("webfront", context=tls, timeout=40) if https
            else http.client.HTTPConnection("webfront", timeout=5))
    if payload is None and method == "POST":
        payload = json.dumps(dict(email="guest@example.org", message="<b>hello</b>"))
    conn.request(method, path + op, payload,
                 {"Origin": origin, "Content-Type": "application/json", **headers})
    response = conn.getresponse()
    data = response.read()
    print(response.status, data[:100], flush=True)
    return response


expected = {"offline": 503, "disabled": 404, "existing_location": 204, "existing_prefix": 404,
            "existing_regex": 204, "direct_conflict": 204}.get(mode, 200)
for _ in range(100):
    try:
        if request().status == expected:
            break
    except OSError:
        pass
    time.sleep(1)
else:
    raise AssertionError("front failed")
if mode == "body_limit":
    chunk = b"x" * (1024 * 1024)
    at_limit = 12 * len(chunk)
    assert request("validate", "POST", payload=chunk * 12, **{"Content-Type": "text/plain"}).status == 415
    response = request("validate", "POST", payload=iter([chunk] * 12 + [b"x"]))
    assert response.status == 413 and response.getheader("Access-Control-Allow-Origin") == origin

    # Sending headers alone also verifies that an oversized length is
    # rejected without waiting for the client to upload the body.
    for secure, expected in ((True, 413), (False, 403)):
        conn = (http.client.HTTPSConnection("webfront", context=tls, timeout=10) if secure
                else http.client.HTTPConnection("webfront", timeout=10))
        conn.putrequest("POST", path + "validate")
        conn.putheader("Origin", origin)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(at_limit + 1))
        conn.endheaders()
        response = conn.getresponse()
        print(response.status, "oversized length", "HTTPS" if secure else "HTTP", flush=True)
        assert response.status == expected
        if secure:
            assert response.getheader("Access-Control-Allow-Origin") == origin
        conn.close()
    sys.exit()
if mode == "external":
    assert request("validate", "POST", Authorization="Bearer validate").status == 200
    assert request("sendmail", "OPTIONS", **{"Access-Control-Request-Method": "POST"}).status == 204
    assert request(https=False).status == 403
    sys.exit()
if mode in ("offline", "disabled", "existing_location"):
    assert not request().getheader("Access-Control-Allow-Origin")
    sys.exit()
if mode == "existing_prefix":
    assert request("validate", "POST", Authorization="Bearer validate").status == 204
    front = http.client.HTTPConnection("webfront", timeout=5)
    front.request("GET", "/health")
    assert front.getresponse().status == 204
    front.close()
    sys.exit()
if mode == "existing_regex":
    assert not request().getheader("Access-Control-Allow-Origin")
    assert request("validate", "POST", Authorization="Bearer validate").status == 404
    sys.exit()
if mode == "trusted_tls":
    assert request(**{"X-Forwarded-Proto": "http"}).status == 403
    assert request(https=False).status == 403
    sys.exit()
if mode == "direct_conflict":
    for operation in ("schema", "validate"):
        redirection = request(operation, https=False)
        assert redirection.status == 301
        assert redirection.getheader("Location") == "https://webfront" + path + operation
    assert request("validate").status == 404
    sys.exit()
assert request("%73chema").status == 404
assert request("schema/").status == 404
assert request(**{"X-Forwarded-Proto": "http"}).status == 200
for method in ("GET", "OPTIONS", "POST"):
    response = request(method=method, https=False, **{"X-Forwarded-Proto": "https"})
    assert response.status == 403 and not response.getheader("Access-Control-Allow-Origin")
assert request("validate", "POST", Authorization="Bearer validate").status == 200
assert request("validate", "POST", Authorization="Bearer validate", **{"Idempotency-Key": "invalid key"}).status == 400
oversized = request("validate", "POST", payload=" " * 65537)
assert oversized.status == 413 and oversized.getheader("Access-Control-Allow-Origin") == origin
chunked = request("validate", "POST", payload=iter((b" " * 40000, b" " * 25537)))
assert chunked.status == 413 and chunked.getheader("Access-Control-Allow-Origin") == origin
for _ in range(120):
    if request("sendmail", "POST").status == 401:
        break
    time.sleep(1)
for _ in range(180):
    try:
        socket.create_connection(("antispam", 11332), 2).close()
        break
    except OSError:
        time.sleep(1)
for token in ("sendmail1", "sendmail2"):
    assert request("sendmail", "POST", Authorization="Bearer " + token, **{"Idempotency-Key": "one"}).status == 200
events = Path("/state/deliveries")
for _ in range(120):
    if events.exists() and len(events.read_text().splitlines()) >= 2:
        break
    time.sleep(1)
records = [json.loads(line) for line in events.read_text().splitlines()]
assert sorted(row["recipient"] for row in records) == ["form-test@outside.example", "submission@mail.example"]
for record in records:
    assert record["sender"] == "local@mail.example"
    message = BytesParser(policy=default).parsebytes(base64.b64decode(record["message"]))
    assert message["From"].addresses[0].addr_spec == "forms@mail.example"
    assert message["From"].addresses[0].display_name == "お問い合わせ窓口", repr(message["From"])
    assert message["Reply-To"].addresses[0].addr_spec == "guest@example.org"
    assert "&lt;b&gt;hello&lt;/b&gt;" in message.get_content()

# Exercise sender checks over the actual SMTP protocol on the shared listener.
with smtplib.SMTP("smtp", 10028, timeout=15) as smtp:
    smtp.ehlo()
    assert smtp.mail("local@mail.example")[0] == 530

for cert in (None, "untrusted"):
    context = ssl.create_default_context(cafile="/client/smtp-ca")
    if cert is not None:
        context.load_cert_chain("/client/untrusted-cert", "/client/untrusted-key")
    try:
        with smtplib.SMTP("smtp", 10028, timeout=15) as smtp:
            smtp.starttls(context=context)
            result = smtp.ehlo()
            if result[0] == 250:
                result = smtp.mail("local@mail.example")
            assert result[0] >= 400 and b"certificate" in result[1].lower(), result
    except (ssl.SSLError, smtplib.SMTPServerDisconnected):
        pass

tls.load_cert_chain("/client/forms-cert", "/client/forms-key")
with smtplib.SMTP("smtp", 10028, timeout=15) as smtp:
    smtp.starttls(context=tls)
    smtp.ehlo()
    assert not any(smtp.has_extn(name) for name in ("auth", "xclient", "xforward"))
    for address in ("sender@outside.example", "sender@alternate.example", "sender@routed.example", ""):
        result = smtp.mail(address)
        assert result[0] >= 500, (address, result)
    for headers in ("From: outside@outside.example\r\n",
                    "From: one@mail.example\r\nFrom: two@mail.example\r\n", ""):
        result = smtp.mail("workload@mail.example")
        assert result[0] == 250, result
        assert smtp.rcpt("workload-test@outside.example")[0] == 250
        result = smtp.data(headers + "Subject: test\r\n\r\nFixture message.")
        assert result[0] >= 500, (headers, result)
    smtp.sendmail("workload@mail.example", ["workload-test@outside.example"],
                  "From: Workload <sender@mail.example>\r\nSubject: test\r\n\r\nFixture message.")
for _ in range(60):
    records = [json.loads(line) for line in events.read_text().splitlines()]
    if len(records) >= 3:
        break
    time.sleep(1)
assert len(records) == 3, records
assert any(row["relay"] and row["status"] == 250 and row["recipient"] == "workload-test@outside.example"
           for row in records)
