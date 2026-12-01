"""Command line interface: striim_upgrade.py <command> [options]."""
import argparse
import datetime as dt
import getpass
import os
import signal
import sys
import time
from pathlib import Path

from . import TOOL_NAME, __version__, report, rollback as rb
from .config import SCHEMA, load_config, find_config
from .context import Context
from .errors import (ConfigError, EXIT_ABORTED, EXIT_CONFIG, EXIT_INTERRUPTED, EXIT_LOCKED, EXIT_OK, EXIT_PREREQ,
                     EXIT_ROLLED_BACK, EXIT_STEP_FAILED, Interrupted, LockError, OperatorAbort, UpgradeError)
from .log import Logger
from .runner import run_steps
from .state import HostLock, StateStore
from .steps import build_steps
from .system import System
from .ui import UI

# seams for tests
SYSTEM_FACTORY = System
SLEEP = time.sleep

PHASES = ["pre", "upgrade", "start", "all", "full"]
EPILOG = """
phases:
  pre      checks, stop service, [MDR export on ONE VM], backup, get + validate .deb       (every VM)
  upgrade  remove old pkg, install new, restore conf, verify props, chown, upgrade.sh      (every VM)
  start    daemon-reload, reenable, start, health checks   (ONLY after 'upgrade' finished on ALL VMs)
  all      pre + upgrade   (never starts the service)
  full     pre + upgrade + start   (single-node installations)
"""


def build_parser():
    p = argparse.ArgumentParser(prog="striim_upgrade.py", description="Striim in-place upgrade automation (%s %s)" %
                                (TOOL_NAME, __version__), epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version="%s %s" % (TOOL_NAME, __version__))
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def common(sp, runs=True):
        sp.add_argument("-c", "--config", help="config file (default: $STRIIM_UPGRADE_CONFIG, "
                                               "/etc/striim-upgrade/upgrade.conf; the current directory is NOT searched)")
        if runs:
            sp.add_argument("--dry-run", action="store_true", help="show what would run; change nothing")
            sp.add_argument("--assume-yes", "--yes", dest="assume_yes", action="store_true",
                            help="auto-answer confirmations (NOT recommended in production; recorded in the report)")
            sp.add_argument("--no-prompts", "--auto", dest="no_prompts", action="store_true",
                            help="skip the 'proceed to next step?' gates (safety confirmations stay)")
            sp.add_argument("--force", action="store_true", help="ignore 'earlier step must be done' guards")
            sp.add_argument("--rerun", action="store_true", help="re-execute steps already marked done")
            sp.add_argument("--operator", help="name of the person running the upgrade (for the report)")
            sp.add_argument("--ticket", help="change ticket id (for the report)")
            sp.add_argument("--no-color", action="store_true")

    def pkgopts(sp):
        sp.add_argument("--mdr-node", action="store_true", help="run the MDR export on THIS VM (ONE VM only)")
        sp.add_argument("--no-mdr-node", action="store_true", help="this VM does not run the MDR export")
        sp.add_argument("--deb-name", help="file name of the new .deb in the data dir (overrides config)")
        sp.add_argument("--deb-source", help="http(s):// URL or gs:// URI to download the .deb from")
        sp.add_argument("--sha256", help="expected sha256 of the .deb (recommended)")
        sp.add_argument("--skip-version-check", action="store_true", help="do not require the old version installed")

    r = sub.add_parser("run", help="run an upgrade phase on this VM")
    common(r)
    pkgopts(r)
    r.add_argument("--phase", required=True, choices=PHASES)

    pf = sub.add_parser("preflight", help="run only the prerequisite checks (changes nothing)")
    common(pf)
    pkgopts(pf)
    pf.add_argument("--phase", default="pre", choices=["pre", "upgrade", "start"])

    rbp = sub.add_parser("rollback", help="restore this VM to the old version from the verified backup")
    common(rbp)

    stp = sub.add_parser("status", help="show what has been done on this VM")
    common(stp, runs=False)
    rp = sub.add_parser("report", help="regenerate the report from the recorded state")
    common(rp, runs=False)
    ic = sub.add_parser("init-config", help="write a documented sample configuration file")
    ic.add_argument("-o", "--output", default="upgrade.conf")
    return p


# ------------------------------------------------------------------------------ helpers
def _overrides(args):
    o = {}
    if getattr(args, "no_prompts", False):
        o["step_prompts"] = False
    if getattr(args, "no_color", False):
        o["color"] = "never"
    if getattr(args, "deb_name", None):
        o["deb_name"] = os.path.basename(args.deb_name)
    if getattr(args, "deb_source", None):
        o["deb_source"] = args.deb_source
    if getattr(args, "sha256", None):
        o["sha256"] = args.sha256
    return o


def _make_dirs(cfg, dry):
    ok = True
    for d in (cfg.work, cfg.log_dir, cfg.state_dir, cfg.report_dir, cfg.artifact_dir):
        try:
            d.mkdir(parents=True, exist_ok=True, mode=0o750)
        except OSError:
            ok = False
            if not dry:
                raise ConfigError("cannot create %s - is [paths] data_dir mounted and writable?" % d)
    return ok


def _pick_deb(ctx):
    cfg, s, ui, log = ctx.cfg, ctx.sys, ctx.ui, ctx.log
    cands = sorted(cfg.data.glob("*.deb"), key=lambda p: p.stat().st_mtime, reverse=True) if cfg.data.is_dir() else []
    if not cands:
        return None
    inst, _ = s.pkg_info(cfg.package_name)
    log.info("Found %d .deb file(s) in %s (newest first). Installed version: %s" % (len(cands), cfg.data, inst))
    for n, p in enumerate(cands, 1):
        pk, vr = s.deb_field(p, "Package"), s.deb_field(p, "Version")
        if pk != cfg.package_name:
            note = "not a %s package" % cfg.package_name
        elif inst and vr and s.ver_gt(vr, inst):
            note = "NEWER than installed -> candidate"
        else:
            note = "same/older than installed -> do NOT use"
        when = dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        log.out("%d) %s | %s %s | %.0f MB | %s | %s" % (n, p.name, pk or "?", vr or "?", p.stat().st_size / 1024 ** 2, when, note))
    if not ui.interactive or ui.assume_yes:
        return None
    ans = ui.ask("Number of the .deb to use (0 = none of these / download a new one)", default="0",
                 validator=lambda a: None if a.isdigit() and 0 <= int(a) <= len(cands) else "enter 0-%d" % len(cands))
    return None if ans == "0" else cands[int(ans) - 1].name


def resolve_inputs(ctx, args):
    """Gather every detail the operator must provide, once, and remember it in the state file."""
    cfg, state, ui = ctx.cfg, ctx.state, ctx.ui
    inp = state.inputs
    default_op = os.environ.get("SUDO_USER") or getpass.getuser()
    op = getattr(args, "operator", None) or inp.get("operator") or ui.ask("Your name (for the audit trail)", default_op)
    ticket = getattr(args, "ticket", None) or inp.get("change_ticket")
    if ticket is None:
        ticket = ui.ask("Change ticket / reference number", "", required=cfg.require_change_ticket)
    inp["operator"], inp["change_ticket"] = op, ticket

    phase = ctx.phase
    if phase in ("pre", "all", "full") or ctx.command == "preflight" and phase == "pre":
        if getattr(args, "mdr_node", False):
            inp["mdr_node"] = True
        elif getattr(args, "no_mdr_node", False):
            inp["mdr_node"] = False
        elif "mdr_node" not in inp:
            ans = ui.ask("Should THIS VM run the MDR (metadata) export? Answer yes on exactly ONE VM of the cluster",
                         "no", validator=lambda a: None if a.lower() in ("yes", "no", "y", "n") else "yes or no")
            inp["mdr_node"] = ans.lower() in ("yes", "y")
    ctx.mdr_node = bool(inp.get("mdr_node", False))

    if phase in ("pre", "upgrade", "all", "full") or (ctx.command == "preflight" and phase != "start"):
        name = cfg.deb_name or inp.get("deb_name") or _pick_deb(ctx)
        if not name:
            name = ui.ask("File name of the new striim-node .deb (stored in %s)" % cfg.data, required=True)
        name = os.path.basename(name)
        src = cfg.deb_source or inp.get("deb_source") or ""
        ctx.deb_path = cfg.data / name
        need_src = not ctx.deb_path.exists() and not src and phase in ("pre", "all", "full")
        if need_src:
            src = ui.ask("%s not found. Download URL (http/https) or gs:// URI" % ctx.deb_path, required=True,
                         validator=lambda a: None if a.startswith(("http://", "https://", "gs://")) else
                         "must start with http://, https:// or gs://")
        inp["deb_name"], inp["deb_source"] = name, src
        if cfg.sha256:
            inp["sha256"] = cfg.sha256.lower()
        if ctx.deb_path.exists():
            v = ctx.sys.deb_field(ctx.deb_path, "Version")
            if v:
                inp["new_version"] = v
    elif inp.get("deb_name"):
        ctx.deb_path = cfg.data / inp["deb_name"]
    ctx.new_version = inp.get("new_version") or ctx.new_version
    state.save()


def _attest_change_window(ctx):
    ctx.ui.require("Is the change approved, the maintenance window agreed with the application owners, and are "
                   "Striim applications/pipelines allowed to stop now?", critical=True)


def _do_rollback(ctx):
    ctx.command, ctx.phase = "rollback", "rollback"
    steps = rb.build_rollback_steps(ctx)
    result = run_steps(ctx, steps, ns="rollback_steps", allow_rollback=False)
    if result.outcome == "completed":
        ctx.archive_after_report = True
    return result


# ------------------------------------------------------------------------------ commands
def cmd_init_config(args):
    out = Path(args.output)
    if out.exists():
        print("refusing to overwrite existing %s" % out)
        return EXIT_CONFIG
    example = Path(__file__).resolve().parent.parent / "config" / "upgrade.conf.example"
    if example.is_file():
        out.write_text(example.read_text())
    else:
        lines, sec = [], None
        for s, k, _a, _t, d in SCHEMA:
            if s != sec:
                lines += ["", "[%s]" % s]
                sec = s
            lines.append("%s = %s" % (k, ", ".join(d) if isinstance(d, list) else d))
        out.write_text("\n".join(lines) + "\n")
    print("wrote %s - review every setting before use" % out)
    return EXIT_OK


def cmd_status(args, cfg):
    sys_ = SYSTEM_FACTORY(Logger(quiet=True), False)
    path = cfg.state_dir / ("state_%s.json" % sys_.hostname())
    if not path.exists():
        print("No upgrade state recorded on this host (%s)." % path)
        return EXIT_OK
    st = StateStore(path, sys_.hostname(), persist=False)
    d = st.data
    print("Host %s | attempt %s | operator %s | ticket %s | new version %s" % (
        d["host"], d["attempt"], d["inputs"].get("operator", "-"), d["inputs"].get("change_ticket", "-"),
        d["inputs"].get("new_version", "-")))
    for ph, keys in report.PHASE_KEYS.items():
        print("\n%s" % ph.upper())
        for row in report._steps_table(d, keys, "steps"):
            print("  %-12s %-18s %s %s" % (row["status"], row["key"], row["finished"] or row["started"] or "", row["message"][:80]))
    if d["rollback_steps"]:
        print("\nROLLBACK")
        for row in report._steps_table(d, report.RB_KEYS, "rollback_steps"):
            print("  %-12s %-18s %s" % (row["status"], row["key"], row["message"][:80]))
    print("\nstate file: %s" % path)
    return EXIT_OK


def execute(args, cfg):
    command = args.command
    dry = bool(getattr(args, "dry_run", False))
    for k, v in _overrides(args).items():     # idempotent: main() already applied them via load_config
        setattr(cfg, k, v)
    host = SYSTEM_FACTORY(Logger(quiet=True), False).hostname()
    have_dirs = _make_dirs(cfg, dry)
    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "-%d" % os.getpid()
    suffix = "_dryrun" if dry else ""
    log_file = cfg.log_dir / ("striim_upgrade_%s_%s_%s%s.log" % (host, run_id.split("-")[0], command, suffix)) if have_dirs else None
    jsonl = log_file.with_suffix(".jsonl") if log_file else None
    log = Logger(log_file, jsonl, color=cfg.color, run_id=run_id)
    lock = HostLock(cfg.state_dir / "upgrade.lock")
    # The lock MUST be held before the state file is read: a run that loses the race must never touch (or
    # even load and later save) the state of the run that owns the host.
    if not dry:
        try:
            lock.acquire()
        except LockError as exc:
            log.fail(str(exc))
            log.close()
            return EXIT_LOCKED
    try:
        state = StateStore(cfg.state_dir / ("state_%s.json" % host), host, persist=not dry)
    except Exception:
        lock.release()
        log.close()
        raise
    ui = UI(log, state, assume_yes=args.assume_yes)
    ui.dry_run = dry
    system = SYSTEM_FACTORY(log, dry_run=dry)
    phase = getattr(args, "phase", "") if command in ("run", "preflight") else ""
    if command == "rollback":
        phase = "rollback"
    ctx = Context(cfg, system, log, state, ui, run_id, dry_run=dry, force=args.force, rerun=args.rerun,
                  command=command, phase=phase)
    ctx.archive_after_report = False
    ctx.sleep = SLEEP
    ctx.skip_version_check = bool(getattr(args, "skip_version_check", False))
    result, error, outcome = None, "", "failed"
    try:
        state.start_run(run_id, command, phase, sys.argv[1:])
        log.banner("%s %s | host=%s | command=%s phase=%s | dry_run=%s | run=%s" % (
            TOOL_NAME, __version__, host, command, phase or "-", dry, run_id))
        log.info("config: %s" % cfg.source)
        log.info("log file: %s" % log_file)
        if dry:
            log.dry("DRY-RUN: read-only checks run for real; every command that changes the system is only printed")
        if command == "rollback":
            resolve_ops = getattr(args, "operator", None) or state.inputs.get("operator") or ui.ask(
                "Your name (for the audit trail)", os.environ.get("SUDO_USER") or getpass.getuser())
            state.inputs["operator"] = resolve_ops
            if getattr(args, "ticket", None):
                state.inputs["change_ticket"] = args.ticket
            result = _do_rollback(ctx)
        else:
            resolve_inputs(ctx, args)
            if command == "preflight":
                from .steps import PreflightPre, PreflightUpgrade, PreflightStart
                steps = [{"pre": PreflightPre, "upgrade": PreflightUpgrade, "start": PreflightStart}[phase](ctx)]
                saved = ctx.cfg.step_prompts
                ctx.cfg.step_prompts = False
                ctx.rerun = True
                result = run_steps(ctx, steps, allow_rollback=False)
                ctx.cfg.step_prompts = saved
            else:
                if phase in ("pre", "all", "full") and state.status("preflight_pre") != "done" and not dry:
                    _attest_change_window(ctx)
                result = run_steps(ctx, build_steps(ctx, phase))
                if result.outcome == "rollback_requested":
                    log.warn("Rolling back this host as requested ...")
                    result = _do_rollback(ctx)
        outcome = result.outcome
        error = result.error
    except OperatorAbort as exc:
        log.warn("stopped: %s" % exc)
        outcome, error = "aborted", str(exc)
    except (Interrupted, KeyboardInterrupt) as exc:
        log.fail("INTERRUPTED: %s. The host may be in a PARTIAL state - the state file records where; "
                 "re-run the same command to resume or use 'rollback'." % (exc or "operator"))
        outcome, error = "interrupted", str(exc)
    except UpgradeError as exc:
        log.fail("ERROR: %s" % exc)
        outcome, error = "failed", str(exc)
    finally:
        if state.data["runs"]:
            state.end_run(run_id, outcome)
        paths = []
        try:
            _model, paths = report.write_reports(ctx, outcome, error)
        except Exception as exc:  # noqa - the report must never mask the real result
            log.fail("could not write report: %r" % exc)
        if ctx.archive_after_report and not dry and outcome == "completed":
            moved = rb.retire_backup(ctx)
            state.archive_attempt("rolled back by operator")
            log.info("rollback complete: backup retired to %s; state reset for a fresh attempt" % moved)
        lock.release()
        log.banner("RESULT: %s" % _status_line(ctx, outcome))
        for pth in paths:
            log.info("report: %s" % pth)
        log.info("log   : %s" % log_file)
        log.close()
    if outcome == "interrupted":
        return EXIT_INTERRUPTED
    if outcome == "completed":
        return EXIT_ROLLED_BACK if ctx.command == "rollback" else EXIT_OK
    if outcome == "aborted":
        return EXIT_ABORTED
    failed = result.failed_step if result else None
    return EXIT_PREREQ if (failed and str(failed).startswith("preflight")) else EXIT_STEP_FAILED


def _status_line(ctx, outcome):
    return report.overall_status(ctx, outcome, [r for ph in report.PHASE_KEYS.values() for r in
                                                report._steps_table(ctx.state.data, ph, "steps") if r["status"] != "pending"], [])


def cmd_report(args, cfg):
    dry = False
    host = SYSTEM_FACTORY(Logger(quiet=True), False).hostname()
    path = cfg.state_dir / ("state_%s.json" % host)
    if not path.exists():
        print("No state recorded on this host (%s)" % path)
        return EXIT_CONFIG
    _make_dirs(cfg, False)
    log = Logger(None, None, color="never", quiet=True, run_id="report")
    state = StateStore(path, host, persist=False)
    ctx = Context(cfg, SYSTEM_FACTORY(log, False), log, state, UI(log, None, interactive=False), "report", command="report")
    log.log_file = state.data["runs"][-1].get("log") if state.data["runs"] else ""
    _model, paths = report.write_reports(ctx, "completed")
    for p in paths:
        print("report: %s" % p)
    return EXIT_OK


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "init-config":
        return cmd_init_config(args)
    try:
        cfg = load_config(args.config, _overrides(args))
    except ConfigError as exc:
        print("CONFIGURATION ERROR: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    if args.command in ("run", "rollback", "preflight") and not getattr(args, "dry_run", False) and os.geteuid() != 0:
        print("This command changes the system and must run as root (use sudo). Try --dry-run to rehearse.",
              file=sys.stderr)
        return EXIT_CONFIG
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if args.command == "status":
            return cmd_status(args, cfg)
        if args.command == "report":
            return cmd_report(args, cfg)
        return execute(args, cfg)
    except ConfigError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    except RuntimeError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return EXIT_STEP_FAILED
