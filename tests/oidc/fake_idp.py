"""Deterministic OIDC responses for the Flask and container integration tests."""
import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import requests
from Cryptodome.PublicKey import RSA
from jwkest.jwk import RSAKey
from oic.oic.message import IdToken

ISSUER = 'https://idp.example.org'
EMAIL = 'alice@example.org'


class FakeIdP:
    key = RSAKey(key=RSA.generate(2048), use='sig', kid='test-key')

    def __init__(self, issuer=ISSUER, email=EMAIL):
        self.issuer = issuer
        self.calls = []
        self.nonce = None
        self.claims = {}
        self.email = email
        self.sub = 'subject-1'
        self.active = True
        self.outage = set()
        self.omit = set()
        self.rotate = False
        self.reject_refresh = False
        self.introspection = True
        self.signing_key = self.key
        self.missing_refresh = False
        self.single_use_refresh = False
        self.valid_refresh_tokens = set()
        self.refresh_sequence = 0
        self.introspection_claims = {}
        self.refresh_id_token = False
        # None keeps the existing permissive fixture. False models a legacy client.
        self.browser_pkce = None
        self.authorization_codes = {}
        self.issued_codes = 0

    def authorize(self, args):
        self.issued_codes += 1
        code = f'test-authorization-code-{self.issued_codes}'
        self.authorization_codes[code] = args
        return code

    @staticmethod
    def _matches_s256(authorization, token):
        verifiers = token.get('code_verifier', [])
        if (authorization.get('code_challenge_method') != ['S256'] or len(verifiers) != 1
                or not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', verifiers[0])):
            return False
        digest = hashlib.sha256(verifiers[0].encode('ascii')).digest()
        expected = base64.b64encode(digest, altchars=b'-_').decode('ascii').rstrip('=')
        return authorization.get('code_challenge') == [expected]

    def _valid_browser_exchange(self, authorization, args, headers):
        if (not authorization or authorization.get('redirect_uri') != args.get('redirect_uri')
                or headers.get('Authorization') != 'Basic bWFpbHU6c2VjcmV0' or 'client_secret' in args):
            return False
        if self.browser_pkce:
            return self._matches_s256(authorization, args)
        return ('code_challenge' not in authorization and 'code_challenge_method' not in authorization
                and 'code_verifier' not in args)

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((path, kwargs))
        response = requests.Response()
        response.url = url
        response.headers['Content-Type'] = 'application/json'
        response.status_code = 200
        if path in self.outage:
            response.status_code = 503
            data = {'error': 'temporarily_unavailable'}
        elif path.endswith('/.well-known/openid-configuration'):
            data = {'issuer': self.issuer, 'authorization_endpoint': self.issuer + '/authorize',
                    'token_endpoint': self.issuer + '/token', 'userinfo_endpoint': self.issuer + '/userinfo',
                    'jwks_uri': self.issuer + '/jwks', 'response_types_supported': ['code'],
                    'subject_types_supported': ['public'], 'id_token_signing_alg_values_supported': ['RS256']}
            if self.introspection:
                data['introspection_endpoint'] = self.issuer + '/introspect'
            if self.browser_pkce is not None:
                data['code_challenge_methods_supported'] = ['S256']
        elif path == '/jwks':
            data = {'keys': [self.key.serialize()]}
        elif path == '/token':
            args = parse_qs(kwargs.get('data', ''), keep_blank_values=True)
            grant = args.get('grant_type', [''])[0]
            nonce = self.nonce
            valid_browser_exchange = True
            if grant == 'authorization_code' and self.browser_pkce is not None:
                authorization = self.authorization_codes.pop(args.get('code', [''])[0], {})
                valid_browser_exchange = self._valid_browser_exchange(authorization, args, kwargs.get('headers', {}))
                nonce = authorization.get('nonce', [None])[0]
            if grant == 'password':
                assert set(args.get('scope', [''])[0].split()) == {'openid','email','profile'}
            if not valid_browser_exchange or (grant == 'password' and args.get('password') != ['idp-password']):
                response.status_code = 400
                data = {'error': 'invalid_grant'}
            elif grant == 'refresh_token' and (self.reject_refresh or (
                    self.single_use_refresh and args.get('refresh_token', [''])[0] not in self.valid_refresh_tokens)):
                response.status_code = 400
                data = {'error': 'invalid_grant'}
            else:
                data = {'access_token': 'access-1', 'token_type': 'Bearer', 'expires_in': 300}
                if self.single_use_refresh and grant == 'refresh_token':
                    self.valid_refresh_tokens.remove(args['refresh_token'][0])
                if not self.missing_refresh and self.single_use_refresh:
                    self.refresh_sequence += 1
                    data['refresh_token'] = f'single-use-{self.refresh_sequence}'
                    self.valid_refresh_tokens.add(data['refresh_token'])
                elif not self.missing_refresh and (grant != 'refresh_token' or self.rotate):
                    data['refresh_token'] = 'refresh-2' if self.rotate else 'refresh-1'
                if grant == 'authorization_code' or (grant == 'refresh_token' and self.refresh_id_token):
                    now = int(time.time())
                    claims = {'iss': self.issuer, 'aud': ['mailu'], 'sub': self.sub, 'iat': now,
                              'exp': now + 300, 'nonce': nonce, 'auth_time': now}
                    claims.update(self.claims)
                    for key in self.omit:
                        claims.pop(key, None)
                    data['id_token'] = IdToken(**claims).to_jwt(key=[self.signing_key], algorithm='RS256')
        elif path == '/userinfo':
            data = {'sub': self.sub, 'email': self.email, 'name': 'Alice', 'email_verified': False}
        elif path == '/introspect':
            data = {'active': self.active, 'exp': int(time.time()) + 300, **self.introspection_claims}
        else:
            raise AssertionError('Unexpected provider request: ' + url)
        response._content = json.dumps(data).encode()
        return response
