"""Synthetic single-process issuer. Serial handling makes consumption atomic."""

import base64
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import ssl
from urllib.parse import parse_qs

used = set()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        auth = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
        op = auth.split(":")[0]
        token = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())["token"][0]
        active = auth == f"{op}:test-{op}" and token.startswith(op) and token not in used
        single = op == "sendmail"
        if active and single:
            used.add(token)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(active=active, aud="contact-" + op, single_use=single)).encode())


server = HTTPServer(("", 8443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tls/cert.pem", "/tls/key.pem")
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
