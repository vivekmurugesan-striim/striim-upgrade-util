"""All interaction with the operating system goes through this class.

Keeping it in one place gives us: dry-run support, uniform logging/masking,
safe Ctrl-C handling for long running commands, and an easy seam for tests.
"""
import hashlib
import json
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .errors import Interrupted, StepFailed


class CmdResult:
    def __init__(self, rc, out, cmd):
        self.rc, self.out, self.cmd = rc, out, cmd

    @property
    def ok(self):
        return self.rc == 0


class System:
    def __init__(self, log, dry_run=False):
        self.log = log
        self.dry_run = dry_run

    # ------------------------------------------------------------ commands
    def run(self, cmd, cwd=None, mutating=True, check=True, quiet=False, timeout=None, env=None):
        """Run a command, streaming output to console+log. Mutating commands are skipped in dry-run."""
        argv = [str(c) for c in cmd]
        printable = " ".join(shlex.quote(a) for a in argv)
        if not quiet or mutating:
            self.log.work("   running: %s%s" % (printable, "   (cwd=%s)" % cwd if cwd else ""))
        if self.dry_run and mutating:
            self.log.dry("   not executed (dry-run)")
            return CmdResult(0, "", argv)
        rc, out = self._execute(argv, cwd, env, timeout, quiet)
        if check and rc != 0:
            raise StepFailed("command exited with code %d: %s" % (rc, printable),
                             remedy="Read the command output above in the log, fix the cause, then resume.")
        return CmdResult(rc, out, argv)

    def _execute(self, argv, cwd, env, timeout, quiet):
        try:
            # own session: a Ctrl-C meant for us must never kill dpkg / upgrade.sh half way
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    universal_newlines=True, bufsize=1, start_new_session=True,
                                    errors="replace")
        except OSError as exc:
            return 127, "cannot execute %s: %s" % (argv[0], exc)
        timed_out = {"v": False}

        def _kill():
            timed_out["v"] = True
            self.log.fail("   command exceeded timeout of %ss - terminating it" % timeout)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                except OSError:
                    break
                time.sleep(3)

        timer = threading.Timer(timeout, _kill) if timeout else None
        if timer:
            timer.daemon = True
            timer.start()
        lines, interrupted = [], False
        try:
            while True:
                try:
                    for line in proc.stdout:
                        lines.append(line)
                        if not quiet:
                            self.log.out(line.rstrip())
                    break
                except KeyboardInterrupt:
                    if interrupted:  # second Ctrl-C: operator insists
                        self.log.fail("   second interrupt - abandoning the running command (it keeps running!)")
                        raise Interrupted("abandoned a running command: %s" % " ".join(argv))
                    interrupted = True
                    self.log.warn("   Ctrl-C received. The command is NOT killed (stopping dpkg/upgrade.sh midway can "
                                  "corrupt the system). Waiting for it to finish - press Ctrl-C again to abandon.")
            rc = proc.wait()
        finally:
            if timer:
                timer.cancel()
        out = "".join(lines)
        if timed_out["v"]:
            return 124, out
        if interrupted:
            raise Interrupted("interrupted by operator after the running command finished (rc=%s)" % rc)
        return rc, out

    # ------------------------------------------------------------ environment
    def is_root(self):
        return os.geteuid() == 0

    def hostname(self):
        return socket.gethostname()

    def which(self, name):
        return shutil.which(name)

    def os_pretty_name(self):
        try:
            for line in open("/etc/os-release"):
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
        return platform.platform()

    def has_systemd(self):
        return os.path.isdir("/run/systemd/system")

    def user_exists(self, name):
        import pwd
        try:
            pwd.getpwnam(name)
            return True
        except KeyError:
            return False

    def owner_of(self, path):
        import grp
        import pwd
        st = os.stat(str(path))
        return pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name

    def is_mount(self, path):
        return os.path.ismount(str(path))

    def disk_free(self, path):
        return shutil.disk_usage(str(path)).free

    # ------------------------------------------------------------ packages / services
    def pkg_info(self, name):
        """(version, status) e.g. ('5.4.2','ii'); (None, None) if dpkg has never heard of it."""
        r = self.run(["dpkg-query", "-W", "-f=${Version}|${db:Status-Abbrev}", name],
                     mutating=False, check=False, quiet=True)
        if r.rc != 0 or "|" not in r.out:
            return None, None
        ver, status = r.out.split("|", 1)
        return ver.strip(), status.strip()

    def deb_field(self, path, field):
        r = self.run(["dpkg-deb", "-f", str(path), field], mutating=False, check=False, quiet=True)
        return r.out.strip() if r.rc == 0 else ""

    def ver_gt(self, a, b):
        return self.run(["dpkg", "--compare-versions", a, "gt", b], mutating=False, check=False, quiet=True).rc == 0

    def service_state(self, svc):
        return self.run(["systemctl", "is-active", svc], mutating=False, check=False, quiet=True).out.strip()

    def service_enabled(self, svc):
        return self.run(["systemctl", "is-enabled", svc], mutating=False, check=False, quiet=True).out.strip()

    # ------------------------------------------------------------ files
    @staticmethod
    def sha256(path):
        h = hashlib.sha256()
        with open(str(path), "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def tree_manifest(root):
        """{relative path: (kind, size|link target, mode)} - hidden files included, symlinks not followed."""
        root = str(root)
        manifest = {}
        stack = [root]
        while stack:
            cur = stack.pop()
            with os.scandir(cur) as it:
                for e in it:
                    rel = os.path.relpath(e.path, root)
                    st = e.stat(follow_symlinks=False)
                    if e.is_symlink():
                        manifest[rel] = ("l", os.readlink(e.path), 0)
                    elif e.is_dir(follow_symlinks=False):
                        manifest[rel] = ("d", 0, st.st_mode & 0o7777)
                        stack.append(e.path)
                    else:
                        manifest[rel] = ("f", st.st_size, st.st_mode & 0o7777)
        return manifest

    @staticmethod
    def manifest_totals(m):
        files = [v for v in m.values() if v[0] == "f"]
        return {"entries": len(m), "files": len(files), "bytes": sum(v[1] for v in files)}

    @staticmethod
    def manifest_diff(src, dst, allow_extra=False):
        missing = sorted(set(src) - set(dst))
        extra = [] if allow_extra else sorted(set(dst) - set(src))
        changed = sorted(k for k in set(src) & set(dst) if src[k] != dst[k])
        return missing, extra, changed

    @staticmethod
    def json_sanity(path):
        """Full parse for files up to 256 MB; boundary check beyond that (avoid loading GBs into RAM)."""
        p = Path(path)
        size = p.stat().st_size
        if size <= 256 * 1024 * 1024:
            with open(str(p)) as fh:
                json.load(fh)
            return "parsed fully"
        with open(str(p), "rb") as fh:
            head = fh.read(4096).lstrip()
            fh.seek(max(0, size - 4096))
            tail = fh.read().rstrip()
        if head[:1] in (b"{", b"[") and tail[-1:] in (b"}", b"]"):
            return "large file: start/end structure checked only"
        raise ValueError("does not start/end like a JSON document")

    # ------------------------------------------------------------ network
    def tcp_open(self, host, port, timeout=3):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def http_status(self, url, timeout=10, method="GET"):
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:  # noqa - any network failure means "not reachable"
            return None
