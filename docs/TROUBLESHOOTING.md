# Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `CONFIGURATION ERROR: unknown setting [x] y` | typo in `upgrade.conf`; compare with `config/upgrade.conf.example` |
| `must run as root` | use `sudo`; `--dry-run` works without root but some checks will fail |
| pre-flight: `installed version is 5.4.2` fails | host is on another version. Do not force it; check `dpkg -l striim-node`. Set `[general] old_version` only if the procedure applies to that version |
| pre-flight: `dpkg database is consistent` fails | broken/half-installed package: `dpkg --audit`, `dpkg --configure -a`, then re-run |
| pre-flight: not enough free space | free space on `data_dir` (needs 1.2 × striim size + package) or set `[paths] backup_dir` to a larger mount |
| `backup target … already exists and is not empty` | a backup from an earlier attempt exists. Rename/archive the directory **and** its `.manifest.json`; the tool never overwrites a backup |
| `no java process left running as 'striim'` | the service stopped but a JVM remains; stop it gracefully (not `kill -9` unless Striim advises), re-run |
| download failed | check URL/credentials/proxy; or copy the `.deb` to `data_dir` and re-run |
| `sha256 does not match` | corrupt or wrong file; delete it and fetch again; verify the checksum source |
| `… is NOT newer than installed` | an old `.deb` was selected |
| `upgrade.sh` step fails on a benign "Exception" line | adjust `[mdr] error_patterns` after confirming the line is harmless — never just to get past a real error |
| `another striim upgrade process is running` | wait; check `ps`; the lock is released automatically when the process ends |
| `state file … was unreadable … moved to …corrupt-…` | inspect the quarantined file; verify the host state manually (`dpkg -l`, files) before re-running — do not start over blindly |
| service starts then dies | `journalctl -u striim-node -n 200`; compare `startUp.properties` with the backup; if unresolved → `rollback` |
| port/URL health check warns after start | Striim can take minutes; verify manually; adjust/disable `[service] app_port`, `health_url` |

Where to look: the run log (`logs/…log`) has every command and its full output; the report lists every check; `status`
shows the per-step state. When contacting support, send the log, the JSON report, and `upgrade.sh` output.
