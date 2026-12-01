"""Rollback: put this host back on the old version from the verified backup.

Rollback decides what to do from the REAL system state (installed package
version, files on disk) plus the recorded upgrade state, so it also works when
the upgrade died at an arbitrary point or the state file is incomplete.
"""
import datetime as dt
import os
import shlex
import shutil

from . import artifacts, checks
from .errors import StepFailed, StepSkipped
from .steps import Step

TOUCHING = ("remove_old", "install_new", "restore_conf", "fix_ownership", "mdr_upgrade")
ACTIVE_STATES = ("running", "done", "failed", "interrupted")


def rollback_flags(ctx):
    """(touched, mdr_touched), recomputed on every call from the recorded steps and the real package state.

    Deliberately NOT cached on the context: when a rollback is resumed, rb_assess is skipped as done, so any
    value it had set in memory would be lost and later steps would wrongly decide 'nothing to do'.
    """
    cfg = ctx.cfg
    ver, st = ctx.sys.pkg_info(cfg.package_name)
    touched = any(ctx.state.status(k) in ACTIVE_STATES for k in TOUCHING) or \
        (ver is not None and ver != cfg.old_version) or (st not in ("ii", None) and ver == cfg.old_version)
    mdr = ctx.state.status("mdr_upgrade") in ACTIVE_STATES
    return touched, mdr


class RbAssess(Step):
    key, phase, title = "rb_assess", "rollback", "Assess what the failed/partial upgrade changed"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ver, st = s.pkg_info(cfg.package_name)
        ctx.log.info("   installed package now: %s %s (status '%s')" % (cfg.package_name, ver, st))
        for k in ("backup",) + TOUCHING:
            ctx.log.info("   recorded step %-14s %s" % (k, ctx.state.status(k)))
        touched, mdr = rollback_flags(ctx)
        ok, probs = artifacts.validate_backup(cfg, s)
        if touched:
            ctx.check(ok, "verified backup is available: %s" % cfg.backup_path,
                      "backup unusable: %s" % "; ".join(probs),
                      "Without a valid backup an automatic rollback is unsafe. Contact Striim support; "
                      "do NOT delete anything.")
            ctx.warn("the package/files on this host WERE changed - rollback will restore them")
        else:
            ctx.info("no package/file change was made on this host - rollback only needs to restart the service")
        if mdr:
            ctx.warn("upgrade.sh (metadata repository migration) was started on this host - the shared MDR may "
                     "have been changed and needs a restore (see step rb_mdr)")
        ctx.ui.require("Roll this host back to %s %s? Make sure the other VMs are stopped (or being rolled back)." % (
            cfg.package_name, cfg.old_version), critical=True)


class RbStop(Step):
    key, phase, title = "rb_stop", "rollback", "Make sure the Striim service is stopped"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        s.run(["systemctl", "stop", cfg.service_name], check=False)
        if ctx.dry:
            return ctx.dry_note()
        ctx.check(s.service_state(cfg.service_name) != "active", "%s is stopped" % cfg.service_name,
                  "%s is still active" % cfg.service_name)


class RbRemoveNew(Step):
    key, phase, title = "rb_remove_new", "rollback", "Remove the new package (if installed)"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if not rollback_flags(ctx)[0]:
            raise StepSkipped("nothing was changed")
        ver, st = s.pkg_info(cfg.package_name)
        if ver is None or ver == cfg.old_version or st == "un":
            raise StepSkipped("new package is not installed (found %s/%s)" % (ver, st))
        s.run(["dpkg", "--remove", cfg.package_name])
        if ctx.dry:
            return ctx.dry_note()
        ver, st = s.pkg_info(cfg.package_name)
        ctx.check(ver is None or st in ("rc", "un"), "new package removed (status '%s')" % st,
                  "package still present: %s/%s" % (ver, st))


class RbInstallOld(Step):
    key, phase, title = "rb_install_old", "rollback", "Reinstall the previous package version"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if not rollback_flags(ctx)[0]:
            raise StepSkipped("nothing was changed")
        ver, st = s.pkg_info(cfg.package_name)
        if ver == cfg.old_version and st == "ii":
            raise StepSkipped("%s %s already installed" % (cfg.package_name, ver))
        old = checks.find_previous_deb(ctx)
        if old is None:
            path = ctx.ui.ask("Path to the OLD %s %s .deb (blank = none available)" % (cfg.package_name, cfg.old_version))
            if path and os.path.isfile(path) and s.deb_field(path, "Package") == cfg.package_name and \
                    s.deb_field(path, "Version") == cfg.old_version:
                old = path
        if old is None:
            ctx.ui.require("The old .deb is NOT available. Restore only the files from the backup and the systemd "
                           "unit (dpkg will not list the package until you reinstall %s %s later). Continue?" % (
                               cfg.package_name, cfg.old_version), critical=True)
            self._restore_units()
            ctx.warn("old package not reinstalled - install %s %s with dpkg when you have the .deb" % (
                cfg.package_name, cfg.old_version))
            return
        s.run(["dpkg", "-i", old], timeout=1800)
        if ctx.dry:
            return ctx.dry_note()
        ver, st = s.pkg_info(cfg.package_name)
        ctx.check(ver == cfg.old_version and st == "ii", "%s %s reinstalled" % (cfg.package_name, ver),
                  "expected %s/ii, found %s/%s" % (cfg.old_version, ver, st))

    def _restore_units(self):
        ctx, cfg = self.ctx, self.ctx.cfg
        meta = artifacts.meta_dir(cfg)
        if not meta.is_dir():
            ctx.warn("no saved systemd unit files in %s" % meta)
            return
        for f in sorted(meta.iterdir()):
            dest = "/" + f.name.replace("__", "/")
            if not ctx.dry:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(str(f), dest)
            ctx.info("restored unit file %s" % dest)


class RbRestoreFiles(Step):
    key, phase, title = "rb_restore_files", "rollback", "Restore the Striim directory from the backup"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        if not rollback_flags(ctx)[0]:
            raise StepSkipped("nothing was changed")
        use_rsync = bool(s.which("rsync"))
        if use_rsync:
            cmd = ["rsync", "-aH", "--delete", "%s/" % cfg.backup_path, "%s/" % cfg.home]
        else:
            cmd = ["cp", "-a", "%s/." % cfg.backup_path, "%s/" % cfg.home]
            ctx.warn("rsync not installed: files will be copied over but files that only exist in the new version "
                     "stay in place")
        ctx.ui.require("About to overwrite %s with the backup using: %s  Continue?" % (
            cfg.home, " ".join(shlex.quote(str(c)) for c in cmd)), critical=True)
        s.run(cmd, timeout=cfg.mdr_command_timeout)
        if ctx.dry:
            return ctx.dry_note()
        src, dst = s.tree_manifest(cfg.backup_path), s.tree_manifest(cfg.home)
        missing, extra, changed = s.manifest_diff(src, dst, allow_extra=not use_rsync)
        ctx.check(not (missing or extra or changed), "%s now matches the backup" % cfg.home,
                  "%s differs from backup: %d missing, %d extra, %d changed" % (
                      cfg.home, len(missing), len(extra), len(changed)))


class RbMdr(Step):
    key, phase, title = "rb_mdr", "rollback", "Restore the metadata repository (MDR)"

    def execute(self):
        ctx, cfg = self.ctx, self.ctx.cfg
        if not rollback_flags(ctx)[1]:
            raise StepSkipped("upgrade.sh never ran on this host")
        art = ctx.state.data["artifacts"].get("mdr_export", {})
        if cfg.mdr_restore_command:
            argv = shlex.split(cfg.expand(cfg.mdr_restore_command))
            ctx.ui.require("Run the configured MDR restore command: %s ?" % " ".join(argv), critical=True)
            ctx.sys.run(argv, cwd=str(cfg.home / "bin"), timeout=cfg.mdr_command_timeout)
            if ctx.dry:
                return ctx.dry_note()
            ctx.record("MDR restore command executed", "PASS")
        else:
            ctx.log.warn("   MANUAL ACTION REQUIRED: the tool cannot restore the metadata repository by itself.")
            ctx.log.info("   MDR export file : %s" % (art.get("copy") or art.get("file") or "(none recorded on this host)"))
            ctx.log.info("   Restore it with the procedure confirmed by Striim support (or set [mdr] restore_command),")
            ctx.log.info("   or confirm it was not modified. Do not start Striim on old binaries against a migrated MDR.")
            if not ctx.dry:
                ok = ctx.ui.confirm("Type 'yes' ONLY when the MDR has been restored / confirmed unchanged.",
                                    critical=True, never_auto=True)
                ctx.check(ok, "operator confirmed the MDR is restored or unchanged", "MDR restore not confirmed",
                          "Restore the MDR, then run 'rollback' again.")


class RbStart(Step):
    key, phase, title = "rb_start", "rollback", "Start the old version and verify"

    def execute(self):
        ctx, cfg, s = self.ctx, self.ctx.cfg, self.ctx.sys
        ctx.ui.require("Start %s now? Do this only after ALL VMs have been rolled back and the MDR is consistent." %
                       cfg.service_name, critical=True)
        s.run(["systemctl", "daemon-reload"])
        s.run(["systemctl", "reenable", cfg.service_name])
        s.run(["systemctl", "start", cfg.service_name])
        if ctx.dry:
            return ctx.dry_note()
        ctx.sleep(cfg.start_settle_seconds)
        ctx.check(s.service_state(cfg.service_name) == "active", "%s is active" % cfg.service_name,
                  "%s is '%s'" % (cfg.service_name, s.service_state(cfg.service_name)),
                  "journalctl -u %s -n 100" % cfg.service_name)
        ctx.sleep(cfg.stability_seconds)
        ctx.check(s.service_state(cfg.service_name) == "active", "still active after %ds" % cfg.stability_seconds,
                  "service died after start")
        ver, st = s.pkg_info(cfg.package_name)
        if ver:
            ctx.info("installed package: %s %s (%s)" % (cfg.package_name, ver, st))


def build_rollback_steps(ctx):
    return [cls(ctx) for cls in (RbAssess, RbStop, RbRemoveNew, RbInstallOld, RbRestoreFiles, RbMdr, RbStart)]


def retire_backup(ctx):
    """After a successful rollback the backup of this attempt is renamed so a new attempt never collides with it."""
    cfg = ctx.cfg
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    moved = []
    for p in (cfg.backup_path, artifacts.manifest_path(cfg), artifacts.meta_dir(cfg)):
        if p.exists():
            new = p.with_name(p.name + ".rolled_back_" + stamp)
            os.rename(str(p), str(new))
            moved.append(str(new))
    return moved
