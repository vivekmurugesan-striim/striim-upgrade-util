"""Post-run report: text, JSON and a self-contained HTML page."""
import datetime as dt
import html
import json
import os

from . import __version__
from .state import now_iso

PHASE_KEYS = {
    "pre": ["preflight_pre", "stop_service", "mdr_export", "backup", "package", "verify_inactive"],
    "upgrade": ["preflight_upgrade", "remove_old", "install_new", "restore_conf", "verify_props",
                "fix_ownership", "mdr_upgrade"],
    "start": ["preflight_start", "start_service", "post_checks"],
}
RB_KEYS = ["rb_assess", "rb_stop", "rb_remove_new", "rb_install_old", "rb_restore_files", "rb_mdr", "rb_start"]
NEXT_HINT = {
    "pre": "Repeat 'pre' on every other VM, then run '--phase upgrade' on every VM.",
    "upgrade": "When EVERY VM has finished the upgrade phase, run '--phase start' on every VM.",
    "start": "Complete the post-upgrade checklist (cluster shows all nodes on the new version, applications "
             "running, lag normal) and attach this report to the change ticket.",
}


def _steps_table(data, keys, ns):
    rows = []
    for k in keys:
        rec = data[ns].get(k)
        if rec:
            started, finished = rec.get("started"), rec.get("finished")
            dur = ""
            if started and finished:
                dur = "%ds" % (dt.datetime.fromisoformat(finished) - dt.datetime.fromisoformat(started)).total_seconds()
            rows.append({"key": k, "title": rec.get("title", k), "status": rec["status"], "started": started,
                         "finished": finished, "duration": dur, "attempts": rec.get("attempts", 0),
                         "message": rec.get("message", ""), "checks": rec.get("checks", [])})
        elif ns == "steps" and k == "mdr_export":
            continue   # only present on the MDR node
        else:
            rows.append({"key": k, "title": k, "status": "pending", "started": None, "finished": None,
                         "duration": "", "attempts": 0, "message": "", "checks": []})
    return rows


def overall_status(ctx, outcome, rows, rb_rows):
    if ctx.dry:
        return "DRY-RUN (nothing was changed)"
    if ctx.command == "report":
        sts = [r["status"] for r in rows]
        if "failed" in sts or "interrupted" in sts:
            return "FAILED / INTERRUPTED - see steps"
        if sts and all(x in ("done", "skipped") for x in sts):
            return "COMPLETE (all recorded steps done)"
        return "IN PROGRESS / NOT FINISHED"
    if ctx.command == "rollback":
        return {"completed": "ROLLED BACK", "aborted": "ROLLBACK INCOMPLETE (stopped by operator)",
                "failed": "ROLLBACK FAILED"}.get(outcome, "ROLLBACK " + outcome.upper())
    if ctx.command == "preflight":
        fails = [c for r in rows for c in r["checks"] if c["result"] == "FAIL"]
        return "PREREQUISITES FAILED" if (fails or outcome == "failed") else (
            "PREREQUISITES PASSED WITH WARNINGS" if any(c["result"] == "WARN" for r in rows for c in r["checks"])
            else "PREREQUISITES PASSED")
    if outcome == "failed":
        return "FAILED"
    if outcome == "aborted":
        return "INCOMPLETE (stopped by operator)"
    if outcome == "interrupted":
        return "INTERRUPTED"
    if outcome == "rollback_requested":
        return "FAILED (rollback requested)"
    warns = sum(1 for r in rows for c in r["checks"] if c["result"] == "WARN")
    return "SUCCESS WITH WARNINGS" if warns else "SUCCESS"


def build_model(ctx, outcome, error=""):
    data = ctx.state.data
    rows = {ph: _steps_table(data, keys, "steps") for ph, keys in PHASE_KEYS.items()}
    rb_rows = _steps_table(data, RB_KEYS, "rollback_steps") if data["rollback_steps"] else []
    if ctx.command == "rollback":
        focus = rb_rows
    elif ctx.command == "report":
        focus = [r for ph in rows.values() for r in ph]
    elif ctx.command == "preflight":
        focus = [r for r in rows["pre"] + rows["upgrade"] + rows["start"] if r["key"].startswith("preflight")]
    else:
        focus = [r for ph in rows.values() for r in ph if r["status"] != "pending" or ctx.phase in ("all", "full")]
    status = overall_status(ctx, outcome, focus, rb_rows)
    phases = {}
    for ph, rs in rows.items():
        sts = [r["status"] for r in rs]
        phases[ph] = ("done" if all(s in ("done", "skipped") for s in sts) else
                      "failed" if "failed" in sts else
                      "interrupted" if "interrupted" in sts else
                      "in-progress" if any(s == "done" for s in sts) else "not started")
    warnings = [(r["key"], c["name"], c["detail"]) for r in focus for c in r["checks"] if c["result"] == "WARN"]
    failures = [(r["key"], r["message"]) for r in focus if r["status"] == "failed"]
    next_steps = []
    if ctx.command == "rollback" and outcome == "completed":
        next_steps.append("Verify the old version is healthy on every VM, then investigate the failure before retrying.")
        next_steps.append("A new upgrade attempt starts clean (the old backup was renamed *.rolled_back_*).")
    elif outcome == "completed" and ctx.phase in NEXT_HINT and not ctx.dry:
        next_steps.append(NEXT_HINT[ctx.phase])
    elif outcome == "completed" and ctx.phase == "all":
        next_steps.append(NEXT_HINT["upgrade"])
    elif outcome == "completed" and ctx.phase == "full":
        next_steps.append(NEXT_HINT["start"])
    elif outcome in ("failed", "aborted", "interrupted"):
        next_steps.append("Fix the cause, then re-run the SAME command: completed steps are skipped and the failed "
                          "step is re-checked against the real system state.")
        next_steps.append("To abandon the upgrade on this host: run the 'rollback' command.")
    return {
        "tool_version": __version__, "generated": now_iso(), "host": ctx.sys.hostname(),
        "command": ctx.command, "phase": ctx.phase, "run_id": ctx.run_id, "dry_run": ctx.dry,
        "status": status, "outcome": outcome, "error": error,
        "attempt": data["attempt"],
        "operator": data["inputs"].get("operator", ""), "change_ticket": data["inputs"].get("change_ticket", ""),
        "old_version": ctx.cfg.old_version, "new_version": ctx.new_version or data["inputs"].get("new_version", ""),
        "mdr_node": ctx.mdr_node, "phases": phases, "steps": rows, "rollback_steps": rb_rows,
        "warnings": warnings, "failures": failures, "artifacts": data["artifacts"],
        "confirmations": data["confirmations"], "runs": data["runs"], "history": [
            {"attempt": h["attempt"], "archived": h["archived"], "reason": h["reason"]} for h in data["history"]],
        "config": ctx.cfg.snapshot(), "log_file": str(ctx.log.log_file or ""), "jsonl_file": str(ctx.log.jsonl_file or ""),
        "state_file": str(ctx.state.path), "next_steps": next_steps,
        "log_counts": dict(ctx.log.counts),
    }


# ------------------------------------------------------------------------------------ renderers
def render_text(m):
    L = []
    w = L.append
    w("=" * 78)
    w("STRIIM UPGRADE REPORT")
    w("=" * 78)
    w("Status          : %s" % m["status"])
    w("Host            : %s    Tool version: %s" % (m["host"], m["tool_version"]))
    w("Command / phase : %s / %s   (run %s, attempt %s)%s" % (m["command"], m["phase"] or "-", m["run_id"],
                                                             m["attempt"], "   DRY-RUN" if m["dry_run"] else ""))
    w("Upgrade         : %s -> %s" % (m["old_version"], m["new_version"] or "(not determined yet)"))
    w("Operator        : %s    Change ticket: %s" % (m["operator"] or "-", m["change_ticket"] or "-"))
    w("MDR export node : %s" % ("yes" if m["mdr_node"] else "no"))
    w("Generated       : %s" % m["generated"])
    if m["error"]:
        w("Error           : %s" % m["error"])
    w("")
    w("PHASE PROGRESS ON THIS HOST")
    for ph in ("pre", "upgrade", "start"):
        w("  %-8s %s" % (ph, m["phases"][ph]))
    w("")
    for ph in ("pre", "upgrade", "start"):
        w("STEPS - %s" % ph.upper())
        for r in m["steps"][ph]:
            w("  [%-11s] %-18s %s%s" % (r["status"], r["key"], r["title"], ("  (%s)" % r["duration"]) if r["duration"] else ""))
            if r["message"]:
                w("        message: %s" % r["message"].replace("\n", "\n                 "))
            for c in r["checks"]:
                w("        - %-7s %s%s" % (c["result"], c["name"].replace("\n", " | "),
                                            (" [%s]" % c["detail"]) if c["detail"] and c["result"] in ("WARN", "FAIL") else ""))
        w("")
    if m["rollback_steps"]:
        w("ROLLBACK STEPS")
        for r in m["rollback_steps"]:
            w("  [%-11s] %-18s %s" % (r["status"], r["key"], r["title"]))
            if r["message"]:
                w("        message: %s" % r["message"])
            for c in r["checks"]:
                w("        - %-7s %s" % (c["result"], c["name"].replace("\n", " | ")))
        w("")
    if m["failures"]:
        w("FAILURES")
        for k, msg in m["failures"]:
            w("  %s: %s" % (k, msg))
        w("")
    if m["warnings"]:
        w("WARNINGS")
        for k, name, detail in m["warnings"]:
            w("  %s: %s%s" % (k, name, (" -> " + detail) if detail else ""))
        w("")
    w("ARTIFACTS AND LOCATIONS")
    for k, v in sorted(m["artifacts"].items()):
        w("  %-16s %s" % (k, json.dumps(v) if isinstance(v, (dict, list)) else v))
    w("  %-16s %s" % ("log file", m["log_file"] or "-"))
    w("  %-16s %s" % ("audit (jsonl)", m["jsonl_file"] or "-"))
    w("  %-16s %s" % ("state file", m["state_file"]))
    w("")
    if m["confirmations"]:
        w("OPERATOR CONFIRMATIONS (audit trail)")
        for c in m["confirmations"][-40:]:
            w("  %s  %-6s%s %s" % (c["ts"], c["answer"][:20], " (auto)" if c["auto"] else "      ", c["question"][:110]))
        w("")
    w("NEXT STEPS")
    for n in m["next_steps"] or ["(none)"]:
        w("  - " + n)
    w("")
    return "\n".join(L)


def render_html(m):
    e = html.escape
    color = {"done": "#1a7f37", "skipped": "#6e7781", "failed": "#cf222e", "interrupted": "#bc4c00",
             "pending": "#6e7781", "running": "#0969da"}
    st_cls = "ok" if m["status"].startswith("SUCCESS") or m["status"] in ("ROLLED BACK", "PREREQUISITES PASSED") \
        else ("dry" if m["dry_run"] else "bad")
    out = ["<!doctype html><html><head><meta charset='utf-8'><title>Striim upgrade report - %s</title>" % e(m["host"]),
           "<style>body{font:14px system-ui,sans-serif;margin:2em;max-width:1100px}table{border-collapse:collapse;width:100%}"
           "td,th{border:1px solid #d0d7de;padding:4px 8px;text-align:left;vertical-align:top}th{background:#f6f8fa}"
           ".banner{padding:12px 16px;border-radius:6px;color:#fff;font-size:18px}.ok{background:#1a7f37}.bad{background:#cf222e}"
           ".dry{background:#8250df}code,pre{background:#f6f8fa;padding:2px 4px}.PASS{color:#1a7f37}.WARN{color:#9a6700}"
           ".FAIL{color:#cf222e}details{margin:2px 0}</style></head><body>",
           "<h1>Striim upgrade report</h1><div class='banner %s'>%s</div>" % (st_cls, e(m["status"])),
           "<table>"]
    for k, v in (("Host", m["host"]), ("Command / phase", "%s / %s" % (m["command"], m["phase"] or "-")),
                 ("Upgrade", "%s &rarr; %s" % (e(m["old_version"]), e(m["new_version"] or "?"))),
                 ("Operator", m["operator"] or "-"), ("Change ticket", m["change_ticket"] or "-"),
                 ("Run / attempt", "%s / %s" % (m["run_id"], m["attempt"])), ("Generated", m["generated"]),
                 ("Error", m["error"] or "-")):
        out.append("<tr><th>%s</th><td>%s</td></tr>" % (e(k), v if k == "Upgrade" else e(str(v))))
    out.append("</table>")

    def table(rows):
        t = ["<table><tr><th>Status</th><th>Step</th><th>Description</th><th>Duration</th><th>Details</th></tr>"]
        for r in rows:
            det = e(r["message"]) if r["message"] else ""
            if r["checks"]:
                det += "<details><summary>%d check(s)</summary><ul>%s</ul></details>" % (
                    len(r["checks"]), "".join("<li><b class='%s'>%s</b> %s</li>" % (
                        e(c["result"]), e(c["result"]), e(c["name"]) + (" <i>(%s)</i>" % e(c["detail"]) if c["detail"] else ""))
                        for c in r["checks"]))
            t.append("<tr><td style='color:%s;font-weight:bold'>%s</td><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                color.get(r["status"], "#000"), e(r["status"]), e(r["key"]), e(r["title"]), e(r["duration"]), det))
        t.append("</table>")
        return "".join(t)

    for ph in ("pre", "upgrade", "start"):
        out.append("<h2>Phase: %s &mdash; %s</h2>%s" % (ph, e(m["phases"][ph]), table(m["steps"][ph])))
    if m["rollback_steps"]:
        out.append("<h2>Rollback</h2>" + table(m["rollback_steps"]))
    if m["failures"]:
        out.append("<h2>Failures</h2><ul>%s</ul>" % "".join("<li><code>%s</code> %s</li>" % (e(k), e(v)) for k, v in m["failures"]))
    if m["warnings"]:
        out.append("<h2>Warnings</h2><ul>%s</ul>" % "".join("<li><code>%s</code> %s</li>" % (e(k), e(n)) for k, n, _d in m["warnings"]))
    out.append("<h2>Artifacts and locations</h2><table>")
    for k, v in sorted(m["artifacts"].items()):
        out.append("<tr><th>%s</th><td><code>%s</code></td></tr>" % (e(k), e(json.dumps(v) if isinstance(v, (dict, list)) else str(v))))
    for k, v in (("log file", m["log_file"]), ("audit log (jsonl)", m["jsonl_file"]), ("state file", m["state_file"])):
        out.append("<tr><th>%s</th><td><code>%s</code></td></tr>" % (k, e(v or "-")))
    out.append("</table><h2>Operator confirmations</h2><table><tr><th>Time</th><th>Answer</th><th>Question</th></tr>")
    for c in m["confirmations"][-60:]:
        out.append("<tr><td>%s</td><td>%s%s</td><td>%s</td></tr>" % (e(c["ts"]), e(c["answer"]), " (auto)" if c["auto"] else "", e(c["question"])))
    out.append("</table><h2>Next steps</h2><ul>%s</ul></body></html>" % "".join("<li>%s</li>" % e(n) for n in m["next_steps"]))
    return "".join(out)


def _mask_obj(mask, o):
    if isinstance(o, str):
        return mask(o)
    if isinstance(o, dict):
        return {k: _mask_obj(mask, v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_mask_obj(mask, v) for v in o]
    return o


def write_reports(ctx, outcome, error=""):
    cfg = ctx.cfg
    model = build_model(ctx, outcome, error)
    cfg.report_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
    base = "striim_upgrade_report_%s_%s_%s%s" % (model["host"], dt.datetime.now().strftime("%Y%m%d_%H%M%S"),
                                                 ctx.command, "_dryrun" if ctx.dry else "")
    written = []
    renderers = {"txt": render_text, "json": lambda m: json.dumps(_mask_obj(ctx.log.mask, m), indent=2, default=str),
                 "html": render_html}
    for fmt in cfg.report_formats:
        path = cfg.report_dir / ("%s.%s" % (base, fmt))
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            body = renderers[fmt](model)
            fh.write(body if fmt == "json" else ctx.log.mask(body))
        written.append(str(path))
    return model, written
