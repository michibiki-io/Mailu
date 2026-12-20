"""Exercise the actual front mount decision without touching deployed routes."""

import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class MountTest(unittest.TestCase):
    def mount(self, suffix, base="", enabled="true", **paths):
        spec = importlib.util.spec_from_file_location(
            "forms", Path(__file__).resolve().parents[2] / "core/nginx/forms.py")
        module = importlib.util.module_from_spec(spec)
        conf = SimpleNamespace(jinja=lambda path, args: args["FORMS_MOUNT"])
        args = dict(WEB_BASE_PATH=base, **paths)
        with patch.dict(sys.modules, socrate=SimpleNamespace(conf=conf)), patch.dict(
                os.environ, FORMS_ENABLED=enabled, WEB_FORMS=suffix):
            spec.loader.exec_module(module)
            module.configure(args)
        return args["FORMS_LOCATION"], args["FORMS_FALLBACK"]

    def test_reserved_and_ambiguous(self):
        for path in ("", "/", "//forms", "/forms/", "/a.b", "/a/b+1", "/foo%2F", "/internal",
                     "/admin", "/api/v1", "/sso", "/static", "/webmail", "/webdav",
                     "/Autodiscover", "/mobileconfig-test", "/health", "/mail"):
            with self.subTest(path=path):
                self.assertEqual(self.mount(path), ("", ""))
        self.assertEqual(self.mount("/app", "/suite", WEB_ADMIN="/suite/app/admin"), ("", ""))
        self.assertEqual(self.mount("/admin", enabled="false"), ("", ""))

    def test_disabled_uses_fallback(self):
        location, fallback = self.mount("/forms", "/suite", enabled="false")
        self.assertEqual(location, "")
        self.assertEqual(fallback, 'if ($uri ~ "^/suite/forms(/|$)") { return 404; }')

    def test_valid(self):
        for base in ("", "/mailu", "/services/mail"):
            self.assertEqual(self.mount("/forms", base, WEB_WEBMAIL=base + "/"), (base + "/forms", ""))
            self.assertEqual(self.mount("/apiary/support-1", base), (base + "/apiary/support-1", ""))
