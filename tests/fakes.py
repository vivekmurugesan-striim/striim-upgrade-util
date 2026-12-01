"""A tiny simulated Debian host (dpkg, systemctl, Striim files) for end-to-end tests."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from striim_upgrader import cli  # noqa: E402
from striim_upgrader.config import Config  # noqa: E402
from striim_upgrader.system import System  # noqa: E402

FAKE_TOOLS = {"systemctl", "dpkg", "dpkg-query", "dpkg-deb", "pgrep", "wget", "curl", "gsutil", "journalctl", "chown"}


def vkey(v):
    return [int(x) if x.isdigit() else x for x in v.replace("-", ".").split(".")]


class FakeSystem(System):
    def __init__(self, tmp, old="5.4.2"):
        self.log = None
        self.dry_run = False
        self.root = Path(tmp)
        self.home = self.root / "opt" / "striim"
        self.data = self.root / "data"
        self.java = self.root / "java17"
        self.pkg = {"version": old, "status": "ii"}
        self.svc, self.enabled = "active", "enabled"
        self.calls, self.fail_rules, self.remote, self.owners = [], [], {}, {}
        self.mdr_rc, self.mdr_out = 0, ""
        self.data.mkdir(parents=True)
        self.java.mkdir()
        self._lay_down(old, conf_marker="ORIGINAL-CONF")

    # ------------------------------------------------------------- fake world
    def _lay_down(self, version, conf_marker):
        for d in ("bin", "conf", "lib", ".striim"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        (self.home / "bin" / "tools.sh").write_text("#!/bin/sh\n")
        (self.home / "bin" / "upgrade.sh").write_text("#!/bin/sh\n")
        os.chmod(str(self.home / "bin" / "upgrade.sh"), 0o644)
        (self.home / "lib" / ("striim-%s.jar" % version)).write_text("jar " + version)
        (self.home / ".striim" / "hidden.dat").write_text("hidden state")
        (self.home / "conf" / "sks.p12").write_bytes(b"\x00keystore-" + conf_marker.encode())
        (self.home / "conf" / "sksKey.pwd").write_text("s3cret-" + conf_marker)
        (self.home / "conf" / "startUp.properties").write_text(
            "NodeName=node1\nMetaDataRepositoryLocation=localhost:5432\nMetaDataRepositoryPassword=hunter2hunter2\n# note=%s\n"
            % conf_marker)

    def make_deb(self, path, version, pkg="striim-node"):
        Path(path).write_text("Package: %s\nVersion: %s\nArchitecture: amd64\n" % (pkg, version))
        return Path(path)

    def bind(self, log, dry_run=False):
        self.log, self.dry_run = log, dry_run
        return self

    def fail(self, *prefix, rc=1, out="simulated failure", times=1):
        self.fail_rules.append({"prefix": list(prefix), "rc": rc, "out": out, "times": times})

    # ------------------------------------------------------------- environment overrides
    def is_root(self):
        return True

    def hostname(self):
        return "testhost"

    def os_pretty_name(self):
        return "FakeOS 1.0"

    def has_systemd(self):
        return True

    def user_exists(self, name):
        return True

    def owner_of(self, path):
        return self.owners.get(str(path), ("root", "root"))

    def is_mount(self, path):
        return True

    def disk_free(self, path):
        return 500 * 1024 ** 3

    def tcp_open(self, host, port, timeout=3):
        return True

    def http_status(self, url, timeout=10, method="GET"):
        return 200

    def which(self, name):
        return "/fake/" + name if name in FAKE_TOOLS else shutil.which(name)

    # ------------------------------------------------------------- command simulation
    def _ret(self, rc, out, quiet):
        if not quiet:
            for line in out.splitlines():
                self.log.out(line)
        return rc, out

    def _execute(self, argv, cwd, env, timeout, quiet):
        self.calls.append(list(argv))
        for rule in self.fail_rules:
            if rule["times"] > 0 and argv[:len(rule["prefix"])] == rule["prefix"]:
                rule["times"] -= 1
                return self._ret(rule["rc"], rule["out"], quiet)
        c, a = argv[0], argv[1:]
        base = os.path.basename(c)
        if c == "dpkg-query":
            if self.pkg is None:
                return self._ret(1, "no packages found", quiet)
            return self._ret(0, "%s|%s " % (self.pkg["version"], self.pkg["status"]), quiet)
        if c == "dpkg-deb":
            if a[0] == "-c":
                return self._ret(0 if Path(a[1]).exists() else 2, "listing", quiet)
            fields = dict(l.split(": ", 1) for l in Path(a[1]).read_text().splitlines() if ": " in l)
            return self._ret(0, fields.get(a[2], ""), quiet)
        if c == "dpkg":
            return self._dpkg(a, quiet)
        if c == "systemctl":
            return self._systemctl(a, quiet)
        if c == "pgrep":
            return self._ret(0 if self.svc == "active" else 1, "1234 java" if self.svc == "active" else "", quiet)
        if c == "chown":
            self.owners[a[1]] = tuple(a[0].split(":"))
            return self._ret(0, "", quiet)
        if c == "journalctl":
            return self._ret(0, "", quiet)
        if c in ("wget", "curl", "gsutil"):
            dest = a[a.index("-O") + 1] if "-O" in a else (a[a.index("-o") + 1] if "-o" in a else a[-1])
            src = a[-1] if c != "gsutil" else a[-2]
            if src not in self.remote:
                return self._ret(8, "404 not found", quiet)
            self.make_deb(dest, self.remote[src])
            return self._ret(0, "downloaded", quiet)
        if base == "tools.sh":
            (Path(cwd) / "export.json").write_text('{"apps": [], "version": "%s"}' % self.pkg["version"])
            return self._ret(0, "export done", quiet)
        if base == "upgrade.sh":
            out = "INFO migration start\nupdate webaction_version set version = '%s'\n%s" % (self.pkg["version"], self.mdr_out)
            return self._ret(self.mdr_rc, out, quiet)
        p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        return self._ret(p.returncode, p.stdout, quiet)

    def _dpkg(self, a, quiet):
        if a[0] == "--audit":
            return self._ret(0, "", quiet)
        if a[0] == "--print-architecture":
            return self._ret(0, "amd64\n", quiet)
        if a[0] == "--compare-versions":
            return self._ret(0 if vkey(a[1]) > vkey(a[3]) else 1, "", quiet)
        if a[0] == "--remove":
            for d in ("bin", "lib"):
                shutil.rmtree(str(self.home / d), ignore_errors=True)
            self.pkg["status"] = "rc"
            self.svc, self.enabled = "inactive", "disabled"
            return self._ret(0, "dpkg: warning: directory '/opt/striim/conf' not empty so not removed", quiet)
        if a[0] == "-i":
            fields = dict(l.split(": ", 1) for l in Path(a[1]).read_text().splitlines() if ": " in l)
            self._lay_down(fields["Version"], conf_marker="PACKAGE-DEFAULT-%s" % fields["Version"])
            self.pkg = {"version": fields["Version"], "status": "ii"}
            return self._ret(0, "Setting up striim-node (%s) ..." % fields["Version"], quiet)
        return self._ret(1, "unsupported", quiet)

    def _systemctl(self, a, quiet):
        v = a[0]
        if v == "stop":
            self.svc = "inactive"
        elif v == "start":
            self.svc = "active"
        elif v == "reenable":
            self.enabled = "enabled"
        elif v == "is-active":
            return self._ret(0 if self.svc == "active" else 3, self.svc, quiet)
        elif v == "is-enabled":
            return self._ret(0, self.enabled, quiet)
        elif v == "status":
            return self._ret(0, "striim-node.service - %s" % self.svc, quiet)
        return self._ret(0, "", quiet)


def make_env(tmp, **cfg_over):
    """Returns (fake, cfg). Waits are zeroed; the cli talks to the fake host."""
    fake = FakeSystem(tmp)
    values = {"striim_home": str(fake.home), "data_dir": str(fake.data), "java_home": str(fake.java),
              "stop_timeout": 1, "start_settle_seconds": 0, "stability_seconds": 0, "health_timeout": 0,
              "download_retries": 2, "step_prompts": False, "color": "never", "app_port": 9080}
    values.update(cfg_over)
    cfg = Config(values, source="test")
    cli.SYSTEM_FACTORY = lambda log, dry_run=False: fake.bind(log, dry_run)
    cli.SLEEP = lambda s: None
    return fake, cfg


def run_cli(cfg, *argv):
    args = cli.build_parser().parse_args(list(argv))
    return cli.execute(args, cfg)
