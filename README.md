# Striim Upgrade Tool

Automates the in-place upgrade of a **striim-node `.deb` installation** (default: 5.4.2 → 5.4.2.2, the
procedure in *Striim Upgrade steps.txt*) on Debian/Ubuntu VMs, one VM at a time.

* Python 3.8+ standard library only — nothing to `pip install`
* Runs as root on each Striim VM
* Every step is **checked before, verified after, logged, and resumable**; nothing proceeds past a failed check
* Produces a **report** (text / JSON / HTML) and a full **audit log** for the change ticket
* Has a **rollback** command and crash-safe state, so a failure at any step can be recovered

> **Read this first.** The tool was developed and tested against a simulated host (a fake `dpkg`/`systemctl`
> and Striim directory — see [Testing](#testing)). It has **not** been run against a real Striim cluster by its
> author. Rehearse it on a non-production cluster and with `--dry-run` before the production window.
> The metadata repository (MDR) restore during rollback is deliberately **not** automated unless you
> configure it — see [Rollback](#rollback).

---

## 1. Quick start (single VM, full upgrade)

```bash
cd striim-upgrade-tool
python3 striim_upgrade.py init-config -o upgrade.conf       # then review/edit upgrade.conf
sudo chown root:root upgrade.conf && sudo chmod 600 upgrade.conf   # it defines commands run as root
sudo python3 striim_upgrade.py run --phase full -c upgrade.conf --dry-run   # rehearsal: changes nothing
sudo python3 striim_upgrade.py run --phase full -c upgrade.conf \
     --mdr-node \
     --deb-source https://…/striim-node-5.4.2.2-Linux.deb \
     --deb-name striim-node-5.4.2.2-Linux.deb \
     --sha256 <checksum from the release notes>
```

The tool asks for what it needs (your name, change ticket, which VM runs the MDR export, which `.deb`),
shows the plan, and asks for confirmation before every risky action.

## 2. Multi-VM cluster (the usual case)

The tool works on **one VM per invocation**; *you* decide when the cluster moves to the next phase. The rule from
the procedure is enforced by prompts and recorded in the audit trail: **no node is started until every node has
finished the upgrade phase.**

| # | Where | Command |
|---|-------|---------|
| 0 | one VM | `sudo python3 striim_upgrade.py run --phase pre --mdr-node --dry-run` (rehearsal) |
| 1 | **the one VM that runs the MDR export** | `sudo python3 striim_upgrade.py run --phase pre --mdr-node …` |
| 2 | every other VM | `sudo python3 striim_upgrade.py run --phase pre …` |
| 3 | every VM, after *all* finished step 1–2 | `sudo python3 striim_upgrade.py run --phase upgrade` |
| 4 | every VM, after *all* finished step 3 | `sudo python3 striim_upgrade.py run --phase start` |
| 5 | any VM | `sudo python3 striim_upgrade.py report` and attach the report to the change ticket |

Phases: `pre` (checks, stop service, MDR export, backup, get + validate package), `upgrade` (remove old package,
install new, restore config, verify properties, chown, `upgrade.sh -a forward`), `start` (daemon-reload, reenable,
start, health checks), `all` = `pre`+`upgrade` (never starts), `full` = all three (single node).

Step-by-step operator walkthrough: **[docs/OPERATOR_GUIDE.md](docs/OPERATOR_GUIDE.md)**.

## 3. Commands

```
striim_upgrade.py run        --phase {pre,upgrade,start,all,full} [options]
striim_upgrade.py preflight  [--phase pre|upgrade|start] [options]   # prerequisite checks only
striim_upgrade.py rollback   [options]                                # restore this VM to the old version
striim_upgrade.py status                                              # what is done on this VM
striim_upgrade.py report                                              # regenerate the report from state
striim_upgrade.py init-config [-o upgrade.conf]                       # write a documented sample config
```

| Option | Meaning |
|--------|---------|
| `-c, --config FILE` | config file (else `$STRIIM_UPGRADE_CONFIG`, then `/etc/striim-upgrade/upgrade.conf`; the current directory is **not** searched; as root the file should be root-owned and not group/world-writable — implicit files that are not are refused, explicit ones warn) |
| `--dry-run` | read-only checks run for real; every state-changing command is only printed |
| `--mdr-node` / `--no-mdr-node` | this VM does / does not run the MDR export (**exactly one VM**) |
| `--deb-name`, `--deb-source`, `--sha256` | package file name (in `data_dir`), download URL (`http(s)://` or `gs://`), checksum |
| `--operator`, `--ticket` | recorded in log and report |
| `--no-prompts` | skip the "proceed to next step?" gates (safety confirmations stay) |
| `--assume-yes` | auto-answer confirmations — **not for production**; every auto-answer is recorded in the report |
| `--rerun` | re-execute steps already marked done |
| `--force` | ignore "earlier step must be done" guards (only under guidance) |
| `--skip-version-check` | do not require the old version to be installed |

Exit codes: `0` ok · `1` step failed · `2` configuration/usage error · `3` prerequisite check failed ·
`4` stopped by operator · `5` rolled back · `6` another run holds the lock · `130` interrupted.

## 4. What the tool does, step by step

| Phase | Step | Check before → verification after |
|-------|------|-----------------------------------|
| pre | `preflight_pre` | root, systemd, tools, Java 17, `striim` user, installed version = `old_version`, `dpkg --audit` clean, disk space (backup ×1.2 + package), conf files present (checksums recorded), backup target free, old `.deb` available for rollback (warn), package source reachable, MDR endpoint reachable (best effort) |
| pre | `stop_service` | `systemctl stop` → state inactive, **no `java` left running as `striim`** |
| pre | `mdr_export` *(one VM)* | asks "all VMs stopped?" → `tools.sh -A export …`; export file fresh, non-empty, valid JSON; second copy stored with matching sha256 |
| pre | `backup` | `cp -a` of `/opt/striim` (incl. hidden dirs) into a `.partial` dir → every path/size/mode compared with the source, conf checksums compared → atomically renamed and sealed with a manifest. Never overwrites an existing backup |
| pre | `package` | download to `.part` (retries) → archive readable, sha256, name, version newer than installed, architecture, `expected_new_version`; operator confirms the version |
| pre | `verify_inactive` | service really inactive |
| upgrade | `preflight_upgrade` | pre steps done, backup valid, package unchanged since validation, service stopped, operator confirms **every VM is stopped and backed up** |
| upgrade | `remove_old` | backup re-validated; critical confirmation → `dpkg --remove` → status `rc`, config kept |
| upgrade | `install_new` | `dpkg -i` → installed version = new, status `ii`; if the package auto-started the service it is stopped again |
| upgrade | `restore_conf` | `cp -p` of `sks.p12`, `sksKey.pwd`, `startUp.properties` → identical to backup **and** to the pre-upgrade original |
| upgrade | `verify_props` | prints `startUp.properties` with secrets masked; operator confirms |
| upgrade | `fix_ownership` | `chown striim:striim` → verified |
| upgrade | `mdr_upgrade` | `chmod +x`, critical confirmation → `upgrade.sh -a forward`; exit code 0, no error lines (configurable regex), operator confirms |
| start | `preflight_start` | upgrade steps done, installed version, operator confirms **upgrade finished on ALL VMs** |
| start | `start_service` | `daemon-reload`, `reenable`, `start` → active, enabled, **stays active** for `stability_seconds` |
| start | `post_checks` | version, java process, port/URL health, error-level journal entries; prints the manual follow-up checklist |

## 5. Configuration (externalised)

Everything site specific lives in one INI file — see [`config/upgrade.conf.example`](config/upgrade.conf.example),
every setting is documented there. Highlights: paths (`striim_home`, `data_dir`, `backup_dir`, `work_dir`),
versions (`old_version`, `expected_new_version`), package source/checksum, MDR commands, timeouts, health checks,
error patterns, report formats. Unknown keys and invalid values are rejected at start-up with all problems listed.
Command-line options override the file.

## 6. Logging, state and reports

All under `work_dir` (default `/data/striim_upgrade/`, mode 0750, files 0600):

| Path | Content |
|------|---------|
| `logs/striim_upgrade_<host>_<time>_<command>.log` | every action, command, output line, verification, operator answer |
| `logs/….jsonl` | same events, machine readable (audit/SIEM) |
| `state/state_<host>.json` | which step is done/failed/interrupted, checks, inputs, artifacts, confirmations, run history |
| `reports/striim_upgrade_report_<host>_<time>_<command>.{txt,json,html}` | **written automatically at the end of every run, also after failure/abort** |
| `artifacts/mdr_export_<host>_<time>.json` | extra copy of the MDR export |
| `<backup_dir>` + `.manifest.json` + `.meta/` | sealed backup, its manifest, saved systemd unit files |

The report contains: overall status, host/operator/ticket, versions, phase progress, every step with timing and
every individual check (PASS/WARN/FAIL), failures, warnings, artifact locations, the full operator-confirmation
audit trail, and next steps. Passwords, tokens and URL query strings are masked everywhere.

## 7. Failure handling and recovery

* **Fails closed:** a failed check stops the run; nothing after it executes.
* **State is saved after every step** (atomic write). Re-run the *same command* to resume — finished steps are
  skipped; a step that was interrupted is first checked against the **real system state** (e.g. package already
  removed) so it is neither repeated nor skipped wrongly.
* When a step fails in an interactive session you are offered: **retry** now, **abort** (resume later), or
  **roll back**. Non-interactive runs abort.
* **Ctrl-C / SIGTERM never kills `dpkg` or `upgrade.sh` mid-run** (they run in their own session); the tool waits for
  the command to finish, then stops and records the step as *interrupted*. A second Ctrl-C abandons the wait.
* A **host lock** prevents two instances running at once; a corrupt state file is quarantined, not ignored.

Details and scenario table: **[docs/RECOVERY_AND_ROLLBACK.md](docs/RECOVERY_AND_ROLLBACK.md)**.

### Rollback

```bash
sudo python3 striim_upgrade.py rollback
```

Derived from the real system state: stop service → remove the new package → reinstall the old one (the old `.deb`
is looked up in `data_dir` / `[package] previous_deb`; without it the files and systemd unit are restored from the
backup only, with a warning) → `rsync -aH --delete` the sealed backup over `/opt/striim` and verify it matches →
**MDR restore** → start and verify.

The MDR step is **manual by design** unless you set `[mdr] restore_command`: Striim's procedure for restoring the
metadata repository must be confirmed with Striim support, and the tool will not guess. `--assume-yes` does **not**
answer this question. After a successful rollback the backup is renamed `*.rolled_back_<time>` (never deleted) and
the state is archived, so a new attempt starts clean.

## 8. Limits (be aware)

* One VM per run; cluster-wide ordering is enforced through prompts/attestations, not by talking to other VMs.
* Does not verify Striim applications/pipelines or cluster membership after start — follow the printed checklist.
* The MDR restore is manual unless configured; the tool never deletes the backup or MDR export.
* Debian/Ubuntu with systemd only.
* `MetaDataRepositoryLocation` in `startUp.properties` is used for a best-effort reachability warning; if the key
  differs in your release the check is skipped.

## 9. Testing

```bash
make test        # or: python3 -m unittest discover -s tests -b
```

47 tests drive the real code end to end against a simulated host (`tests/fakes.py`): happy path, dry-run,
resume after failure, crash between action and state write, wrong/old package, checksum mismatch, existing backup,
MDR errors, service start failure, rollback (full, partial, MDR confirmation), reports, lock, config validation,
secret masking, state corruption. They do not replace a rehearsal on a real non-production cluster.

## 10. Project layout

```
striim_upgrade.py            launcher
striim_upgrader/             cli · config · steps · checks · rollback · runner · state · report · system · ui · log
config/upgrade.conf.example  documented configuration
docs/                        operator guide · recovery & rollback · troubleshooting
tests/                       unit and end-to-end tests
Makefile                     test, dist (release tarball)
```

Differences from the earlier single-file script (`Upgrade_script/striim_upgrade.py`): externalised config, sealed/verified
backup with manifest, resumable probing of real state, rollback command, reports, audit trail, lock, Ctrl-C safety,
architecture/checksum/archive validation, `.deb` download retries, per-phase prerequisite checks, operator inputs
recorded once.
