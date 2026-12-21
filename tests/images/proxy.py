"""Use normal mail clients and a cookie-aware HTTPS client on the test network."""
from html.parser import HTMLParser
import imaplib
import os
from pathlib import Path
import poplib
import re
import socket
import smtplib
import ssl
import subprocess
import tempfile
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

HOST = "mail.example.org"
ORIGIN = "https://" + HOST
EMAIL = "alice@example.org"
PREFIX = os.environ["WEB_BASE_PATH"]
ADMIN_ENABLED = os.environ["ADMIN"] == "true"
ADMIN_PATH = PREFIX + os.environ["WEB_ADMIN"]
MAILBOX = PREFIX + os.environ["WEB_WEBMAIL"].rstrip("/") + "/"
CA = "/certs/cert.pem"


class MailuLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and "button-mailu" in attrs.get("class", "").split():
            self.hrefs.append(attrs.get("href"))


def mail():
    tls = ssl.create_default_context(cafile=CA)
    greeting = f"Dovecot ready. Mailu {HOST}.".encode()
    with smtplib.SMTP(HOST, 25, timeout=10) as smtp:
        smtp.ehlo()
        smtp.starttls(context=tls)
        assert not smtp.sendmail(
            "sender@example.org", [EMAIL], "Subject: Native image smoke\r\n\r\nMailu fixture message\r\n"
        )
    with imaplib.IMAP4_SSL(HOST, 993, ssl_context=tls, timeout=10) as imap:
        assert imap.welcome.startswith(b"* OK ") and imap.welcome.endswith(greeting), imap.welcome
        imap.login(EMAIL, "fixture-only-password")
        assert imap.select("INBOX", readonly=True) == ("OK", [b"1"])
        status, message = imap.fetch("1", "(BODY.PEEK[TEXT])")
        assert status == "OK" and b"Mailu fixture message" in message[0][1], message
    pop3 = poplib.POP3_SSL(HOST, 995, context=tls, timeout=10)
    try:
        assert pop3.getwelcome() == b"+OK " + greeting, pop3.getwelcome()
    finally:
        pop3.quit()
    for port, prefix in ((143, b"* OK "), (110, b"+OK ")):
        with socket.create_connection((HOST, port), timeout=10) as connection:
            with connection.makefile("rb") as reader:
                welcome = reader.readline().rstrip(b"\r\n")
        assert welcome.startswith(prefix) and welcome.endswith(greeting), (port, welcome)
    print("SMTP STARTTLS delivery, IMAPS retrieval and IMAP/POP3 greetings passed")


def web():
    tls = ssl.create_default_context(cafile=CA)
    tls.set_alpn_protocols(["h2", "http/1.1"])
    with socket.create_connection((HOST, 443), timeout=10) as connection:
        with tls.wrap_socket(connection, server_hostname=HOST) as https:
            assert https.selected_alpn_protocol() == "h2"

    with requests.Session() as browser:
        browser.verify = CA
        browser.trust_env = False

        def get(target, status, **kwargs):
            url = target if target.startswith("https://") else ORIGIN + target
            response = browser.get(url, timeout=10, allow_redirects=False, **kwargs)
            assert response.status_code == status, (response.url, response.status_code, response.text[:300])
            if url.startswith(ORIGIN):
                assert response.raw.version == 11, response.raw.version
            return response

        def oidc_login(**params):
            authorization = get(PREFIX + "/sso/oidc/start", 302, params=params)
            provider = authorization.headers["Location"]
            assert urlsplit(provider).netloc == "idp:8443", provider
            assert parse_qs(urlsplit(provider).query)["redirect_uri"] == [
                ORIGIN + PREFIX + "/sso/login/oidc"
            ], provider
            callback = get(provider, 302).headers["Location"]
            return get(callback, 302)

        def open_roundcube():
            sso = get(MAILBOX, 302).headers["Location"]
            assert sso == "sso.php", sso
            index = get(MAILBOX + sso, 302).headers["Location"]
            assert index == "index.php", index
            inbox = get(MAILBOX + index, 200)
            assert "Mailu Webmail" in inbox.text
            assert any(cookie.name == "roundcube_sessauth" for cookie in browser.cookies)
            return inbox

        if PREFIX:
            redirect = get(PREFIX, 308)
            assert redirect.headers["Location"] == PREFIX + "/", redirect.headers
            get("/sso/login", 404)
        login = get(MAILBOX, 302).headers["Location"]
        assert urlsplit(login).path == PREFIX + "/sso/login", login
        assert parse_qs(urlsplit(login).query)["url"] == [MAILBOX], login
        login_page = get(login, 200).text
        assert "OpenID Connect" in login_page
        favicon_path = PREFIX + "/favicon.ico"
        favicon_link = f'<link rel="icon" href="{favicon_path}">'
        assert favicon_link in login_page
        favicon = get(favicon_path, 200)
        assert favicon.headers["Content-Type"] == "image/x-icon", favicon.headers
        assert favicon.content == Path("/static/favicon.ico").read_bytes()
        login_script = PREFIX + "/static/sso-login.js"
        assert f'src="{login_script}"' in login_page
        get(login_script, 200)

        completed = oidc_login()
        webmail_location = completed.headers["Location"]
        assert webmail_location == MAILBOX.rstrip("/"), completed.headers
        assert get(webmail_location, 301).headers["Location"] == MAILBOX
        assert any(cookie.secure and cookie.path == (PREFIX or "/") and cookie.name == "session"
                   for cookie in browser.cookies), browser.cookies
        get(PREFIX + "/static/mailu.png", 200)

        inbox = open_roundcube()
        links = MailuLinks()
        links.feed(inbox.text)
        if not ADMIN_ENABLED:
            assert not links.hrefs, links.hrefs
            print("Roundcube Mailu button hidden with ADMIN=false")
            return

        assert links.hrefs and all(links.hrefs), links.hrefs
        destinations = {urljoin(inbox.url, href) for href in links.hrefs}
        assert destinations == {ORIGIN + ADMIN_PATH}, destinations
        settings = browser.get(destinations.pop(), timeout=10)
        assert settings.status_code == 200, settings.status_code
        assert settings.url == ORIGIN + ADMIN_PATH + "/user/settings", settings.url
        assert favicon_link in settings.text
        get("https://idp:8443/checked", 200)

        # Re-login in the same browser, with Roundcube cookies still present.
        completed = oidc_login(url=settings.url)
        assert completed.headers["Location"] == settings.url, completed.headers
        get(settings.url, 200)
        inbox = open_roundcube()
        token = re.search(r'"request_token"\s*:\s*"([^"]+)"', inbox.text)
        assert token is not None, "Roundcube did not emit a request token"
        listing = get(MAILBOX, 200, params={"_task": "mail", "_action": "list", "_mbox": "INBOX", "_remote": "1"},
                      headers={"X-Roundcube-Request": token[1]})
        assert "Native image smoke" in listing.text
        preview = get(MAILBOX, 200, params={"_task": "mail", "_action": "preview", "_mbox": "INBOX",
                                           "_uid": "1", "_framed": "1"})
        assert "Mailu fixture message" in preview.text
        print(f"OIDC re-login refreshed Roundcube and opened the seeded message at {PREFIX or '/'}")

        # Send the same task and request token as Roundcube's logout button.
        roundcube_logout = get(MAILBOX, 302, params={"_task": "logout", "_token": token[1]})
        logout_url = roundcube_logout.headers["Location"]
        assert logout_url == PREFIX + "/sso/logout", logout_url
        logout = get(logout_url, 302)
        assert urlsplit(logout.headers["Location"]).path == PREFIX + "/sso/login", logout.headers
        signed_out = get(MAILBOX, 302).headers["Location"]
        assert urlsplit(signed_out).path == PREFIX + "/sso/login", signed_out
        get("/internal/auth/user", 404)
    print(f"HTTP/1.1 OIDC, Roundcube SSO, Mailu button and logout passed at {PREFIX or '/'}")


def web_http2():
    with tempfile.TemporaryDirectory() as directory:
        response_body = Path(directory) / "body"
        cookies = Path(directory) / "cookies"
        cookies.touch()

        def request(path, expected, *args):
            result = subprocess.run(
                ["curl", "--http2", "--silent", "--show-error", "--max-time", "10",
                 "--cacert", CA, "--cookie", str(cookies), "--cookie-jar", str(cookies),
                 "--output", str(response_body), "--write-out", "%{http_version}\n%{http_code}\n%{redirect_url}",
                 *args, ORIGIN + path],
                text=True, capture_output=True, check=True,
            )
            protocol, status, redirect = result.stdout.split("\n", 2)
            assert (protocol, status) == ("2", str(expected)), (path, result.stdout)
            return redirect

        login = PREFIX + "/sso/login"
        request(login, 200)
        assert "OpenID Connect" in response_body.read_text()
        request(login, 302, "--data-urlencode", f"email={EMAIL}", "--data-urlencode",
                "pw=fixture-only-password", "--data-urlencode", "submitAdmin=Sign in")
        request(ADMIN_PATH + "/user/settings", 200)
        sso = request(MAILBOX, 302)
        assert urlsplit(sso).path == MAILBOX + "sso.php", sso
        index = request(MAILBOX + "sso.php", 302)
        assert urlsplit(index).path == MAILBOX + "index.php", index
        request(MAILBOX + "index.php", 200)
        assert "Mailu Webmail" in response_body.read_text()
        request(PREFIX + "/sso/logout", 302)
        request(MAILBOX, 302)
        request("/internal/auth/user", 404)
    print(f"HTTP/2 local sign-in, Web UI and Roundcube SSO passed at {PREFIX or '/'}")


if __name__ == "__main__":
    if ADMIN_ENABLED:
        mail()
    web()
    if ADMIN_ENABLED:
        web_http2()
