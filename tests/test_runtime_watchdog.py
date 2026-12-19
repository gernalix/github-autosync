from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import runtime_watchdog as watchdog
import systemd_runtime as units


class RuntimeWatchdogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(mock.patch.object(watchdog, "STATE_DIR", self.root))
        self.enterContext(mock.patch.object(watchdog.time, "time", return_value=100000))
        self.inspect = self.enterContext(mock.patch.object(
            watchdog.local_drift, "inspect_checkout", return_value={"status": "current"}))
        self.plan = self.enterContext(mock.patch.object(units, "changes", return_value=[]))
        self.refresh = self.enterContext(mock.patch.object(units, "refresh"))
        self.timer = dict(Id=watchdog.TIMER, ActiveState="active", LoadState="loaded",
                          UnitFileState="enabled", NextElapseUSecRealtime="@103000",
                          LastTriggerUSec="@99400", ActiveEnterTimestamp="@60000",
                          Triggers=watchdog.SERVICE, NeedDaemonReload="no")
        self.job = dict(Id=watchdog.SERVICE, Type="oneshot", LoadState="loaded",
                        ActiveState="inactive", Result="success", NeedDaemonReload="no",
                        ExecMainExitTimestamp="@99410")
        self.calls = []
        self.runner = self.enterContext(mock.patch.object(watchdog, "run", side_effect=self.manager))

    def manager(self, cmd, **kwargs):
        self.assertEqual(cmd[:2], ["systemctl", "--user"])
        self.assertLessEqual(kwargs["timeout"], 30)
        action = cmd[2:]
        self.calls.append(action)
        stdout = ""
        if action[0] == "show":
            self.assertEqual(action[-2:], [watchdog.TIMER, watchdog.SERVICE])
            stdout = "\n\n".join("\n".join(f"{k}={v}" for k, v in d.items())
                                 for d in (self.timer, self.job)) + "\n"
        elif action == ["daemon-reload"]:
            for unit in (self.timer, self.job):
                unit["NeedDaemonReload"] = "no"
                if unit.get("LoadState") == "not-found":
                    unit["LoadState"] = "loaded"
        elif action in (["enable", "--now", watchdog.TIMER], ["start", watchdog.TIMER],
                        ["restart", watchdog.TIMER]):
            self.timer.update(ActiveState="active", UnitFileState="enabled", NextElapseUSecRealtime="@103000")
        else:
            self.assertEqual(action, ["start", "--no-block", watchdog.SERVICE])
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    def test_healthy_means_one_local_read(self):
        result = watchdog.repair()
        self.assertEqual(("ok", "healthy", []), (result["status"], result["reason"], result["actions"]))
        self.assertEqual([x[0] for x in self.calls], ["show"])
        self.inspect.assert_not_called()
        self.refresh.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_restores_only_stopped_timer_then_reads_back(self):
        self.timer["ActiveState"] = "inactive"
        self.assertEqual(watchdog.repair()["actions"], ["start-timer"])
        self.assertEqual([x[0] for x in self.calls], ["show", "start", "show"])
        self.assertEqual(watchdog.repair()["actions"], [])
        self.refresh.assert_not_called()

    def test_disabled_timer_and_overdue_schedule(self):
        self.timer.update(UnitFileState="disabled", ActiveState="failed")
        self.assertEqual(watchdog.repair()["actions"], ["enable-timer"])
        self.timer["NextElapseUSecRealtime"] = "@99000"
        self.assertEqual(watchdog.repair()["actions"], ["rearm-timer"])
        self.assertEqual(watchdog.repair()["actions"], [])

    def test_masked_or_unknown_or_wrong_trigger_is_never_repaired(self):
        for fault in (dict(UnitFileState="masked"), dict(LoadState="error"),
                      dict(Triggers="unrelated.service"), dict(NextElapseUSecRealtime="unexpected")):
            with self.subTest(fault=fault), mock.patch.dict(self.timer, fault):
                self.assertEqual(watchdog.repair()["status"], "blocked")
        self.assertTrue(all(x[0] == "show" for x in self.calls))

    def test_missing_units_restore_only_on_verified_checkout(self):
        self.plan.return_value = [Path(watchdog.TIMER)]
        self.refresh.return_value = [watchdog.TIMER]
        for checkout in ({"status": "drift", "dirty": True}, {"status": "unknown"},
                         {"status": "drift", "reason": "wrong-branch"}):
            self.inspect.return_value = checkout
            self.assertEqual(watchdog.repair()["status"], "blocked")
        self.refresh.assert_not_called()
        self.inspect.return_value = {"status": "current"}
        self.assertEqual(watchdog.repair()["actions"], ["restore-units", "reload"])
        self.assertEqual([x[0] for x in self.calls], ["daemon-reload", "show"])

    def test_pending_dropin_leaves_the_coordinated_reload_to_its_writer(self):
        for unit in (self.timer, self.job):
            with mock.patch.dict(unit, NeedDaemonReload="yes"):
                for _ in range(2):
                    result = watchdog.repair()
                    self.assertEqual((result["status"], result["reason"], result["actions"]),
                                     ("ok", "reload-pending", []))
        self.assertEqual(watchdog.repair()["reason"], "healthy")
        self.assertEqual([cmd[0] for cmd in self.calls], ["show"] * 5)
        self.inspect.assert_not_called()
        self.refresh.assert_not_called()

    def test_pending_dropin_does_not_hide_faults_or_start_with_unreviewed_settings(self):
        for unit, fault in ((self.timer, dict(ActiveState="failed")),
                            (self.timer, dict(NextElapseUSecRealtime="")),
                            (self.timer, dict(UnitFileState="masked")),
                            (self.job, dict(LoadState="error")),
                            (self.job, dict(ActiveState="failed", Result="timeout")),
                            (self.job, dict(ExecMainExitTimestamp="@90000"))):
            with (self.subTest(fault=fault), mock.patch.dict(self.job, NeedDaemonReload="yes"),
                  mock.patch.dict(unit, fault)):
                result = watchdog.repair()
                self.assertEqual((result["status"], result["actions"]), ("blocked", []))
        self.assertTrue(all(c[0] == "show" for c in self.calls))
        self.job.update(ActiveState="failed", Result="timeout")
        self.assertEqual(watchdog.repair()["actions"], ["start-service"])

    def test_lost_manager_definition_after_an_interrupted_repair(self):
        self.job.update(LoadState="not-found", NeedDaemonReload="yes")
        self.assertEqual(watchdog.repair()["actions"], ["reload"])
        self.assertEqual([cmd[0] for cmd in self.calls], ["show", "daemon-reload", "show"])
        self.inspect.assert_called_once()
        self.refresh.assert_not_called()

    def test_missing_definition_and_separate_staged_change_block_repair(self):
        self.job.update(LoadState="not-found", NeedDaemonReload="yes")
        for value in ("yes", "unknown", ""):
            with mock.patch.dict(self.timer, NeedDaemonReload=value):
                result = watchdog.repair()
                self.assertEqual((result["status"], result["actions"]), ("blocked", []))
        self.inspect.assert_not_called()
        self.assertEqual([cmd[0] for cmd in self.calls], ["show"] * 3)

    def test_new_dropin_during_recovery_suppresses_the_request(self):
        self.job.update(ActiveState="failed", Result="timeout")

        def staged(*args):
            self.job["NeedDaemonReload"] = "yes"
            return {"status": "current"}

        self.inspect.side_effect = staged
        self.assertEqual(watchdog.repair()["reason"], "state-changed")
        self.assertEqual([cmd[0] for cmd in self.calls], ["show", "show"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_exit_failure_cannot_create_a_provider_retry_loop(self):
        self.job.update(ActiveState="failed", Result="exit-code", ExecMainExitTimestamp="@90000")
        for _ in range(3):
            self.assertEqual(watchdog.repair()["reason"], "failed-awaiting-scheduled-retry")
        self.assertTrue(all(x[0] == "show" for x in self.calls))
        self.inspect.assert_not_called()

    def test_abnormal_termination_allows_one_bounded_request(self):
        self.job.update(ActiveState="failed", Result="timeout")
        self.assertEqual(watchdog.repair()["actions"], ["start-service"])
        self.job["ExecMainExitTimestamp"] = "@100001"
        self.assertEqual(watchdog.repair()["reason"], "recovery-already-requested")
        self.assertEqual(sum(cmd[0] == "start" for cmd in self.calls), 1)
        self.assertNotIn(["reset-failed", watchdog.SERVICE], self.calls)

    def test_missed_run_recovers_without_restarting_an_active_or_imminent_service(self):
        self.timer["LastTriggerUSec"] = "@90000"
        self.job["ExecMainExitTimestamp"] = "@90010"
        for state in ("activating", "active", "deactivating"):
            with mock.patch.dict(self.job, ActiveState=state):
                self.assertEqual(watchdog.repair()["actions"], [])
        with mock.patch.dict(self.timer, NextElapseUSecRealtime="@100090"):
            self.assertEqual(watchdog.repair()["actions"], [])
        self.assertEqual(watchdog.repair()["reason"], "recover-missed-run")
        self.assertEqual(sum(cmd[0] == "start" for cmd in self.calls), 1)

    def test_boot_grace_and_concurrent_completion(self):
        self.job["ExecMainExitTimestamp"] = ""
        self.timer.update(ActiveEnterTimestamp="@99900", LastTriggerUSec="")
        self.assertEqual(watchdog.repair()["actions"], [])
        self.timer["ActiveEnterTimestamp"] = "@90000"
        def completed(*args):
            self.job["ExecMainExitTimestamp"] = "@99999"
            return {"status": "current"}
        self.inspect.side_effect = completed
        self.assertEqual(watchdog.repair()["reason"], "state-changed")
        self.assertTrue(all(c[0] == "show" for c in self.calls))

    def test_bad_reply_or_manager_error_fails_without_mutating(self):
        self.runner.side_effect = None
        self.runner.return_value = subprocess.CompletedProcess([], 0, "redacted", "")
        self.assertEqual(watchdog.repair()["status"], "blocked")
        self.runner.side_effect = subprocess.TimeoutExpired(["systemctl"], 25)
        self.assertEqual(watchdog.repair()["status"], "blocked")
        self.refresh.assert_not_called()

    def test_watchdog_units_are_local_bounded_and_persistent(self):
        service = (units.SOURCE / "github-autosync-watchdog.service").read_text()
        timer = (units.SOURCE / "github-autosync-watchdog.timer").read_text()
        self.assertIn("runtime_watchdog.py --repair", service)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", service)
        self.assertNotIn("network-online.target", service)
        self.assertIn("TimeoutStartSec=4min", service)
        self.assertIn("OnUnitInactiveSec=5min", timer)
        self.assertIn("Persistent=true", timer)


class RuntimeFilesTests(unittest.TestCase):
    def test_migrate_only_exact_legacy_override_and_preserve_local_settings(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            old = root / units.OLD_TIMER
            old.parent.mkdir()
            old.write_bytes(units.OLD_CONTENT)
            extra = old.with_name("99-operator.conf")
            extra.write_text("[Timer]\nAccuracySec=3s\n")
            self.assertEqual(len(units.refresh(root)), 5)
            self.assertFalse(old.exists())
            self.assertEqual(old.with_suffix(".conf.before-hourly").read_bytes(), units.OLD_CONTENT)
            self.assertEqual(extra.read_text(), "[Timer]\nAccuracySec=3s\n")
            self.assertEqual(units.refresh(root), [])
            old.write_text("owner change")
            self.assertEqual(units.refresh(root), [])
            self.assertEqual(old.read_text(), "owner change")
            (root / watchdog.SERVICE).unlink()
            self.assertEqual(units.refresh(root), [watchdog.SERVICE])

    def test_mask_or_conflicting_backup_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            timer = root / watchdog.TIMER
            timer.symlink_to(os.devnull)
            with self.assertRaises(OSError):
                units.refresh(root)
            timer.unlink()
            old = root / units.OLD_TIMER
            old.parent.mkdir()
            old.write_bytes(units.OLD_CONTENT)
            old.with_suffix(".conf.before-hourly").write_text("different")
            with self.assertRaises(OSError):
                units.refresh(root)
            self.assertTrue(old.is_file())
            self.assertFalse(timer.exists())

    def test_watchdog_and_installer_share_a_lock(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "runtime-watchdog.lock"
            with units.WatchdogLock(path):
                with self.assertRaises(BlockingIOError), units.WatchdogLock(path):
                    self.fail("concurrent writer")
            with units.WatchdogLock(path):
                pass
