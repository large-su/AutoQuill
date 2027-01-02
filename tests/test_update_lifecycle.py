"""Update handoff must mean the worker started, with isolated runtime state."""
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import paths, update_stage as stage
from webui import update_api
from tests import isolated_data_dir


class UpdateLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aq_lifecycle_")
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.object(paths, "DATA_ROOT", str(self.root)))
        self.enterContext(isolated_data_dir(self.root))

    def test_status_does_not_fail_an_active_install(self):
        stage.update(stage=stage.STAGE_APPLYING, host_pid=os.getpid())
        status = update_api.api_update_status()
        self.assertEqual(status["stage"], stage.STAGE_APPLYING)
        self.assertEqual(stage.load()["stage"], stage.STAGE_APPLYING)

    def test_security_failure_blocks_identical_update_before_downloading(self):
        package_hash = "c" * 64
        plan = update_api.updater.UpdatePlan(version="8.0.0", sha256=package_hash)
        for reason in ("无法成功完成操作，因为文件包含病毒或潜在的垃圾软件。",
                       "The file contains a virus or potentially unwanted software."):
            stage.update(stage="failed", phase="failed", version=plan.version,
                         sha256=package_hash, error=reason)
            with mock.patch.object(update_api.threading, "Thread") as worker, \
                    mock.patch.dict(update_api._dl, running=False):
                reply = update_api._start_download(plan, auto_install=True)
                self.assertFalse(reply["ok"])
                worker.assert_not_called()
                self.assertIn("保护历史", reply["message"])
                self.assertEqual(stage.load()["sha256"], package_hash)
                self.assertEqual(update_api.api_update_status()["phase"], "security_blocked")

    def test_distinct_release_is_not_blocked_by_an_older_security_failure(self):
        stage.update(stage="failed", phase="security_blocked", version="8.0.0", sha256="a" * 64)
        plan = update_api.updater.UpdatePlan(version="8.0.1", sha256="b" * 64)
        with mock.patch.object(update_api.threading, "Thread") as worker, \
                mock.patch.dict(update_api._dl, running=False):
            self.assertTrue(update_api._start_download(plan, auto_install=True)["ok"])
            worker.return_value.start.assert_called_once()

    def test_matching_manifest_does_not_erase_security_failure_or_allow_same_binary(self):
        stage.update(stage="failed", phase="security_blocked", version="8.0.0",
                     install_dir=str(self.root), sha256="a" * 64)
        status = stage.reconcile(stage.load(), "8.0.0", str(self.root), False)
        self.assertEqual(status["stage"], "failed")
        plan = update_api.updater.UpdatePlan(version="8.0.1", sha256="A" * 64)
        with mock.patch.object(update_api.threading, "Thread") as worker, \
                mock.patch.dict(update_api._dl, running=False):
            self.assertFalse(update_api._start_download(plan, auto_install=False)["ok"])
            worker.assert_not_called()

    def test_manual_bootstrap_reconciles_old_broken_update(self):
        from core.version import VERSION
        for old_stage in (stage.STAGE_STAGED, stage.STAGE_APPLYING, stage.STAGE_FAILED):
            with self.subTest(old_stage=old_stage):
                stage.update(stage=old_stage, version="1.0.0", operation="update",
                             install_dir=str(self.root), host_pid=0, error="old failure")
                with mock.patch.object(update_api.updater, "current_install_dir",
                                       return_value=str(self.root)):
                    status = update_api.api_update_status()
                self.assertEqual(status["stage"], stage.STAGE_DONE)
                self.assertEqual(status["installed_version"], VERSION)
                self.assertEqual(status["error"], "")

    def test_old_running_version_does_not_claim_new_update_installed(self):
        stage.update(stage=stage.STAGE_STAGED, version="99.0.0", operation="update",
                     install_dir=str(self.root), host_pid=0)
        with mock.patch.object(update_api.updater, "current_install_dir", return_value=str(self.root)):
            status = update_api.api_update_status()
        self.assertEqual(status["stage"], stage.STAGE_STAGED)

    def test_interrupted_update_does_not_lock_cleanup_after_restart(self):
        stage.update(stage=stage.STAGE_DOWNLOADING, version="99.0.0", install_dir=str(self.root))
        with mock.patch.object(update_api.updater, "current_install_dir", return_value=str(self.root)):
            with mock.patch.dict(update_api._dl, running=True):
                self.assertEqual(update_api.api_update_status()["stage"], stage.STAGE_DOWNLOADING)
            with update_api._apply_lock:
                self.assertEqual(update_api.api_update_status()["stage"], stage.STAGE_DOWNLOADING)
            status = update_api.api_update_status()
            self.assertEqual(status["stage"], stage.STAGE_FAILED)
            self.assertIn("中断", status["error"])
            self.assertTrue(update_api.api_update_cleanup()["ok"])
            self.assertEqual(stage.load()["stage"], stage.STAGE_IDLE)

    def test_status_must_not_overwrite_a_newer_host_result(self):
        stage.update(stage=stage.STAGE_APPLYING, host_pid=10101, attempt_id="first")
        old = stage.load()
        stage.update(stage=stage.STAGE_DONE, phase="verified", installed_version="8.0.0")
        result = stage.reconcile(old, "7.3.1", str(self.root), False)
        self.assertEqual((result["stage"], result["phase"]), (stage.STAGE_DONE, "verified"))
        self.assertEqual(result, stage.load())

    def test_legacy_state_with_bom_and_mixed_types(self):
        state = dict(stage=stage.STAGE_APPLYING, host_pid=str(os.getpid()), installer=[],
                     install_dir={}, error=None, updated_at="2026-12-22T12:34:56+08:00")
        stage.stage_file().write_text(json.dumps(state), encoding="utf-8-sig")
        status = update_api.api_update_status()
        self.assertEqual(status["stage"], stage.STAGE_APPLYING)
        self.assertEqual(status["host_pid"], os.getpid())
        self.assertFalse(status["installer_exists"])
        stage.stage_file().write_text(json.dumps({"stage": [], "installer": "a\0b"}))
        self.assertEqual(update_api.api_update_status()["stage"], stage.STAGE_IDLE)

    def test_empty_installer_is_never_the_working_directory(self):
        stage.update(stage=stage.STAGE_STAGED, installer="")
        self.assertIsNone(stage.staged_installer())

    @unittest.skipUnless(os.name == "nt", "Windows WMI process handoff")
    def test_spawn_means_actual_worker_ran(self):
        # No installation or quitting: a finite worker writes a distinct marker.
        marker = self.root / "worker-started.txt"
        script = ("[IO.File]::WriteAllText('%s', 'started'); "
                  "$r=@{pid=$PID;token=$env:AQ_UPDATE_TOKEN}|ConvertTo-Json; "
                  "[IO.File]::WriteAllText($env:AQ_UPDATE_READY_FILE,$r)") % marker
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive",
               "-EncodedCommand", encoded]
        ok, detail = update_api._spawn_detached_host(cmd, stage.log_file())
        deadline = time.monotonic() + 4
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(ok, detail)
        self.assertTrue(marker.exists(), "reported ready but worker never ran")


if __name__ == "__main__":
    unittest.main()
