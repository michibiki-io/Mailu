""" Mailu admin app utilities
"""

import time
try:
    import cPickle as pickle
except ImportError:
    import pickle

import dns.resolver
import dns.exception
import dns.flags
import dns.rdtypes
import dns.rdatatype
import dns.rdataclass

import hmac
import secrets
import string
import time
from contextlib import ExitStack, contextmanager
from threading import RLock

from multiprocessing import Value
from mailu import limiter
from flask import current_app as app

import flask
import flask_login
import flask_migrate
import flask_babel
import ipaddress
import redis
import requests

from datetime import datetime, timedelta
from flask.sessions import SessionMixin, SessionInterface
from itsdangerous.encoding import want_bytes
from werkzeug.datastructures import CallbackDict
from werkzeug.middleware.proxy_fix import ProxyFix

from mailu.oidc import oidc_client

# Login configuration
login = flask_login.LoginManager()
login.login_view = "sso.login"

@login.unauthorized_handler
def handle_needs_login():
    """ redirect unauthorized requests to login page """
    return flask.redirect(
        flask.url_for('sso.login', url=flask.request.url)
    )

# DNS stub configured to do DNSSEC enabled queries
resolver = dns.resolver.Resolver()
resolver.use_edns(0, dns.flags.DO, 1232)
resolver.flags = dns.flags.AD | dns.flags.RD

def has_dane_record(domain, timeout=10):
    try:
        result = resolver.resolve(f'_25._tcp.{domain}', dns.rdatatype.TLSA,dns.rdataclass.IN, lifetime=timeout)
        if result.response.flags & dns.flags.AD:
            for record in result:
                if isinstance(record, dns.rdtypes.ANY.TLSA.TLSA):
                    if record.usage in [2,3] and record.selector in [0,1] and record.mtype in [0,1,2]:
                        return True
    except dns.resolver.NoNameservers:
        # If the DNSSEC data is invalid and the DNS resolver is DNSSEC enabled
        # we will receive this non-specific exception. The safe behaviour is to
        # accept to defer the email.
        app.logger.warn(f'Unable to lookup the TLSA record for {domain}. Is the DNSSEC zone okay on https://dnsviz.net/d/{domain}/dnssec/?')
        return app.config['DEFER_ON_TLS_ERROR']
    except dns.exception.Timeout:
        app.logger.warn(f'Timeout while resolving the TLSA record for {domain} ({timeout}s).')
    except (dns.resolver.NXDOMAIN, dns.name.EmptyLabel):
        pass # this is expected, not TLSA record is fine
    except Exception as e:
        app.logger.info(f'Error while looking up the TLSA record for {domain} {e}')
        pass

# Rate limiter
limiter = limiter.LimitWraperFactory()

def extract_network_from_ip(ip):
    n = ipaddress.ip_network(ip)
    if n.version == 4:
        return str(n.supernet(prefixlen_diff=(32-app.config["AUTH_RATELIMIT_IP_V4_MASK"])).network_address)
    else:
        return str(n.supernet(prefixlen_diff=(128-app.config["AUTH_RATELIMIT_IP_V6_MASK"])).network_address)

def is_exempt_from_ratelimits(ip):
    ip = ipaddress.ip_address(ip)
    return any(ip in cidr for cidr in app.config['AUTH_RATELIMIT_EXEMPTION'])

def is_ip_in_subnet(ip, subnets=[]):
    if isinstance(subnets, str):
        subnets = [subnets]
    ip = ipaddress.ip_address(ip)
    try:
        return any(ip in cidr for cidr in [ipaddress.ip_network(subnet, strict=False) for subnet in subnets])
    except:
        app.logger.debug(f'Unable to parse {subnets!r}, assuming {ip!r} is not in the set')
        return False
    
def is_suspicious_country_ip(ip):
    if len(app.config['GEOIP_API_URL']) == 0 or\
        len(app.config['GEOIP_SUSPICIOUS_COUNTRY_CODES']) == 0:
        return False
    try:
        ip = ipaddress.ip_address(ip)
        ip = str(ip)
        apiUrl = app.config['GEOIP_API_URL']
        if "{ip}" in apiUrl:
            requestUrl = apiUrl.format(ip=ip)
            res = requests.get(requestUrl,timeout=1)
            if res.status_code == 200:
                if res.text == app.config['GEOIP_API_UNKNOWN_COUNTRY_RESPONSE']:
                    return app.config['GEOIP_ALLOW_ACCESS_FROM_UNKNOWN_COUNTRY']
                elif res.text in app.config['GEOIP_SUSPICIOUS_COUNTRY_CODES']:
                    return True
    except Exception as e:
        app.logger.info(f'Error while getting country code of {ip}')
        return False
    return False

# Application translation
babel = flask_babel.Babel()

def get_locale():
    """ selects locale for translation """
    if not app.config['SESSION_COOKIE_NAME'] in flask.request.cookies:
        return flask.request.accept_languages.best_match(app.config.translations.keys())
    language = flask.session.get('language')
    if not language in app.config.translations:
        language = flask.request.accept_languages.best_match(app.config.translations.keys())
        flask.session['language'] = language
    return language


# Proxy fixer
class PrefixMiddleware(object):
    """ fix proxy headers """
    def __init__(self):
        self.app = None

    def __call__(self, environ, start_response):
        return self.app(environ, start_response)

    def init_app(self, app):
        self.app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
        app.wsgi_app = self

proxy = PrefixMiddleware()


# Data migrate
migrate = flask_migrate.Migrate()

# session store (inspired by https://github.com/mbr/flask-kvsession)
OIDC_SESSION_LOCK_WAIT = 5
# Allow the sequential provider calls to finish. A later expired owner cannot
# save over another request; the refresh path persists rotation immediately.
OIDC_SESSION_LOCK_LEASE = 120


class RedisStore:
    """ Stores session data in a redis db. """

    def __init__(self, redisstore):
        self.redis = redisstore

    def get(self, key):
        """ load item from store. """
        value = self.redis.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def put(self, key, value, ttl=None, *, guard=None):
        """ save item to store. """
        if guard is not None:
            return self._guarded_command(key, guard, 'SET', value, 'EX', int(ttl))
        if ttl:
            return self.redis.setex(key, int(ttl), value)
        return self.redis.set(key, value)

    def put_if_exists(self, key, value, ttl=None, *, guard=None):
        """ Update an item only if it has not been deleted. """
        if guard is not None:
            return self._guarded_command(key, guard, 'SET', value, 'EX', int(ttl), 'XX')
        options = {'ex': int(ttl)} if ttl else {}
        return self.redis.set(key, value, xx=True, **options)

    def delete(self, key, *, guard=None):
        """ delete item from store. """
        if guard is not None:
            return self._guarded_command(key, guard, 'DEL')
        return self.redis.delete(key)

    @contextmanager
    def lock_oidc_session(self, key):
        name = b'oidc-session-lock-' + key
        lock = self.redis.lock(name, timeout=OIDC_SESSION_LOCK_LEASE,
                               blocking_timeout=OIDC_SESSION_LOCK_WAIT)
        owner = secrets.token_hex(16).encode('ascii')
        if not lock.acquire(token=owner):
            yield None
            return
        try:
            yield name, owner
        finally:
            try:
                lock.release()
            except redis.exceptions.LockNotOwnedError:
                pass  # The lease has already expired or been taken by another request.

    def owns_oidc_session(self, guard):
        name, owner = guard
        return self.redis.get(name) == owner

    def _guarded_command(self, key, guard, command, *args):
        name, owner = guard
        return self.redis.eval(
            "if redis.call('GET', KEYS[2]) == ARGV[1] then "
            "return redis.call(ARGV[2], KEYS[1], unpack(ARGV, 3)) end",
            2, key, name, owner, command, *args,
        )

    def take(self, key):
        value = self.redis.eval("local v = redis.call('GET', KEYS[1]); redis.call('DEL', KEYS[1]); return v", 1, key)
        if value is None:
            raise KeyError(key)
        return value

    def list(self, prefix=None):
        """ return list of keys starting with prefix """
        if prefix:
            prefix += b'*'
        return list(self.redis.scan_iter(match=prefix))

class DictStore:
    """ Stores session data in a python dict. """

    def __init__(self):
        self.dict = {}
        self.expiry = {}
        self.lock = RLock()
        self.oidc_lock = RLock()

    def get(self, key):
        """ load item from store. """
        key = want_bytes(key)
        with self.lock:
            if self.expiry.get(key, float("inf")) <= time.time():
                self.delete(key)
            return self.dict[key]

    def put(self, key, value, ttl=None, *, guard=None):
        """ save item to store. """
        key = want_bytes(key)
        with self.lock:
            for expired in [k for k, until in self.expiry.items() if until <= time.time()]:
                self.delete(expired)
            self.dict[key] = value
            self.expiry[key] = time.time() + ttl if ttl else float("inf")
            return True

    def delete(self, key, *, guard=None):
        """ delete item from store. """
        key = want_bytes(key)
        with self.lock:
            deleted = self.dict.pop(key, None)
            self.expiry.pop(key, None)
            return deleted is not None

    def put_if_exists(self, key, value, ttl=None, *, guard=None):
        """Update an item only if it still exists and is unexpired."""
        key = want_bytes(key)
        with self.lock:
            now = time.time()
            if key not in self.dict or self.expiry[key] <= now:
                self.delete(key)
                return False
            self.dict[key] = value
            self.expiry[key] = now + ttl if ttl else float("inf")
            return True

    @contextmanager
    def lock_oidc_session(self, key):
        acquired = self.oidc_lock.acquire(timeout=OIDC_SESSION_LOCK_WAIT)
        try:
            yield True if acquired else None
        finally:
            if acquired:
                self.oidc_lock.release()

    def owns_oidc_session(self, guard):
        return guard is True

    def take(self, key):
        with self.lock:
            value = self.get(key)
            self.delete(key)
            return value

    def list(self, prefix=None):
        """ return list of keys starting with prefix """
        if prefix is None:
            return list(self.dict.keys())
        return [key for key in self.dict if key.startswith(prefix)]

class MailuSession(CallbackDict, SessionMixin):
    """ Custom flask session storage. """

    # default modified to false
    modified = False
    oidc_guard = None

    def __init__(self, key=None, app=None):

        self.app = app or flask.current_app

        initial = None

        key = want_bytes(key)
        if parsed := self.app.session_config.parse_key(key, self.app):
            try:
                initial = pickle.loads(app.session_store.get(key))
            except (KeyError, EOFError, pickle.UnpicklingError):
                # either the cookie was manipulated or we did not find the
                # session in the backend or the pickled data is invalid.
                # => start new session
                pass
            else:
                user_id = initial.get('_user_id')
                if user_id and parsed[0] != self.app.session_config.gen_uid(user_id):
                    # Old authenticated sessions under an anonymous UID cannot be revoked by user.
                    self.app.session_store.delete(key)
                    initial = None
                else:
                    (self._uid, self._sid, self._created) = parsed
                    self._key = key

        if initial is None:
            # start new session
            self.new = True
            self._uid = None
            self._sid = None
            self._created = self.app.session_config.gen_created()
            self._key = None

        def _on_update(obj):
            obj.modified = True

        CallbackDict.__init__(self, initial, _on_update)

    @property
    def saved(self):
        """ this reflects if the session was saved. """
        return self._key is not None

    @property
    def sid(self):
        """ this reflects the session's id. """
        if self._sid is None or self._uid is None or self._created is None:
            return None
        return b''.join([self._uid, self._sid, self._created])

    def destroy(self):
        """ destroy session for security reasons. """
        self.delete()

        self._uid = None
        self._sid = None
        self._created = None

        self.clear()

        self.modified = True
        self.new = False

    def regenerate(self):
        """ generate new id for session to avoid `session fixation`. """
        self.delete(clear_token=False)
        self._sid = None
        self.modified = True

    def delete(self, clear_token=True):
        """ Delete stored session. """
        if self.saved:
            deleted = self.app.session_store.delete(self._key, guard=self.oidc_guard)
            if clear_token and 'webmail_token' in self and (self.oidc_guard is None or deleted):
                self.app.session_store.delete(self['webmail_token'], guard=self.oidc_guard)
            self._key = None

    def save_existing(self):
        return self.app.session_store.put_if_exists(
            self._key, pickle.dumps(dict(self)), self.app.config['SESSION_TIMEOUT'],
            guard=self.oidc_guard,
        )

    def save(self):
        """ Save session to store. """
        set_cookie = False
        # Session keys are scoped to the authenticated identity. Refresh the
        # UID when Flask-Login changes _user_id, including an anonymous login.
        uid = self.app.session_config.gen_uid(self.get('_user_id', ''))
        if self._uid != uid:
            if self._uid is not None:
                self.delete(clear_token=False)
                self._sid = None
            self._uid = uid

        # create new session id for new or regenerated sessions and force setting the cookie
        if self._sid is None:
            self._sid = self.app.session_config.gen_sid()
            set_cookie = True

        # get new session key
        key = self.sid

        # delete old session if key has changed
        if key != self._key:
            self.delete()

        # A concurrent revocation may have deleted this key since it was
        # loaded. Do not recreate it when this response finishes.
        if key == self._key:
            if not self.save_existing():
                return False
        else:
            if not self.app.session_store.put(
                key, pickle.dumps(dict(self)), self.app.config['SESSION_TIMEOUT'], guard=self.oidc_guard,
            ):
                return False
        if set_cookie and 'webmail_token' in self:
            self.app.session_store.put(self['webmail_token'], key,
                                       self.app.config['PERMANENT_SESSION_LIFETIME'], guard=self.oidc_guard)

        self._key = key

        self.new = False
        self.modified = False

        return set_cookie

class MailuSessionConfig:
    """ Stores sessions crypto config """

    # default size of session key parts
    uid_bits = 64 # default if SESSION_KEY_BITS is not set in config
    sid_bits = 128 # for now. must be multiple of 8!
    time_bits = 32 # for now. must be multiple of 8!

    def __init__(self, app=None):

        if app is None:
            app = flask.current_app

        bits = app.config.get('SESSION_KEY_BITS', self.uid_bits)
        if not 64 <= bits <= 256:
            raise ValueError('SESSION_KEY_BITS must be between 64 and 256!')

        uid_bytes = bits//8 + (bits%8>0)
        sid_bytes = self.sid_bits//8

        key = want_bytes(app.secret_key)

        self._hmac    = hmac.new(hmac.digest(key, b'SESSION_UID_HASH', digest='sha256'), digestmod='sha256')
        self._uid_len = uid_bytes
        self._uid_b64 = len(self._encode(bytes(uid_bytes)))
        self._sid_len = sid_bytes
        self._sid_b64 = len(self._encode(bytes(sid_bytes)))
        self._key_min = self._uid_b64 + self._sid_b64
        self._key_max = self._key_min + len(self._encode(bytes(self.time_bits//8)))

    def gen_sid(self):
        """ Generate random session id. """
        return self._encode(secrets.token_bytes(self._sid_len))

    def gen_uid(self, uid):
        """ Generate hashed user id part of session key. """
        _hmac = self._hmac.copy()
        _hmac.update(want_bytes(uid))
        return self._encode(_hmac.digest()[:self._uid_len])

    def gen_created(self, now=None):
        """ Generate base64 representation of creation time. """
        return self._encode(int(now or time.time()).to_bytes(8, byteorder='big').lstrip(b'\0'))

    def parse_key(self, key, app=None, now=None):
        """ Split key into sid, uid and creation time. """

        if app is None:
            app = flask.current_app

        if not (isinstance(key, bytes) and self._key_min <= len(key) <= self._key_max):
            return None

        uid = key[:self._uid_b64]
        sid = key[self._uid_b64:self._key_min]
        crt = key[self._key_min:]

        # validate if parts are decodeable
        created = self._decode(crt)
        if created is None or self._decode(uid) is None or self._decode(sid) is None:
            return None

        # validate creation time
        if now is None:
            now = int(time.time())
        created = int.from_bytes(created, byteorder='big')
        if not created <= now <= created + app.config['PERMANENT_SESSION_LIFETIME']:
            return None

        return (uid, sid, crt)

    def _encode(self, value):
        return secrets.base64.urlsafe_b64encode(value).rstrip(b'=')

    def _decode(self, value):
        try:
            return secrets.base64.urlsafe_b64decode(value + b'='*(4-len(value)%4))
        except secrets.binascii.Error:
            return None

class MailuSessionInterface(SessionInterface):
    """ Custom flask session interface. """

    def open_session(self, app, request):
        """ Load or create session. """
        key = request.cookies.get(app.config['SESSION_COOKIE_NAME'])
        session = MailuSession(key, app)
        if lock := request.environ.get('mailu.oidc_session_lock'):
            session.oidc_guard = lock[1]
            return session
        if not session.saved or (session.get('auth_origin') != 'oidc' and 'oidc_token' not in session):
            return session

        with ExitStack() as scope:
            guard = scope.enter_context(app.session_store.lock_oidc_session(session.sid))
            if guard is None:
                request.environ['mailu.oidc_session_busy'] = True
                return MailuSession(app=app)
            # Another worker may have rotated credentials or revoked the session
            # while this request was waiting. Keep the lease through the save.
            session = MailuSession(key, app)
            session.oidc_guard = guard
            request.environ['mailu.oidc_session_lock'] = (scope.pop_all(), guard)
            return session

    @staticmethod
    def reject_busy_session():
        if flask.request.environ.get('mailu.oidc_session_busy'):
            # An auth_request error is retryable without redirecting to sign-in.
            flask.abort(503)

    @staticmethod
    def release_session_lock(_error):
        if lock := flask.request.environ.pop('mailu.oidc_session_lock', None):
            lock[0].close()

    def save_session(self, app, session, response):
        """ Save modified session. """
        if flask.request.environ.get('mailu.oidc_session_busy'):
            return
        if session.oidc_guard is not None and not app.session_store.owns_oidc_session(session.oidc_guard):
            return

        # If the session is modified to be empty, remove the cookie.
        # If the session is empty, return without setting the cookie.
        if not session:
            if session.modified:
                session.delete()
                response.delete_cookie(
                    app.config['SESSION_COOKIE_NAME'],
                    domain=self.get_cookie_domain(app),
                    path=self.get_cookie_path(app),
                )
            return

        # Add a "Vary: Cookie" header if the session was accessed
        if session.accessed:
            response.vary.add('Cookie')

        # save session and update cookie if necessary
        if session.save():
            response.set_cookie(
                app.config['SESSION_COOKIE_NAME'],
                session.sid.decode('ascii'),
                expires=datetime.now()+timedelta(seconds=app.config['PERMANENT_SESSION_LIFETIME']),
                httponly=self.get_cookie_httponly(app),
                domain=self.get_cookie_domain(app),
                path=self.get_cookie_path(app),
                secure=self.get_cookie_secure(app),
                samesite=self.get_cookie_samesite(app)
            )

class MailuSessionExtension:
    """ Server side session handling """

    @staticmethod
    def cleanup_sessions(app=None):
        """ Remove invalid or expired sessions. """

        app = app or flask.current_app
        now = int(time.time())

        count = 0
        for key in app.session_store.list():
            if key.startswith(b'oidc-'):
                continue  # OIDC transient records have their own bounded Redis TTL
            if key.startswith(b'token-'):
                if sessid := app.session_store.get(key):
                    if not app.session_config.parse_key(sessid, app, now=now):
                        app.session_store.delete(sessid)
                        app.session_store.delete(key)
                        count += 1
                else:
                    app.session_store.delete(key)
                    count += 1
            elif not app.session_config.parse_key(key, app, now=now):
                app.session_store.delete(key)
                count += 1

        return count

    @staticmethod
    def prune_sessions(uid=None, keep=None, app=None):
        """ Remove sessions
            uid: remove all sessions (NONE) or sessions belonging to a specific user
            keep: keep listed sessions
        """

        keep = keep or set()
        app = app or flask.current_app

        prefix = None if uid is None else app.session_config.gen_uid(uid)

        count = 0
        for key in app.session_store.list(prefix):
            if key not in keep and not key.startswith((b'token-', b'oidc-')):
                app.session_store.delete(key)
                count += 1

        return count

    def init_app(self, app):
        """ Replace session management of application. """

        redis_session = False

        if app.config.get('MEMORY_SESSIONS'):
            # in-memory session store for use in development
            app.session_store = DictStore()

        else:
            # redis-based session store for use in production
            redis_session = True
            app.session_store = RedisStore(
                redis.StrictRedis().from_url(app.config['SESSION_STORAGE_URL'])
            )

        app.session_config = MailuSessionConfig(app)
        app.session_interface = MailuSessionInterface()
        app.before_request(app.session_interface.reject_busy_session)
        app.teardown_request(app.session_interface.release_session_lock)
        if redis_session:
            # clean expired sessions once on first use in case lifetime was changed
            with app.app_context():
                with cleaned.get_lock():
                    if not cleaned.value:
                        cleaned.value = True
                        app.logger.info('cleaning session store')
                        MailuSessionExtension.cleanup_sessions(app)

cleaned = Value('i', False)
session = MailuSessionExtension()

# this is used by the webmail to authenticate IMAP/SMTP
def verify_temp_token(email, token):
    try:
        if token.startswith('token-'):
            if sessid := app.session_store.get(token):
                session = MailuSession(sessid, app)
                if session.get('_user_id', '') == email:
                    return True
    except:
        pass

def gen_temp_token(email, session):
    token = session.get('webmail_token', 'token-'+secrets.token_urlsafe())
    session['webmail_token'] = token
    app.session_store.put(token,
            session.sid,
            app.config['PERMANENT_SESSION_LIFETIME'],
    )
    return token

def isBadOrPwned(form):
    try:
        if len(form.pw.data) < 8:
            return "This password is too short."
        breaches = int(form.pwned.data)
    except ValueError:
        breaches = -1
    if breaches > 0:
        return f"This password appears in {breaches} data breaches! It is not unique; please change it."
    return None

def formatCSVField(field):
    if not field.data:
        field.data = ''
        return
    if isinstance(field.data,str):
        data = field.data.replace(" ","").split(",")
    else:
        data = field.data
    field.data = ", ".join(data)

# All tokens are 32 characters hex lowercase
def is_app_token(candidate):
    if len(candidate) == 32 and all(c in string.hexdigits[:-6] for c in candidate):
        return True
    return False

def truncated_pw_hash(pw):
    return hmac.new(app.truncated_pw_key, bytearray(pw, 'utf-8'), 'sha256').hexdigest()[:6]
