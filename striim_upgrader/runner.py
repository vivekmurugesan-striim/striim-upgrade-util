"""Step orchestration: ordering, resume, gating, failure handling."""
import traceback

from . import state as st
from .errors import (Interrupted, OperatorAbort, StepFailed, StepSkipped)


class RunResult:
    def __init__(self, outcome, failed_step=None, error=""):
        self.outcome = outcome          # completed | aborted | failed | rollback_requested
        self.failed_step = failed_step
        self.error = error


def _show_plan(ctx, steps, ns):
    ctx.log.info("-" * 74)
    ctx.log.info("Plan (%d steps):" % len(steps))
    for i, s in enumerate(steps, 1):
        ctx.log.info("  %2d. %-34s %-12s %s" % (i, s.key, "[%s]" % ctx.state.status(s.key, ns), s.title))
    ctx.log.info("-" * 74)


def run_steps(ctx, steps, ns="steps", allow_rollback=True):
    log, state, ui = ctx.log, ctx.state, ctx.ui
    total = len(steps)
    _show_plan(ctx, steps, ns)
    pending = [s for s in steps if state.status(s.key, ns) not in ("done", "skipped") or ctx.rerun]
    if not pending and not ctx.dry:
        log.ok("Nothing to do: every step of this phase is already complete on this host (use --rerun to repeat).")
        return RunResult("completed")
    if not ui.gate("Ready to begin STEP 1/%d: '%s'. Start?" % (total, steps[0].title)):
        log.info("Stopped by operator before any change. Re-run the same command to start.")
        return RunResult("aborted")

    for i, step in enumerate(steps, 1):
        tag = "STEP %d/%d" % (i, total)
        status = state.status(step.key, ns)
        if status in (st.DONE, st.SKIPPED) and not ctx.rerun and not ctx.dry:
            log.info("%s SKIPPED (already %s on this host): %s" % (tag, status, step.title))
            continue
        ctx.current_key, ctx.current_ns = step.key, ns
        if status in (st.INTERRUPTED, st.FAILED, st.RUNNING) and not ctx.dry:
            log.warn("%s was %s earlier - checking the real system state before re-running" % (step.key, status))
            if step.applied():
                state.begin(step.key, step.title, ns)
                state.finish(step.key, st.DONE, "already applied (detected from system state after interruption)", ns)
                log.ok("%s COMPLETED (detected as already applied): %s" % (tag, step.title))
                continue
        while True:
            log.step("%s IN PROGRESS: %s" % (tag, step.title))
            state.begin(step.key, step.title, ns)
            try:
                step.execute()
                state.finish(step.key, st.DONE, "", ns)
                log.ok("%s COMPLETED: %s" % (tag, step.title))
                break
            except StepSkipped as exc:
                state.finish(step.key, st.SKIPPED, str(exc), ns)
                log.info("%s SKIPPED: %s (%s)" % (tag, step.title, exc))
                break
            except OperatorAbort as exc:
                state.finish(step.key, st.FAILED, "operator stopped: %s" % exc, ns)
                log.warn("%s stopped by operator: %s" % (tag, exc))
                log.info("Nothing further was executed. Re-run the same command to continue from this step.")
                return RunResult("aborted", step.key, str(exc))
            except (Interrupted, KeyboardInterrupt) as exc:
                state.finish(step.key, st.INTERRUPTED, "interrupted: %s" % exc, ns)
                raise Interrupted(str(exc) or "interrupted")
            except StepFailed as exc:
                state.finish(step.key, st.FAILED, str(exc), ns)
                action = _on_failure(ctx, step, exc, tag, ns, allow_rollback)
            except Exception as exc:  # noqa - unexpected bug: never lose the trail
                tb = traceback.format_exc()
                for line in tb.splitlines():
                    log.out(line)
                state.finish(step.key, st.FAILED, "internal error: %r" % exc, ns)
                action = _on_failure(ctx, step, StepFailed("internal error: %r (see traceback in the log)" % exc),
                                     tag, ns, allow_rollback)
            if action == "retry":
                continue
            if action == "rollback":
                return RunResult("rollback_requested", step.key, state.step(step.key, ns)["message"])
            return RunResult("failed", step.key, state.step(step.key, ns)["message"])
        if i < total and ctx.cfg.step_prompts:
            nxt = steps[i]
            if not ui.gate("STEP %d/%d finished. Next is STEP %d/%d: '%s'. Proceed?" % (i, total, i + 1, total, nxt.title)):
                log.info("Stopped by operator. Re-run the same command to resume at STEP %d." % (i + 1))
                return RunResult("aborted")
    return RunResult("completed")


def _on_failure(ctx, step, exc, tag, ns, allow_rollback):
    log, ui = ctx.log, ctx.ui
    log.fail("%s FAILED: %s" % (tag, step.title))
    log.fail("   reason: %s" % exc)
    if getattr(exc, "remedy", ""):
        log.fail("   suggested fix: %s" % exc.remedy)
    log.fail("   State is saved. Nothing after this step was executed.")
    if ns == "steps" and step.key not in ("remove_old", "install_new", "restore_conf", "verify_props",
                                          "fix_ownership", "mdr_upgrade") and step.phase != "start":
        log.info("   No package/file change has been made yet: it is safe to fix the cause and resume, or to "
                 "run 'rollback' which only restarts the old service.")
    options = {"r": "retry this step now (after you fixed the cause)",
               "a": "abort - fix later and re-run the same command to resume"}
    if allow_rollback and ns == "steps":
        options["b"] = "roll back this host to the old version"
    if ctx.dry or ui.assume_yes or not ui.interactive:
        return "abort"
    choice = ui.choose("How do you want to proceed?", options, default="a")
    return {"r": "retry", "a": "abort", "b": "rollback"}[choice]
