"""Backup manifest: the proof that a backup is complete and what it contains."""
import json
import os

from .state import now_iso


def manifest_path(cfg):
    b = cfg.backup_path
    return b.with_name(b.name + ".manifest.json")


def meta_dir(cfg):
    b = cfg.backup_path
    return b.with_name(b.name + ".meta")


def partial_path(cfg):
    b = cfg.backup_path
    return b.with_name(b.name + ".partial")


def write_manifest(cfg, host, version, totals, conf_hashes, extra=None):
    doc = {"created": now_iso(), "host": host, "source": str(cfg.home), "backup": str(cfg.backup_path),
           "striim_version": version, "totals": totals, "conf_sha256": conf_hashes}
    doc.update(extra or {})
    p = manifest_path(cfg)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(str(tmp), str(p))
    return doc


def read_manifest(cfg):
    try:
        return json.loads(manifest_path(cfg).read_text())
    except (OSError, ValueError):
        return None


def validate_backup(cfg, system):
    """Return (ok, problems). Cheap: manifest present, dir present, conf checksums still match."""
    problems = []
    doc = read_manifest(cfg)
    if doc is None:
        problems.append("backup manifest %s missing or unreadable" % manifest_path(cfg))
        return False, problems
    if not cfg.backup_path.is_dir():
        problems.append("backup directory %s missing" % cfg.backup_path)
        return False, problems
    for f in cfg.conf_files:
        p = cfg.backup_path / "conf" / f
        want = doc.get("conf_sha256", {}).get(f)
        if not p.is_file():
            problems.append("backup lacks conf/%s" % f)
        elif want and system.sha256(p) != want:
            problems.append("conf/%s in backup no longer matches the checksum recorded at backup time" % f)
    return (not problems), problems
