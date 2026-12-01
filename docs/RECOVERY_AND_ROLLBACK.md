# Recovery and rollback

## 1. How recovery works

* The state file `state/state_<host>.json` records each step as `pending → running → done | failed | interrupted | skipped`,
  written atomically after every change.
* Re-running the **same command** resumes: `done` steps are skipped; a `failed`/`interrupted` step is first probed
  against the real system (`dpkg-query`, files) and either marked done (it had actually completed) or executed again.
* Steps are idempotent: backup uses a `.partial` directory and a final atomic rename; downloads use `.part`; the MDR
  export moves any old `export.json` aside; a sealed backup is never overwritten.
* `--rerun` repeats completed steps; `--force` skips "earlier step done" guards. Use them only under guidance.

## 2. Failure scenarios

| Where it failed | System state | What to do |
|-----------------|--------------|-----------|
| `preflight_*` | untouched | fix the failed check, re-run |
| `stop_service` | service may be partly stopped | check `journalctl -u striim-node`, resolve, re-run |
| `mdr_export` | service stopped, nothing changed | fix cause (DB reachable?), re-run (old export moved aside) |
| `backup` | service stopped, `.partial` dir may exist | free space/fix, re-run (partial is discarded and recreated) |
| `package` (download, sha256, version) | untouched | re-run; a bad file is never installed |
| `remove_old` | backup verified; package possibly removed | re-run — if already removed it continues |
| `install_new` | old package removed, new not (fully) installed | read dpkg error, fix (e.g. dependency), re-run. If you cannot: `rollback` |
| `restore_conf`, `verify_props`, `fix_ownership` | new package installed | re-run; files come from the sealed backup |
| `mdr_upgrade` | **shared metadata repository may be partly migrated** | read `upgrade.sh` output/log. Re-run relies on Striim's migration history (the tool asks you to confirm). If unsure → contact Striim support; rollback needs the MDR restore |
| `start_service` / `post_checks` | upgraded; service failing | `journalctl -u striim-node -n 200`; fix and re-run `--phase start`; otherwise rollback |
| Tool killed / SSH dropped / reboot | step marked *interrupted* on next start | re-run the same command; check `status` first |

When a step fails interactively the tool offers `[r]etry`, `[a]bort`, `[b] roll back`. Non-interactive runs abort.

## 3. Rollback

```bash
sudo python3 striim_upgrade.py rollback          # add --dry-run to rehearse
```

The decisions come from the **real** package version and files plus the recorded steps:

| Step | Action | Verification |
|------|--------|--------------|
| `rb_assess` | shows what changed; if nothing was changed on this host only a restart is needed; requires a valid sealed backup when something was changed | backup manifest + conf checksums |
| `rb_stop` | `systemctl stop` | not active |
| `rb_remove_new` | `dpkg --remove` the new package | status `rc`/removed |
| `rb_install_old` | `dpkg -i` the old `.deb` (found in `data_dir` or `[package] previous_deb`, or you type its path). **No old `.deb`** → you must confirm a files-only restore; the saved systemd unit files are put back; reinstall the package later | version = `old_version`, status `ii` |
| `rb_restore_files` | `rsync -aH --delete <backup>/ <striim_home>/` (without rsync: `cp -a`, new-version-only files remain, warned) after a critical confirmation | every path/size/mode equals the backup |
| `rb_mdr` | only if `upgrade.sh` ran: runs `[mdr] restore_command` if configured, otherwise **you** restore the MDR (procedure confirmed with Striim support) and type `yes`. **`--assume-yes` does not answer this** | explicit human confirmation |
| `rb_start` | asks "all VMs rolled back and MDR consistent?", `daemon-reload`, `reenable`, `start` | active, stays active |

After success the backup, manifest and meta dir are renamed `*.rolled_back_<time>` (kept), the upgrade attempt is
archived in the state history and a new attempt starts clean. Roll back **every** VM of the cluster before starting
any node.

**Not covered:** automatic MDR restore (unless configured), applications' own data, anything outside `striim_home`
and the package/unit files. Validate the rollback procedure in a non-production environment first.

## 4. Never

* Start any node before every VM finished the upgrade phase.
* Delete the backup directory, its manifest, or the MDR export during the change window.
* Continue after a failed verification without understanding why.
* Run two instances on one host (a lock prevents it; do not remove the lock file by hand while a run is active).
