import importlib.util
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "workload_submission", Path(__file__).resolve().parents[2] / "core/postfix/workload_submission.py")
submission = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submission)


class SubmissionTest(unittest.TestCase):
    def test_listener_is_opt_in_and_defaults_to_loopback(self):
        with patch.object(submission.ssl, "SSLContext") as tls:
            self.assertIsNone(submission.submission_listener({}))
            tls.assert_not_called()
            self.assertEqual(submission.submission_listener({"WORKLOAD_SUBMISSION_ENABLED": "true"}),
                             "127.0.0.1:10028")

    def test_direct_requires_its_permission(self):
        env = {"WORKLOAD_SUBMISSION_ENABLED": "true", "WORKLOAD_SUBMISSION_MODE": "direct"}
        with TemporaryDirectory() as directory, patch.object(submission.ssl, "SSLContext"):
            permission = Path(directory) / "allow-direct"
            with patch.object(submission, "DIRECT_PERMISSION", permission):
                with self.assertLogs(level="ERROR"):
                    self.assertIsNone(submission.submission_listener(env))
                permission.write_text("allow-direct=false\n")
                with self.assertLogs(level="ERROR"):
                    self.assertIsNone(submission.submission_listener(env))
                permission.write_text("allow-direct=true\n")
                self.assertEqual(submission.submission_listener(env), "10028")

    def test_invalid_mode_and_credentials_keep_listener_closed(self):
        env = {"WORKLOAD_SUBMISSION_ENABLED": "true", "WORKLOAD_SUBMISSION_MODE": "mtls"}
        with self.assertLogs(level="ERROR") as log:
            self.assertIsNone(submission.submission_listener(env))
        self.assertIn("WORKLOAD_SUBMISSION_CONFIG_ERROR", log.output[0])
        with patch.object(submission.ssl, "SSLContext") as tls:
            tls.return_value.load_cert_chain.side_effect = ssl.SSLError
            env["WORKLOAD_SUBMISSION_MODE"] = "tunnel"
            with self.assertLogs(level="ERROR"):
                self.assertIsNone(submission.submission_listener(env))
