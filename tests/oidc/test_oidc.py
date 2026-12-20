"""Real Flask application and PyOIDC protocol regression tests, no live IdP."""
import importlib.metadata
import io
import ipaddress
import json
import os
import pickle
import re
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import flask
from Cryptodome.PublicKey import RSA
from jwkest.jwk import RSAKey
from srslib import SRS
from mailu import create_app_from_config, configuration, models, oidc, utils
from mailu.internal import nginx
from mailu.internal.views.postfix import _has_full_srs_hash

from fake_idp import EMAIL, ISSUER, FakeIdP

WEBMAIL_COOKIES = ('roundcube_sessauth', 'roundcube_sessid', 'smsession')


class TestConfig:
    def __init__(self, uri, **overrides):
        self.uri, self.overrides = uri, overrides

    def init_app(self, app):
        configuration.ConfigManager().init_app(app)
        app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=self.uri, MEMORY_SESSIONS=True,
                          RATELIMIT_STORAGE_URL='memory://', SECRET_KEY='deterministic-test-key',
                          CREDENTIAL_ROUNDS=4, OIDC_ENABLED=True, OIDC_PROVIDER_INFO_URL=ISSUER,
                          OIDC_REDIRECT_HOST='mail.example.org', API_TOKEN='', ADMIN=True,
                          SESSION_COOKIE_SECURE=False, WTF_CSRF_ENABLED=True)
        app.config.update(self.overrides)


class OidcTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.config = TestConfig('sqlite:///' + self.directory.name + '/mailu.db')
        self.app = create_app_from_config(self.config)
        self.ctx = self.app.app_context(); self.ctx.push()
        models.db.create_all()
        models.Base.metadata.create_all(models.db.engine)
        domain = models.Domain(name='example.org', max_users=3, max_quota_bytes=500000)
        user = models.User(domain=domain, localpart='alice', password='openid')
        user.set_password('local-password')
        models.db.session.add_all([domain, user]); models.db.session.commit()
        self.client = self.app.test_client()
        self.idp = FakeIdP()
        self.transport = patch('requests.sessions.Session.request', autospec=True, side_effect=lambda session, method, url, **kwargs: self.idp.request(method, url, **kwargs)); self.transport.start()
        # Avoid unrelated DNS/network lookups in Mailu's country exemption checks.
        self.geo = patch('mailu.utils.is_suspicious_country_ip', return_value=False); self.geo.start()

    def tearDown(self):
        self.geo.stop(); self.transport.stop()
        models.db.session.remove(); models.db.drop_all(); self.ctx.pop(); self.directory.cleanup()

    def user(self):
        return models.User.get(EMAIL)

    def begin(self, client=None, base='', **query):
        client = client or self.client
        response = client.get(base + '/sso/oidc/start', query_string=query)
        self.assertEqual(response.status_code, 302)
        args = parse_qs(urlsplit(response.location).query)
        self.assertIn('state', args, response.location)
        self.idp.nonce = args['nonce'][0]
        return args

    def callback(self, args, client=None, base='', **changes):
        code = changes.pop('code', None)
        if code is None:
            code = 'valid-code' if self.idp.browser_pkce is None else self.idp.authorize(args)
        return (client or self.client).get(
            base + '/sso/login/oidc', query_string={'code': code, 'state': args['state'][0], **changes})

    def login(self):
        response = self.callback(self.begin())
        self.assertEqual(response.location, '/admin')
        return response

    def csrf(self, path, client=None):
        client = client or self.client
        with client.application.app_context():
            response = client.get(path)
        self.assertEqual(response.status_code, 200, response.data[:500])
        match = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', response.data)
        self.assertIsNotNone(match, response.data[:1000])
        return match[1].decode()

    def passwordless(self):
        self.user().password = 'openid'; models.db.session.commit()

    def begin_reauthentication(self, operation='token', target=EMAIL, client=None, base=''):
        client = client or self.client
        path = base + '/sso/oidc/reauthenticate?' + urlencode({'operation': operation, 'target': target})
        csrf = self.csrf(path, client)
        response = client.post(path, data={'csrf_token': csrf})
        self.assertEqual(response.status_code, 302)
        args = parse_qs(urlsplit(response.location).query)
        self.idp.nonce = args['nonce'][0]
        return args

    def reauthenticate(self, operation='token', target=EMAIL, client=None, base=''):
        args = self.begin_reauthentication(operation, target, client, base)
        self.assertEqual(args['prompt'], ['login']); self.assertEqual(args['max_age'], ['0'])
        return self.callback(args, client, base)

    def token_requests(self):
        return [parse_qs(kwargs['data']) for path, kwargs in self.idp.calls if path == '/token']

    def test_pkce_fake_idp_rfc7636_vector(self):
        authorization = {'code_challenge_method': ['S256'],
                         'code_challenge': ['E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM']}
        token = {'code_verifier': ['dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk']}
        self.assertTrue(self.idp._matches_s256(authorization, token))
        self.assertFalse(self.idp._matches_s256(authorization, {'code_verifier': ['a' * 43]}))

    def test_pkce_disabled_with_discovery_keeps_legacy_login_and_reauthentication(self):
        self.idp.browser_pkce = False
        for base in ('', '/apps/mailu'):
            with self.subTest(base=base):
                app = self.app
                if base:
                    with patch.dict(os.environ, WEB_BASE_PATH=base):
                        app = create_app_from_config(self.config)
                self.assertIs(app.config['OIDC_PKCE_ENABLED'], False)
                client = app.test_client()
                self.assertEqual(self.callback(self.begin(client, base), client, base).location, base + '/admin')
                self.assertEqual(self.reauthenticate(client=client, base=base).location,
                                 base + '/admin/token/create')
                with client.session_transaction(base + '/') as session:
                    self.assertIn('oidc_proof', session)
        self.assertEqual(len(self.token_requests()), 4)
        self.assertTrue(all('code_verifier' not in form for form in self.token_requests()))

    def test_pkce_required_login_and_fresh_reauthentication_on_root_and_subpath(self):
        self.idp.browser_pkce = True
        verifiers = []
        for base in ('', '/apps/mailu'):
            with self.subTest(base=base):
                if base:
                    self.config.overrides['OIDC_PKCE_ENABLED'] = True
                    with patch.dict(os.environ, WEB_BASE_PATH=base):
                        app = create_app_from_config(self.config)
                else:
                    app = self.app
                    app.config['OIDC_PKCE_ENABLED'] = True
                client = app.test_client()
                before = len(self.token_requests())
                with self.assertLogs(level='DEBUG') as logs:
                    start = client.get(base + '/sso/oidc/start')
                    auth = parse_qs(urlsplit(start.location).query)
                    self.assertEqual(auth['code_challenge_method'], ['S256'])
                    self.assertNotIn('code_verifier', auth)
                    with client.session_transaction(base + '/') as session:
                        tx = pickle.loads(app.session_store.get(session['oidc_transaction']))
                        self.assertNotIn(tx['code_verifier'], repr(dict(session)))
                    self.assertNotIn(tx['code_verifier'], str(start.headers))
                    self.assertEqual(self.callback(auth, client, base).location, base + '/admin')
                    self.assertEqual(self.reauthenticate(client=client, base=base).location,
                                     base + '/admin/token/create')
                with client.session_transaction(base + '/') as session:
                    self.assertIn('oidc_proof', session)
                exchanges = self.token_requests()[before:]
                self.assertEqual(len(exchanges), 2)
                self.assertEqual(sum('<do_access_token> URL:' in line for line in logs.output), 2)
                for form in exchanges:
                    self.assertEqual(form['redirect_uri'], ['https://mail.example.org' + base + '/sso/login/oidc'])
                    verifier, = form['code_verifier']
                    self.assertNotIn(verifier, '\n'.join(logs.output))
                    self.assertRegex(verifier, r'^[A-Za-z0-9._~-]{43,128}$')
                    verifiers.append(verifier)
        self.assertEqual(len(set(verifiers)), 4)

    def test_pkce_callback_rejects_wrong_state_session_nonce_and_replay(self):
        self.app.config['OIDC_PKCE_ENABLED'] = True
        self.idp.browser_pkce = True
        args = self.begin()
        code = self.idp.authorize(args)
        self.assertEqual(self.callback(args, code=code, state='wrong').location, '/sso/login')
        self.assertEqual(self.callback(args, self.app.test_client(), code=code).location, '/sso/login')
        self.assertEqual(self.token_requests(), [])
        self.idp.claims['nonce'] = 'wrong'
        self.assertEqual(self.callback(args, code=code).location, '/sso/login')
        self.assertEqual(self.callback(args, code=code).location, '/sso/login')
        self.assertEqual(len(self.token_requests()), 1)
        self.idp.claims.clear()
        self.login()

    def test_pkce_callback_rejects_missing_expired_or_changed_settings_before_exchange(self):
        self.idp.browser_pkce = True
        for started_enabled, finished_enabled, problem in (
                (True, True, 'missing'), (True, True, 'expired'), (True, False, None), (False, True, None)):
            with self.subTest(started=started_enabled, finished=finished_enabled, problem=problem):
                self.app.config['OIDC_PKCE_ENABLED'] = started_enabled
                args = self.begin()
                with self.client.session_transaction() as session:
                    key = session['oidc_transaction']
                tx = pickle.loads(self.app.session_store.get(key))
                if problem == 'missing':
                    tx.pop('code_verifier')
                elif problem == 'expired':
                    tx['until'] = 0
                self.app.session_store.put(key, pickle.dumps(tx), oidc.TRANSACTION_TTL)
                self.app.config['OIDC_PKCE_ENABLED'] = finished_enabled
                self.assertEqual(self.callback(args).location, '/sso/login')
                self.assertEqual(self.token_requests(), [])
                expected_error = ('Authentication verification has expired' if problem == 'expired' else
                                  'OIDC PKCE settings changed or verification is missing; start again')
                with self.client.session_transaction() as session:
                    self.assertEqual(session['_flashes'][-1], ('error', expected_error))

    def test_pkce_wrong_verifier_is_rejected_without_retry(self):
        self.app.config['OIDC_PKCE_ENABLED'] = True
        self.idp.browser_pkce = True
        args = self.begin()
        code = self.idp.authorize({**args, 'code_challenge': ['A' * 43]})
        send = self.idp.request

        def reflect_verifier(method, url, **kwargs):
            response = send(method, url, **kwargs)
            if urlsplit(url).path == '/token':
                self.assertEqual(response.status_code, 400)
                verifier, = parse_qs(kwargs['data'])['code_verifier']
                response._content = json.dumps({'error': 'invalid_grant', 'error_description': verifier}).encode()
            return response

        with patch.object(self.idp, 'request', reflect_verifier), self.assertLogs(level='DEBUG') as logs:
            self.assertEqual(self.callback(args, code=code).location, '/sso/login')
        self.assertEqual(len(self.token_requests()), 1)
        verifier, = self.token_requests()[0]['code_verifier']
        self.assertNotIn(verifier, '\n'.join(logs.output))
        self.assertEqual(self.callback(args, code=code).location, '/sso/login')
        self.assertEqual(len(self.token_requests()), 1)

    def test_pkce_valid_verifier_does_not_bypass_reauthentication_freshness_or_actor(self):
        self.app.config['OIDC_PKCE_ENABLED'] = True
        self.idp.browser_pkce = True
        self.login()
        for claims, omit, email in (({'auth_time': 0}, set(), EMAIL), ({}, {'auth_time'}, EMAIL),
                                    ({}, set(), 'someone-else@example.org')):
            with self.subTest(claims=claims, omit=omit, email=email):
                self.idp.claims, self.idp.omit, self.idp.email = claims, omit, email
                self.assertEqual(self.reauthenticate().location, '/sso/login')
                with self.client.session_transaction() as session:
                    self.assertNotIn('oidc_proof', session)

    def test_pkce_boolean_environment(self):
        for value, expected in (('false', False), ('NO', False), ('TRUE', True), ('yes', True)):
            with self.subTest(value=value), patch.dict(os.environ, OIDC_PKCE_ENABLED=value):
                application = flask.Flask(__name__)
                configuration.ConfigManager().init_app(application)
                self.assertIs(application.config['OIDC_PKCE_ENABLED'], expected)
        for value in ('0', '1', 'off', ''):
            with self.subTest(value=value), patch.dict(os.environ, OIDC_PKCE_ENABLED=value):
                with self.assertRaisesRegex(ValueError, 'OIDC_PKCE_ENABLED must be true or false'):
                    configuration.ConfigManager().init_app(flask.Flask(__name__))

    def test_extra_scopes_configuration_validates_environment_and_file(self):
        scope_file = Path(self.directory.name) / 'extra-scopes'
        for from_file in (False, True):
            for value, expected in (
                    ('', []), (' \t\r\n', []), ('YES', ['YES']),
                    ('groups\tGROUPS\r\nopenid', ['groups', 'GROUPS', 'openid']),
                    ('offline_access\u00a0', None), ('a\x1fb', None), ('quo"te', None),
                    ('back\\slash', None)):
                with self.subTest(from_file=from_file, value=value):
                    scope_file.write_text(value)
                    env = ({'OIDC_EXTRA_SCOPES_FILE': str(scope_file), 'OIDC_EXTRA_SCOPES': 'ignored'}
                           if from_file else {'OIDC_EXTRA_SCOPES': value})
                    application = flask.Flask(__name__)
                    with patch.dict(os.environ, env):
                        if expected is None:
                            with self.assertRaisesRegex(ValueError, 'OIDC_EXTRA_SCOPES'):
                                configuration.ConfigManager().init_app(application)
                        else:
                            configuration.ConfigManager().init_app(application)
                            self.assertEqual(application.config['OIDC_EXTRA_SCOPES'], expected)

    def test_browser_extra_scopes_and_prompts_preserve_password_grant(self):
        for pkce in (False, True):
            self.app.config['OIDC_PKCE_ENABLED'] = pkce
            self.idp.browser_pkce = pkce
            for extras, scope, consent in (
                    ([], 'openid email profile', False),
                    (['groups', 'profile', 'groups', 'YES', 'Offline_Access'],
                     'openid email profile groups YES Offline_Access', False),
                    (['offline_access', 'email', 'groups', 'offline_access'],
                     'openid email profile offline_access groups', True)):
                with self.subTest(pkce=pkce, extras=extras):
                    self.app.config['OIDC_EXTRA_SCOPES'] = extras
                    client = self.app.test_client()
                    login = self.begin(client)
                    self.assertEqual(login['scope'], [scope])
                    self.assertEqual(login.get('prompt'), ['consent'] if consent else None)
                    self.assertNotIn('max_age', login)
                    self.assertEqual('code_challenge' in login, pkce)
                    self.assertEqual(self.callback(login, client).location, '/admin')
                    fresh = self.begin_reauthentication(client=client)
                    self.assertEqual(fresh['scope'], [scope])
                    self.assertEqual(fresh['prompt'], ['login consent' if consent else 'login'])
                    self.assertEqual(fresh['max_age'], ['0'])
                    self.assertEqual('code_challenge' in fresh, pkce)
                    self.assertEqual(self.callback(fresh, client).location, '/admin/token/create')
        with self.app.test_request_context():
            self.assertTrue(self.user().check_password('idp-password'))
        self.assertEqual(self.token_requests()[-1]['scope'], ['openid email profile'])

    def test_library_version_and_pins(self):
        self.assertEqual(importlib.metadata.version('oic'), '1.7.0')
        for path in ['/tests/dependencies/requirements-prod.txt', '/tests/dependencies/requirements-dev.txt', '/tests/oidc/requirements.txt']:
            self.assertIn('oic==1.7.0', Path(path).read_text().splitlines())

    def test_oidc_login_uses_configured_webmail_or_admin_fallback(self):
        self.config.overrides.update(WEB_ADMIN='/settings', WEB_WEBMAIL='/inbox')
        for base in ('', '/apps/mailu'):
            with patch.dict(os.environ, WEB_BASE_PATH=base):
                app = create_app_from_config(self.config)
            admin_page = '/settings/client'
            for webmail, query, destination in (
                    ('roundcube', {}, base + '/inbox'),
                    ('snappymail', {'url': ''}, base + '/inbox'),
                    ('roundcube', {'url': base + admin_page}, 'http://localhost' + base + admin_page),
                    ('roundcube', {'url': 'https://external.example/'}, base + '/inbox'),
                    ('none', {}, base + '/settings'),
                    ('NONE', {}, base + '/settings')):
                with self.subTest(base=base, webmail=webmail, query=query):
                    app.config['WEBMAIL'] = webmail
                    client = app.test_client()
                    response = self.callback(self.begin(client, base, **query), client, base)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, destination)

    def test_oidc_login_expires_webmail_cookies_only_on_normal_success(self):
        for base in ('', '/apps/mailu'):
            with self.subTest(base=base):
                with patch.dict(os.environ, WEB_BASE_PATH=base):
                    app = create_app_from_config(self.config)
                client = app.test_client()
                for name in WEBMAIL_COOKIES:
                    client.set_cookie(name, 'old-webmail-session')

                response = self.callback(self.begin(client, base), client, base)
                self.assertEqual(response.location, base + '/admin')
                for name in WEBMAIL_COOKIES:
                    self.assertIsNone(client.get_cookie(name), name)
                    client.set_cookie(name, 'current-webmail-session')

                fresh = self.reauthenticate(client=client, base=base)
                self.assertEqual(fresh.location, base + '/admin/token/create')
                failed = self.callback(self.begin(client, base), client, base, state='wrong')
                self.assertEqual(failed.location, base + '/sso/login')
                for name in WEBMAIL_COOKIES:
                    self.assertEqual(client.get_cookie(name).value, 'current-webmail-session')

    def test_subpath_routes_local_and_oidc_login(self):
        self.config.overrides.update(WEB_ADMIN='/settings', WEB_WEBMAIL='/inbox',
                                     WEB_API='/rest', API_TOKEN='subpath-test-token')
        with patch.dict(os.environ, WEB_BASE_PATH='/apps/mailu'):
            app = create_app_from_config(self.config)
        base = '/apps/mailu'
        client = app.test_client()
        public = 'https://mail.example.org'
        login = base + '/sso/login'
        destination = public + base + '/settings/client'
        return_query = urlencode({'url': destination})
        page = client.get(login + '?' + return_query, base_url=public)
        self.assertEqual(page.status_code, 200)
        favicon_link = f'<link rel="icon" href="{base}/favicon.ico">'.encode()
        self.assertIn(favicon_link, page.data)
        client_setup = client.get(destination)
        self.assertEqual(client_setup.status_code, 200)
        self.assertIn(favicon_link, client_setup.data)
        self.assertIn(f'data-static="{base}/static/"'.encode(), page.data)
        self.assertIn(f'{base}/static/mailu.png'.encode(), page.data)
        self.assertEqual(client.get(base + '/static/mailu.png').status_code, 200)
        self.assertEqual(client.get('/static/mailu.png').status_code, 404)
        self.assertEqual(client.get('/sso/login').status_code, 404)
        self.assertEqual(client.get(base + '/rest/v1/swagger.json').status_code, 200)
        discovery = client.get('/internal/autoconfig/mozilla')
        self.assertIn(f'{base}/settings/client'.encode(), discovery.data)

        local = client.post(login + '?' + return_query, base_url=public,
                            data={'email': EMAIL, 'pw': 'local-password', 'submitAdmin': 'Sign in'})
        self.assertEqual(local.location, destination)
        session_name = app.config['SESSION_COOKIE_NAME']
        session = client.get_cookie(session_name, domain='mail.example.org', path=base)
        self.assertIsNotNone(session)
        # nginx's auth subrequest forwards the cookie on the original Webmail request.
        auth = app.test_client(use_cookies=False)
        self.assertEqual(auth.get('/internal/auth/user', base_url=public,
                                  headers={'Cookie': f'{session_name}={session.value}'}).status_code, 200)
        logout = client.get(base + '/sso/logout', base_url=public)
        self.assertEqual(logout.location, login)
        self.assertIsNone(client.get_cookie(session_name, domain='mail.example.org', path=base))

        start = client.get(base + '/sso/oidc/start?' + return_query, base_url=public)
        args = parse_qs(urlsplit(start.location).query)
        self.idp.nonce = args['nonce'][0]
        callback_path = base + '/sso/login/oidc'
        self.assertEqual(args['redirect_uri'], [public + callback_path])
        callback = client.get(callback_path, base_url=public,
                              query_string={'code': 'valid-code', 'state': args['state'][0]})
        self.assertEqual(callback.location, destination)
        token = next(kwargs for path, kwargs in self.idp.calls if path == '/token')
        self.assertEqual(parse_qs(token['data'])['redirect_uri'], [public + callback_path])

    def test_local_first_and_session_cannot_authenticate_password(self):
        self.login(); self.idp.calls.clear()
        with self.app.test_request_context():
            flask.session['oidc_token'] = {'access_token': 'not-a-password'}
            self.assertTrue(self.user().check_password('local-password'))
            self.assertFalse(self.idp.calls)
            self.assertFalse(self.user().check_password('wrong'))
            self.assertTrue(self.user().check_password('idp-password'))
            self.assertNotIn('auth_origin', flask.session)
        self.assertTrue(any(path == '/token' for path, _ in self.idp.calls))

    def test_oidc_disabled_local_and_passwordless_idp(self):
        self.app.config['OIDC_ENABLED'] = False
        with self.app.test_request_context():
            self.assertTrue(self.user().check_password('local-password'))
            self.assertFalse(self.user().check_password('idp-password'))
        self.app.config['OIDC_ENABLED'] = True; self.passwordless()
        with self.app.test_request_context():
            self.assertTrue(self.user().check_password('idp-password'))
            self.assertNotIn('oidc_token', flask.session)

    def test_callback_and_introspection_real_library(self):
        self.idp.email = 'ALICE@EXAMPLE.ORG'
        self.login()
        self.assertEqual(self.user().displayed_name, 'Alice')
        response = self.client.get('/internal/auth/user')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['X-User'], EMAIL)
        self.assertTrue(response.headers['X-User-Token'].startswith('token-'))
        self.assertTrue(any(p == '/introspect' for p, _ in self.idp.calls))

    def test_callback_replay_cross_session_cancel_and_missing_state(self):
        args = self.begin()
        other = self.app.test_client()
        self.assertEqual(self.callback(args, other).location, '/sso/login')
        self.assertEqual(self.callback(args).location, '/admin')
        self.assertEqual(self.callback(args).location, '/sso/login')
        self.assertEqual(self.client.get('/sso/login/oidc').location, '/sso/login')
        args = self.begin()
        self.assertEqual(self.callback(args, error='access_denied').location, '/sso/login')

    def test_protocol_nonce_issuer_audience_expiry_and_missing_claims(self):
        for claims, omit in [({'nonce':'wrong'},set()), ({'iss':'https://wrong.test'},set()),
                             ({'aud':['other-client']},set()), ({'exp':int(time.time())-60},set()), ({}, {'sub'}), ({}, {'nonce'})]:
            with self.subTest(claims=claims, omit=omit):
                self.idp.claims, self.idp.omit = claims, omit
                response = self.callback(self.begin())
                self.assertEqual(response.location, '/sso/login')
                with self.client.session_transaction() as s: self.assertNotIn('_user_id', s)
        self.idp.claims = {}; self.idp.omit = set()
        args = self.begin(); self.idp.claims['sub'] = 'different'
        self.assertEqual(self.callback(args).location, '/sso/login')

    def test_worker_restart_does_not_lose_transaction(self):
        args = self.begin()
        self.app.extensions['mailu_oidc']['provider'] = None
        self.assertEqual(self.callback(args).location, '/admin')

    def test_disabled_and_deleted_session_next_request(self):
        self.login(); self.user().enabled = False; models.db.session.commit()
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 403)
        with self.client.session_transaction() as s: self.assertNotIn('_user_id', s)
        self.user().enabled = True; models.db.session.commit(); self.login()
        models.db.session.delete(self.user()); models.db.session.commit()
        self.assertEqual(self.client.get('/admin/').status_code, 403)

    def test_disabled_new_oidc_and_application_tokens(self):
        self.user().enabled = False; models.db.session.commit()
        self.assertEqual(self.callback(self.begin()).location, '/sso/login')
        with self.app.test_request_context():
            self.assertFalse(nginx.check_credentials(self.user(), 'local-password', '127.0.0.1', 'smtp'))

    def test_introspection_cache_revocation_zero_ttl(self):
        self.login(); self.assertEqual(self.client.get('/internal/auth/user').status_code, 200)
        self.idp.active = False
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 200)
        with self.client.session_transaction() as s: s['oidc_token'] = {**s['oidc_token'], 'checked_until': 0}
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 403)
        self.assertFalse(any('refresh_token' in kwargs.get('data', '') for p, kwargs in self.idp.calls if p == '/token'))
        self.idp.active = True; self.app.config['OIDC_INTROSPECTION_CACHE_TTL'] = 0
        self.login(); self.client.get('/admin/')
        self.idp.active = False
        self.assertEqual(self.client.get('/admin/').status_code, 403)

    def test_outage_retains_session_and_local_login_recovers(self):
        self.login(); self.idp.outage.add('/introspect')
        self.assertEqual(self.client.get('/admin/').status_code, 503)
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 403)
        with self.client.session_transaction() as s: self.assertIn('oidc_token', s)
        self.assertEqual(self.client.get('/sso/login').status_code, 200)
        response = self.client.post('/sso/login', data={'email':EMAIL,'pw':'local-password','submitAdmin':'Sign in'})
        self.assertEqual(response.location, '/admin')
        with self.client.session_transaction() as s:
            self.assertEqual(s['auth_origin'],'local'); self.assertNotIn('oidc_token',s)
        self.assertEqual(self.client.get('/admin/').status_code, 302)

    def test_discovery_recovery_and_missing_introspection(self):
        self.idp.outage.add('/.well-known/openid-configuration')
        self.assertEqual(self.client.get('/sso/oidc/start').location, '/sso/login')
        self.assertTrue(self.app.config['OIDC_ENABLED'])
        count = len(self.idp.calls)
        self.client.get('/sso/oidc/start'); self.assertEqual(len(self.idp.calls), count)
        self.idp.outage.clear(); self.app.extensions['mailu_oidc']['retry_at'] = 0
        self.login()
        self.app.extensions['mailu_oidc']['provider'] = None; self.idp.introspection = False
        self.assertEqual(self.client.get('/sso/oidc/start').location, '/sso/login')

    def test_refresh_rotation_nonrotation_rejection_and_outage(self):
        for rotate in (False, True):
            self.idp.rotate = False; self.login(); self.idp.rotate = rotate
            with self.client.session_transaction() as s: s['oidc_token'] = {**s['oidc_token'], 'expires_at':0}
            self.assertEqual(self.client.get('/internal/auth/user').status_code, 200)
            with self.client.session_transaction() as s:
                self.assertEqual(s['oidc_token']['refresh_token'], 'refresh-2' if rotate else 'refresh-1')
        with self.client.session_transaction() as s: s['oidc_token'] = {**s['oidc_token'], 'expires_at':0}
        self.idp.outage.add('/token')
        self.assertEqual(self.client.get('/admin/').status_code, 503)
        with self.client.session_transaction() as s: self.assertIn('oidc_token',s)
        self.idp.outage.clear(); self.idp.reject_refresh = True
        self.assertEqual(self.client.get('/admin/').status_code, 403)

    def test_provision_existing_domain_limits_privileges_no_password(self):
        self.app.config['OIDC_AUTH_CREATE'] = True
        self.idp.email = 'new@example.org'; self.assertEqual(self.callback(self.begin()).location, '/admin')
        user = models.User.get(self.idp.email)
        self.assertFalse(user.global_admin); self.assertFalse(user.has_local_password)
        self.assertEqual(user.quota_bytes, 500000)
        self.client.get('/sso/logout')
        domain = models.Domain.query.get('example.org'); domain.max_users = 2; models.db.session.commit()
        self.idp.email = 'third@example.org'; self.assertEqual(self.callback(self.begin()).location, '/sso/login')
        self.assertIsNone(models.User.get(self.idp.email))
        self.idp.email = EMAIL; self.login()  # existing users work at capacity

    def test_provision_default_off_unknown_domain_no_mail_provision(self):
        self.idp.email = 'new@example.org'
        self.assertEqual(self.callback(self.begin()).location, '/sso/login')
        self.assertIsNone(models.User.get(self.idp.email))
        self.app.config['OIDC_AUTH_CREATE'] = True; self.idp.email = 'new@unknown.test'
        self.assertEqual(self.callback(self.begin()).location, '/sso/login')
        self.assertIsNone(models.Domain.query.get('unknown.test'))

    def test_oidc_provision_keeps_the_upstream_address_reservations(self):
        domain = self.user().domain
        models.db.session.add(models.Alias(domain=domain, localpart='existing-alias', destination=[EMAIL]))
        models.db.session.add(models.User(domain=domain, localpart='collision-name', password='openid'))
        models.db.session.commit()
        self.app.config['OIDC_AUTH_CREATE'] = True
        with patch.dict(os.environ, RECIPIENT_DELIMITER='+'):
            for email in ('existing-alias@example.org', 'alice+tag@example.org', 'collision+name@example.org'):
                with self.subTest(email=email):
                    self.idp.email = email
                    self.assertEqual(self.callback(self.begin()).location, '/sso/login')
                    self.assertIsNone(models.User.get(email))
                    with self.client.session_transaction() as session:
                        self.assertNotIn('_user_id', session)

    def test_microsoft_autodiscover_parses_valid_xml_and_refuses_dtds(self):
        path = '/internal/autoconfig/microsoft'
        payload = (f'<Autodiscover><Request><EMailAddress>{EMAIL}</EMailAddress>'
                   '<AcceptableResponseSchema>http://schemas.microsoft.com/exchange/autodiscover/'
                   'outlook/responseschema/2006a</AcceptableResponseSchema></Request></Autodiscover>')
        response = self.client.post(path, data=payload, content_type='application/xml')
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'<LoginName>{EMAIL}</LoginName>'.encode(), response.data)
        for invalid in ('<!DOCTYPE Autodiscover>' + payload, '<Autodiscover>'):
            with self.subTest(invalid=invalid):
                response = self.client.post(path, data=invalid, content_type='application/xml')
                self.assertEqual(response.status_code, 400)

    def test_token_post_requires_local_password_or_fresh_one_use_proof(self):
        self.login(); csrf = self.csrf('/admin/token/create')
        data = {'csrf_token':csrf, 'raw_password':'a'*32, 'comment':'test'}
        self.client.post('/admin/token/create', data=data)
        self.assertEqual(len(self.user().tokens), 0)
        data['current_pw']='local-password'; self.client.post('/admin/token/create', data=data)
        self.assertEqual(len(self.user().tokens), 1)
        self.passwordless(); self.reauthenticate()
        csrf = self.csrf('/admin/token/create'); data.update(csrf_token=csrf, current_pw='', raw_password='b'*32)
        self.client.post('/admin/token/create', data=data); self.assertEqual(len(self.user().tokens),2)
        data['raw_password']='c'*32; self.client.post('/admin/token/create', data=data)
        self.assertEqual(len(self.user().tokens),2)

    def test_proof_wrong_operation_stale_account_and_csrf(self):
        self.login(); self.passwordless(); self.reauthenticate()
        csrf = self.csrf('/admin/user/password')
        self.client.post('/admin/user/password', data={'csrf_token':csrf, 'pw':'new-local-password', 'pw2':'new-local-password'})
        self.assertFalse(self.user().has_local_password)
        self.client.post('/admin/token/create', data={'raw_password':'a'*32})
        self.assertEqual(len(self.user().tokens),0)
        with self.client.session_transaction() as s:
            key=s['oidc_proof']; value=pickle.loads(self.app.session_store.get(key));value['until']=0
            self.app.session_store.put(key,pickle.dumps(value),120)
        csrf=self.csrf('/admin/token/create')
        self.client.post('/admin/token/create',data={'csrf_token':csrf,'raw_password':'a'*32})
        self.assertEqual(len(self.user().tokens),0)

    def test_initial_password_fresh_oidc_and_later_local_password(self):
        self.login(); self.passwordless(); self.reauthenticate('password')
        csrf=self.csrf('/admin/user/password')
        self.client.post('/admin/user/password',data={'csrf_token':csrf,'pw':'new-local-password','pw2':'new-local-password'})
        self.assertTrue(self.user().check_password_internal('new-local-password'))
        csrf=self.csrf('/admin/user/password')
        self.client.post('/admin/user/password',data={'csrf_token':csrf,'current_pw':'new-local-password','pw':'another-password','pw2':'another-password'})
        self.assertTrue(self.user().check_password_internal('another-password'))

    def test_stale_auth_time_and_wrong_actor_reauthentication(self):
        self.login()
        for claims in ({'auth_time':int(time.time())-600}, {'sub':'wrong-subject'}):
            self.idp.claims=claims
            self.assertEqual(self.reauthenticate().location,'/sso/login')
            with self.client.session_transaction() as s:self.assertNotIn('oidc_proof',s)

    def test_smtp_tokens_protocol_policies_and_session_independence(self):
        self.login(); self.passwordless()
        with self.app.test_request_context():
            flask.session['oidc_token']={'arbitrary':'browser-only'}
            self.assertFalse(nginx.check_credentials(self.user(),'wrong','127.0.0.1','smtp'))
            self.assertTrue(nginx.check_credentials(self.user(),'idp-password','127.0.0.1','smtp'))
            self.app.config['AUTH_REQUIRE_TOKENS']=True
            self.assertFalse(nginx.check_credentials(self.user(),'idp-password','127.0.0.1','smtp'))
            token=models.Token(user=self.user(),ip=['127.0.0.1/32']);token.set_password('a'*32)
            models.db.session.add(token);models.db.session.commit()
            self.assertTrue(nginx.check_credentials(self.user(),'a'*32,'127.0.0.1','smtp'))
            self.assertFalse(nginx.check_credentials(self.user(),'a'*32,'192.0.2.1','smtp'))
            self.user().enable_imap=False
            self.assertFalse(nginx.check_credentials(self.user(),'a'*32,'127.0.0.1','imap'))

    def test_logout_keeps_idp_and_application_tokens(self):
        self.login(); csrf=self.csrf('/admin/token/create')
        self.client.post('/admin/token/create',data={'csrf_token':csrf,'current_pw':'local-password','raw_password':'a'*32})
        self.idp.calls.clear(); response=self.client.get('/sso/logout')
        self.assertEqual(response.location,'/sso/login');self.assertFalse(self.idp.calls)
        self.assertEqual(len(self.user().tokens),1)
        with self.client.session_transaction() as s:self.assertNotIn('_user_id',s);self.assertNotIn('oidc_token',s)
        self.assertIn('roundcube_sessid=empty',str(response.headers))


    def test_bad_signature_missing_refresh_and_introspection_identity(self):
        self.idp.signing_key = RSAKey(key=RSA.generate(2048), use='sig', kid='wrong-key')
        self.assertEqual(self.callback(self.begin()).location, '/sso/login')
        self.idp.signing_key = self.idp.key; self.idp.missing_refresh = True; self.login()
        with self.client.session_transaction() as s: s['oidc_token'] = {**s['oidc_token'], 'expires_at':0}
        self.assertEqual(self.client.get('/admin/').status_code,403)
        self.idp.missing_refresh = False; self.login(); self.idp.introspection_claims={'sub':'wrong-sub'}
        self.assertEqual(self.client.get('/admin/').status_code,403)

    def test_second_application_worker_callback_and_refresh(self):
        args=self.begin()
        other_app=create_app_from_config(self.config)
        other_app.session_store=self.app.session_store
        other=other_app.test_client()
        cookie=self.client.get_cookie(self.app.config['SESSION_COOKIE_NAME'])
        other.set_cookie(cookie.key,cookie.value)
        self.assertEqual(self.callback(args,other).location,'/admin')
        with other.session_transaction() as s:s['oidc_token']={**s['oidc_token'],'expires_at':0}
        self.assertEqual(other.get('/internal/auth/user').status_code,200)

    def test_forced_password_post_cannot_bypass_fresh_verification(self):
        self.app.config['WEBMAIL'] = 'roundcube'
        self.user().change_pw_next_login=True;models.db.session.commit()
        for name in WEBMAIL_COOKIES:
            self.client.set_cookie(name, 'old-webmail-session')
        response=self.callback(self.begin());self.assertEqual(response.location,'/sso/pw_change')
        for name in WEBMAIL_COOKIES:
            self.assertIsNone(self.client.get_cookie(name), name)
        self.passwordless();csrf=self.csrf('/sso/pw_change')
        data={'csrf_token':csrf,'pw':'initial-password','pw2':'initial-password'}
        self.client.post('/sso/pw_change',data=data);self.assertFalse(self.user().has_local_password)
        self.reauthenticate('forced_password');data['csrf_token']=self.csrf('/sso/pw_change')
        self.assertEqual(self.client.post('/sso/pw_change',data=data).location,'/webmail')
        self.assertTrue(self.user().check_password_internal('initial-password'))
        self.assertFalse(self.user().change_pw_next_login)

    def test_delegated_token_verifies_actor_and_admin_password_rights(self):
        actor=self.user();actor.global_admin=True
        target=models.User(domain=actor.domain,localpart='bob',password='openid')
        target.set_password('target-password');models.db.session.add(target);models.db.session.commit()
        self.login();path='/admin/token/create/bob@example.org';csrf=self.csrf(path)
        data={'csrf_token':csrf,'raw_password':'a'*32,'current_pw':'target-password'}
        self.client.post(path,data=data);self.assertEqual(len(target.tokens),0)
        data['current_pw']='local-password';self.client.post(path,data=data);self.assertEqual(len(target.tokens),1)
        path='/admin/user/password/bob@example.org';csrf=self.csrf(path)
        self.client.post(path,data={'csrf_token':csrf,'pw':'admin-new-password','pw2':'admin-new-password'})
        self.assertTrue(target.check_password_internal('admin-new-password'))

    def test_new_reauthentication_invalidates_old_proof_and_csrf_start(self):
        self.login();self.reauthenticate()
        path='/sso/oidc/reauthenticate?operation=password'
        self.assertEqual(self.client.post(path).status_code,200)
        with self.client.session_transaction() as s:self.assertIn('oidc_proof',s)
        csrf=self.csrf(path);self.client.post(path,data={'csrf_token':csrf})
        with self.client.session_transaction() as s:self.assertNotIn('oidc_proof',s)

    def test_rotated_refresh_survives_following_introspection_outage(self):
        self.login();self.idp.rotate=True;self.idp.outage.add('/introspect')
        with self.client.session_transaction() as s:s['oidc_token']={**s['oidc_token'],'expires_at':0}
        request = self.idp.request

        def check_persisted_rotation(method, url, **kwargs):
            if urlsplit(url).path == '/introspect':
                persisted = pickle.loads(self.app.session_store.get(flask.session.sid))
                self.assertEqual(persisted['oidc_token']['refresh_token'], 'refresh-2')
            return request(method, url, **kwargs)

        with patch.object(self.idp, 'request', check_persisted_rotation):
            self.assertEqual(self.client.get('/admin/').status_code,503)
        with self.client.session_transaction() as s:self.assertEqual(s['oidc_token']['refresh_token'],'refresh-2')
        self.idp.outage.clear();self.assertEqual(self.client.get('/admin/').status_code,302)

    def test_documentation_parses(self):
        from docutils.core import publish_doctree
        warnings=io.StringIO()
        publish_doctree(Path('/tests/oidc.rst').read_text(),settings_overrides={'halt_level':2,'warning_stream':warnings})
        self.assertEqual(warnings.getvalue(),'')


    def test_management_api_keeps_token_boundary(self):
        self.login()
        management=create_app_from_config(TestConfig(self.config.uri,API_TOKEN='unit-management-token'))
        management.session_store=self.app.session_store
        client=management.test_client();cookie=self.client.get_cookie(self.app.config['SESSION_COOKIE_NAME'])
        client.set_cookie(cookie.key,cookie.value)
        self.assertEqual(client.get('/api/v1/user').status_code,401)
        self.assertEqual(client.get('/api/v1/user',headers={'Authorization':'Bearer wrong-token'}).status_code,403)
        self.assertEqual(client.get('/api/v1/user',headers={'Authorization':'Bearer unit-management-token'}).status_code,200)

    def test_account_disable_revokes_local_and_oidc_sessions(self):
        manager = models.User(domain=self.user().domain, localpart='manager', global_admin=True)
        manager.set_password('manager-password')
        models.db.session.add(manager)
        models.db.session.commit()
        cookie_name = self.app.config['SESSION_COOKIE_NAME']

        for channel in ('admin', 'api', 'cli', 'admin-self'):
            with self.subTest(channel=channel):
                if channel == 'admin-self':
                    self.user().global_admin = True
                    models.db.session.commit()
                self.client = self.app.test_client()
                self.login()
                local = self.app.test_client()
                with local.session_transaction() as session:
                    session['login_context'] = True
                anonymous_key = local.get_cookie(cookie_name).value.encode()
                response = local.post('/sso/login', data={
                    'email': EMAIL, 'pw': 'local-password', 'submitAdmin': 'Sign in',
                })
                self.assertEqual(response.status_code, 302)
                keys = [client.get_cookie(cookie_name).value.encode() for client in (local, self.client)]
                user_prefix = self.app.session_config.gen_uid(EMAIL)
                self.assertTrue(all(key.startswith(user_prefix) for key in keys))
                self.assertNotIn(anonymous_key, self.app.session_store.list())
                for client in (local, self.client):
                    with self.app.app_context():
                        self.assertEqual(client.get('/internal/auth/user').status_code, 200)

                if channel == 'api':
                    api = create_app_from_config(TestConfig(self.config.uri, API_TOKEN='unit-management-token'))
                    api.session_store = self.app.session_store
                    response = api.test_client().patch('/api/v1/user/' + EMAIL, json={'enabled': False},
                                                       headers={'Authorization': 'Bearer unit-management-token'})
                    self.assertEqual(response.status_code, 200, response.data)
                elif channel in ('admin', 'admin-self'):
                    if channel == 'admin-self':
                        admin = local
                    else:
                        admin = self.app.test_client()
                        response = admin.post('/sso/login', data={
                            'email': manager.email, 'pw': 'manager-password', 'submitAdmin': 'Sign in',
                        })
                        self.assertEqual(response.status_code, 302)
                    path = '/admin/user/edit/' + EMAIL
                    with self.app.app_context():
                        page = admin.get(path)
                        self.assertEqual(page.status_code, 200)
                        csrf = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', page.data)[1].decode()
                    with self.app.app_context():
                        response = admin.post(path, data={'csrf_token': csrf, 'quota_bytes': '0'})
                    self.assertEqual(response.status_code, 302)
                else:
                    cli = self.app.test_cli_runner().invoke(args=['mailu', 'user-delete', EMAIL])
                    self.assertEqual(cli.exit_code, 0, (cli.output, cli.exception))

                models.db.session.expire_all()
                self.assertFalse(self.user().enabled)
                self.assertFalse(set(keys) & set(self.app.session_store.list()))
                if channel == 'admin-self':
                    self.assertEqual(response.location, '/sso/login')
                    self.assertIsNone(local.get_cookie(cookie_name))
                self.user().enabled = True
                models.db.session.commit()
                for client in (local, self.client):
                    with self.app.app_context():
                        self.assertEqual(client.get('/internal/auth/user').status_code, 403)

    def test_legacy_authenticated_session_requires_sign_in(self):
        config = self.app.session_config
        legacy = config.gen_uid('') + config.gen_sid() + config.gen_created()
        self.app.session_store.put(legacy, pickle.dumps({'_user_id': EMAIL, 'auth_origin': 'local'}))
        self.client.set_cookie(self.app.config['SESSION_COOKIE_NAME'], legacy.decode())
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 403)
        self.assertNotIn(legacy, self.app.session_store.list())

    def test_reauthentication_preserves_or_replaces_tokens_for_same_subject(self):
        for previous_refresh, returned_refresh in ((True, False), (True, True), (False, False)):
            with self.subTest(previous_refresh=previous_refresh, returned_refresh=returned_refresh):
                self.client = self.app.test_client()
                self.idp.missing_refresh = not previous_refresh
                self.idp.rotate = False
                self.login()
                with self.client.session_transaction() as session:
                    session['oidc_token'] = {**session['oidc_token'], 'expires_at': 0}
                    before = session['oidc_token']
                self.idp.missing_refresh = not returned_refresh
                self.idp.rotate = returned_refresh
                self.assertEqual(self.reauthenticate().location, '/admin/token/create')
                with self.client.session_transaction() as session:
                    self.assertIn('oidc_proof', session)
                    after = session['oidc_token']
                if previous_refresh and not returned_refresh:
                    self.assertEqual(after, before)
                    self.assertEqual(self.client.get('/internal/auth/user').status_code, 200)
                else:
                    self.assertGreater(after['expires_at'], time.time())
                    self.assertEqual(after['refresh_token'], 'refresh-2' if returned_refresh else None)

    def test_reauthentication_rejects_missing_or_different_subject_in_oidc_session(self):
        for origin, stored_subject in (('code', None), ('code', 'different'), ('password', 'different')):
            with self.subTest(origin=origin, stored_subject=stored_subject):
                client = self.app.test_client()
                if origin == 'code':
                    self.assertEqual(self.callback(self.begin(client), client).location, '/admin')
                else:
                    self.assertEqual(client.post('/sso/login', data={
                        'email': EMAIL, 'pw': 'idp-password', 'submitAdmin': 'Sign in',
                    }).location, '/admin')
                with client.session_transaction() as session:
                    self.assertEqual(session['auth_origin'], 'oidc')
                    before = {**session['oidc_token'], 'sub': stored_subject}
                    session['oidc_token'] = before
                self.assertEqual(self.reauthenticate(client=client).location, '/sso/login')
                with client.session_transaction() as session:
                    self.assertNotIn('oidc_proof', session)
                    self.assertEqual(session['oidc_token'], before)

    def test_concurrent_expiry_and_reauthentication_use_latest_single_use_credentials(self):
        for operation in ('webmail', 'retain', 'replace'):
            with self.subTest(operation=operation):
                self.client = self.app.test_client()
                self.idp.single_use_refresh = True
                self.idp.missing_refresh = False
                self.login()
                fresh = self.begin_reauthentication() if operation != 'webmail' else None
                with self.client.session_transaction() as session:
                    session['oidc_token'] = {**session['oidc_token'], 'expires_at': 0}
                    original = session['oidc_token']['refresh_token']
                parallel = self.app.test_client()
                parallel.set_cookie(self.app.config['SESSION_COOKIE_NAME'],
                                    self.client.get_cookie(self.app.config['SESSION_COOKIE_NAME']).value)
                store = self.app.session_store
                acquire = store.lock_oidc_session
                provider = self.idp.request
                refreshing, waiting, proceed = Event(), Event(), Event()

                @contextmanager
                def observe_lock(key):
                    if refreshing.is_set():
                        waiting.set()
                    with acquire(key) as guard:
                        yield guard

                def delay_refresh(method, url, **kwargs):
                    form = parse_qs(kwargs.get('data', ''))
                    if form.get('grant_type') == ['refresh_token'] and not refreshing.is_set():
                        refreshing.set()
                        if not proceed.wait(4):
                            raise AssertionError('second browser request did not reach the session lock')
                    if operation == 'retain' and form.get('grant_type') == ['authorization_code']:
                        self.idp.missing_refresh = True
                    return provider(method, url, **kwargs)

                before = len(self.token_requests())
                with patch.object(store, 'lock_oidc_session', observe_lock), \
                        patch.object(self.idp, 'request', delay_refresh), ThreadPoolExecutor(2) as workers:
                    first = workers.submit(self.client.get, '/internal/auth/user')
                    try:
                        self.assertTrue(refreshing.wait(4))
                        if fresh is None:
                            second = workers.submit(parallel.get, '/internal/auth/user')
                        else:
                            second = workers.submit(self.callback, fresh, parallel)
                        self.assertTrue(waiting.wait(4))
                    finally:
                        proceed.set()
                    self.assertEqual(first.result(timeout=5).status_code, 200)
                    result = second.result(timeout=5)
                    self.assertEqual(result.status_code, 200 if fresh is None else 302)
                    if fresh is not None:
                        self.assertEqual(result.location, '/admin/token/create')
                refreshes = [form['refresh_token'][0] for form in self.token_requests()[before:]
                             if form.get('grant_type') == ['refresh_token']]
                self.assertEqual(refreshes, [original])
                with self.client.session_transaction() as session:
                    rotated = session['oidc_token']['refresh_token']
                    self.assertNotEqual(rotated, original)
                    self.assertEqual('oidc_proof' in session, fresh is not None)
                    session['oidc_token'] = {**session['oidc_token'], 'expires_at': 0}
                self.idp.missing_refresh = False
                self.assertEqual(self.client.get('/internal/auth/user').status_code, 200)
                self.assertEqual(self.token_requests()[-1]['refresh_token'], [rotated])

    def test_wait_timeout_does_not_clear_oidc_session_and_retry_uses_rotated_token(self):
        self.idp.single_use_refresh = True
        self.login()
        with self.client.session_transaction() as session:
            session['oidc_token'] = {**session['oidc_token'], 'expires_at': 0}
            old = session['oidc_token']['refresh_token']
        name = self.app.config['SESSION_COOKIE_NAME']
        cookie = self.client.get_cookie(name).value
        other = self.app.test_client()
        other.set_cookie(name, cookie)
        waiting, release = Event(), Event()
        request = self.idp.request

        def stalled_refresh(method, url, **kwargs):
            if parse_qs(kwargs.get('data', '')).get('refresh_token') == [old]:
                waiting.set()
                if not release.wait(4):
                    raise AssertionError('test did not release the provider')
            return request(method, url, **kwargs)

        with patch.object(utils, 'OIDC_SESSION_LOCK_WAIT', 0.05), \
                patch.object(self.idp, 'request', stalled_refresh), ThreadPoolExecutor(1) as workers:
            first = workers.submit(self.client.get, '/internal/auth/user')
            try:
                self.assertTrue(waiting.wait(4))
                result = other.get('/internal/auth/user')
                self.assertEqual(result.status_code, 503)
                self.assertNotIn('Set-Cookie', result.headers)
                self.assertEqual(other.get_cookie(name).value, cookie)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)
        self.assertEqual(other.get('/internal/auth/user').status_code, 200)
        with other.session_transaction() as session:
            self.assertNotEqual(session['oidc_token']['refresh_token'], old)

    def test_mixed_case_rate_limits_and_device_cookie_share_buckets(self):
        limiter = utils.limiter
        ip = '198.51.100.2'
        self.app.config['AUTH_RATELIMIT_USER'] = '1/hour'
        with patch.object(limiter, 'is_subject_to_rate_limits', return_value=True):
            limiter.rate_limit_user(EMAIL.upper(), ip, 'test-device', EMAIL, 'wrong-password')
            self.assertTrue(limiter.should_rate_limit_user(EMAIL, ip, 'test-device', EMAIL.upper()))
            self.assertFalse(limiter.should_rate_limit_user(EMAIL, ip))
            limiter.rate_limit_user(EMAIL.upper(), ip, password='another-password')
            self.assertTrue(limiter.should_rate_limit_user(EMAIL, ip))

    def test_geoip_still_blocks_local_and_oidc_sign_in(self):
        args = self.begin()
        with patch.object(utils, 'is_suspicious_country_ip', return_value=True):
            local = self.client.post('/sso/login', data={
                'email': EMAIL, 'pw': 'local-password', 'submitAdmin': 'Sign in',
            })
            self.assertIn(b'rate-limit', local.data)
            self.assertEqual(self.callback(args).location, '/sso/login')
        self.assertEqual(self.client.get('/internal/auth/user').status_code, 403)

    def test_invalid_localpart_is_rejected_by_model_and_trusted_proxy(self):
        with self.assertRaises(ValueError):
            models.User(domain=self.user().domain, localpart='bad/path')
        self.app.config.update(PROXY_AUTH_WHITELIST=[ipaddress.ip_network('127.0.0.1/32')],
                               PROXY_AUTH_CREATE=True)
        header = self.app.config['PROXY_AUTH_HEADER']
        response = self.client.get('/sso/login', headers={header: 'bad/path@example.org'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(models.User.query.count(), 1)

    def test_srs_recipient_requires_the_full_hash(self):
        original = 'sender@example.net'
        encoded = SRS(self.app.srs_key, hash_length=4).forward(original, self.app.config['DOMAIN'])
        self.assertTrue(_has_full_srs_hash(encoded))
        response = self.client.get('/internal/postfix/recipient/map/' + encoded)
        self.assertEqual(response.json, original)
        self.assertFalse(_has_full_srs_hash('SRS0=abc=00=example.net=sender@example.org'))

    def test_local_verification_rate_limit_and_atomic_proof_consumption(self):
        from concurrent.futures import ThreadPoolExecutor
        self.login();csrf=self.csrf('/admin/token/create')
        with patch.object(utils.limiter,'should_rate_limit_user',return_value=True):
            self.client.post('/admin/token/create',data={'csrf_token':csrf,'current_pw':'local-password','raw_password':'a'*32})
        self.assertEqual(len(self.user().tokens),0)
        self.reauthenticate()
        with self.client.session_transaction() as s:key=s['oidc_proof']
        def take():
            try:return self.app.session_store.take(key)
            except KeyError:return None
        with ThreadPoolExecutor(max_workers=2) as executor:values=list(executor.map(lambda _:take(),range(2)))
        self.assertEqual(sum(value is not None for value in values),1)

    def test_concurrent_provision_cannot_exceed_sqlite_domain_limit(self):
        from concurrent.futures import ThreadPoolExecutor
        domain=self.user().domain;domain.max_users=2;models.db.session.commit()
        self.app.config['OIDC_AUTH_CREATE']=True
        def create(email):
            with self.app.app_context():
                try:
                    oidc.provision(email,'New User')
                    return True
                except oidc.OidcError:
                    models.db.session.rollback()
                    return False
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(create,['new1@example.org','new2@example.org']))
        self.assertEqual(sum(results),1)
        self.assertEqual(models.User.query.count(),2)


    def test_header_proxy_creation_clears_previous_oidc_origin(self):
        import ipaddress
        self.login();self.app.config['PROXY_AUTH_CREATE']=True
        self.app.config['PROXY_AUTH_WHITELIST']={ipaddress.ip_network('127.0.0.0/8')}
        response=self.client.get('/sso/login',headers={'X-Auth-Email':'proxy@example.org'})
        self.assertEqual(response.location,'/admin')
        with self.client.session_transaction() as session:
            self.assertEqual(session['_user_id'],'proxy@example.org')
            self.assertNotIn('oidc_token',session)
            self.assertNotIn('auth_origin',session)
        self.idp.outage.add('/introspect')
        self.assertEqual(self.client.get('/admin/').status_code,302)


    def test_refresh_signing_key_outage_is_temporary(self):
        self.login();self.idp.refresh_id_token=True;self.idp.outage.add('/jwks')
        with self.client.session_transaction() as session:
            session['oidc_token']={**session['oidc_token'],'expires_at':0}
        self.assertEqual(self.client.get('/admin/').status_code,503)
        with self.client.session_transaction() as session:self.assertIn('oidc_token',session)
        self.idp.outage.clear()
        self.assertEqual(self.client.get('/admin/').status_code,302)


    def test_failed_form_login_and_rate_limits_never_raise_500(self):
        data={'email':EMAIL,'pw':'wrong-password','submitAdmin':'Sign in'}
        for enabled in (False,True):
            with self.subTest(oidc=enabled):
                self.app.config['OIDC_ENABLED']=enabled
                response=self.client.post('/sso/login',data=data)
                self.assertEqual(response.status_code,200)
                self.assertIn(b'Wrong e-mail or password',response.data)
        for limiter in ('should_rate_limit_ip','should_rate_limit_user'):
            with self.subTest(limiter=limiter),patch.object(utils.limiter,limiter,return_value=True):
                response=self.client.post('/sso/login',data=data)
                self.assertEqual(response.status_code,200)
                self.assertIn(b'rate-limit',response.data)

    def test_oidc_disabled_proxy_token_requires_known_local_password(self):
        import ipaddress
        self.app.config.update(OIDC_ENABLED=False,PROXY_AUTH_CREATE=True,
            PROXY_AUTH_WHITELIST={ipaddress.ip_network('127.0.0.0/8')})
        self.client.get('/sso/login',headers={'X-Auth-Email':'proxy@example.org'})
        csrf=self.csrf('/admin/token/create')
        data={'csrf_token':csrf,'raw_password':'a'*32}
        self.client.post('/admin/token/create',data=data)
        user=models.User.get('proxy@example.org');self.assertEqual(len(user.tokens),0)
        user.set_password('known-password',keep_sessions=True);models.db.session.commit()
        data['current_pw']='known-password';self.client.post('/admin/token/create',data=data)
        self.assertEqual(len(user.tokens),1)

    def test_reauthentication_normalizes_target_and_preserves_specific_error(self):
        self.login();self.reauthenticate(target='ALICE@EXAMPLE.ORG')
        with self.client.session_transaction() as session:
            proof=pickle.loads(self.app.session_store.get(session['oidc_proof']))
            self.assertEqual(proof['target'],EMAIL)
        self.idp.claims={'auth_time':int(time.time())-600};self.reauthenticate()
        with self.client.session_transaction() as session:
            self.assertIn('Fresh authentication for the acting account is required',
                [str(message) for category,message in session.get('_flashes',[])])
        self.assertEqual(self.client.get('/sso/oidc/reauthenticate?operation=token&target=bad').status_code,400)

    def test_forced_password_failure_has_one_verification_message(self):
        self.login();self.passwordless();csrf=self.csrf('/sso/pw_change')
        response=self.client.post('/sso/pw_change',data={'csrf_token':csrf,'pw':'new-password','pw2':'new-password'})
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Current local password or fresh OIDC authentication is required',response.data)
        self.assertNotIn(b'The current password is incorrect!',response.data)

    def test_normal_login_start_preserves_proof_until_login_completes(self):
        self.login();self.reauthenticate();args=self.begin()
        with self.client.session_transaction() as session:self.assertIn('oidc_proof',session)
        self.callback(args)
        with self.client.session_transaction() as session:self.assertNotIn('oidc_proof',session)

    def test_cache_ttl_validation(self):
        for value in ('-1','bad','1.5','true'):
            with self.subTest(value=value), patch.dict(os.environ,OIDC_INTROSPECTION_CACHE_TTL=value):
                with self.assertRaises(ValueError): configuration.ConfigManager().init_app(flask.Flask(__name__))
        for value in ('0','30'):
            with patch.dict(os.environ,OIDC_INTROSPECTION_CACHE_TTL=value):
                application=flask.Flask(__name__);configuration.ConfigManager().init_app(application)
                self.assertEqual(application.config['OIDC_INTROSPECTION_CACHE_TTL'],int(value))


if __name__ == '__main__':
    unittest.main()
