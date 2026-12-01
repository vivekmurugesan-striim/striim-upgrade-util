"""Externalised configuration (INI file) with validation.

Every tunable lives in the INI file; nothing site specific is hard coded in the
code.  Lookup order for the file: --config, $STRIIM_UPGRADE_CONFIG,
/etc/striim-upgrade/upgrade.conf.  The current directory is deliberately NOT searched: the file holds commands
that run as root, so it must never be picked up implicitly from a directory someone else can write to.
"""
import configparser
import os
import re
from pathlib import Path

from .errors import ConfigError

ENV_VAR = "STRIIM_UPGRADE_CONFIG"
SEARCH_PATHS = ["/etc/striim-upgrade/upgrade.conf"]

# (section, key, attribute, type, default)
# types: str | int | float | bool | list
SCHEMA = [
    ("general", "old_version", "old_version", "str", "5.4.2"),
    ("general", "expected_new_version", "expected_new_version", "str", ""),
    ("general", "package_name", "package_name", "str", "striim-node"),
    ("general", "service_name", "service_name", "str", "striim-node"),
    ("general", "striim_user", "striim_user", "str", "striim"),
    ("general", "striim_group", "striim_group", "str", "striim"),
    ("general", "java_home", "java_home", "str", "/usr/lib/jvm/java-17-openjdk-amd64"),
    ("general", "require_change_ticket", "require_change_ticket", "bool", False),

    ("paths", "striim_home", "striim_home", "str", "/opt/striim"),
    ("paths", "data_dir", "data_dir", "str", "/data"),
    ("paths", "backup_dir", "backup_dir", "str", ""),
    ("paths", "work_dir", "work_dir", "str", ""),
    ("paths", "conf_files", "conf_files", "list", ["sks.p12", "sksKey.pwd", "startUp.properties"]),

    ("package", "deb_name", "deb_name", "str", ""),
    ("package", "deb_source", "deb_source", "str", ""),
    ("package", "sha256", "sha256", "str", ""),
    ("package", "require_sha256", "require_sha256", "bool", False),
    ("package", "download_tool", "download_tool", "str", "auto"),
    ("package", "download_retries", "download_retries", "int", 3),
    ("package", "download_timeout", "download_timeout", "int", 7200),
    ("package", "previous_deb", "previous_deb", "str", ""),

    ("mdr", "export_command", "mdr_export_command", "str", "./tools.sh -A export -F export.json -r postgres"),
    ("mdr", "export_file", "mdr_export_file", "str", "export.json"),
    ("mdr", "upgrade_command", "mdr_upgrade_command", "str", "{striim_home}/bin/upgrade.sh -a forward"),
    ("mdr", "upgrade_runs_on", "mdr_upgrade_runs_on", "str", "all"),
    ("mdr", "restore_command", "mdr_restore_command", "str", ""),
    ("mdr", "error_patterns", "mdr_error_patterns", "str", r"\bERROR\b|\bSEVERE\b|\bFATAL\b|Exception"),
    ("mdr", "command_timeout", "mdr_command_timeout", "int", 7200),

    ("service", "stop_timeout", "stop_timeout", "int", 180),
    ("service", "start_settle_seconds", "start_settle_seconds", "int", 10),
    ("service", "stability_seconds", "stability_seconds", "int", 30),
    ("service", "app_port", "app_port", "int", 9080),
    ("service", "health_url", "health_url", "str", ""),
    ("service", "health_timeout", "health_timeout", "int", 300),
    ("service", "health_check_strict", "health_check_strict", "bool", False),

    ("checks", "min_free_factor", "min_free_factor", "float", 1.2),
    ("checks", "extra_space_gb", "extra_space_gb", "float", 2.0),
    ("checks", "min_free_home_gb", "min_free_home_gb", "float", 1.0),
    ("checks", "source_reachability", "source_reachability", "bool", True),

    ("behavior", "step_prompts", "step_prompts", "bool", True),
    ("behavior", "color", "color", "str", "auto"),
    ("behavior", "secret_key_pattern", "secret_key_pattern", "str", r"pass|pwd|secret|key|token|credential"),

    ("report", "formats", "report_formats", "list", ["txt", "json", "html"]),
]

_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off"}


class Config:
    """Attribute container populated from the schema; see SCHEMA for fields."""

    def __init__(self, values=None, source=""):
        for _s, _k, attr, _t, default in SCHEMA:
            setattr(self, attr, list(default) if isinstance(default, list) else default)
        self.source = source
        if values:
            for k, v in values.items():
                setattr(self, k, v)

    # ----- derived locations (all overridable through the file) -----
    @property
    def home(self):
        return Path(self.striim_home)

    @property
    def data(self):
        return Path(self.data_dir)

    @property
    def work(self):
        return Path(self.work_dir) if self.work_dir else self.data / "striim_upgrade"

    @property
    def log_dir(self):
        return self.work / "logs"

    @property
    def state_dir(self):
        return self.work / "state"

    @property
    def report_dir(self):
        return self.work / "reports"

    @property
    def artifact_dir(self):
        return self.work / "artifacts"

    @property
    def backup_path(self):
        if self.backup_dir:
            return Path(self.backup_dir)
        return self.data / ("striim_bkp_" + self.old_version.replace(".", ""))

    @property
    def conf_dir(self):
        return self.home / "conf"

    def expand(self, text):
        """Replace {striim_home}, {data_dir}, {old_version}, {package_name}, {service_name}."""
        mapping = {"striim_home": self.striim_home, "data_dir": self.data_dir,
                   "old_version": self.old_version, "package_name": self.package_name,
                   "service_name": self.service_name}
        return re.sub(r"\{(\w+)\}", lambda m: str(mapping.get(m.group(1), m.group(0))), text)

    def snapshot(self):
        """Plain dict for the report. URL query strings (may hold signed tokens) are masked."""
        out = {}
        for _s, _k, attr, _t, _d in SCHEMA:
            val = getattr(self, attr)
            if isinstance(val, str) and re.match(r"https?://", val):
                val = re.sub(r"\?.*$", "?****", val)
            out[attr] = val
        out["config_source"] = self.source
        out["backup_path"] = str(self.backup_path)
        out["work_dir_effective"] = str(self.work)
        return out


def find_config(explicit=None):
    if explicit:
        if not os.path.isfile(explicit):
            raise ConfigError("config file not found: %s" % explicit)
        return explicit
    env = os.environ.get(ENV_VAR)
    if env:
        if not os.path.isfile(env):
            raise ConfigError("$%s points to a missing file: %s" % (ENV_VAR, env))
        return env
    for p in SEARCH_PATHS:
        if os.path.isfile(p):
            return p
    return None


def check_config_safety(path, strict):
    """The config defines commands executed as root. When running as root, a file that is not root-owned or is
    group/world-writable is refused if it was found implicitly (strict) and warned about if named explicitly.
    Returns a warning string ('' if fine)."""
    if os.geteuid() != 0:
        return ""
    st = os.stat(path)
    problems = []
    if st.st_uid != 0:
        problems.append("not owned by root")
    if st.st_mode & 0o022:
        problems.append("writable by group/others")
    if not problems:
        return ""
    msg = ("config file %s is %s, but it defines commands that run as root. Fix: sudo chown root:root %s && "
           "sudo chmod 600 %s" % (path, " and ".join(problems), path, path))
    if strict:
        raise ConfigError(msg)
    return msg


def _convert(raw, typ, section, key):
    raw = raw.strip()
    try:
        if typ == "str":
            return raw
        if typ == "int":
            return int(raw)
        if typ == "float":
            return float(raw)
        if typ == "bool":
            low = raw.lower()
            if low in _BOOL_TRUE:
                return True
            if low in _BOOL_FALSE:
                return False
            raise ValueError("expected true/false")
        if typ == "list":
            return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
    except ValueError as exc:
        raise ConfigError("[%s] %s: invalid value %r (%s)" % (section, key, raw, exc))
    raise ConfigError("internal: unknown type %s" % typ)


def load_config(path=None, overrides=None):
    """Load, apply CLI overrides (dict attr->value, None ignored) and validate."""
    cfg_path = find_config(path)
    if cfg_path:
        warning = check_config_safety(cfg_path, strict=not (path or os.environ.get(ENV_VAR)))
        if warning:
            import sys
            print("WARNING: " + warning, file=sys.stderr)
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    values = {}
    known = {(s, k) for s, k, *_ in SCHEMA}
    if cfg_path:
        try:
            with open(cfg_path) as fh:
                cp.read_file(fh)
        except (OSError, configparser.Error) as exc:
            raise ConfigError("cannot read config %s: %s" % (cfg_path, exc))
        for section in cp.sections():
            for key in cp[section]:
                if (section, key) not in known:
                    raise ConfigError("unknown setting [%s] %s in %s (typo?)" % (section, key, cfg_path))
        for s, k, attr, typ, _d in SCHEMA:
            if cp.has_option(s, k):
                values[attr] = _convert(cp.get(s, k), typ, s, k)
    cfg = Config(values, source=cfg_path or "(built-in defaults, no config file found)")
    for k, v in (overrides or {}).items():
        if v is not None:
            setattr(cfg, k, v)
    validate(cfg)
    return cfg


def validate(cfg):
    problems = []
    for attr in ("striim_home", "data_dir"):
        if not os.path.isabs(getattr(cfg, attr)):
            problems.append("%s must be an absolute path" % attr)
    for attr in ("backup_dir", "work_dir", "java_home", "previous_deb"):
        v = getattr(cfg, attr)
        if v and not os.path.isabs(v):
            problems.append("%s must be an absolute path (got %r)" % (attr, v))
    if not re.match(r"^[0-9][0-9A-Za-z.+~:-]*$", cfg.old_version):
        problems.append("old_version %r does not look like a version" % cfg.old_version)
    if cfg.expected_new_version and not re.match(r"^[0-9][0-9A-Za-z.+~:-]*$", cfg.expected_new_version):
        problems.append("expected_new_version %r does not look like a version" % cfg.expected_new_version)
    if cfg.deb_name and os.path.basename(cfg.deb_name) != cfg.deb_name:
        problems.append("deb_name must be a bare file name (it is stored in data_dir), got %r" % cfg.deb_name)
    if cfg.deb_source and not re.match(r"^(https?://|gs://)", cfg.deb_source):
        problems.append("deb_source must start with http://, https:// or gs://")
    if cfg.sha256 and not re.match(r"^[0-9a-fA-F]{64}$", cfg.sha256):
        problems.append("sha256 must be 64 hex characters")
    if cfg.mdr_upgrade_runs_on not in ("all", "mdr_node"):
        problems.append("[mdr] upgrade_runs_on must be 'all' or 'mdr_node'")
    if cfg.download_tool not in ("auto", "wget", "curl", "gsutil"):
        problems.append("[package] download_tool must be auto, wget, curl or gsutil")
    if cfg.color not in ("auto", "always", "never"):
        problems.append("[behavior] color must be auto, always or never")
    if not cfg.conf_files:
        problems.append("[paths] conf_files must list at least one file")
    for f in cfg.conf_files:
        if os.path.basename(f) != f:
            problems.append("conf_files entries must be bare file names, got %r" % f)
    for attr in ("download_retries", "download_timeout", "mdr_command_timeout", "stop_timeout",
                 "start_settle_seconds", "stability_seconds", "health_timeout"):
        if getattr(cfg, attr) < 0:
            problems.append("%s must be >= 0" % attr)
    if not (0 <= cfg.app_port <= 65535):
        problems.append("[service] app_port must be 0-65535 (0 disables the port check)")
    if cfg.min_free_factor < 1.0:
        problems.append("[checks] min_free_factor must be >= 1.0")
    for pat_attr in ("mdr_error_patterns", "secret_key_pattern"):
        try:
            re.compile(getattr(cfg, pat_attr))
        except re.error as exc:
            problems.append("%s is not a valid regular expression: %s" % (pat_attr, exc))
    bad_fmt = [f for f in cfg.report_formats if f not in ("txt", "json", "html")]
    if bad_fmt:
        problems.append("[report] formats may only contain txt, json, html (got %s)" % ", ".join(bad_fmt))
    if problems:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(problems))
