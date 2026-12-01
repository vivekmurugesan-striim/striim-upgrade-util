"""Unit tests: configuration, masking, state persistence, UI."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from striim_upgrader import config as cfgmod  # noqa: E402
from striim_upgrader.errors import ConfigError  # noqa: E402
from striim_upgrader.log import Logger, Masker  # noqa: E402
from striim_upgrader.state import StateStore  # noqa: E402
from striim_upgrader.ui import UI  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class ConfigTests(unittest.TestCase):
    def write(self, text):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "u.conf")
        Path(p).write_text(text)
        return p

    def test_example_config_loads_and_matches_defaults(self):
        cfg = cfgmod.load_config(str(ROOT / "config" / "upgrade.conf.example"))
        self.assertEqual(cfg.old_version, "5.4.2")
        self.assertEqual(str(cfg.backup_path), "/data/striim_bkp_542")
        self.assertEqual(cfg.conf_files, ["sks.p12", "sksKey.pwd", "startUp.properties"])

    def test_overrides_and_expansion(self):
        cfg = cfgmod.load_config(self.write("[paths]\nstriim_home = /srv/striim\ndata_dir = /backup\n"))
        self.assertEqual(cfg.expand(cfg.mdr_upgrade_command), "/srv/striim/bin/upgrade.sh -a forward")
        self.assertEqual(str(cfg.backup_path), "/backup/striim_bkp_542")

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(ConfigError):
            cfgmod.load_config(self.write("[general]\nold_versoin = 5.4.2\n"))

    def test_bad_values_are_rejected_with_all_problems(self):
        with self.assertRaises(ConfigError) as cm:
            cfgmod.load_config(self.write("[paths]\ndata_dir = relative/path\n[package]\ndeb_source = ftp://x\nsha256 = abc\n"))
        msg = str(cm.exception)
        self.assertIn("data_dir", msg)
        self.assertIn("deb_source", msg)
        self.assertIn("sha256", msg)

    def test_type_error(self):
        with self.assertRaises(ConfigError):
            cfgmod.load_config(self.write("[service]\nstop_timeout = soon\n"))

    def test_inline_comments_and_lists(self):
        cfg = cfgmod.load_config(self.write("[paths]\nconf_files = a.p12, b.pwd   # two files\n"))
        self.assertEqual(cfg.conf_files, ["a.p12", "b.pwd"])

    def test_snapshot_masks_url_query(self):
        cfg = cfgmod.load_config(self.write("[package]\ndeb_source = https://h/x.deb?sig=SECRET\n"))
        self.assertNotIn("SECRET", json.dumps(cfg.snapshot()))


class ConfigSafetyTests(unittest.TestCase):
    def test_current_directory_is_never_searched(self):
        d = tempfile.mkdtemp()
        Path(d, "upgrade.conf").write_text("[general]\nold_version = 9.9.9\n")
        old = os.getcwd()
        os.chdir(d)
        try:
            cfg = cfgmod.load_config(None)
        finally:
            os.chdir(old)
        self.assertNotEqual(cfg.old_version, "9.9.9")
        self.assertNotIn(d, [os.path.dirname(p) for p in cfgmod.SEARCH_PATHS])

    def test_root_refuses_unsafe_implicit_config_and_warns_for_explicit(self):
        from unittest import mock
        d = tempfile.mkdtemp()
        p = os.path.join(d, "u.conf")
        Path(p).write_text("[general]\n")
        os.chmod(p, 0o666)
        with mock.patch("os.geteuid", return_value=0):
            with self.assertRaises(ConfigError):
                cfgmod.check_config_safety(p, strict=True)
            self.assertIn("writable", cfgmod.check_config_safety(p, strict=False))
        with mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(cfgmod.check_config_safety(p, strict=True), "")


class MaskTests(unittest.TestCase):
    def test_masks(self):
        m = Masker()
        self.assertNotIn("hunter2", m("MetaDataRepositoryPassword=hunter2"))
        self.assertNotIn("abc123", m("curl --token abc123 http://x"))
        self.assertNotIn("SIG", m("downloading https://h/f.deb?X-Amz-Signature=SIG"))
        self.assertNotIn("pw", m("https://user:pw@host/x"))
        m.add("literal-secret")
        self.assertNotIn("literal-secret", m("see literal-secret here"))


class StateTests(unittest.TestCase):
    def test_atomic_persist_and_interrupted_detection(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.json")
        s = StateStore(p, "h")
        s.begin("backup", "Backup")
        s2 = StateStore(p, "h")                         # "process restarted" while step was running
        self.assertEqual(s2.status("backup"), "interrupted")
        self.assertFalse(os.path.exists(p + ".tmp"))
        self.assertEqual(os.stat(p).st_mode & 0o077, 0)

    def test_corrupt_state_is_quarantined_not_ignored(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.json")
        Path(p).write_text("{not json")
        with self.assertRaises(RuntimeError):
            StateStore(p, "h")
        self.assertTrue([f for f in os.listdir(d) if "corrupt" in f])

    def test_archive_attempt(self):
        s = StateStore(os.path.join(tempfile.mkdtemp(), "s.json"), "h", persist=False)
        s.begin("backup", "b")
        s.finish("backup", "done")
        s.archive_attempt("test")
        self.assertEqual(s.data["steps"], {})
        self.assertEqual(s.data["attempt"], 2)
        self.assertEqual(s.data["history"][0]["steps"]["backup"]["status"], "done")


class UITests(unittest.TestCase):
    def mk(self, **kw):
        return UI(Logger(quiet=True), **kw)

    def test_non_interactive_declines_without_assume_yes(self):
        self.assertFalse(self.mk(interactive=False).confirm("q"))

    def test_assume_yes_confirms_but_never_auto_does_not(self):
        ui = self.mk(assume_yes=True, interactive=False)
        self.assertTrue(ui.confirm("q"))
        self.assertFalse(ui.confirm("human only", never_auto=True))

    def test_interactive_typed_yes(self):
        ui = self.mk(interactive=True)
        ui._read = lambda prompt: "yes"
        self.assertTrue(ui.confirm("q"))
        ui._read = lambda prompt: "y"
        self.assertFalse(ui.confirm("q"))                # must type the full word

    def test_ask_validates(self):
        ui = self.mk(interactive=True)
        answers = iter(["bad", "good"])
        ui._read = lambda prompt: next(answers)
        self.assertEqual(ui.ask("x", validator=lambda a: None if a == "good" else "no"), "good")


if __name__ == "__main__":
    unittest.main()
