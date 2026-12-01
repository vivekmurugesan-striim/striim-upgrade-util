"""Prerequisite validation run at the start of each phase.

Each check is PASS / WARN / FAIL. Any FAIL blocks the phase. WARNs are shown
and the operator must explicitly accept them.
"""
import glob
import os
import re
import sys
from pathlib import Path

from . import artifacts
from .context import PASS, WARN, FAIL, INFO
from .errors import PrereqFailed, OperatorAbort


class Results:
    def __init__(self, ctx, title):
        self.ctx, self.title = ctx, title
        self.items = []

    def add(self, status, name, detail="", remedy=""):
        self.items.append((status, name, detail, remedy))
        msg = "%s%s" % (name, (": " + detail) if detail else "")
        if status == PASS:
            self.ctx.log.ok("   [PASS] " + msg)
        elif status == WARN:
            self.ctx.log.warn("   [WARN] %s%s" % (msg, ("  -> " + remedy) if remedy else ""))
        elif status == FAIL:
            self.ctx.log.fail("   [FAIL] %s%s" % (msg, ("  -> " + remedy) if remedy else ""))
        else:
            self.ctx.log.info("   [INFO] " + msg)
        self.ctx.record(name + (": " + detail if detail else ""), status, remedy)

    def p(self, name, detail=""):
        self.add(PASS, name, detail)

    def w(self, name, detail="", remedy=""):
        self.add(WARN, name, detail, remedy)

    def f(self, name, detail="", remedy=""):
        self.add(FAIL, name, detail, remedy)

    def i(self, name, detail=""):
        self.add(INFO, name, detail)

    def test(self, cond, name, detail_ok="", detail_bad="", remedy="", severity=FAIL):
        if cond:
            self.add(PASS, name, detail_ok)
        else:
            self.add(severity, name, detail_bad, remedy)
        return bool(cond)

    def conclude(self):
        fails = [i for i in self.items if i[0] == FAIL]
        warns = [i for i in self.items if i[0] == WARN]
        self.ctx.log.info("   %s: %d passed, %d warning(s), %d failed" % (
            self.title, sum(1 for i in self.items if i[0] == PASS), len(warns), len(fails)))
        if fails:
            raise PrereqFailed("%d prerequisite check(s) failed: %s" % (len(fails), "; ".join(f[1] for f in fails)),
                               remedy="; ".join(f[3] for f in fails if f[3]) or "Fix the failed checks and re-run.")
        if warns and not self.ctx.dry:
            if not self.ctx.ui.confirm("%d warning(s) above. Do you accept them and want to continue?" % len(warns)):
                raise OperatorAbort("operator did not accept the prerequisite warnings")


# ---------------------------------------------------------------------------- common helpers
def _common(ctx, r, need_download_tool=False):
    cfg, s = ctx.cfg, ctx.sys
    r.test(s.is_root(), "running as root", "", "not root", "Run with sudo / as root.")
    r.i("host / OS", "%s | %s | Python %s" % (s.hostname(), s.os_pretty_name(), sys.version.split()[0]))
    r.test(sys.version_info >= (3, 8), "Python >= 3.8", sys.version.split()[0], sys.version.split()[0],
           "Use Python 3.8 or newer (python3 --version).")
    r.test(s.has_systemd(), "systemd is the init system", "", "systemd not detected",
           "This tool drives systemctl; it supports systemd based Debian/Ubuntu hosts only.")
    tools = ["systemctl", "dpkg", "dpkg-query", "dpkg-deb", "cp", "pgrep"]
    if need_download_tool:
        tools.append(_download_tool(ctx) or "wget")
    for t in tools:
        r.test(s.which(t), "tool available: %s" % t, "", "missing: %s" % t, "Install %s." % t)
    if not s.which("rsync"):
        r.w("tool rsync not found", "needed only for rollback file restore (falls back to cp)", "apt-get install rsync")
    return


def _download_tool(ctx):
    cfg, s = ctx.cfg, ctx.sys
    src = ctx.state.inputs.get("deb_source", "")
    if cfg.download_tool != "auto":
        return cfg.download_tool
    if src.startswith("gs://"):
        return "gsutil"
    for t in ("wget", "curl"):
        if s.which(t):
            return t
    return None


def _java_ok(cfg):
    if os.path.isdir(cfg.java_home):
        return True, cfg.java_home
    for cand in glob.glob("/usr/lib/jvm/*17*"):
        if os.path.isdir(cand):
            return True, cand
    return False, cfg.java_home


def _mdr_endpoint(cfg):
    p = cfg.conf_dir / "startUp.properties"
    try:
        for line in p.read_text().splitlines():
            m = re.match(r"\s*MetaDataRepositoryLocation\s*=\s*([^:\s]+):(\d+)", line)
            if m:
                return m.group(1), int(m.group(2))
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------- phase: pre
def prereq_pre(ctx):
    cfg, s = ctx.cfg, ctx.sys
    r = Results(ctx, "pre-upgrade prerequisites")
    need_dl = not (ctx.deb_path and ctx.deb_path.exists())
    _common(ctx, r, need_download_tool=need_dl)

    r.test(cfg.home.is_dir(), "Striim home exists", str(cfg.home), "%s not found" % cfg.home,
           "Check [paths] striim_home in the config.")
    if ctx.mdr_node:
        r.test((cfg.home / "bin" / "tools.sh").exists(), "tools.sh present (MDR export)", "",
               "%s missing" % (cfg.home / "bin" / "tools.sh"), "MDR export needs bin/tools.sh.")
    ok, jh = _java_ok(cfg)
    r.test(ok, "Java 17 installed", jh, "no Java 17 under %s or /usr/lib/jvm" % cfg.java_home,
           "Install openjdk-17 or set [general] java_home.")
    r.test(cfg.data.is_dir(), "data dir exists", str(cfg.data), "%s not found" % cfg.data,
           "Mount/create the data directory (holds backup, package, logs).")
    if cfg.data.is_dir():
        r.test(os.access(str(cfg.data), os.W_OK), "data dir writable", "", "not writable", "Fix permissions.")
        if not s.is_mount(cfg.data):
            r.w("data dir %s is not a separate mount point" % cfg.data, "",
                "Confirm this is intended - the backup should not live on the same disk as Striim if avoidable.")
    r.test(s.user_exists(cfg.striim_user), "user '%s' exists" % cfg.striim_user, "",
           "user %s missing" % cfg.striim_user, "Create the service user or fix [general] striim_user.")

    ver, st = s.pkg_info(cfg.package_name)
    r.i("installed package", "%s %s (dpkg status '%s')" % (cfg.package_name, ver, st))
    if ctx.skip_version_check:
        r.w("installed-version check skipped (--skip-version-check)")
    else:
        r.test(ver == cfg.old_version and st == "ii", "installed version is %s" % cfg.old_version,
               "", "expected %s/ii, found %s/%s" % (cfg.old_version, ver, st),
               "This tool upgrades from %s only. Check [general] old_version or use --skip-version-check "
               "if you are certain." % cfg.old_version)
    audit = s.run(["dpkg", "--audit"], mutating=False, check=False, quiet=True)
    r.test(audit.rc == 0 and not audit.out.strip(), "dpkg database is consistent", "",
           "dpkg --audit reports problems:\n" + audit.out.strip(), "Repair broken packages first.")
    r.i("service state", "%s is '%s'" % (cfg.service_name, s.service_state(cfg.service_name)))

    # disk space (sizes from a Python walk: no dependency on 'du' flavour)
    if cfg.home.is_dir():
        totals = s.manifest_totals(s.tree_manifest(cfg.home))
        used = totals["bytes"]
        deb_present = ctx.deb_path is not None and ctx.deb_path.exists()
        need = int(used * cfg.min_free_factor) + (0 if deb_present else int(cfg.extra_space_gb * 1024 ** 3))
        free = s.disk_free(cfg.data) if cfg.data.is_dir() else 0
        r.test(free > need, "enough free space on %s for backup + package" % cfg.data,
               "free %.2f GB, need ~%.2f GB (striim size %.2f GB)" % (free / 1024 ** 3, need / 1024 ** 3, used / 1024 ** 3),
               "free %.2f GB but need ~%.2f GB" % (free / 1024 ** 3, need / 1024 ** 3),
               "Free up space on %s or move the backup via [paths] backup_dir." % cfg.data)
        hfree = s.disk_free(cfg.home)
        r.test(hfree > cfg.min_free_home_gb * 1024 ** 3, "free space on Striim home filesystem",
               "%.2f GB" % (hfree / 1024 ** 3), "only %.2f GB free" % (hfree / 1024 ** 3),
               "The new package needs room under %s." % cfg.home)

    bp = cfg.backup_path
    sealed_ok, _ = artifacts.validate_backup(cfg, s)
    stale = bp.exists() and any(bp.iterdir()) and ctx.state.status("backup") != "done" and not (
        sealed_ok and ctx.state.status("backup") in ("running", "interrupted", "failed"))
    r.test(not stale, "backup target is free", str(bp), "%s already exists and is not empty" % bp,
           "Rename or archive it (it may be a backup from an earlier attempt). The tool never overwrites a backup.")
    if sealed_ok and not stale and bp.exists():
        r.i("a complete sealed backup from an interrupted run exists and will be reused", str(bp))
    if artifacts.partial_path(cfg).exists():
        r.i("leftover partial backup from an interrupted run will be discarded and recreated",
            str(artifacts.partial_path(cfg)))

    for f in cfg.conf_files:
        p = cfg.conf_dir / f
        r.test(p.is_file() and p.stat().st_size > 0, "conf file present and non-empty: %s" % f, "",
               "missing or empty: %s" % p, "Without this file the node identity/keystore cannot be restored.")
        if p.is_file() and f not in ctx.state.data["orig_hashes"]:
            ctx.state.data["orig_hashes"][f] = s.sha256(p)
    ctx.state.save()

    # rollback readiness
    prev = _find_previous_deb(ctx)
    if prev:
        r.p("previous package available for rollback", str(prev))
    else:
        r.w("previous %s %s .deb not found - rollback would restore files from backup only" % (
            cfg.package_name, cfg.old_version),
            "", "Put the old .deb in %s (or set [package] previous_deb) to enable a clean package rollback." % cfg.data)

    # package source
    if ctx.deb_path and ctx.deb_path.exists():
        r.p("new package already present", str(ctx.deb_path))
    else:
        src = ctx.state.inputs.get("deb_source", "")
        if not src:
            r.f("package source", "no .deb in data dir and no download source given",
                "Provide --deb-source (http(s):// or gs://) or place the .deb in %s." % cfg.data)
        elif cfg.source_reachability:
            _check_source(ctx, r, src)
    # MDR reachability (best effort)
    ep = _mdr_endpoint(cfg)
    if ep:
        if s.tcp_open(ep[0], ep[1]):
            r.p("metadata repository reachable (best effort)", "%s:%d" % ep)
        else:
            r.w("metadata repository %s:%d not reachable from this host" % ep, "",
                "Verify the MDR database is up and reachable; upgrade.sh must connect to it.")
    else:
        r.i("metadata repository endpoint not detected in startUp.properties (check skipped)")
    r.conclude()


def _check_source(ctx, r, src):
    s = ctx.sys
    if src.startswith("gs://"):
        res = s.run(["gsutil", "ls", src], mutating=False, check=False, quiet=True, timeout=60)
        r.test(res.rc == 0, "download source reachable (gsutil)", "", "gsutil cannot list %s" % src,
               "Check gcloud auth / bucket path.", severity=WARN)
    else:
        code = s.http_status(src, method="HEAD")
        r.test(code is not None and code < 400, "download source reachable (HTTP %s)" % code, "",
               "HTTP check returned %s" % code, "Check URL / proxy / network. (Some servers reject HEAD; "
               "the download itself is the real test.)", severity=WARN)


def _find_previous_deb(ctx):
    cfg, s = ctx.cfg, ctx.sys
    if cfg.previous_deb and os.path.isfile(cfg.previous_deb):
        return Path(cfg.previous_deb)
    if not cfg.data.is_dir():
        return None
    for p in sorted(cfg.data.glob("*.deb")):
        if s.deb_field(p, "Package") == cfg.package_name and s.deb_field(p, "Version") == cfg.old_version:
            return p
    return None


find_previous_deb = _find_previous_deb


# ---------------------------------------------------------------------------- phase: upgrade
def prereq_upgrade(ctx):
    cfg, s = ctx.cfg, ctx.sys
    r = Results(ctx, "upgrade-phase prerequisites")
    _common(ctx, r)
    for k in ("backup", "package", "verify_inactive"):
        done = ctx.state.status(k) == "done"
        r.test(done or ctx.force or ctx.dry, "pre-phase step done: %s" % k, "", "step '%s' has not completed on this host" % k,
               "Run '--phase pre' first.")
    ok, probs = artifacts.validate_backup(cfg, s)
    r.test(ok, "backup is present and valid", str(cfg.backup_path), "; ".join(probs),
           "Re-run the pre phase to produce a verified backup.", severity=WARN if ctx.dry else FAIL)
    r.test(ctx.deb_path is not None and ctx.deb_path.is_file(), "new package file present",
           str(ctx.deb_path), "package file missing: %s" % ctx.deb_path, "Re-run the pre phase.",
           severity=WARN if ctx.dry else FAIL)
    if ctx.deb_path and ctx.deb_path.is_file():
        want = ctx.state.data["artifacts"].get("package_sha256")
        if want:
            r.test(s.sha256(ctx.deb_path) == want, "package unchanged since validation", "",
                   "package checksum changed after validation", "Re-download and re-run the pre phase.")
    st = s.service_state(cfg.service_name)
    r.test(st in ("inactive", "failed", "unknown", ""), "%s is not running" % cfg.service_name, st,
           "service is '%s'" % st, "Stop it (and on ALL cluster VMs) before upgrading.",
           severity=WARN if ctx.dry else FAIL)
    audit = s.run(["dpkg", "--audit"], mutating=False, check=False, quiet=True)
    r.test(audit.rc == 0 and not audit.out.strip(), "dpkg database is consistent", "",
           "dpkg --audit reports problems:\n" + audit.out.strip(), "Repair broken packages first.")
    _confirm_cluster_stopped(ctx, r)
    r.conclude()


def _confirm_cluster_stopped(ctx, r):
    if ctx.dry:
        r.i("cluster-wide confirmation skipped (dry-run)")
        return
    ok = ctx.ui.confirm("Is striim-node STOPPED on EVERY VM of this cluster, and are the backups/MDR export "
                        "of all VMs complete?")
    r.test(ok, "operator confirmed all cluster VMs stopped and backed up", "", "operator did not confirm",
           "Complete the pre phase on every VM first.")


# ---------------------------------------------------------------------------- phase: start
def prereq_start(ctx):
    cfg, s = ctx.cfg, ctx.sys
    r = Results(ctx, "start-phase prerequisites")
    _common(ctx, r)
    for k in ("remove_old", "install_new", "restore_conf", "fix_ownership"):
        r.test(ctx.state.status(k) == "done" or ctx.force or ctx.dry, "upgrade step done: %s" % k, "",
               "step '%s' has not completed on this host" % k, "Run '--phase upgrade' first.")
    mdr_state = ctx.state.status("mdr_upgrade")
    r.test(mdr_state in ("done", "skipped") or ctx.force or ctx.dry, "MDR upgrade step finished", mdr_state,
           "MDR upgrade status is '%s'" % mdr_state, "Run '--phase upgrade' first.")
    want = ctx.new_version
    ver, st = s.pkg_info(cfg.package_name)
    if want:
        r.test(ver == want and st == "ii", "installed version is %s" % want, "",
               "installed is %s/%s" % (ver, st), "The new package is not installed correctly.")
    else:
        r.i("expected new version unknown (no state) - installed is %s" % ver)
    for f in cfg.conf_files:
        p = cfg.conf_dir / f
        r.test(p.is_file(), "conf file present: %s" % f, "", "missing %s" % p, "Restore from the backup.")
    ok, _ = _java_ok(cfg)
    r.test(ok, "Java 17 installed")
    if s.service_state(cfg.service_name) == "active":
        r.w("%s is already active on this host" % cfg.service_name, "", "Was it started manually?")
    if not ctx.dry:
        ok = ctx.ui.confirm("Has the UPGRADE phase completed successfully on ALL VMs of the cluster? "
                            "Starting any node earlier can corrupt the cluster metadata.")
        r.test(ok, "operator confirmed upgrade finished on all VMs", "", "operator did not confirm",
               "Finish the upgrade phase on every VM first.")
    r.conclude()
