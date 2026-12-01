"""Console + file logging with secret masking and a JSON-lines audit trail."""
import datetime as dt
import json
import os
import re
import sys
import threading

TAGS = {"ok": "[ OK ]", "fail": "[FAIL]", "work": "[WORK]", "info": "[INFO]",
        "warn": "[WARN]", "out": "     |", "step": "[STEP]", "dry": "[DRY ]"}
COLORS = {"ok": "32", "fail": "31;1", "warn": "33", "step": "36;1", "dry": "35"}


class Masker:
    """Hide secrets before anything reaches the console, log or report."""

    _PATTERNS = [
        re.compile(r"(?i)((?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|credential)[\w.-]*\s*[=:]\s*)(\S+)"),
        re.compile(r"(?i)(--?(?:password|passwd|token|secret)[= ]\s*)(\S+)"),
        re.compile(r"(https?://[^\s?]+)\?\S+"),
        re.compile(r"(https?://[^/\s:@]+:)[^@\s]+(@)"),
    ]

    def __init__(self):
        self._literals = set()

    def add(self, secret):
        if secret and len(secret) >= 4:
            self._literals.add(secret)

    def __call__(self, text):
        for lit in self._literals:
            text = text.replace(lit, "********")
        text = self._PATTERNS[0].sub(r"\1********", text)
        text = self._PATTERNS[1].sub(r"\1********", text)
        text = self._PATTERNS[2].sub(r"\1?****", text)
        text = self._PATTERNS[3].sub(r"\1****\2", text)
        return text


class Logger:
    def __init__(self, log_file=None, jsonl_file=None, color="auto", run_id="", quiet=False):
        self.run_id = run_id
        self.mask = Masker()
        self.quiet = quiet
        self._lock = threading.Lock()
        self._fh = self._open(log_file)
        self._jh = self._open(jsonl_file)
        self.log_file = log_file
        self.jsonl_file = jsonl_file
        if color == "always":
            self.color = True
        elif color == "never":
            self.color = False
        else:
            self.color = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
        self.counts = {"warn": 0, "fail": 0}

    @staticmethod
    def _open(path):
        if not path:
            return None
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, "a", buffering=1)

    def close(self):
        for fh in (self._fh, self._jh):
            if fh:
                try:
                    fh.close()
                except OSError:
                    pass
        self._fh = self._jh = None

    def _emit(self, kind, msg, **extra):
        msg = self.mask(str(msg))
        now = dt.datetime.now()
        tag = TAGS[kind]
        if kind in self.counts:
            self.counts[kind] += 1
        with self._lock:
            if not self.quiet:
                line = "[%s] %s %s" % (now.strftime("%H:%M:%S"), tag, msg)
                if self.color and kind in COLORS:
                    line = "\033[%sm%s\033[0m" % (COLORS[kind], line)
                print(line, flush=True)
            if self._fh:
                self._fh.write("%s [%s] %s %s\n" % (now.isoformat(timespec="seconds"), self.run_id, tag, msg))
            if self._jh:
                rec = {"ts": now.isoformat(timespec="seconds"), "run": self.run_id, "level": kind, "msg": msg}
                rec.update({k: (self.mask(v) if isinstance(v, str) else v) for k, v in extra.items()})
                self._jh.write(json.dumps(rec) + "\n")

    def ok(self, msg, **kw):
        self._emit("ok", msg, **kw)

    def fail(self, msg, **kw):
        self._emit("fail", msg, **kw)

    def work(self, msg, **kw):
        self._emit("work", msg, **kw)

    def info(self, msg, **kw):
        self._emit("info", msg, **kw)

    def warn(self, msg, **kw):
        self._emit("warn", msg, **kw)

    def out(self, msg, **kw):
        self._emit("out", msg, **kw)

    def step(self, msg, **kw):
        self._emit("step", msg, **kw)

    def dry(self, msg, **kw):
        self._emit("dry", msg, **kw)

    def banner(self, text):
        self.info("=" * 74)
        self.info(text)
        self.info("=" * 74)
