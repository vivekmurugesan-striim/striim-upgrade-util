"""End-to-end tests against the simulated host."""
import glob
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fakes import make_env, run_cli  # noqa: E402

NEW = "5.4.2.2"
COMMON = ["--assume-yes", "--no-color", "--operator", "tester", "--ticket", "CHG-1"]
URL = "https://example.test/striim-node-5.4.2.2-Linux.deb"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fake, self.cfg = make_env(self._tmp.name)
        self.fake.remote[URL] = NEW

    def run_phase(self, phase, *extra):
        return run_cli(self.cfg, "run", "--phase", phase, "--deb-name", "striim-node-5.4.2.2-Linux.deb",
                       "--deb-source", URL, *COMMON, *extra)

    def state(self):
        return json.loads(Path(self.cfg.state_dir / "state_testhost.json").read_text())

    def reports(self, ext):
        return sorted(glob.glob(str(self.cfg.report_dir / ("*." + ext))))

    def cmds(self, *prefix):
        return [c for c in self.fake.calls if c[:len(prefix)] == list(prefix)]


class HappyPath(Base):
    def test_full_upgrade_single_node(self):
        self.assertEqual(self.run_phase("full", "--mdr-node"), 0)
        f = self.fake
        self.assertEqual(f.pkg, {"version": NEW, "status": "ii"})
        self.assertEqual(f.svc, "active")
        # config restored from the ORIGINAL (not the package default) and owned by striim
        self.assertIn("ORIGINAL-CONF", (f.home / "conf" / "startUp.properties").read_text())
        self.assertEqual(f.owners[str(f.home / "conf" / "sks.p12")], ("striim", "striim"))
        # backup sealed, with hidden dir and manifest
        bk = self.cfg.backup_path
        self.assertTrue((bk / ".striim" / "hidden.dat").exists())
        self.assertTrue(Path(str(bk) + ".manifest.json").exists())
        # mdr export taken, copy stored
        self.assertTrue(list(self.cfg.artifact_dir.glob("mdr_export_*.json")))
        st = self.state()
        for k in ("backup", "package", "remove_old", "install_new", "mdr_upgrade", "start_service", "post_checks"):
            self.assertEqual(st["steps"][k]["status"], "done", k)
        # ordering guarantee: service start is the very last mutating action
        order = [c[:2] for c in f.calls if c[0] in ("dpkg", "systemctl") and c[1] in ("--remove", "-i", "start", "stop")]
        self.assertEqual(order[0], ["systemctl", "stop"])
        self.assertLess(order.index(["dpkg", "--remove"]), order.index(["dpkg", "-i"]))
        self.assertLess(order.index(["dpkg", "-i"]), order.index(["systemctl", "start"]))

    def test_reports_and_logs_written(self):
        self.assertEqual(self.run_phase("full", "--mdr-node"), 0)
        self.assertTrue(self.reports("txt") and self.reports("json") and self.reports("html"))
        txt = Path(self.reports("txt")[0]).read_text()
        self.assertIn("SUCCESS", txt)
        self.assertIn("CHG-1", txt)
        self.assertIn("5.4.2 -> 5.4.2.2", txt)
        data = json.loads(Path(self.reports("json")[0]).read_text())
        self.assertEqual(data["operator"], "tester")
        logs = glob.glob(str(self.cfg.log_dir / "*.log"))
        self.assertTrue(logs)
        content = Path(logs[0]).read_text()
        self.assertIn("STEP", content)
        self.assertNotIn("hunter2hunter2", content)            # secret never logged
        self.assertTrue(glob.glob(str(self.cfg.log_dir / "*.jsonl")))
        self.assertEqual(os.stat(logs[0]).st_mode & 0o077, 0)  # log not world/group readable

    def test_phases_are_separate_and_start_is_gated(self):
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(self.cmds("systemctl", "start"), [])           # 'all' never starts the service
        self.assertEqual(self.fake.svc, "inactive")
        self.assertEqual(self.run_phase("start"), 0)
        self.assertEqual(self.fake.svc, "active")

    def test_non_mdr_vm_skips_export(self):
        self.assertEqual(self.run_phase("all", "--no-mdr-node"), 0)
        self.assertNotIn("mdr_export", self.state()["steps"])
        self.assertEqual(self.cmds("./tools.sh"), [])

    def test_rerun_is_idempotent(self):
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        n = len(self.cmds("dpkg", "-i"))
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(len(self.cmds("dpkg", "-i")), n)               # nothing repeated


class DryRun(Base):
    def test_dry_run_changes_nothing(self):
        before = sorted(str(p) for p in self.fake.home.rglob("*"))
        self.assertEqual(self.run_phase("full", "--mdr-node", "--dry-run"), 0)
        self.assertEqual(self.fake.pkg["version"], "5.4.2")
        self.assertEqual(self.fake.svc, "active")                        # never even stopped
        self.assertEqual(before, sorted(str(p) for p in self.fake.home.rglob("*")))
        self.assertFalse(self.cfg.backup_path.exists())
        self.assertFalse((self.cfg.state_dir / "state_testhost.json").exists())
        self.assertEqual(self.cmds("dpkg", "--remove"), [])
        self.assertTrue(self.reports("txt"))
        self.assertIn("DRY-RUN", Path(self.reports("txt")[0]).read_text())


class Failures(Base):
    def test_failed_install_then_resume(self):
        self.fake.fail("dpkg", "-i", out="dpkg: error processing archive")
        self.assertEqual(self.run_phase("all", "--mdr-node"), 1)
        st = self.state()
        self.assertEqual(st["steps"]["remove_old"]["status"], "done")
        self.assertEqual(st["steps"]["install_new"]["status"], "failed")
        self.assertNotIn("restore_conf", st["steps"])                   # nothing after the failure ran
        self.assertIn("FAILED", Path(self.reports("txt")[-1]).read_text())
        removes = len(self.cmds("dpkg", "--remove"))
        # operator fixes the cause and re-runs the SAME command
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(len(self.cmds("dpkg", "--remove")), removes)   # completed steps were not repeated
        self.assertEqual(self.fake.pkg["version"], NEW)
        self.assertEqual(self.state()["steps"]["install_new"]["attempts"], 2)

    def test_crash_between_action_and_state_write_is_detected(self):
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        # simulate: dpkg --remove succeeded, then the tool was killed before recording it
        self.fake.pkg["status"] = "rc"
        self.fake.svc = "inactive"
        st = self.state()
        st["steps"]["remove_old"] = {"title": "x", "status": "running", "attempts": 1, "checks": [], "started": None,
                                      "finished": None, "message": ""}
        for k in ("preflight_upgrade",):
            st["steps"][k] = {"title": k, "status": "done", "attempts": 1, "checks": [], "started": None,
                              "finished": None, "message": ""}
        (self.cfg.state_dir / "state_testhost.json").write_text(json.dumps(st))
        self.assertEqual(self.run_phase("upgrade"), 0)
        self.assertEqual(self.cmds("dpkg", "--remove"), [])             # not removed twice
        self.assertEqual(self.fake.pkg["version"], NEW)

    def test_wrong_package_version_blocks_before_any_change(self):
        self.fake.remote[URL] = "5.4.1"                                  # older than installed
        self.assertEqual(self.run_phase("all", "--mdr-node"), 1)
        self.assertEqual(self.fake.pkg["version"], "5.4.2")
        self.assertEqual(self.cmds("dpkg", "--remove"), [])
        self.assertEqual(self.state()["steps"]["package"]["status"], "failed")

    def test_sha256_mismatch_blocks(self):
        rc = self.run_phase("pre", "--mdr-node", "--sha256", "0" * 64)
        self.assertEqual(rc, 1)
        self.assertEqual(self.cmds("dpkg", "--remove"), [])

    def test_preflight_failure_exit_code_3(self):
        fake, _ = self.fake, None
        fake.pkg["version"] = "5.3.0"
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 3)
        self.assertEqual(self.cmds("systemctl", "stop"), [])             # nothing touched the service

    def test_existing_backup_is_never_overwritten(self):
        self.cfg.backup_path.mkdir(parents=True)
        (self.cfg.backup_path / "precious").write_text("old backup")
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 3)
        self.assertEqual((self.cfg.backup_path / "precious").read_text(), "old backup")

    def test_mdr_error_output_fails_step(self):
        self.fake.mdr_out = "ERROR could not migrate table"
        self.assertEqual(self.run_phase("all", "--mdr-node"), 1)
        self.assertEqual(self.state()["steps"]["mdr_upgrade"]["status"], "failed")

    def test_service_not_stopping_blocks(self):
        self.fake.fail("pgrep", rc=0, out="99 java", times=5)
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 1)
        self.assertNotIn("backup", self.state()["steps"])

    def test_service_start_failure_is_reported(self):
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.fake.fail("systemctl", "start", rc=1, out="Job failed")
        self.assertEqual(self.run_phase("start"), 1)
        self.assertEqual(self.state()["steps"]["start_service"]["status"], "failed")


class Rollback(Base):
    def test_rollback_after_full_upgrade_restores_old_version(self):
        old_deb = self.fake.make_deb(self.fake.data / "striim-node-5.4.2-Linux.deb", "5.4.2")
        self.cfg.mdr_restore_command = "/usr/bin/true"
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(self.fake.pkg["version"], NEW)
        rc = run_cli(self.cfg, "rollback", *COMMON)
        self.assertEqual(rc, 5)
        f = self.fake
        self.assertEqual(f.pkg, {"version": "5.4.2", "status": "ii"})
        self.assertEqual(f.svc, "active")
        self.assertIn("ORIGINAL-CONF", (f.home / "conf" / "startUp.properties").read_text())
        self.assertTrue((f.home / "lib" / "striim-5.4.2.jar").exists())
        self.assertFalse((f.home / "lib" / ("striim-%s.jar" % NEW)).exists())  # rsync --delete removed new files
        st = self.state()
        self.assertEqual(st["steps"], {})                                        # clean slate for a new attempt
        self.assertEqual(len(st["history"]), 1)
        self.assertFalse(self.cfg.backup_path.exists())                          # retired, not deleted
        self.assertTrue(glob.glob(str(self.cfg.backup_path) + ".rolled_back_*"))
        self.assertTrue(old_deb.exists())

    def test_rollback_requires_human_for_mdr_restore(self):
        self.fake.make_deb(self.fake.data / "striim-node-5.4.2-Linux.deb", "5.4.2")
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        # --assume-yes must NOT auto-confirm "the MDR was restored"
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 1)
        self.assertEqual(self.state()["rollback_steps"]["rb_mdr"]["status"], "failed")
        self.assertNotEqual(self.fake.svc, "active")                             # old service NOT started

    def test_rollback_before_any_change_only_restarts(self):
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 5)
        self.assertEqual(self.cmds("dpkg", "--remove"), [])
        self.assertEqual(self.cmds("rsync"), [])
        self.assertEqual(self.fake.svc, "active")


class Misc(Base):
    def test_status_and_report_commands(self):
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        args = __import__("striim_upgrader.cli", fromlist=["x"]).build_parser().parse_args(["status"])
        from striim_upgrader import cli
        self.assertEqual(cli.cmd_status(args, self.cfg), 0)
        args = cli.build_parser().parse_args(["report"])
        before = len(self.reports("txt"))
        self.assertEqual(cli.cmd_report(args, self.cfg), 0)
        self.assertEqual(len(self.reports("txt")), before + 1)

    def test_second_instance_is_locked_out(self):
        from striim_upgrader.state import HostLock
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        lock = HostLock(self.cfg.state_dir / "upgrade.lock")
        lock.acquire()
        try:
            self.assertEqual(self.run_phase("pre", "--mdr-node"), 6)
        finally:
            lock.release()




class RecoveryRegression(Base):
    """Cases found in code review."""

    def test_rollback_resume_still_restores_mdr_and_files(self):
        self.fake.make_deb(self.fake.data / "striim-node-5.4.2-Linux.deb", "5.4.2")
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 1)           # stops at rb_mdr (human needed)
        self.assertEqual(self.state()["rollback_steps"]["rb_assess"]["status"], "done")
        self.cfg.mdr_restore_command = "/usr/bin/true"
        self.fake.calls.clear()
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 5)            # resumed; rb_assess is skipped
        self.assertIn(["/usr/bin/true"], self.fake.calls)                      # MDR step really executed
        self.assertEqual(self.fake.pkg["version"], "5.4.2")
        self.assertEqual(self.fake.svc, "active")

    def test_resume_rollback_does_not_skip_file_restore(self):
        self.fake.make_deb(self.fake.data / "striim-node-5.4.2-Linux.deb", "5.4.2")
        self.cfg.mdr_restore_command = "/usr/bin/true"
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.fake.fail("rsync", rc=23, out="rsync failed")
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 1)
        self.assertEqual(self.state()["rollback_steps"]["rb_restore_files"]["status"], "failed")
        self.assertEqual(run_cli(self.cfg, "rollback", *COMMON), 5)
        self.assertIn("ORIGINAL-CONF", (self.fake.home / "conf" / "startUp.properties").read_text())

    def test_locked_out_instance_never_touches_state(self):
        from striim_upgrader.state import HostLock
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        path = self.cfg.state_dir / "state_testhost.json"
        st = json.loads(path.read_text())
        st["steps"]["backup"]["status"] = "running"            # as if the lock owner is mid-step
        path.write_text(json.dumps(st))
        before = path.read_bytes()
        lock = HostLock(self.cfg.state_dir / "upgrade.lock")
        lock.acquire()
        try:
            self.assertEqual(self.run_phase("pre", "--mdr-node"), 6)
        finally:
            lock.release()
        self.assertEqual(path.read_bytes(), before)

    def test_crash_after_backup_rename_is_resumable(self):
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        st = self.state()
        st["steps"]["backup"]["status"] = "running"            # killed right after the rename
        st["artifacts"].pop("backup", None)
        (self.cfg.state_dir / "state_testhost.json").write_text(json.dumps(st))
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        self.assertEqual(self.state()["steps"]["backup"]["status"], "done")
        self.assertIn("backup", self.state()["artifacts"])

    def test_crash_before_backup_rename_redoes_copy(self):
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        from striim_upgrader import artifacts
        os.rename(str(self.cfg.backup_path), str(artifacts.partial_path(self.cfg)))   # complete copy, not sealed
        st = self.state()
        st["steps"]["backup"]["status"] = "interrupted"
        (self.cfg.state_dir / "state_testhost.json").write_text(json.dumps(st))
        self.assertEqual(self.run_phase("pre", "--mdr-node"), 0)
        self.assertTrue((self.cfg.backup_path / "conf" / "sks.p12").exists())
        self.assertFalse(artifacts.partial_path(self.cfg).exists())

    def test_rerun_flag_repeats_completed_steps(self):
        self.assertEqual(self.run_phase("all", "--mdr-node"), 0)
        self.assertEqual(self.run_phase("start"), 0)
        n = len(self.cmds("systemctl", "start"))
        self.assertEqual(self.run_phase("start", "--rerun"), 0)
        self.assertEqual(len(self.cmds("systemctl", "start")), n + 1)

    def test_remove_old_applied_needs_positive_evidence(self):
        from types import SimpleNamespace
        from striim_upgrader.steps import RemoveOld
        ctx = SimpleNamespace(sys=self.fake, cfg=self.cfg)
        step = RemoveOld(ctx)
        self.fake.pkg = None                                   # dpkg knows nothing (or the query failed)
        self.assertIsNone(step.applied())
        self.fake.pkg = {"version": "5.4.2", "status": "ii"}
        self.assertIsNone(step.applied())
        self.fake.pkg = {"version": "5.4.2", "status": "rc"}
        self.assertTrue(step.applied())


class InteractiveFailureMenu(Base):
    """Scripted operator at the keyboard: failure menu -> retry / rollback."""

    def _drive(self, menu_answers, *extra):
        from unittest import mock
        from striim_upgrader import cli
        from striim_upgrader.ui import UI
        answers = iter(menu_answers)

        def factory(log, state=None, assume_yes=False):
            ui = UI(log, state, assume_yes=False, interactive=True)
            ui._read = lambda prompt: next(answers) if "choice" in prompt else "yes"
            return ui
        with mock.patch.object(cli, "UI", factory):
            return run_cli(self.cfg, "run", "--phase", "all", "--deb-name", "striim-node-5.4.2.2-Linux.deb",
                           "--deb-source", URL, "--no-color", "--operator", "tester", "--ticket", "CHG-1",
                           "--mdr-node", *extra)

    def test_retry_after_failure_completes(self):
        self.fake.fail("dpkg", "-i", out="dpkg: error processing archive")
        self.assertEqual(self._drive(["r"]), 0)
        self.assertEqual(self.fake.pkg["version"], NEW)
        self.assertEqual(self.state()["steps"]["install_new"]["attempts"], 2)

    def test_abort_choice_leaves_resumable_state(self):
        self.fake.fail("dpkg", "-i", out="dpkg: error processing archive")
        self.assertEqual(self._drive(["a"]), 1)
        self.assertEqual(self.state()["steps"]["install_new"]["status"], "failed")

    def test_rollback_choice_restores_old_version(self):
        self.fake.make_deb(self.fake.data / "striim-node-5.4.2-Linux.deb", "5.4.2")
        self.fake.fail("dpkg", "-i", out="dpkg: error processing archive", times=1)
        self.assertEqual(self._drive(["b"]), 5)
        self.assertEqual(self.fake.pkg, {"version": "5.4.2", "status": "ii"})
        self.assertEqual(self.fake.svc, "active")


if __name__ == "__main__":
    unittest.main()
