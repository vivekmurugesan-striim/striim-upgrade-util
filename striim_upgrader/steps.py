"""The upgrade steps. Each step: act -> verify -> record. Steps are idempotent and
may probe the real system (applied()) so a resume after a crash is safe."""
import datetime as dt
import os
import re
import shlex
import shutil
import time

from . import artifacts, checks
from .errors import StepFailed, StepSkipped


class Step:
    key = ""
    phase = ""
    title = ""

    def __init__(self, ctx):
        self.ctx = ctx

    def applied(self):
        """True if the real system already shows this step's result (used after an interrupted run)."""
        return None

    def execute(self):
        raise NotImplementedError


# ============================================================================ phase: pre
class PreflightPre(Step):
    key, phase, title = "preflight_pre", "pre", "Prerequisite checks and validation"

    def execute(self):
        checks.prereq_pre(self.ctx)


class StopService(Step):
    key, phase, title = "stop_service", "pre", "Stop the Striim service"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        s.run(["systemctl", "stop", cfg.service_name], timeout=cfg.stop_timeout + 60)
        if ctx.dry:
            return ctx.dry_note()
        state = ""
        deadline = time.time() + cfg.stop_timeout
        while True:
            state = s.service_state(cfg.service_name)
            if state in ("inactive", "failed", "unknown"):
                break
            if time.time() >= deadline:
                break
            ctx.log.info("   service state is '%s', waiting ..." % state)
            ctx.sleep(5)
        s.run(["systemctl", "status", cfg.service_name, "--no-pager"], mutating=False, check=False)
        ctx.check(state in ("inactive", "failed", "unknown"), "%s is stopped (%s)" % (cfg.service_name, state),
                  "%s state is '%s' after %ds" % (cfg.service_name, state, cfg.stop_timeout),
                  "Check 'journalctl -u %s'; a stuck JVM may need to be stopped manually." % cfg.service_name)
        r = s.run(["pgrep", "-u", cfg.striim_user, "-a", "java"], mutating=False, check=False, quiet=True)
        ctx.check(r.rc != 0, "no java process left running as '%s'" % cfg.striim_user,
                  "java still running as %s:\n%s" % (cfg.striim_user, r.out.strip()),
                  "Stop the leftover process gracefully, then resume.")


class MdrExport(Step):
    key, phase, title = "mdr_export", "pre", "MDR (metadata repository) export backup"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ctx.ui.require("MDR export runs on ONE VM only. Confirm striim-node is STOPPED on ALL VMs of the cluster.",
                       critical=True)
        bindir = cfg.home / "bin"
        target = bindir / cfg.mdr_export_file
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        if target.exists() and not ctx.dry:
            prev = target.with_name(target.name + ".prev-" + stamp)
            os.replace(str(target), str(prev))
            ctx.info("moved previous export aside to %s" % prev)
        started = time.time()
        s.run(shlex.split(cfg.expand(cfg.mdr_export_command)), cwd=str(bindir), timeout=cfg.mdr_command_timeout)
        if ctx.dry:
            return ctx.dry_note()
        ctx.check(target.is_file(), "%s exists" % target, "%s was not created" % target,
                  "Check the export command output above.")
        ctx.check(target.stat().st_mtime >= started - 2, "export file written by this run",
                  "export file is older than this run")
        ctx.check(target.stat().st_size > 0, "export size %d bytes" % target.stat().st_size, "export file is empty")
        try:
            how = s.json_sanity(target)
            ctx.check(True, "export is valid JSON (%s)" % how, "")
        except Exception as exc:  # noqa
            ctx.check(False, "", "export is not valid JSON: %s" % exc)
        cfg.artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        copy = cfg.artifact_dir / ("mdr_export_%s_%s.json" % (s.hostname(), stamp))
        shutil.copy2(str(target), str(copy))
        want = s.sha256(target)
        ctx.check(s.sha256(copy) == want, "second copy stored at %s (sha256 match)" % copy,
                  "copy checksum mismatch")
        ctx.state.set_artifact("mdr_export", {"file": str(target), "copy": str(copy), "sha256": want,
                                              "bytes": target.stat().st_size})


class Backup(Step):
    key, phase, title = "backup", "pre", "Back up the Striim directory"

    def applied(self):
        ok, _ = artifacts.validate_backup(self.ctx.cfg, self.ctx.sys)
        if not ok:
            return None
        doc = artifacts.read_manifest(self.ctx.cfg) or {}
        t = doc.get("totals", {})
        self.ctx.state.set_artifact("backup", {"path": str(self.ctx.cfg.backup_path),
                                               "manifest": str(artifacts.manifest_path(self.ctx.cfg)),
                                               "entries": t.get("entries"), "files": t.get("files"),
                                               "bytes": t.get("bytes")})
        return True

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        final, part = cfg.backup_path, artifacts.partial_path(cfg)
        if final.exists() and any(final.iterdir()):
            raise StepFailed("%s already exists and is not empty - refusing to overwrite" % final,
                             remedy="Rename/archive the old backup directory and its .manifest.json, then resume.")
        if part.exists() and not ctx.dry:
            ctx.info("discarding leftover partial backup %s" % part)
            shutil.rmtree(str(part))
        if not ctx.dry:
            part.mkdir(parents=True, exist_ok=False)
        # 'cp -a SRC/. DST/' copies hidden dirs (e.g. .striim) and keeps owner/perms/timestamps
        s.run(["cp", "-a", "%s/." % cfg.home, "%s/" % part])
        if ctx.dry:
            return ctx.dry_note()
        src, dst = s.tree_manifest(cfg.home), s.tree_manifest(part)
        st_src, st_dst = s.manifest_totals(src), s.manifest_totals(dst)
        ctx.log.info("   source: %s" % st_src)
        ctx.log.info("   backup: %s" % st_dst)
        missing, extra, changed = s.manifest_diff(src, dst)
        ctx.check(not (missing or extra or changed), "backup matches %s (every path, size and mode)" % cfg.home,
                  "backup differs: %d missing, %d extra, %d changed (e.g. %s)" % (
                      len(missing), len(extra), len(changed), (missing + extra + changed)[:3]),
                  "Check free space and re-run; the partial backup will be discarded and recreated.")
        hashes = {}
        for f in cfg.conf_files:
            a, b = s.sha256(cfg.conf_dir / f), s.sha256(part / "conf" / f)
            ctx.check(a == b, "conf backup checksum OK: %s" % f, "checksum mismatch in backup for %s" % f)
            hashes[f] = a
        # Everything that describes the backup is written BEFORE the final rename; the rename is the single
        # atomic "seal". A crash at any earlier point leaves only the .partial dir (redone on resume); a crash
        # right after the rename leaves a complete, manifest-backed backup that Backup.applied() recognises.
        # systemd unit files are kept too: lets rollback rebuild the service even without the old .deb
        meta = artifacts.meta_dir(cfg)
        meta.mkdir(parents=True, exist_ok=True)
        for unit in ("/usr/lib/systemd/system/%s.service" % cfg.service_name,
                     "/etc/systemd/system/%s.service" % cfg.service_name):
            if os.path.isfile(unit):
                shutil.copy2(unit, str(meta / (unit.strip("/").replace("/", "__"))))
        ver, _ = s.pkg_info(cfg.package_name)
        artifacts.write_manifest(cfg, s.hostname(), ver, st_dst, hashes)
        os.rename(str(part), str(final))
        ctx.state.set_artifact("backup", {"path": str(final), "manifest": str(artifacts.manifest_path(cfg)),
                                          "entries": st_dst["entries"], "files": st_dst["files"],
                                          "bytes": st_dst["bytes"]})
        ctx.info("backup complete and sealed: %s (manifest %s)" % (final, artifacts.manifest_path(cfg)))


class AcquirePackage(Step):
    key, phase, title = "package", "pre", "Obtain and validate the new .deb package"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        deb = ctx.deb_path
        if deb.exists() and deb.stat().st_size > 0:
            ctx.info("%s already present - download skipped" % deb)
        else:
            self._download(deb)
        if ctx.dry:
            return ctx.dry_note()
        ctx.check(deb.is_file() and deb.stat().st_size > 0, "%s exists (%d bytes)" % (deb, deb.stat().st_size),
                  "package file missing or empty")
        digest = s.sha256(deb)
        ctx.info("sha256: %s" % digest)
        want = (ctx.state.inputs.get("sha256") or cfg.sha256 or "").lower()
        if want:
            ctx.check(digest == want, "sha256 matches the expected value", "sha256 does not match the expected value",
                      "The download is corrupt or is not the release you expect. Delete it and fetch again.")
        elif cfg.require_sha256:
            ctx.check(False, "", "no sha256 supplied but [package] require_sha256 is true",
                      "Provide --sha256 or [package] sha256.")
        else:
            ctx.warn("no sha256 supplied - integrity of the download cannot be proven",
                     "Pass --sha256 <value from the release notes>.")
        r = s.run(["dpkg-deb", "-c", deb], mutating=False, check=False, quiet=True)
        ctx.check(r.rc == 0, "package archive is readable end to end", "dpkg-deb cannot read the archive (truncated?)",
                  "Delete the file and download again.")
        pkg, ver = s.deb_field(deb, "Package"), s.deb_field(deb, "Version")
        arch_pkg = s.deb_field(deb, "Architecture")
        arch_sys = s.run(["dpkg", "--print-architecture"], mutating=False, check=False, quiet=True).out.strip()
        ctx.check(pkg == cfg.package_name, "package name is %s" % cfg.package_name, "unexpected package name '%s'" % pkg)
        ctx.check(bool(ver) and ver != cfg.old_version, "package version %s differs from %s" % (ver, cfg.old_version),
                  "package version '%s' is empty or equals the installed %s" % (ver, cfg.old_version))
        if arch_sys and arch_pkg not in ("all", arch_sys):
            ctx.check(False, "", "package architecture %s does not match this host (%s)" % (arch_pkg, arch_sys))
        ctx.info("architecture %s / host %s" % (arch_pkg, arch_sys or "?"))
        if cfg.expected_new_version:
            ctx.check(ver == cfg.expected_new_version, "version equals expected %s" % cfg.expected_new_version,
                      "package is %s but config expects %s" % (ver, cfg.expected_new_version),
                      "Wrong file? Check [general] expected_new_version and the package you downloaded.")
        cur, _ = s.pkg_info(cfg.package_name)
        if cur:
            ctx.check(s.ver_gt(ver, cur), "%s is newer than installed %s" % (ver, cur),
                      "%s is NOT newer than installed %s" % (ver, cur), "That is an older/same package - wrong file.")
        ctx.state.set_input("new_version", ver)
        ctx.state.set_artifact("package_sha256", digest)
        ctx.state.set_artifact("package", {"file": str(deb), "version": ver, "sha256": digest,
                                           "bytes": deb.stat().st_size})
        ctx.new_version = ver
        ctx.ui.require("Package %s  version %s  sha256 %s...  - is this the correct release to install?" % (
            deb.name, ver, digest[:16]))

    def _download(self, deb):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        src = ctx.state.inputs.get("deb_source", "")
        if not src:
            raise StepFailed("%s not found and no download source was given" % deb,
                             remedy="Provide --deb-source or place the file in %s." % cfg.data)
        tool = checks._download_tool(ctx)
        if not tool:
            raise StepFailed("no download tool (wget/curl/gsutil) available", remedy="Install wget or curl.")
        part = deb.with_name(deb.name + ".part")
        if part.exists() and not ctx.dry:
            part.unlink()
        cmd = {"gsutil": ["gsutil", "cp", src, part],
               "wget": ["wget", "--progress=dot:giga", "-O", part, src],
               "curl": ["curl", "-fL", "--retry", "3", "-o", part, src]}[tool]
        last = None
        for attempt in range(1, max(1, cfg.download_retries) + 1):
            try:
                s.run(cmd, timeout=cfg.download_timeout)
                last = None
                break
            except StepFailed as exc:
                last = exc
                ctx.log.warn("   download attempt %d/%d failed: %s" % (attempt, cfg.download_retries, exc))
                if part.exists() and not ctx.dry:
                    part.unlink()
                ctx.sleep(5 * attempt)
        if last:
            raise StepFailed("download failed after %d attempts: %s" % (cfg.download_retries, last),
                             remedy="Check network/credentials/URL, or copy the .deb to %s manually." % cfg.data)
        if not ctx.dry:
            os.replace(str(part), str(deb))   # a half downloaded file is never named like the package


class VerifyInactive(Step):
    key, phase, title = "verify_inactive", "pre", "Verify the Striim service is inactive"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        s.run(["systemctl", "status", cfg.service_name, "--no-pager"], mutating=False, check=False)
        if ctx.dry:
            return ctx.dry_note()
        st = s.service_state(cfg.service_name)
        ctx.check(st in ("inactive", "failed", "unknown"), "%s is not running (%s)" % (cfg.service_name, st),
                  "%s is '%s' - do NOT continue" % (cfg.service_name, st), "Stop the service and resume.")


# ============================================================================ phase: upgrade
class PreflightUpgrade(Step):
    key, phase, title = "preflight_upgrade", "upgrade", "Upgrade-phase prerequisite checks"

    def execute(self):
        checks.prereq_upgrade(self.ctx)


class RemoveOld(Step):
    key, phase, title = "remove_old", "upgrade", "Remove the existing Striim package (config stays on disk)"

    def applied(self):
        # Only a positive sighting counts: dpkg reports the OLD version in state 'rc' (removed, config kept).
        # "dpkg knows nothing" (None) is also what a failed query returns, so it is NOT evidence of removal.
        ver, st = self.ctx.sys.pkg_info(self.ctx.cfg.package_name)
        return True if (ver == self.ctx.cfg.old_version and st == "rc") else None

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ctx.require_steps("backup", "package")
        st = s.service_state(cfg.service_name)
        ctx.check(st in ("inactive", "failed", "unknown") or ctx.dry, "%s is not running" % cfg.service_name,
                  "%s is running" % cfg.service_name, "Stop it first.")
        ok, probs = artifacts.validate_backup(cfg, s)
        ctx.check(ok or ctx.dry, "backup %s verified and sealed" % cfg.backup_path, "; ".join(probs),
                  "Re-run the pre phase to make a good backup. Nothing has been removed yet.")
        ctx.ui.require("About to REMOVE package %s (config files stay). Backup %s is verified. Continue?" % (
            cfg.package_name, cfg.backup_path), critical=True)
        s.run(["dpkg", "--remove", cfg.package_name])
        if ctx.dry:
            return ctx.dry_note()
        ver, st = s.pkg_info(cfg.package_name)
        ctx.check(ver is None or st in ("rc", "un"), "package removed (dpkg status '%s')" % st,
                  "unexpected dpkg status '%s' after remove" % st)
        if not cfg.conf_dir.is_dir():
            ctx.warn("%s vanished during removal - it will be rebuilt from the backup" % cfg.conf_dir)


class InstallNew(Step):
    key, phase, title = "install_new", "upgrade", "Install the new Striim package"

    def applied(self):
        ver, st = self.ctx.sys.pkg_info(self.ctx.cfg.package_name)
        return True if (self.ctx.new_version and ver == self.ctx.new_version and st == "ii") else None

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ctx.check(ctx.deb_path is not None and (ctx.deb_path.is_file() or ctx.dry), "package file present",
                  "package file %s missing" % ctx.deb_path)
        s.run(["dpkg", "-i", ctx.deb_path], timeout=1800)
        if ctx.dry:
            return ctx.dry_note()
        ver, st = s.pkg_info(cfg.package_name)
        ctx.check(ver == ctx.new_version and st == "ii", "%s %s installed (status '%s')" % (cfg.package_name, ver, st),
                  "expected %s/ii, found %s/%s" % (ctx.new_version, ver, st),
                  "Read the dpkg output above. You can retry; the backup is untouched.")
        state = s.service_state(cfg.service_name)
        if state == "active":
            ctx.warn("the package started %s on install - stopping it again (must stay down until ALL VMs are done)" %
                     cfg.service_name)
            s.run(["systemctl", "stop", cfg.service_name])
            ctx.check(s.service_state(cfg.service_name) != "active", "service stopped again",
                      "service still active after install")


class RestoreConf(Step):
    key, phase, title = "restore_conf", "upgrade", "Restore sks.p12 / sksKey.pwd / startUp.properties from backup"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if not cfg.conf_dir.is_dir() and not ctx.dry:
            cfg.conf_dir.mkdir(parents=True)
        for f in cfg.conf_files:
            src = cfg.backup_path / "conf" / f
            ctx.check(src.is_file() or ctx.dry, "backup file exists: %s" % src, "missing in backup: %s" % src)
            s.run(["cp", "-p", src, cfg.conf_dir / f])
        if ctx.dry:
            return ctx.dry_note()
        for f in cfg.conf_files:
            new, bak = s.sha256(cfg.conf_dir / f), s.sha256(cfg.backup_path / "conf" / f)
            ctx.check(new == bak, "restored file identical to backup: %s" % f, "checksum mismatch after restore: %s" % f)
            orig = ctx.state.data["orig_hashes"].get(f)
            if orig:
                ctx.check(new == orig, "%s identical to the pre-upgrade original" % f,
                          "%s differs from the pre-upgrade original" % f)


class VerifyProps(Step):
    key, phase, title = "verify_props", "upgrade", "Verify startUp.properties"

    def execute(self):
        ctx, cfg = self.ctx, self.ctx.cfg
        p = cfg.conf_dir / "startUp.properties"
        if ctx.dry:
            return ctx.dry_note()
        rx = re.compile(cfg.secret_key_pattern, re.I)
        lines = p.read_text(errors="replace").splitlines()
        live = [l for l in lines if l.strip() and not l.strip().startswith("#")]
        ctx.log.info("   %s (secrets masked):" % p)
        for l in lines:
            if "=" in l and not l.strip().startswith("#"):
                k, v = l.split("=", 1)
                l = ("%s=********" % k) if rx.search(k) else l
            ctx.log.out(l)
        ctx.check(len(live) > 0, "startUp.properties has %d active settings" % len(live),
                  "startUp.properties has no active settings")
        ctx.ui.require("Review the masked startUp.properties above. Does it look right (data present, correct node)?")


class FixOwnership(Step):
    key, phase, title = "fix_ownership", "upgrade", "Set owner of conf files to the Striim user"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        for f in cfg.conf_files:
            s.run(["chown", "%s:%s" % (cfg.striim_user, cfg.striim_group), cfg.conf_dir / f])
        if ctx.dry:
            return ctx.dry_note()
        for f in cfg.conf_files:
            owner, group = s.owner_of(cfg.conf_dir / f)
            ctx.check((owner, group) == (cfg.striim_user, cfg.striim_group), "%s owned by %s:%s" % (f, owner, group),
                      "%s is owned by %s:%s" % (f, owner, group))


class MdrUpgrade(Step):
    key, phase, title = "mdr_upgrade", "upgrade", "Run the Striim metadata upgrade (upgrade.sh -a forward)"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if cfg.mdr_upgrade_runs_on == "mdr_node" and not ctx.mdr_node:
            raise StepSkipped("[mdr] upgrade_runs_on = mdr_node and this host is not the MDR node")
        ctx.require_steps("install_new", "restore_conf", "fix_ownership")
        argv = shlex.split(cfg.expand(cfg.mdr_upgrade_command))
        prev = ctx.state.status(self.key)
        if prev in ("interrupted", "failed"):
            ctx.ui.require("A previous upgrade.sh run on this host ended as '%s'. Re-running relies on Striim's own "
                           "migration history. Review its log first. Continue?" % prev, critical=True)
        script = argv[0]
        if not ctx.dry and os.path.isfile(script):
            s.run(["chmod", "+x", script])
        ctx.ui.require("Running '%s' on this VM (updates the shared metadata repository). Continue?" % " ".join(argv),
                       critical=True)
        res = s.run(argv, timeout=cfg.mdr_command_timeout)
        if ctx.dry:
            return ctx.dry_note()
        ctx.check(res.rc == 0, "upgrade.sh exit code 0", "upgrade.sh exit code %d" % res.rc)
        rx = re.compile(cfg.mdr_error_patterns)
        bad = [l for l in res.out.splitlines() if rx.search(l)]
        ctx.check(not bad, "no error lines matched %r in the output" % cfg.mdr_error_patterns,
                  "error lines found:\n" + "\n".join(bad[:10]),
                  "Read the output; if the lines are benign adjust [mdr] error_patterns. If not, see the rollback guide.")
        if ctx.new_version and ctx.new_version not in res.out:
            ctx.warn("output does not mention the new version %s - read it carefully" % ctx.new_version)
        ctx.ui.require("Read the upgrade.sh output above. Did the metadata migration complete successfully?")


# ============================================================================ phase: start
class PreflightStart(Step):
    key, phase, title = "preflight_start", "start", "Start-phase prerequisite checks"

    def execute(self):
        checks.prereq_start(self.ctx)


class StartService(Step):
    key, phase, title = "start_service", "start", "Start the Striim service and verify it stays up"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ctx.started_service_at = dt.datetime.now()
        s.run(["systemctl", "daemon-reload"])
        s.run(["systemctl", "reenable", cfg.service_name])
        s.run(["systemctl", "start", cfg.service_name])
        if ctx.dry:
            return ctx.dry_note()
        ctx.sleep(cfg.start_settle_seconds)
        ctx.check(s.service_state(cfg.service_name) == "active", "%s is active" % cfg.service_name,
                  "%s state is '%s'" % (cfg.service_name, s.service_state(cfg.service_name)),
                  "Run: journalctl -u %s -n 100  and see the troubleshooting guide." % cfg.service_name)
        en = s.service_enabled(cfg.service_name)
        ctx.check(en == "enabled", "%s is enabled on boot" % cfg.service_name, "is-enabled says '%s'" % en)
        waited = 0
        while waited < cfg.stability_seconds:
            chunk = min(5, cfg.stability_seconds - waited)
            ctx.sleep(chunk)
            waited += chunk
            ctx.check(s.service_state(cfg.service_name) == "active", "",
                      "service died %ds after start" % waited, "Check journalctl -u %s." % cfg.service_name)
        ctx.log.ok("   verified: %s stayed active for %ds" % (cfg.service_name, cfg.stability_seconds))
        ctx.record("service stayed active for %ds" % cfg.stability_seconds, "PASS")
        s.run(["systemctl", "status", cfg.service_name, "--no-pager"], mutating=False, check=False)


class PostChecks(Step):
    key, phase, title = "post_checks", "start", "Post-upgrade health checks"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if ctx.dry:
            return ctx.dry_note()
        ver, st = s.pkg_info(cfg.package_name)
        if ctx.new_version:
            ctx.check(ver == ctx.new_version and st == "ii", "installed version is %s" % ver,
                      "installed is %s/%s, expected %s" % (ver, st, ctx.new_version))
        r = s.run(["pgrep", "-u", cfg.striim_user, "-a", "java"], mutating=False, check=False, quiet=True)
        ctx.check(r.rc == 0, "Striim java process is running", "no java process owned by %s" % cfg.striim_user)
        self._wait_health()
        since = getattr(ctx, "started_service_at", ctx.started_at).strftime("%Y-%m-%d %H:%M:%S")
        j = s.run(["journalctl", "-u", cfg.service_name, "--since", since, "-p", "err", "--no-pager", "-q"],
                  mutating=False, check=False, quiet=True)
        errs = [l for l in j.out.splitlines() if l.strip()]
        if errs:
            ctx.warn("%d error-level journal line(s) since start, e.g.: %s" % (len(errs), errs[0][:200]),
                     "Review: journalctl -u %s -p err" % cfg.service_name)
        else:
            ctx.log.ok("   verified: no error-level journal entries since start")
            ctx.record("no error-level journal entries since start", "PASS")
        ctx.log.info("   MANUAL follow-ups (cannot be automated safely):")
        for line in ("confirm the cluster shows ALL nodes on version %s" % (ctx.new_version or ver),
                     "confirm applications are running (or restart them per your runbook) and lag is normal",
                     "record the report + log files + backup location in the change ticket",
                     "keep %s and the MDR export until the change is formally closed" % cfg.backup_path):
            ctx.log.info("     - " + line)

    def _wait_health(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        probes = []
        if cfg.app_port:
            probes.append(("TCP port %d listening" % cfg.app_port, lambda: s.tcp_open("127.0.0.1", cfg.app_port)))
        if cfg.health_url:
            probes.append(("health URL answers", lambda: (s.http_status(cfg.health_url) or 999) < 400))
        for name, fn in probes:
            deadline = time.time() + cfg.health_timeout
            ok = fn()
            while not ok and time.time() < deadline:
                ctx.sleep(5)
                ok = fn()
            if ok:
                ctx.log.ok("   verified: " + name)
                ctx.record(name, "PASS")
            elif cfg.health_check_strict:
                ctx.check(False, "", "%s did not become true within %ds" % (name, cfg.health_timeout))
            else:
                ctx.warn("%s did not become true within %ds" % (name, cfg.health_timeout),
                         "Striim can take minutes to start; verify manually. Set [service] app_port=0 to disable.")


# ============================================================================ plans
def build_steps(ctx, phase):
    pre = [PreflightPre, StopService] + ([MdrExport] if ctx.mdr_node else []) + [Backup, AcquirePackage, VerifyInactive]
    up = [PreflightUpgrade, RemoveOld, InstallNew, RestoreConf, VerifyProps, FixOwnership, MdrUpgrade]
    start = [PreflightStart, StartService, PostChecks]
    plan = {"pre": pre, "upgrade": up, "start": start, "all": pre + up, "full": pre + up + start}[phase]
    return [cls(ctx) for cls in plan]
