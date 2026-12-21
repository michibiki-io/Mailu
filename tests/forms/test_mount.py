"""Exercise the actual front mount decision without touching deployed routes."""

import importlib.util
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class MountTest(unittest.TestCase):
    def module(self):
        spec = importlib.util.spec_from_file_location(
            "forms", Path(__file__).resolve().parents[2] / "core/nginx/forms.py")
        module = importlib.util.module_from_spec(spec)
        conf = SimpleNamespace(jinja=lambda path, args: args["FORMS_MOUNT"])
        with patch.dict(sys.modules, socrate=SimpleNamespace(conf=conf)):
            spec.loader.exec_module(module)
        return module

    def mount(self, suffix, base="", enabled="true", **paths):
        module = self.module()
        args = dict(WEB_BASE_PATH=base, **paths)
        with patch.dict(os.environ, FORMS_ENABLED=enabled, WEB_FORMS=suffix):
            module.configure(args)
        return args["FORMS_LOCATION"], args["FORMS_FALLBACK"]

    def test_reserved_and_ambiguous(self):
        for path in ("", "/", "//forms", "/forms/", "/a.b", "/a/b+1", "/foo%2F"):
            with self.subTest(path=path):
                self.assertEqual(self.mount(path), ("", ""))
        for path in ("/internal", "/admin", "/api/v1", "/sso", "/static", "/webmail", "/webdav", "/Autodiscover",
                     "/mobileconfig-test", "/health", "/healthcheck", "/internal-tools", "/mail"):
            with self.subTest(path=path):
                self.assert_reserved(path)
        self.assert_reserved("/app", "/suite", WEB_ADMIN="/suite/app/admin")
        self.assert_reserved("/admin", enabled="false")
        self.assert_reserved("/admin-tools", ADMIN=True)
        self.assertEqual(self.mount("/admin-tools", ADMIN=False), ("/admin-tools", ""))
        self.assert_reserved("/webmail-tools", WEBMAIL="roundcube")
        self.assertEqual(self.mount("/webmail-tools", WEBMAIL="none"), ("/webmail-tools", ""))
        self.assertEqual(self.mount("/forms", WEB_API="/", API=False), ("/forms", ""))
        self.assert_reserved("/tools/api", API=True)
        self.assert_reserved("/xwell-known", WEBDAV="radicale")
        self.assert_reserved("/xwell-known")
        self.assert_reserved("/xwell-known/caldav-v2", WEBDAV="radicale")
        self.assertEqual(self.mount("/xwell-known/other", WEBDAV="radicale"), ("/xwell-known/other", ""))
        self.assertEqual(self.mount("/forms", "/webdav-tools", WEBDAV="none"), ("/webdav-tools/forms", ""))
        self.assert_reserved("/forms", "/webdav-tools", WEBDAV="radicale")

    def assert_reserved(self, suffix, base="", **paths):
        location, fallback = self.mount(suffix, base, **paths)
        self.assertEqual(location, "")
        self.assertEqual(fallback, f'if ($uri ~ "^{base + suffix}(/|$)") {{ return 404; }}')

    def test_disabled_uses_fallback(self):
        location, fallback = self.mount("/forms", "/suite", enabled="false")
        self.assertEqual(location, "")
        self.assertEqual(fallback, 'if ($uri ~ "^/suite/forms(/|$)") { return 404; }')

    def test_valid(self):
        for base in ("", "/mailu", "/services/mail"):
            self.assertEqual(self.mount("/forms", base, WEB_WEBMAIL=base + "/"), (base + "/forms", ""))
            self.assertEqual(self.mount("/apiary/support-1", base), (base + "/apiary/support-1", ""))

    def test_custom_locations_and_includes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "routes.conf"
            (Path(directory) / "extra.inc").write_text('location ^~ "/forms/contact/" {}\n')
            root.write_text(
                '# location /ignored {}\n'
                'include extra.inc;\n'
                'location = /mail {}\n'
                "location /app { add_header X-Note don't; return 302 /app/#/login; }\n"
                'location ~ "^/elsewhere/(one|two)/" {}\n'
                "location /another { add_header X-Note can't; }\n"
                'location ~ ^/\\.well-known/ {}\n'
                'location ~ "^/other|^/forms" {}\n'
                'location ~ ^/foo/? {}\n'
                'location @fallback {}\n'
            )
            self.assertCountEqual(list(self.module().override_locations([root], directory)),
                                  [("/forms/contact/", "prefix"), ("/mail", "exact"),
                                   ("/app", "prefix"), ("/elsewhere/", "regex"), ("/another", "prefix"),
                                   ("/.well-known/", "regex"), (None, "regex"), ("/foo", "regex")])
