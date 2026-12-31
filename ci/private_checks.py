"""Only synthetic fixtures. Run before preparing the disposable instance."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci import security


class PrivateChecks(unittest.TestCase):
    def test_session_policy(self):
        value = "bench_session_http=fixture; Path=/; HttpOnly; SameSite=Lax; Max-Age=1020"
        security.cookie_policy(["XSRF-TOKEN-HTTP=fixture; Path=/", value], 0)
        with self.assertRaises(security.PolicyMismatch):
            security.cookie_policy([value.replace("bench_session_http=", "bench_session=")], 0)
        for missing in ("HttpOnly", "SameSite=Lax", "Max-Age=1020"):
            with self.assertRaises(security.PolicyMismatch):
                security.cookie_policy([value.replace(missing, "")], 0)

    def test_persisted_policy(self):
        good = (1, 1, '["read"]', 1)
        with patch.dict(os.environ, DATABASE="sqlite"), patch.object(security, "sqlite_query") as query:
            query.return_value = [good]
            security.state("project", "1")
            for index, changed in enumerate((0, 0, '["read","write"]', 2)):
                row = list(good)
                row[index] = changed
                query.return_value = [row]
                with self.assertRaises(security.PolicyMismatch):
                    security.state("project", "1")

    def test_redaction(self):
        with patch("subprocess.check_output", return_value=b"fixture-marker"):
            with self.assertRaises(security.PolicyMismatch):
                security.check_logs("1|fixture-marker")

    def test_report_round_trip(self):
        # This one-use CI identity is unrelated to the local recipient.
        with tempfile.TemporaryDirectory() as folder:
            identity = str(Path(folder) / "fixture")
            security.command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", identity)
            recipient = Path(identity + ".pub").read_text().strip()
            report = dict(detail="fixture-marker")
            data = security.encrypt(report, recipient)
            self.assertNotIn(b"fixture-marker", data)
            opened = security.command("age", "-d", "-i", identity, data=data)
            self.assertEqual(json.loads(opened), report)
            self.assertEqual(len(opened), 8192)
            with self.assertRaises(ValueError):
                security.encrypt(report, recipient + "\n" + recipient)
            # A bad recipient must stop the job before any Coolify instance starts.
            security.encrypt({}, Path("ci/reports.pub").read_text().strip())

    def test_blocked_output_and_encryption_failure(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "PRIVATE_CHECKS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_ACTIONS": "true",
            "RUNNER_TEMP": folder, "PROFILE": "fixture", "DIGEST": "image", "GITHUB_SHA": "revision",
            "GITHUB_RUN_ID": "1", "GITHUB_OUTPUT": folder + "/outputs", "PREPARED": "no",
        }):
            root = Path(folder)
            with patch.object(security, "encrypt", side_effect=ValueError):
                with self.assertRaises(ValueError):
                    security.main()
            self.assertEqual(list(root.iterdir()), [])
            security.main()
            self.assertEqual((root / "outputs").read_text(), "fixture=review\n")
            artifact = (root / "fixture.age").read_bytes()
            self.assertTrue(artifact.startswith(b"age-encryption.org/v1\n"))
            self.assertNotIn(b"Runner preparation", artifact)
