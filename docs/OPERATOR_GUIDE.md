# Operator guide — upgrading a Striim cluster

For the person running the change. Print the checklist; keep this open during the window.

## A. Before the change window

- [ ] Change ticket approved, maintenance window agreed with application owners
- [ ] List all Striim VMs; decide **which single VM runs the MDR export** (`--mdr-node`)
- [ ] New `.deb` file name, source URL / `gs://` path and **sha256** from the release notes
- [ ] The **old** `.deb` (5.4.2) is in `/data` (or set `[package] previous_deb`) — enables a clean rollback
- [ ] On every VM: root access, Java 17, installed version `dpkg -l striim-node` = 5.4.2, free space in `/data`
  ≥ 1.2 × size of `/opt/striim` + the package
- [ ] Copy the tool folder and your reviewed `upgrade.conf` to **every** VM (same file everywhere)
- [ ] Rehearse on one VM: `sudo python3 striim_upgrade.py run --phase pre --mdr-node --dry-run -c upgrade.conf`
- [ ] Run `sudo python3 striim_upgrade.py preflight` on every VM and fix every FAIL (WARNs need a conscious decision)
- [ ] Ask Striim support how to restore the MDR for your deployment and note it, or set `[mdr] restore_command`

## B. During the window

Use one terminal per VM (e.g. `tmux`/`screen` so a dropped SSH session does not interrupt anything — the tool is
resumable, but avoid it anyway).

1. **Pre phase on every VM** (MDR VM first, or any order — the MDR export happens only on the `--mdr-node` VM and
   asks you to confirm that *all* VMs are stopped):

   ```bash
   sudo python3 striim_upgrade.py run --phase pre --mdr-node -c upgrade.conf \
        --deb-name striim-node-5.4.2.2-Linux.deb --deb-source https://… --sha256 …    # MDR VM
   sudo python3 striim_upgrade.py run --phase pre -c upgrade.conf …                    # other VMs
   ```

   Answer the prompts (name, ticket, MDR VM yes/no, confirm the package version). When it ends, the VM's Striim is
   stopped, backed up, and the package validated.

2. **Wait until every VM has completed `pre`.** Check with `sudo python3 striim_upgrade.py status`.

3. **Upgrade phase on every VM:**

   ```bash
   sudo python3 striim_upgrade.py run --phase upgrade -c upgrade.conf
   ```

   You will be asked to confirm: all VMs stopped and backed up; the package removal; the masked
   `startUp.properties`; running `upgrade.sh`; and finally that the `upgrade.sh` output was clean.

4. **Wait until every VM has completed `upgrade`.** *Never* start one node earlier.

5. **Start phase on every VM:**

   ```bash
   sudo python3 striim_upgrade.py run --phase start -c upgrade.conf
   ```

6. Work through the **post-upgrade checklist** the tool prints: cluster shows all nodes on the new version;
   applications running (or restarted per your runbook); lag normal.

## C. After the change

- [ ] `sudo python3 striim_upgrade.py report` on every VM; attach `reports/*.html` (or `.txt`) and `logs/*.log` to the ticket
- [ ] **Keep** the backup directory (`/data/striim_bkp_542`), its `.manifest.json` and the MDR export until the
  change is formally closed. The tool never deletes them.

## Prompts you will see

| Prompt | Answer |
|--------|--------|
| "Ready to begin STEP x … Start?" / "STEP n finished … Proceed?" | `yes` to continue. Anything else stops safely; re-run the same command to resume |
| Warnings from the pre-flight | `yes` only if you understand and accept every warning listed |
| "Is striim-node STOPPED on EVERY VM…" | `yes` only when true — this protects the shared metadata repository |
| "About to REMOVE package…" | last point before the system is changed; backup is already verified |
| "How do you want to proceed? [r]etry / [a]bort / [b] rollback" (after a failure) | see the recovery guide |

## If something fails

The tool prints the reason, a suggested fix, and keeps its state. Fix the cause and re-run **the same command**. If
you cannot fix it in the window: `sudo python3 striim_upgrade.py rollback` (see
[RECOVERY_AND_ROLLBACK.md](RECOVERY_AND_ROLLBACK.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).
