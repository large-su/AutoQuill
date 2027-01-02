"""Rollback crosses the real HTTP, planning, checksum and stage boundaries in an isolated data root."""
import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import requests

from core import paths, updater, update_stage as stage, version
from core.rollback_catalog import ROLLBACK_CATALOG
from webui import update_api as api


PACKAGE = b"test historical installer"
SHA = hashlib.sha256(PACKAGE).hexdigest()


def release(target="7.2.0", **extra):
    payload = api._release_payload_for(target)
    payload["assets"][0].update(size=len(PACKAGE), digest="sha256:" + SHA)
    payload["assets"][1].update(size=64)
    payload.update(extra)
    return payload


class RollbackTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="aq_rollback_")
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.install = self.root / "install"
        self.install.mkdir()
        self.data = self.root / "data root"
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(paths, "DATA_ROOT", str(self.data)))
        stack.enter_context(mock.patch.object(version, "VERSION", "7.3.0"))
        self.current_dir = stack.enter_context(mock.patch.object(
            updater, "current_install_dir", return_value=str(self.install)))
        stack.enter_context(mock.patch.dict(api._dl, running=False))
        stack.enter_context(mock.patch.object(updater, "ROLLBACK_CATALOG", {}))
        self.real_github = api._github_releases
        self.github = stack.enter_context(mock.patch.object(api, "_github_releases"))
        self.spawn = stack.enter_context(mock.patch.object(
            api, "_spawn_detached_host", return_value=(True, "ok")))
        self.quit = stack.enter_context(mock.patch.object(api, "_request_app_quit", return_value=True))
        self.threads = stack.enter_context(mock.patch.object(api, "threading"))
        app = FastAPI()
        app.include_router(api.router)
        self.client = stack.enter_context(TestClient(app))

    def post(self, target="7.2.0", **kwargs):
        return self.client.post("/api/update/rollback", json={"version": target, **kwargs}).json()

    def test_v8_catalog_includes_the_last_v7_installer_and_excludes_self(self):
        with mock.patch.object(updater, "ROLLBACK_CATALOG", ROLLBACK_CATALOG):
            self.assertEqual(updater.catalog_versions("8.0.0")[0], "7.3.1")
            plan = updater.build_catalog_rollback_plan("7.3.1", "8.0.0")
            self.assertFalse(plan.error)
            self.assertEqual(plan.installer_name, "AutoQuill-Setup-7.3.1.exe")
            self.assertEqual(plan.installer_size, 44704226)
            self.assertEqual(plan.sha256, "429744460ed73b3df5aa6d78ddb90f1da55d8781784c75bde2a4c25b1710f475")
            self.assertNotIn("7.3.1", updater.catalog_versions("7.3.1"))

    def test_history_filters_unverifiable_releases_and_sorts_by_version(self):
        bad_url, bad_sha, no_hash = release("7.2.1"), release("7.2.2"), release("7.2.3")
        bad_url["assets"][0]["browser_download_url"] = "https://other.invalid/setup.exe"
        bad_sha["assets"][1]["browser_download_url"] += "?other"
        no_hash["assets"] = [no_hash["assets"][0]]
        no_hash["assets"][0].pop("digest")
        incomplete = release("7.2.8")
        incomplete["assets"][0]["state"] = "starter"
        self.github.return_value = [
            release("7.1.0"), release("7.0.1"), release("7.2.0"), release("7.2.0"),
            release("6.9.0"), release("6.10.0"), release("5.0.5"), release("5.0.4"),
            release("7.3.0"), release("7.4.0"), release("7.2.4", prerelease=True),
            release("7.2.5", draft=True), release("7.2.6-beta"), release("7.2.7", assets=[]),
            bad_url, bad_sha, no_hash, incomplete, None,
        ]
        got = self.client.get("/api/update/rollback/versions").json()
        self.assertEqual(got["versions"], ["7.2.0", "7.1.0", "7.0.1", "6.10.0", "6.9.0", "5.0.5"])
        self.assertEqual(got["current"], "7.3.0")
        self.threads.Thread.assert_not_called()

    def test_no_confirmation_source_tree_bad_targets_or_busy_never_fetch(self):
        self.assertFalse(self.post()["ok"])
        for target in ("7.3.0", "8.0.0", "7.2", "7.1.0-beta", "v7.1.0", "../7.1.0", "5.0.4"):
            with self.subTest(target=target):
                self.assertFalse(self.post(target, confirmed=True)["ok"])
        self.current_dir.return_value = None
        self.assertFalse(self.post(confirmed=True)["ok"])
        self.assertFalse(self.client.get("/api/update/rollback/versions").json()["ok"])
        self.current_dir.return_value = str(self.install)
        stage.update(stage=stage.STAGE_APPLYING)
        self.assertFalse(self.post(confirmed=True)["ok"])
        self.github.assert_not_called()
        self.threads.Thread.assert_not_called()

    def test_tag_rechecked_and_bad_hash_or_changed_release_fail_closed(self):
        with mock.patch("requests.get") as get:
            get.return_value.text = "0" * 64
            for payload in (release("7.1.0"), release(prerelease=True), release(draft=True),
                            release(assets=[]), release()):
                self.github.return_value = payload
                self.assertFalse(self.post(confirmed=True)["ok"])
            self.assertEqual(get.call_count, 1)
        self.threads.Thread.assert_not_called()
        self.quit.assert_not_called()

    def test_github_rate_limit_uses_pinned_official_package_and_rejects_corrupt_bytes(self):
        self.github.side_effect = self.real_github
        response = requests.Response()
        response.status_code = 403
        with mock.patch.object(updater, "ROLLBACK_CATALOG", ROLLBACK_CATALOG), \
                mock.patch("requests.get", return_value=response) as get:
            listed = self.client.get("/api/update/rollback/versions").json()
            self.assertEqual(listed["source"], "catalog")
            self.assertEqual(listed["versions"][:4], ["7.2.0", "7.1.0", "7.0.1", "7.0.0"])
            self.assertFalse(self.post("6.11.0", confirmed=True)["ok"])
            self.assertTrue(self.post("7.2.0", confirmed=True)["ok"])
            self.assertEqual(get.call_count, 3)
        job = self.threads.Thread.call_args.kwargs
        plan, auto_install = job["args"]
        self.assertTrue(auto_install)
        self.assertEqual(plan.installer_url, "https://github.com/large-su/AutoQuill/releases/"
                                             "download/v7.2.0/AutoQuill-Setup-7.2.0.exe")
        self.assertEqual(plan.installer_size, ROLLBACK_CATALOG["7.2.0"]["size"])
        self.assertEqual(plan.sha256, ROLLBACK_CATALOG["7.2.0"]["sha256"])
        self.assertEqual(plan.sha_sources, ("catalog",))
        Path(plan.dest).write_bytes(b"corrupt")
        with mock.patch.object(updater, "download", return_value={"ok": True, "bytes": 7}):
            job["target"](*job["args"])
        self.assertEqual(stage.load()["stage"], stage.STAGE_FAILED)
        self.assertFalse(Path(plan.dest).exists())
        self.spawn.assert_not_called()
        self.quit.assert_not_called()

    def test_catalog_never_overrides_withdrawal_or_conflicting_published_checksum(self):
        updater.ROLLBACK_CATALOG["7.2.0"] = {"size": len(PACKAGE), "sha256": SHA}
        self.github.side_effect = self.real_github
        response = requests.Response()
        response.status_code = 404
        with mock.patch("requests.get", return_value=response):
            self.assertFalse(self.post(confirmed=True)["ok"])
        self.github.side_effect = None
        self.github.return_value = release()
        self.github.return_value["assets"][0].pop("digest")
        with mock.patch("requests.get") as get:
            get.return_value.text = "0" * 64
            self.assertFalse(self.post(confirmed=True)["ok"])
        self.threads.Thread.assert_not_called()

    def test_confirmed_rollback_verifies_then_hands_off_only_selected_version(self):
        self.github.return_value = release("7.1.0")
        with mock.patch("requests.get") as get:
            get.return_value.text = SHA
            got = self.post("7.1.0", confirmed=True)
        self.assertTrue(got["ok"], got)
        self.github.assert_called_once_with("/tags/v7.1.0")
        job = self.threads.Thread.call_args.kwargs
        plan, auto_install = job["args"]
        self.assertTrue(auto_install)
        self.assertEqual(plan.sha_sources, ("asset", "digest"))
        self.assertEqual(plan.installer_url, release("7.1.0")["assets"][0]["browser_download_url"])
        Path(plan.dest).write_bytes(PACKAGE)
        with mock.patch.object(updater, "download", return_value={"ok": True, "bytes": len(PACKAGE)}), \
                mock.patch.object(api, "_relaunch_exe", return_value=str(self.install / "AutoQuill.exe")), \
                mock.patch.object(updater, "powershell_apply_command", return_value=["host"]) as command:
            job["target"](*job["args"])
        self.assertEqual(command.call_args.kwargs["expected_version"], "7.1.0")
        self.assertEqual(command.call_args.kwargs["expected_sha256"], SHA)
        self.assertEqual(command.call_args.args[2], str(self.install))
        state = stage.load()
        self.assertEqual((state["operation"], state["stage"]), ("rollback", stage.STAGE_APPLYING))
        self.spawn.assert_called_once()
        self.quit.assert_called_once()

    def test_newer_running_version_does_not_mask_failed_rollback(self):
        stage.update(stage=stage.STAGE_FAILED, operation="rollback", version="7.2.0",
                     install_dir=str(self.install), error="interrupted")
        self.assertEqual(api.api_update_status()["stage"], stage.STAGE_FAILED)
        with mock.patch.object(version, "VERSION", "7.2.0"):
            self.assertEqual(api.api_update_status()["stage"], stage.STAGE_DONE)

    def test_interrupted_rollback_requires_fresh_confirmation_and_never_auto_resumes(self):
        for previous in (stage.STAGE_DOWNLOADING, stage.STAGE_STAGED):
            stage.update(stage=previous, operation="rollback", version="7.1.0", auto_install=True,
                         current="7.3.0", install_dir=str(self.install))
            with mock.patch.dict(api._dl, running=True, version="7.1.0"):
                self.assertEqual(api.api_update_status()["stage"], previous)
                self.assertFalse(api.api_update_cleanup()["ok"])
                self.assertFalse(self.post(confirmed=True)["ok"])
            self.assertEqual(api.api_update_status()["stage"], stage.STAGE_FAILED)
        self.github.assert_not_called()
        self.spawn.assert_not_called()
        self.quit.assert_not_called()

    def test_update_and_public_apply_cannot_install_old_or_rollback_payloads(self):
        with mock.patch.object(api, "_current_release", return_value={"has_update": True, "latest": "7.4.0"}), \
                mock.patch.object(api, "_fetch_release_payload", return_value=release()):
            self.assertFalse(api.api_update_download(auto_install=True)["ok"])
        self.threads.Thread.assert_not_called()
        for operation in ("update", "rollback"):
            stage.update(stage=stage.STAGE_STAGED, operation=operation, version="7.2.0",
                         current="7.3.0", auto_install=True)
            self.assertFalse(self.client.post("/api/update/apply?rollback_version=7.2.0").json()["ok"])
            self.assertEqual(stage.load()["stage"], stage.STAGE_STAGED)
        self.spawn.assert_not_called()
        self.quit.assert_not_called()
