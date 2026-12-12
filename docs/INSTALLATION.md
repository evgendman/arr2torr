# Installation and configuration

This guide covers initial setup, configuration and operational safeguards. The in-place upgrade procedure below is a historical record of the v1.3.4 FileStats-verification update performed on MINI-Ubuntu on 2026-10-29; it is not a current upgrade recipe and should not be rerun on that host. Adapt the four-instance examples to the actual addresses, ports and API keys in your installation.

> **Current MINI-Ubuntu production runtime (2026-12-12):** v1.5.0 is installed at `/opt/torr-arr-importer/importer.py` (SHA-256 `12af852274578d1bf3598ec5091eea4bc71ccb1269a5dfeaad6da8cd2a07ee22`). All four profiles have `max_in_flight = 3`; all four systemd timers are active. The verified rollback snapshot is `/var/backups/torr-arr-importer/pre-final-v1.5.0-quota3-20261212T225753+0500`; the SQLite backup passed `integrity_check` and all six checksums passed. Automated tests, supported-version CI and the controlled Radarr-1080 live quota sweep passed. The initial first-run cycles succeeded on three profiles; the Radarr-1080 service was still processing backlog at the last check. This banner is informational, not an upgrade procedure.

> **Historical deployment status (2026-10-29):** at that time `/opt/torr-arr-importer/importer.py --version` returned `1.3.5`; its `git hash-object` matched source blob `712d6f4a276602250a25c52c5f5ccf6b0af92667`. GitHub Actions [run #139](https://github.com/evgendman/arr2torr/actions/runs/40844001781) passed on Python 3.11 and 3.12 with 56 tests per version. Both Radarr's and Sonarr's terminal-failure blocklist paths had live log confirmation; see the [Roadmap](../ROADMAP.md) and [Operations](OPERATIONS.md).
>
> **Historical config audit (2026-10-29):** the then-current Radarr-1080 TOML omitted `radarr_blocklist_enabled` and relied on the backward-compatible default `true`. Do not assume that old audit describes the current file; inspect active TOMLs before changing blocklist policy, and keep each Radarr/Sonarr flag explicit.

## Requirements

- Linux with systemd;
- Python **3.11 or newer** (tomllib is part of the Python standard library from 3.11);
- reachable Radarr/Sonarr API endpoints and API keys;
- a reachable TorrServer API endpoint;
- a configured Arr download-client entry that allows the Grab workflow to complete. In this streaming-oriented setup it can be Torrent Blackhole.

No extra pip packages are required.

## 1. Install the program and systemd units

From a local checkout of this repository:

    git clone https://github.com/evgendman/arr2torr.git
    cd arr2torr
    sudo ./install.sh

The installer creates the system account `torrimport` if needed, installs the Python program under `/opt/torr-arr-importer/`, installs the systemd template service and timer, creates state/log directories and runs `systemctl daemon-reload`.

The installer does not enable timers automatically. Configure and test an instance first.

> API keys belong only in local files under /etc/torr-arr-importer/. Never commit a populated config to Git.


## In-place upgrade procedure from v1.3.3 to v1.3.4 (used on MINI-Ubuntu, 2026-10-29)

**Important:** the procedure below records the controlled v1.3.4 code-only update performed on MINI-Ubuntu. Do not rerun it there without a deliberate new upgrade/rollback plan; for another host, review and authorize deployment separately. v1.3.4 requires usable TorrServer `FileStats` before recording success and retains Radarr's terminal-failure blocklist behavior after `max_add_attempts`. A permanent API rejection before that limit is not blocklisted. Sonarr behavior is unchanged.

The v1.3.4 candidate adds `metadata_activation_attempt` to `pending_adds` through an in-place SQLite migration; it does not clear or recreate the database. Existing v1.3.3 success-history rows are not automatically reclassified because that version did not record how success was verified. Missing historical hashes remain protected from automatic resurrection. **Do not delete `/var/lib/torr-arr-importer/state.db`.**

1. Prepare the exact tested candidate in a temporary directory and run the checks:

       set -euo pipefail
       SRC="$(mktemp -d /tmp/arr2torr-v1.3.4.XXXXXX)"
       git clone --branch feature/radarr-blocklist-v1.3.2 https://github.com/evgendman/arr2torr.git "$SRC"
       git -C "$SRC" checkout --detach 78ba4801e5e1fc3cfdc4cb620e2e55853e61573c
       python3 -m py_compile "$SRC/src/importer.py"
       (cd "$SRC" && python3 -m unittest discover -s tests -v)
       python3 "$SRC/src/importer.py" --version
       printf '%s\n' "$SRC" > /tmp/arr2torr-v1.3.4-source-path

   The expected version output is `1.3.4`. This pinned source tree passed GitHub Actions [run #111](https://github.com/evgendman/arr2torr/actions/runs/40833149341) on Python 3.11 and 3.12 with 49 tests. The subsequent PR documentation updates left Python source and tests unchanged; [run #117](https://github.com/evgendman/arr2torr/actions/runs/40833440612) also passed on Python 3.11 and 3.12 with 49 tests.

2. Inspect the live timer state first. Stop only the profile timers that are active and are actually being upgraded. On MINI-Ubuntu at the 2026-10-29 check, `radarr-1080` was active and `sonarr-1080` was inactive; no active 4K timer was reported. For that host, stop and drain only Radarr 1080p:

       sudo systemctl stop torr-arr-importer@radarr-1080.timer
       while systemctl is-active --quiet torr-arr-importer@radarr-1080.service; do sleep 1; done

   If the target host's current timer state differs, adjust the commands to that observed state. Do not stop/start unrelated instances or enable 4K profiles as part of this update.

3. Back up the currently installed program, local configs, systemd units and the SQLite state before replacing the importer. Keep the backup under `/tmp` and retain its path:

       set -euo pipefail
       BACKUP="$(mktemp -d /tmp/arr2torr-v1.3.3-backup.XXXXXX)"
       sudo install -d -m 0700 "$BACKUP"
       sudo cp -a /opt/torr-arr-importer/importer.py "$BACKUP/importer.py"
       sudo cp -a /etc/torr-arr-importer "$BACKUP/config"
       sudo cp -a /etc/systemd/system/torr-arr-importer@.service "$BACKUP/"
       sudo cp -a /etc/systemd/system/torr-arr-importer@.timer "$BACKUP/"
       sudo python3 - "$BACKUP/state.db" <<'PY'
       import os, sqlite3, sys
       source = "/var/lib/torr-arr-importer/state.db"
       if not os.path.isfile(source):
           raise SystemExit(f"State database not found: {source}")
       src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
       dst = sqlite3.connect(sys.argv[1])
       src.backup(dst)
       dst.close()
       src.close()
       PY
       printf '%s\n' "$BACKUP" > /tmp/arr2torr-v1.3.3-backup-path
       echo "Backup saved under: $BACKUP"

4. Replace only the importer program after the target timer is stopped. Do not run `install.sh` for this code-only update: the existing systemd units and TOML files should remain untouched:

       SRC="$(cat /tmp/arr2torr-v1.3.4-source-path)"
       sudo install -o root -g root -m 0755 "$SRC/src/importer.py" /opt/torr-arr-importer/importer.py
       /opt/torr-arr-importer/importer.py --version
       sudo cmp "$SRC/src/importer.py" /opt/torr-arr-importer/importer.py

5. Run a read-only dry-run for each profile deliberately included in this upgrade. For the current MINI-Ubuntu validation scope, that is Radarr 1080p only. A dry-run does not send any Radarr blocklist action; it can initialize/migrate the database and baseline existing failed rows, so take the backup first:

       sudo -u torrimport /opt/torr-arr-importer/importer.py --config /etc/torr-arr-importer/radarr-1080.toml --dry-run

   Add a Sonarr dry-run only when Sonarr is intentionally included in the upgrade and its current configuration has been checked.

6. After reviewing the dry-run output, start only the instance timers that were active before the update. For the current MINI-Ubuntu validation scope, start Radarr 1080p only:

       sudo systemctl start torr-arr-importer@radarr-1080.timer
       systemctl list-timers 'torr-arr-importer@*' --all --no-pager

For rollback, stop only those timers, restore the backed-up `importer.py`, and start the same timers again. This code-only update does not change systemd units, so `daemon-reload` is not required. Do **not** restore an older SQLite backup as a routine rollback step: the additive schema column is backward-compatible, and overwriting the live DB could discard importer state created since the backup. Review saved config/unit backups separately only if they were deliberately changed.

## 2. Instance naming and profiles

Use one config file and one systemd instance per Arr instance:

| Systemd instance | Arr type | TorrServer category | Target-quality metadata |
|---|---|---|---:|
| radarr-1080 | radarr | movie | 1080 |
| radarr-4k | radarr | movie | 2160 |
| sonarr-1080 | sonarr | tv | 1080 |
| sonarr-4k | sonarr | tv | 2160 |

The corresponding configuration paths are:

    /etc/torr-arr-importer/radarr-1080.toml
    /etc/torr-arr-importer/radarr-4k.toml
    /etc/torr-arr-importer/sonarr-1080.toml
    /etc/torr-arr-importer/sonarr-4k.toml

Copy an example and set the real values. For example:

    sudo install -m 0640 -o root -g torrimport \
      config/radarr-1080.toml.example \
      /etc/torr-arr-importer/radarr-1080.toml
    sudoedit /etc/torr-arr-importer/radarr-1080.toml

For other instances, use the matching config/*.toml.example file.

### Required configuration fields

    name = "radarr-1080"
    arr_type = "radarr"
    arr_url = "http://192.168.0.14:7878"
    arr_api_key = "PUT_RADARR_API_KEY_HERE"

    torrserver_url = "http://127.0.0.1:8092"
    category = "movie"
    target_quality = 1080

    state_db = "/var/lib/torr-arr-importer/state.db"
    history_page_size = 1000
    timeout = 30
    log_level = "INFO"
    log_file = "/var/log/torr-arr-importer/radarr-1080.log"
    lock_file = ""
    retry_count = 2
    retry_delay = 1.0
    resolve_download_url = true
    max_in_flight = 5

- `max_in_flight` defines this profile's own concurrent FileStats-worker quota in the installed v1.5.0 runtime. The four profiles may use different values; there is no global limit and no cross-profile slot borrowing. The current MINI-Ubuntu production value is `3` in all four profiles.
- arr_url is the base URL of this exact Radarr/Sonarr instance, without /api/v3.
- arr_api_key is that Arr instance's API key, not the Prowlarr API key.
- torrserver_url points to the receiving TorrServer.
- category must be movie for Radarr and tv for Sonarr. The program validates this relationship.
- target_quality is 1080 or 2160. It is recorded as lane metadata; it does not detect the video's physical resolution.
- **Keep state_db identical in every instance config** if you want global duplicate suppression and the “do not resurrect a deliberately removed torrent” behavior.
- Leave lock_file empty to derive one lock file per instance name. If set explicitly, use a distinct path for each instance.
- An empty log_file sends logs to the system journal only.

For the second Radarr/Sonarr profile, replace the base URL, API key, name, category and target-quality value with those belonging to that instance.

## Radarr and Sonarr terminal-failure blocklisting

Every Radarr example TOML explicitly contains `radarr_blocklist_enabled = true`; every Sonarr example TOML explicitly contains `sonarr_blocklist_enabled = true`. Keep the matching flag explicit in each active config so the behavior is visible to an operator. The code defaults each missing flag to `true` for backward compatibility with older TOML files, but explicit configuration is recommended. Set the matching flag to `false` only to deliberately disable automatic blocklisting for that instance.

The feature acts only on `pending_adds` rows in terminal status `failed` whose recorded attempt count has reached `max_add_attempts`. A permanent error before the configured attempt limit is not sufficient. Errors before the TorrServer add, such as a failed/expired Grab download URL, are excluded.

Both applications expose the native `POST /api/v3/history/failed/{historyId}` route. The importer calls it for the specific Grab history entry, letting the corresponding Arr application run its native failure and blocklist pipeline (and any replacement search allowed by that application's settings).

Explicit settings:

    radarr_blocklist_enabled = true
    sonarr_blocklist_enabled = true

For the current MINI-Ubuntu Radarr 1080p profile, the Radarr flag was absent when checked, so add it to the live file with a privileged editor:

    sudoedit /etc/torr-arr-importer/radarr-1080.toml

Keep `radarr_blocklist_enabled = true` if automatic Radarr blocklisting is intended. Apply `sonarr_blocklist_enabled = true` explicitly to each active Sonarr profile only when its automatic blocklist behavior is intended. The v1.3.5 runtime has logged successful native blocklist actions for five failed Sonarr release choices; the [Roadmap](../ROADMAP.md) records the live validation. No systemd reload is needed for TOML changes; the importer reads its config at the beginning of each timer-triggered run.

Radarr and Sonarr blocklist states are stored in separate columns in the shared SQLite database and migrated in place. On first migration for each feature, existing terminal failures are marked `legacy_skipped`, avoiding a retrospective batch of failed-history actions. New terminal failures are processed automatically. `--retry-failed` resets the corresponding state when a failed TorrServer attempt is deliberately re-armed.

For ambiguous POST/network results, the importer does not blindly resend a failed-history action because it can trigger repeated side effects. On later runs it performs a read-only lookup (`/api/v3/blocklist/movie?movieId=...` for Radarr; `/api/v3/blocklist?seriesIds=...` for Sonarr) and compares source titles. Neither API provides the exact infohash in these lookup results, so this recovery evidence is not an exact-hash proof.

The blocklist outcome is appended to the existing grouped terminal Apprise failure message, not sent separately. Structured log prefixes are `RADARR_BLOCKLIST_*` and `SONARR_BLOCKLIST_*`; when a flag is disabled or the failure occurred before the TorrServer add, blocklisting is not mentioned.

## Optional Apprise notifications (terminal-only revision)

Notifications are disabled by default and use the shared Apprise API, not a direct Telegram connection. Add the following flat TOML keys to each instance that should notify. Replace placeholders with values reachable from the Telegram client; do not add a bot token, chat ID or topic ID here.

    notifications_enabled = true
    apprise_url = "http://<MINI-LAN-IP>:8000"
    apprise_config_key = "arr-stack"
    service_name = "arr2torr / Radarr 1080p"
    notification_timeout_sec = 5
    notification_tag_critical = "critical"
    notification_tag_warning = "warnings"
    arr_ui_url = "http://<MINI-LAN-IP>:7878"

Set `service_name` separately in each config, e.g. `arr2torr / Sonarr 1080p`; set `arr_ui_url` to the matching browser-facing Radarr or Sonarr base URL. Leave `arr_ui_url = ""` if you do not want links or the UI base URL is not reachable from Telegram. A link is included only when Arr returns a `titleSlug` and the UI base URL is set.

The current deployed setup only has the 1080p Radarr and Sonarr timers active; keep 4K instance notifications disabled unless those instances are deliberately brought into service.

Behavior in the terminal-only notification revision:
- No Telegram message is sent while a TorrServer add is pending or waiting for an automatic retry; the user cannot act usefully until automatic attempts are exhausted.
- A single grouped message goes to critical when add/verification becomes terminal or a permanent preparation error is encountered before the TorrServer add. Each item includes its media and selected-release titles, a plain-language cause, attempts used or permanent-error context, advice to choose another release, and the Arr card link when available.
- If Seerr Watchlist is enabled, the same critical message states whether the media was added/already present or whether registration could not be confirmed. There is no second Seerr warning or separate retry-warning message.
- The existing SQLite database stores notification attempt count and next retry time. A terminal event is marked delivered only after Apprise returns HTTP 2xx; failed deliveries retry with persisted delays capped at one hour.
- Notification delivery errors are logged but do not change transfer state or cause recursive alerts. Because a timeout can follow successful acceptance by Apprise, retries are at-least-once and can rarely produce a duplicate.
- The old notification_tag_warning config key remains accepted for compatibility but is not used to send user notifications.


## Optional Seerr Watchlist integration (v1.3.0)

This feature is disabled by default. Add these flat TOML keys to the existing Radarr/Sonarr profile that should register terminal failures in Seerr:

    seerr_watchlist_enabled = false
    seerr_url = "http://192.168.0.14:5055"
    seerr_api_key = "PUT_SEERR_API_KEY_HERE"

Replace the placeholder key locally; never commit an actual key or put it in logs. The Watchlist is personal, so the API-key request targets the administrator account (Seerr user ID 1). Do not add `X-API-User` to override it.

For the current MINI-Ubuntu setup, only edit:
- `/etc/torr-arr-importer/radarr-1080.toml`
- `/etc/torr-arr-importer/sonarr-1080.toml`

Both files should keep `seerr_watchlist_enabled = false` until the real API key has been saved and the feature is ready for activation. Enable by changing the value to `true` in those two files only. Keep 4K profiles disabled unless explicitly required.

When enabled, the importer selects only terminal `failed` rows for the current Arr instance and adds their existing TMDb IDs to `POST /api/v1/watchlist`. Series are registered as a whole title. Missing IDs are reported rather than looked up externally. The feature does not create a Seerr media request, intentionally alter Arr monitoring, or initiate a second Arr search.

Notifications reuse the existing Apprise config. Watchlist processing does not emit a separate message: its latest status is included in the one terminal critical transfer-failure alert. Confirmed registration is described naturally as media added to the administrator's Seerr Watchlist; if the entry was already there, the message says so. If registration cannot be confirmed, that problem is stated instead, and retryable Seerr API errors remain eligible for later timer runs.

### Safe activation sequence

1. Stop only the two currently used timers before changing the live configuration:

       sudo systemctl stop torr-arr-importer@radarr-1080.timer torr-arr-importer@sonarr-1080.timer
       while systemctl is-active --quiet torr-arr-importer@radarr-1080.service || systemctl is-active --quiet torr-arr-importer@sonarr-1080.service; do sleep 1; done

2. Edit the two files and replace the placeholder API key. Set `seerr_watchlist_enabled = true` in each file only after entering the real key:

       sudo nano /etc/torr-arr-importer/radarr-1080.toml
       sudo nano /etc/torr-arr-importer/sonarr-1080.toml

3. Validate config parsing without triggering a transfer by running `--dry-run`. Since the Seerr feature is disabled from all dry-run side effects, no Watchlist entries or notifications are created:

       sudo -u torrimport /opt/torr-arr-importer/importer.py --config /etc/torr-arr-importer/radarr-1080.toml --dry-run
       sudo -u torrimport /opt/torr-arr-importer/importer.py --config /etc/torr-arr-importer/sonarr-1080.toml --dry-run

4. Before restarting timers, manually validate the Seerr API with one selected test item (a disposable movie is preferred): confirm `POST /api/v1/watchlist` returns 201 and the item appears in the administrator profile. Repeat the POST to observe the duplicate response, then verify `GET /api/v1/user/1/watchlist?page=1` distinguishes a local Seerr Watchlist entry. Remove the disposable item in Seerr when done. Repeat with a test series if needed. Do not use a genuine failed production item as a test unless explicitly selected.

5. Once the real key and the API behavior are verified, start the same two timers again. Do not enable the 4K timers:

       sudo systemctl start torr-arr-importer@radarr-1080.timer torr-arr-importer@sonarr-1080.timer
       systemctl list-timers 'torr-arr-importer@*' --all --no-pager

## 3. Dry-run before enabling the timer

Run as the service account:

    sudo -u torrimport /opt/torr-arr-importer/importer.py \
      --config /etc/torr-arr-importer/radarr-1080.toml \
      --dry-run

Look at the HISTORY and SNAPSHOT lines. They show how many records were read, how many unique torrent hashes were found, how many hashes already exist in TorrServer, how many were previously imported and how many candidates remain.

A dry-run may call Arr's movie/series endpoint to retrieve IDs for candidates. It does not add torrents to TorrServer and does not mark candidates as successfully imported.

## 4. First real run

Once the candidate list is correct, perform one manual import:

    sudo -u torrimport /opt/torr-arr-importer/importer.py \
      --config /etc/torr-arr-importer/radarr-1080.toml

Then inspect the log and TorrServer's list:

    sudo journalctl -u torr-arr-importer@radarr-1080.service -n 100 --no-pager
    curl -fsS -H 'Content-Type: application/json' \
      -d '{"action":"list"}' http://127.0.0.1:8092/torrents

The command-line manual run uses the local configuration. The systemd service uses the same file, so validating a one-off run first is recommended.

## 5. Enable periodic synchronization

After manual run behavior is correct:

    sudo systemctl enable --now torr-arr-importer@radarr-1080.timer

Repeat for each configured instance:

    sudo systemctl enable --now torr-arr-importer@radarr-4k.timer
    sudo systemctl enable --now torr-arr-importer@sonarr-1080.timer
    sudo systemctl enable --now torr-arr-importer@sonarr-4k.timer

The default timer template runs once about 30 seconds after boot and then every five minutes:

    OnBootSec=30s
    OnUnitActiveSec=5min
    AccuracySec=10s
    Persistent=true

Each timer is an independent systemd instance, even though the schedule defaults are shared. To avoid all four instances doing their API reads at the same moment, enable them at different times or set per-instance timer drop-ins.

Example: give sonarr-4k a different start offset while keeping the five-minute period:

    sudo systemctl edit torr-arr-importer@sonarr-4k.timer

Use this override:

    [Timer]
    OnBootSec=
    OnUnitActiveSec=
    OnBootSec=2min
    OnUnitActiveSec=5min
    AccuracySec=10s
    Persistent=true

After editing a timer drop-in:

    sudo systemctl daemon-reload
    sudo systemctl restart torr-arr-importer@sonarr-4k.timer

Choose different offsets for other instances if needed. The Python process lock prevents overlapping runs of the same instance; staggered timers reduce simultaneous calls across different instances.

## 6. Check timer and service status

    systemctl list-timers 'torr-arr-importer@*' --no-pager
    systemctl status torr-arr-importer@radarr-1080.timer --no-pager
    journalctl -u torr-arr-importer@radarr-1080.service -n 100 --no-pager

Useful service names:

    torr-arr-importer@radarr-1080.service
    torr-arr-importer@radarr-1080.timer
    torr-arr-importer@radarr-4k.service
    torr-arr-importer@radarr-4k.timer
    torr-arr-importer@sonarr-1080.service
    torr-arr-importer@sonarr-1080.timer
    torr-arr-importer@sonarr-4k.service
    torr-arr-importer@sonarr-4k.timer

Each timer triggers a oneshot service. The importer exits after one cycle; systemd schedules the next one.

## 7. Security and permissions

The intended local file layout is:

    /opt/torr-arr-importer/importer.py
    /etc/torr-arr-importer/*.toml
    /var/lib/torr-arr-importer/state.db
    /var/log/torr-arr-importer/*.log
    /etc/systemd/system/torr-arr-importer@.service
    /etc/systemd/system/torr-arr-importer@.timer

The service runs as torrimport, with restricted systemd settings and write access to its state/log directories. Config files should be readable by root and group torrimport, mode 0640, and must not be committed with real API keys.
