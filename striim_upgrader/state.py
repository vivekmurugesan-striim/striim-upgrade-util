"""Crash-safe per-host state: what was done, when, with what result.

The state file is rewritten atomically (temp file + fsync + rename) after every
change, so a power loss or kill -9 can never leave a half written file.  A step
that is still 'running' when the tool starts again was interrupted and is
re-executed (steps are idempotent and probe the real system state).
"""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path

from .errors import LockError

SCHEMA_VERSION = 1
PENDING, RUNNING, DONE, FAILED, INTERRUPTED, SKIPPED = (
    "pending", "running", "done", "failed", "interrupted", "skipped")


def now_iso():
    return dt.datetime.now().isoformat(timespec="seconds")


class StateStore:
    def __init__(self, path, host, persist=True):
        self.path = Path(path)
        self.persist = persist
        self.host = host
        self.data = {
            "schema": SCHEMA_VERSION, "host": host, "created": now_iso(), "attempt": 1,
            "inputs": {}, "steps": {}, "rollback_steps": {}, "artifacts": {},
            "orig_hashes": {}, "confirmations": [], "runs": [], "history": [],
        }
        if self.path.exists():
            self._load()

    # ---------- persistence ----------
    def _load(self):
        try:
            loaded = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            if not self.persist:
                raise RuntimeError("state file %s is unreadable (%s)" % (self.path, exc))
            bad = self.path.with_suffix(".corrupt-" + dt.datetime.now().strftime("%Y%m%d%H%M%S"))
            os.replace(str(self.path), str(bad))
            raise RuntimeError("state file %s was unreadable (%s); it was moved to %s. Review it before "
                               "re-running - do not blindly start over on a half-upgraded host." %
                               (self.path, exc, bad))
        for k, v in loaded.items():
            self.data[k] = v
        # anything still running was killed mid-flight
        for ns in ("steps", "rollback_steps"):
            for rec in self.data[ns].values():
                if rec.get("status") == RUNNING:
                    rec["status"] = INTERRUPTED
                    rec["message"] = "previous run ended while this step was running"

    def save(self):
        if not self.persist:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(self.path))

    # ---------- inputs / artifacts / audit ----------
    @property
    def inputs(self):
        return self.data["inputs"]

    def set_input(self, key, value):
        self.data["inputs"][key] = value
        self.save()

    def set_artifact(self, key, value):
        self.data["artifacts"][key] = value
        self.save()

    def record_confirmation(self, question, answer, auto):
        self.data["confirmations"].append({"ts": now_iso(), "question": question, "answer": answer, "auto": auto})
        self.save()

    # ---------- steps ----------
    def step(self, key, ns="steps"):
        return self.data[ns].get(key)

    def status(self, key, ns="steps"):
        rec = self.data[ns].get(key)
        return rec["status"] if rec else PENDING

    def begin(self, key, title, ns="steps"):
        rec = self.data[ns].get(key) or {"attempts": 0, "checks": []}
        rec.update({"title": title, "status": RUNNING, "started": now_iso(), "finished": None,
                    "message": "", "attempts": rec["attempts"] + 1, "checks": []})
        self.data[ns][key] = rec
        self.save()
        return rec

    def finish(self, key, status, message="", ns="steps"):
        rec = self.data[ns][key]
        rec["status"] = status
        rec["finished"] = now_iso()
        rec["message"] = message
        self.save()

    def add_check(self, key, name, result, detail="", ns="steps"):
        rec = self.data[ns].get(key)
        if rec is not None:
            rec["checks"].append({"name": name, "result": result, "detail": detail})

    def start_run(self, run_id, command, phase, argv):
        self.data["runs"].append({"run_id": run_id, "command": command, "phase": phase, "argv": argv,
                                  "started": now_iso(), "ended": None, "outcome": "running"})
        self.save()

    def end_run(self, run_id, outcome):
        for r in self.data["runs"]:
            if r["run_id"] == run_id:
                r["ended"] = now_iso()
                r["outcome"] = outcome
        self.save()

    def archive_attempt(self, reason):
        """Move the current attempt's steps into history so a fresh attempt starts clean."""
        self.data["history"].append({"attempt": self.data["attempt"], "archived": now_iso(), "reason": reason,
                                     "steps": self.data["steps"], "rollback_steps": self.data["rollback_steps"]})
        self.data["attempt"] += 1
        self.data["steps"] = {}
        self.data["rollback_steps"] = {}
        self.data["orig_hashes"] = {}
        for k in ("backup", "mdr_export", "package_sha256"):
            self.data["artifacts"].pop(k, None)
        self.save()


class HostLock:
    """Exclusive per-host lock so two tool instances can never run at once."""

    def __init__(self, path):
        self.path = Path(path)
        self._fh = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        fh = os.fdopen(fd, "r+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = fh.read().strip()
            fh.close()
            raise LockError("another striim upgrade process is running on this host (%s). "
                            "Wait for it to finish; never run two at once." % (holder or "pid unknown"))
        fh.seek(0)
        fh.truncate()
        fh.write("pid=%d since=%s" % (os.getpid(), now_iso()))
        fh.flush()
        self._fh = fh

    def release(self):
        if self._fh:
            try:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
                self._fh.close()
            except OSError:
                pass
            self._fh = None
