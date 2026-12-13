"""Exercise the same session-save contract in memory and on the image CI Redis."""
import os
import secrets
import time
import unittest

import flask
import redis
from mailu.utils import DictStore, MailuSession, MailuSessionConfig, RedisStore, gen_temp_token


class SessionStoreTest(unittest.TestCase):
    def setUp(self):
        self.app = flask.Flask(__name__)
        self.app.config.update(SECRET_KEY=secrets.token_hex(32), SESSION_TIMEOUT=60,
                               PERMANENT_SESSION_LIFETIME=300)
        self.redis = redis.Redis.from_url(os.environ['MAILU_TEST_REDIS']) if 'MAILU_TEST_REDIS' in os.environ else None
        self.store = RedisStore(self.redis) if self.redis is not None else DictStore()
        self.app.session_store = self.store
        self.app.session_config = MailuSessionConfig(self.app)
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        if self.redis is not None:
            self.addCleanup(self.redis.close)

    def new_session(self, **data):
        session = MailuSession(app=self.app)
        session.update(data)
        self.assertTrue(session.save())
        self.addCleanup(self.store.delete, session.sid)
        return session

    def test_delayed_save_cannot_revive_deleted_or_expired_session(self):
        for expiration in (False, True):
            with self.subTest(expiration=expiration):
                original = self.new_session(_user_id='alice@example.org')
                key = original.sid
                late = MailuSession(key, self.app)
                self.assertEqual(late['_user_id'], 'alice@example.org')
                if not expiration:
                    self.store.delete(key)
                elif self.redis is not None:
                    self.assertTrue(self.redis.pexpireat(key, 1))
                else:
                    self.store.expiry[key] = time.time() - 1

                late['language'] = 'fr'
                self.assertFalse(late.save())
                with self.assertRaises(KeyError):
                    self.store.get(key)
                self.assertNotIn('_user_id', MailuSession(key, self.app))

    def test_delayed_save_updates_live_session_without_rotating_key(self):
        original = self.new_session(_user_id='alice@example.org', language='en')
        key = original.sid
        late = MailuSession(key, self.app)
        self.assertEqual(late['language'], 'en')

        late['language'] = 'fr'
        self.assertFalse(late.save())
        self.assertEqual(late.sid, key)
        self.assertEqual(MailuSession(key, self.app)['language'], 'fr')

    def test_existing_update_refreshes_ttl_and_atomic_take(self):
        key = ('oidc-test-' + secrets.token_hex(16)).encode()
        self.addCleanup(self.store.delete, key)
        self.store.put(key, b'before', ttl=60)
        self.assertTrue(self.store.put_if_exists(key, b'after', ttl=45))
        ttl = self.redis.ttl(key) if self.redis is not None else self.store.expiry[key] - time.time()
        self.assertGreater(ttl, 0)
        self.assertLessEqual(ttl, 45)
        self.assertEqual(self.store.take(key), b'after')
        with self.assertRaises(KeyError):
            self.store.take(key)
        self.assertFalse(self.store.put_if_exists(key, b'replayed', ttl=45))

    def test_redis_expired_owner_cannot_overwrite_or_delete_rotated_credentials(self):
        if self.redis is None:
            self.skipTest('requires Redis lease expiration')
        session = self.new_session(auth_origin='oidc', _user_id='alice@example.org',
                                   oidc_token={'refresh_token': 'initial'})
        key = session.sid
        with self.store.lock_oidc_session(key) as first:
            session.oidc_guard = first
            session['oidc_token'] = {'refresh_token': 'rotated'}
            self.assertTrue(session.save_existing())
            lock_key, _ = first
            self.assertTrue(self.redis.pexpireat(lock_key, 1))
            another_worker = RedisStore(self.redis)
            with another_worker.lock_oidc_session(key) as second:
                self.assertIsNotNone(second)
                current = MailuSession(key, self.app)
                self.assertEqual(current['oidc_token'], {'refresh_token': 'rotated'})
                current.oidc_guard = second
                current['oidc_token'] = {'refresh_token': 'rotated again'}
                self.assertTrue(current.save_existing())
                self.assertFalse(session.save_existing())
                session.delete()
                self.assertEqual(MailuSession(key, self.app)['oidc_token'],
                                 {'refresh_token': 'rotated again'})
                self.store.delete(key)
                self.assertFalse(current.save_existing())

    def test_normal_key_rotation_updates_the_webmail_token(self):
        for identity_change in (False, True):
            with self.subTest(identity_change=identity_change):
                identity = {} if identity_change else {'_user_id': 'alice@example.org'}
                session = self.new_session(language='en', **identity)
                old_key = session.sid
                token = gen_temp_token('alice@example.org', session)
                self.addCleanup(self.store.delete, token)
                self.assertFalse(session.save())
                if identity_change:
                    session['_user_id'] = 'alice@example.org'
                else:
                    session.regenerate()
                self.assertTrue(session.save())
                self.addCleanup(self.store.delete, session.sid)
                self.assertNotEqual(session.sid, old_key)
                with self.assertRaises(KeyError):
                    self.store.get(old_key)
                self.assertEqual(self.store.get(token), session.sid)
                self.assertEqual(MailuSession(session.sid, self.app)['_user_id'], 'alice@example.org')


if __name__ == '__main__':
    unittest.main()
