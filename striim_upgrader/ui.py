"""Operator interaction. Every question and answer is logged and stored for the audit trail."""
import sys

from .errors import OperatorAbort


class UI:
    def __init__(self, log, state=None, assume_yes=False, interactive=None):
        self.log = log
        self.state = state
        self.assume_yes = assume_yes
        self.dry_run = False
        self.interactive = sys.stdin.isatty() if interactive is None else interactive

    def _read(self, prompt):
        try:
            return input(prompt)
        except EOFError:
            return None

    def _record(self, question, answer, auto):
        self.log.info("   operator answer: %s -> %s%s" % (question, answer, " (auto)" if auto else ""))
        if self.state:
            self.state.record_confirmation(question, answer, auto)

    def confirm(self, question, critical=False, never_auto=False):
        """Typed 'yes' required. Returns True/False. With --assume-yes it auto-answers (and is recorded),
        except never_auto questions (facts only a human can attest, e.g. 'the MDR was restored')."""
        self.log.warn(question)
        if self.dry_run:
            self.log.dry("   confirmation skipped (dry-run)")
            return True
        if self.assume_yes and not never_auto:
            self._record(question, "yes", True)
            return True
        if not self.interactive:
            self._record(question, "no (non-interactive; use --assume-yes to auto-confirm)", True)
            return False
        ans = self._read("          type 'yes' to continue: ")
        ans = (ans or "").strip().lower()
        self._record(question, ans or "(none)", False)
        return ans == "yes"

    def require(self, question, critical=False):
        if not self.confirm(question, critical):
            raise OperatorAbort("operator did not confirm: %s" % question)

    def ask(self, prompt, default="", required=False, validator=None, secret=False):
        """Free-text input. Non-interactive: falls back to default or raises."""
        if self.dry_run:
            return default or ""
        if not self.interactive and not self.assume_yes:
            if default or not required:
                return default
            raise OperatorAbort("input required but session is not interactive: %s" % prompt)
        if self.assume_yes and not self.interactive:
            if default or not required:
                return default
            raise OperatorAbort("input required (no default): %s" % prompt)
        while True:
            suffix = " [%s]" % default if default else ""
            ans = self._read("          %s%s: " % (prompt, suffix))
            if ans is None:
                raise OperatorAbort("input closed (EOF) while asking: %s" % prompt)
            ans = ans.strip() or default
            if required and not ans:
                print("          a value is required")
                continue
            if validator and ans:
                err = validator(ans)
                if err:
                    print("          %s" % err)
                    continue
            self._record(prompt, "(hidden)" if secret else ans, False)
            return ans

    def choose(self, prompt, options, default=None):
        """options: ordered dict key -> label. Returns the chosen key."""
        self.log.warn(prompt)
        for k, label in options.items():
            self.log.info("     [%s] %s" % (k, label))
        if self.assume_yes or not self.interactive:
            choice = default or next(iter(options))
            self._record(prompt, choice, True)
            return choice
        while True:
            ans = self._read("          choice%s: " % (" [%s]" % default if default else ""))
            if ans is None:
                raise OperatorAbort("input closed (EOF) while asking: %s" % prompt)
            ans = ans.strip().lower() or (default or "")
            if ans in options:
                self._record(prompt, ans, False)
                return ans
            print("          please enter one of: %s" % ", ".join(options))

    def gate(self, message):
        """Between-step 'proceed?' prompt. Anything but 'yes' stops safely (resume later)."""
        if self.assume_yes or self.dry_run or not self.interactive:
            return True
        ans = self._read("\n          >>> %s [yes/no]: " % message)
        ans = (ans or "").strip().lower()
        self._record(message, ans or "(none)", False)
        return ans == "yes"
