# Running in the background

A run can last up to a week. It needs to survive a closed laptop lid, a dropped
SSH session, and a reboot — and it needs to shut down cleanly when you stop it.

Whichever method you pick, three rules apply:

1. **Never `kill -9`.** `SIGKILL` skips the shutdown path: state is not saved and
   the lock file's metadata is left behind. Send `SIGTERM` (`kill <pid>`) or
   press `Ctrl-C`. The process finishes its in-flight API call, saves state,
   releases the lock, and exits 130.
2. **Only one instance of the tool per machine.** A second one exits 6 rather
   than racing, but there is no reason to start it.
3. **Re-running after success is safe.** It detects the existing instance and
   exits 0 without sending anything, which is what makes `Restart=on-failure`
   and cron jobs safe.

---

## macOS

### The sleep problem

This is the most common reason a macOS run appears to stall. When the Mac
sleeps, the process is suspended: the retry loop stops counting, and nothing
happens until you open the lid. A run started at 6pm may have made three
attempts by morning instead of seventy.

Use `caffeinate`:

```bash
caffeinate -is oci-capacity-provisioner launch
```

- `-i` prevents idle sleep
- `-s` prevents sleep while on AC power

Both only last as long as the command runs. Closing the lid still sleeps the
machine — for a lid-closed run, use `caffeinate -d` with an external display, or
run it somewhere that stays awake.

### tmux, so the terminal can close

```bash
brew install tmux
tmux new -s a1 'caffeinate -is oci-capacity-provisioner launch'

# detach: Ctrl-B then D
tmux attach -t a1          # come back later
tmux send-keys -t a1 C-c   # stop it cleanly
```

### launchd, for a run that survives logout

`~/Library/LaunchAgents/dev.oci-capacity-provisioner.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>dev.oci-capacity-provisioner</string>

    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/caffeinate</string>
        <string>-is</string>
        <string>/Users/YOUR_USERNAME/.local/bin/oci-capacity-provisioner</string>
        <string>launch</string>
        <string>--config</string>
        <string>/Users/YOUR_USERNAME/oci/config.toml</string>
    </array>

    <key>WorkingDirectory</key>
    <string>/Users/YOUR_USERNAME/oci</string>

    <key>RunAtLoad</key>
    <true/>

    <!-- Do not restart automatically: on success the tool exits 0, and a
         restart would just re-detect the instance and exit again. -->
    <key>KeepAlive</key>
    <false/>

    <key>StandardOutPath</key>
    <string>/Users/YOUR_USERNAME/oci/logs/launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/YOUR_USERNAME/oci/logs/launchd.err.log</string>

    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
```

```bash
mkdir -p ~/oci/logs
launchctl load ~/Library/LaunchAgents/dev.oci-capacity-provisioner.plist
launchctl list | grep oci-capacity          # check it is running
tail -f ~/oci/logs/launchd.out.log

launchctl unload ~/Library/LaunchAgents/dev.oci-capacity-provisioner.plist  # stop
```

`launchctl unload` sends `SIGTERM` first, so the shutdown path runs.

Replace `YOUR_USERNAME`, and use absolute paths throughout — launchd jobs do not
inherit your shell's `PATH`. Confirm the binary location with
`which oci-capacity-provisioner`.

---

## Linux

### systemd user service

`~/.config/systemd/user/oci-a1-provisioner.service`:

```ini
[Unit]
Description=OCI Capacity-Aware Provisioner
Documentation=https://github.com/its-spark-dev/oci-capacity-aware-provisioner
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/oci
ExecStart=%h/.local/bin/oci-capacity-provisioner launch --config %h/oci/config.toml

# Restart only on failure. A successful run exits 0 and must stay stopped.
Restart=on-failure
RestartSec=300

# Exit 5 (no capacity within the budget) and 130 (interrupted) are deliberate
# outcomes, not crashes.
SuccessExitStatus=0 5 130

# Give the shutdown path time to finish an in-flight API call and save state.
KillSignal=SIGTERM
TimeoutStopSec=120

# Hardening. The tool needs to read ~/.oci and write its state and log
# directories; nothing else.
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=%h/oci -%h/.local/state/oci-capacity-aware-provisioner
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true

[Install]
WantedBy=default.target
```

```bash
mkdir -p ~/oci/logs ~/.local/state/oci-capacity-aware-provisioner
systemctl --user daemon-reload
systemctl --user enable --now oci-a1-provisioner

systemctl --user status oci-a1-provisioner
journalctl --user -u oci-a1-provisioner -f

systemctl --user stop oci-a1-provisioner    # sends SIGTERM; shuts down cleanly
```

To keep it running after you log out:

```bash
sudo loginctl enable-linger "$USER"
```

### A timer instead of a long-running service

If you prefer short nudges to a camping process, pair `--once` with a timer.
Each firing tries every availability domain once and exits.

`~/.config/systemd/user/oci-a1-once.service`:

```ini
[Unit]
Description=OCI Capacity-Aware Provisioner (single round)

[Service]
Type=oneshot
WorkingDirectory=%h/oci
ExecStart=%h/.local/bin/oci-capacity-provisioner launch --once --config %h/oci/config.toml
SuccessExitStatus=0 5
```

`~/.config/systemd/user/oci-a1-once.timer`:

```ini
[Unit]
Description=Try for Ampere A1 capacity every 15 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min
RandomizedDelaySec=180
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now oci-a1-once.timer
systemctl --user list-timers | grep oci-a1
```

Once the instance exists, every subsequent firing detects it and exits 0 in a
couple of seconds. Disable the timer when you are done:

```bash
systemctl --user disable --now oci-a1-once.timer
```

**Do not set the timer below 5 minutes.** It would not help — the tool's own
interval floor still applies within a run — and it wastes API calls.

### tmux or screen

```bash
tmux new -s a1 'oci-capacity-provisioner launch'
# detach: Ctrl-B then D
tmux attach -t a1
```

```bash
screen -S a1 -dm oci-capacity-provisioner launch
screen -r a1
```

### nohup

Works, with one caveat: nothing is left to deliver `Ctrl-C`, so stop it with
`SIGTERM`.

```bash
nohup oci-capacity-provisioner launch > ~/oci/logs/run.log 2>&1 &
echo $! > ~/oci/run.pid

tail -f ~/oci/logs/run.log
kill "$(cat ~/oci/run.pid)"     # SIGTERM — clean shutdown
```

---

## Windows (WSL)

Supported on a best-effort basis; use the Linux instructions inside WSL.

Two caveats:

- **WSL2 shuts down when the last shell closes.** Keep a terminal open, or set
  `[wsl2] vmIdleTimeout` in `%UserProfile%\.wslconfig`.
- **systemd needs enabling.** Add to `/etc/wsl.conf` and run `wsl --shutdown`:

  ```ini
  [boot]
  systemd=true
  ```

Without systemd, use `tmux`.

---

## Getting told when it lands

Rather than watching a terminal for two days, point the webhook at something
that reaches you:

```bash
export OCI_CAPACITY_WEBHOOK_URL="https://your-endpoint.example/hook"
```

and in `config.toml`:

```toml
[notification]
enabled = true
```

It fires on terminal events only — success, a fatal error, or running out of
time — never once per capacity miss. A webhook failure never affects
provisioning.

---

## Watching a running job

```bash
# The audit trail, live
tail -f logs/provisioner.jsonl | jq -c '{event, round, availability_domain, error_category}'

# Just the attempts
jq -c 'select(.event == "launch.attempt")' logs/provisioner.jsonl

# When is the next try?
jq -c 'select(.event == "round.sleeping") | {next_attempt_at, delay_seconds}' logs/provisioner.jsonl | tail -1

# What OCI has, right now
oci-capacity-provisioner status
```
