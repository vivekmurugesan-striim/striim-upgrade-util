"""Shared run context handed to every step."""
import datetime as dt
import time

from .errors import StepFailed

PASS, WARN, FAIL, INFO, SKIP = "PASS", "WARN", "FAIL", "INFO", "SKIPPED"


class Context:
    def __init__(self, cfg, system, log, state, ui, run_id, dry_run=False, mdr_node=False,
                 force=False, rerun=False, command="run", phase=""):
        self.cfg, self.sys, self.log, self.state, self.ui = cfg, system, log, state, ui
        self.run_id, self.dry = run_id, dry_run
        self.mdr_node, self.force, self.rerun = mdr_node, force, rerun
        self.command, self.phase = command, phase
        self.skip_version_check = False
        self.sleep = time.sleep
        self.deb_path = None
        self.new_version = state.inputs.get("new_version")
        self.current_key = None   # step being executed (for recording checks)
        self.current_ns = "steps"
        self.started_at = dt.datetime.now()

    # ---------------------------------------------------------------- recording
    def record(self, name, result, detail=""):
        if self.current_key:
            self.state.add_check(self.current_key, name, result, detail, self.current_ns)

    def check(self, cond, ok_msg, fail_msg, remedy=""):
        """Fatal verification: logs and records either way, raises StepFailed on failure."""
        if cond:
            self.log.ok("   verified: " + ok_msg)
            self.record(ok_msg, PASS)
            return
        self.record(fail_msg, FAIL)
        raise StepFailed("verification failed: " + fail_msg, remedy=remedy)

    def warn(self, msg, remedy=""):
        self.log.warn("   " + msg + (("  -> " + remedy) if remedy else ""))
        self.record(msg, WARN, remedy)

    def info(self, msg):
        self.log.info("   " + msg)
        self.record(msg, INFO)

    def dry_note(self):
        self.log.dry("   verification skipped (dry-run)")
        self.record("post-action verification", SKIP, "dry-run")

    def require_steps(self, *keys):
        missing = [k for k in keys if self.state.status(k) != "done"]
        if missing and not self.force and not self.dry:
            raise StepFailed("required earlier step(s) not completed on this host: %s" % ", ".join(missing),
                             remedy="Run the earlier phase first (or --force if you are certain; not advised).")
        if missing:
            self.warn("%s: steps not done yet: %s" % ("dry-run" if self.dry else "--force", ", ".join(missing)))

    @property
    def deb_name(self):
        return self.state.inputs.get("deb_name", "")
