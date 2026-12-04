import os
import shutil
import subprocess
import tempfile

import yaml
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / folder)
                for folder in ("pr-watcher", "argocd")]
import argocd_manager as manager
from kubernetes.client.rest import ApiException
from manifest_parser import extract_primary_service
from render import normalize


class ComposeTests(unittest.TestCase):
    def test_container_ports(self):
        for port in ("127.0.0.1:8080:8000", "8080:8000", {"published": 8080, "target": 8000}, 8000):
            compose = {"services": {"api": {"image": "example/api:sha", "ports": [port]}}}
            self.assertEqual(extract_primary_service(compose)["port"], "8000")
            self.assertEqual(normalize(compose)["services"]["api"]["ports"], ["8000"])

    def test_reject_unsupported_or_unresolved(self):
        for extra in ({"build": "."}, {"volumes": ["/:/host"]}, {"privileged": True},
                      {"environment": {"TOKEN": "${TOKEN}"}}, {"environment": ["TOKEN"]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                normalize({"services": {"api": {"image": "api:sha", **extra}}})

    @unittest.skipUnless(shutil.which("kompose"), "Kompose binary not on PATH")
    def test_real_conversion_is_deterministic(self):
        renderer = Path(__file__).resolve().parents[1] / "argocd" / "render.py"
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "docker-compose.yaml").write_text(
                "services:\n  api:\n    image: example/api:sha\n    ports: ['8080:8000']\n"
                "  worker:\n    image: example/worker:sha\n")
            outputs = [subprocess.check_output([sys.executable, str(renderer)], cwd=directory)
                       for _ in range(2)]
        self.assertEqual(outputs[0], outputs[1])
        resources = list(yaml.safe_load_all(outputs[0]))
        self.assertEqual([r["kind"] for r in resources].count("Deployment"), 2)
        service = next(r for r in resources if r["kind"] == "Service")
        self.assertEqual(service["spec"]["ports"][0]["targetPort"], 8000)
        for deployment in (r for r in resources if r["kind"] == "Deployment"):
            self.assertFalse(deployment["spec"]["template"]["spec"]["automountServiceAccountToken"])

    def test_multiple_services(self):
        spec = {"services": {"api": {"image": "api:sha", "ports": [8000]},
                              "db": {"image": "postgres:17"}}}
        self.assertEqual(set(normalize(spec)["services"]), {"api", "db"})


@patch.dict(os.environ, {"SHADOW_ALLOWED_REPOS": "owner/repo", "ARGOCD_SYNC_TIMEOUT": "1"})
class LifecycleTests(unittest.TestCase):
    revision = "a" * 40

    def test_isolation_and_policy(self):
        app = manager.application("owner/repo", 1, self.revision)
        self.assertNotEqual(manager.application_name("owner/repo", 1), manager.application_name("other/repo", 1))
        self.assertTrue(app["spec"]["syncPolicy"]["automated"]["prune"])
        self.assertEqual(app["spec"]["source"]["targetRevision"], self.revision)
        with self.assertRaises(ValueError):
            manager.application("other/repo", 1, self.revision)
        with self.assertRaises(ValueError):
            manager.application("owner/repo", 1, "main")

    def test_create_then_health(self):
        ready = manager.application("owner/repo", 1, self.revision)
        ready["status"] = {"sync": {"revision": self.revision, "status": "Synced"},
                           "health": {"status": "Healthy"}}
        connection = Mock()
        connection.get_namespaced_custom_object.side_effect = [ApiException(status=404), ready]
        with patch.object(manager, "api", return_value=connection):
            url = manager.sync_shadow("owner/repo", 1, self.revision, "api", "8000")
        connection.create_namespaced_custom_object.assert_called_once()
        self.assertIn("api.shadow-", url)

    def test_update_and_superseded_revision(self):
        old = manager.application("owner/repo", 1, "b" * 40)
        connection = Mock()
        connection.get_namespaced_custom_object.return_value = old
        with patch.object(manager, "api", return_value=connection), self.assertRaisesRegex(RuntimeError, "superseded"):
            manager.sync_shadow("owner/repo", 1, self.revision, "api", "8000")
        connection.patch_namespaced_custom_object.assert_called_once()

    def test_timeout_does_not_activate(self):
        connection = Mock()
        connection.get_namespaced_custom_object.return_value = manager.application("owner/repo", 1, self.revision)
        with patch.object(manager, "api", return_value=connection), patch.object(manager.time, "monotonic", side_effect=[0, 2]):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                manager.sync_shadow("owner/repo", 1, self.revision, "api", "8000")

    def test_delete_idempotent_but_errors_propagate(self):
        connection = Mock()
        with patch.object(manager, "api", return_value=connection):
            connection.delete_namespaced_custom_object.side_effect = ApiException(status=404)
            manager.delete_shadow("owner/repo", 1)
            connection.delete_namespaced_custom_object.side_effect = ApiException(status=403)
            with self.assertRaises(ApiException):
                manager.delete_shadow("owner/repo", 1)


if __name__ == "__main__":
    unittest.main()
