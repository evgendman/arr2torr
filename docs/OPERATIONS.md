# Operations and troubleshooting

**Runtime note (2026-12-12):** MINI-Ubuntu runs v1.5.0. All four profiles have `max_in_flight = 3`, and all four systemd timers are active. The verified rollback snapshot is `/var/backups/torr-arr-importer/pre-final-v1.5.0-quota3-20261212T225753+0500`. The controlled live quota sweep was performed on Radarr-1080 only; see the [Roadmap](../ROADMAP.md) for per-profile first-run results and backup checksums.

## Understand the v1.5.0 FileStats and cache-release cycle

A normal cycle for one Radarr/Sonarr instance performs:

1. `START` — selected source, Arr type, category and target quality lane.
2. `HISTORY` — fetch and deduplicate the configured Arr Grabbed history.
3. Read the shared SQLite import and pending state. Confirmed imports and terminal failures are not blindly re-added.
4. Prioritize eligible pending hashes owned by the instance, then admit new candidates into the sliding verification window.
5. Check only exact infohashes with TorrServer `action=get`. Submit `action=add` only when absent and permitted by the bounded retry state.
6. Keep no more than the profile's configured `max_in_flight` hashes in active verification. A completed, terminal or deferred item releases its owned slot immediately.
7. Poll unresolved hashes with exact-hash `action=get` until usable FileStats arrive, the hash's verification window expires, or a service error defers the work.
8. On verification timeout, increment `verification_attempt_count` once for the window: attempts one and two move to `verification_retry_wait`; timeout three becomes terminal `failed`.
9. On usable FileStats, atomically save the ordered file inventory and promote the hash into `imports`.
10. Only after SQLite commit, send TorrServer `action=drop`. If it fails, keep a durable retry marker.
11. `DONE` — reports submitted/added/failed counts, pending-row total and elapsed time. The pending-row total may include terminal `failed` history; inspect SQLite status by source to determine whether any active work remains.

Ordinary and rebuild processing do not request the full TorrServer inventory. An idle run with no eligible new hashes, due pending observations or due cache-drop retries makes zero TorrServer requests. The five-item limit is per instance; up to four concurrent profiles may have 20 active hashes in aggregate.

Useful log events:

- `HISTORY`, `HASH_SYNC`, `DONE`: per-run source scan and outcome summary.
- `VERIFY_QUEUED`, `VERIFY_WINDOW_PROGRESS`: current bounded-window activity and remaining candidates.
- `PENDING_METADATA`: exact-hash GET found an object but usable FileStats are not ready.
- `PENDING_WAIT_TIMEOUT`: this hash's bounded verification window expired; inspect its verification attempt count and whether it is deferred or terminal.
- `VERIFY_DEFERRED_SERVICE_ERROR`, `TORRSERVER_CIRCUIT_OPEN`: operational/service errors deferred without charging torrent-failure attempts.
- `PENDING_GET_MISSING`, `PENDING_MISSING_RESOLVED`: two-distinct-run 404 safeguard and its resolution.
- `TERMINAL_RELEASE_FAILURES`: terminal release-specific failures for the run.

For the long Prowlarr URL case, v1.4.3 normalizes recognized `/{indexer_id}/download` proxy URLs by changing only the non-essential `file` label to `t`; the API key and protected `link` value remain unchanged. The full Arr title is still passed separately to TorrServer.

## v1.4.4 FileStats persistence and cache drop

The `torrent_file_stats` table stores a verified inventory keyed by the exact lowercase infohash. It contains `schema_version`, `files_json`, `files_sha256`, `captured_at` and drop lifecycle columns. The file array order is significant and must not be sorted: consumers may use its zero-based position as Elementum `oindex`.

The order of operations is strict:

1. Validate FileStats for the exact expected hash.
2. In one SQLite transaction, write the file list and checksum, insert the hash into `imports` and remove its row from `pending_adds`.
3. After the transaction commits, send `action=drop`.
4. Record the successful drop or preserve a retry marker.

If validation or the SQLite transaction fails, arr2torr does not send `action=drop`. A failed or ambiguous drop is logged as `CACHE_DROP_FAILED`; later retries are logged as `CACHE_DROP_RETRIED`. Each importer run attempts at most five due/stale drop records. Retry delay is five minutes; an `in_progress` claim older than 15 minutes is considered interrupted and can be reclaimed.

Useful events:
- `CACHE_DROPPED`: SQLite data was committed and TorrServer acknowledged the `drop` request.
- `CACHE_DROP_FAILED`: the request failed/was ambiguous; the hash remains queued for retry.
- `CACHE_DROP_RETRIED`: a later run completed a deferred drop.
- `CACHE_DROP_RETRY_FAILED`: a deferred request failed again.

`action=drop` closes the active runtime object but retains TorrServer's saved database record. It is unconditional and can interrupt a stream currently using that object. A later request may reactivate the saved hash, but this does not guarantee seamless continuation of an already-open playback connection.

The migration is additive. It does not backfill the old `imports` rows, scan TorrServer, re-add hashes or trigger any mass drop. Only FileStats that arr2torr actually observes and validates after v1.4.4 is installed are persisted. A future torr2strm reader may use this table; no torr2strm configuration change is part of this release.

Before deployment, back up both `/opt/torr-arr-importer/importer.py` and `/var/lib/torr-arr-importer/state.db`; use SQLite's online backup API for the latter and verify `PRAGMA integrity_check` on the backup. Do not deploy until the two backup artifacts and their hashes have been checked.

## Implemented state model and deliberate-removal protection

The v1.4.4 importer does not compare full Arr and TorrServer inventories. It uses:

- **A** — unique usable Grabbed hashes in the configured Arr history;
- **I** — hashes in the shared SQLite verified-import history;
- **P** — hashes in the shared SQLite `pending_adds` table, including unresolved, retry-waiting and terminal rows;
- **P_due** — non-terminal pending hashes owned by this instance whose observation/retry is due now.

New candidates are `A − I − P`. This instance's eligible work is `P_due ∪ (A − I − P)`. A row in `pending_adds` with status `failed` is terminal history, not active queue work. The importer makes no TorrServer request for an idle cycle with no new candidate and no due pending observation.

Two distinct safeguards follow:

- **Cross-instance duplicate protection:** every instance shares the same pending claim and verified-import state. Only one instance can own an unresolved hash and send its add request.
- **Deliberate-removal protection:** once usable FileStats have confirmed a hash and it is in I, normal runs do not query TorrServer for it. Removing it from TorrServer therefore does not cause an automatic resurrection.

A newly encountered hash that already exists in TorrServer with usable FileStats is recorded in I as an observed, ready item. Its FileStats are validated before that record is made.

## In-run verification and retry behavior (retained from v1.4.3)

The immediate `action=add` response is checked for usable FileStats. `ADDED` is logged only when the exact expected hash has a non-empty usable file list, positive unique IDs and unique safe relative paths. An HTTP acknowledgement, echoed hash or status string such as `Torrent added`, `Torrent getting info`, `Torrent working` or `Torrent in db` is never sufficient on its own.

The sliding verification window is capped at five active hashes per importer instance. It includes due existing pending items and new eligible candidates. A slot is released as soon as the hash is confirmed, terminally failed or deferred, and the next eligible hash can enter. The limit is per instance; four concurrent profiles can have up to 20 active hashes in aggregate.

Each hash has its own `verification_timeout_sec` deadline (default 120 seconds), starting when it enters active verification. A verification-window expiration increments `verification_attempt_count` once. The first two expirations move the row to `verification_retry_wait`; the third makes it terminal `failed`. This is separate from `attempt_count`, which increases only when the importer actually submits `action=add` (maximum three).

A present-but-incomplete object is never blindly re-added. In TorrServer MatriX.145, `action=get` can start reloading a database-only record; subsequent reads can observe the transition. A 404 after a previously accepted add is handled separately: a 404 in the same run as the add is not counted, and two missing observations on separate runs are required before considering another add.

Network failures, HTTP 5xx, rate limits and authorization/configuration failures do not consume add or verification attempts and do not prove a release is defective. After three consecutive TorrServer API errors, the per-run circuit breaker stops further TorrServer requests and defers unresolved work; a successful response resets the streak. Process interruption also does not charge an unfinished verification window.

Only release-specific permanent input errors and exhausted add/verification limits can reach Radarr/Sonarr terminal handling. Service-wide failures must not blocklist a release.

## When to use --rebuild

\`--rebuild\` is an explicit recovery/repopulation mode. It ignores the successful-import exclusion **I** for that execution, but still queries only the exact Arr hashes being reconsidered. A ready object with usable FileStats is skipped; an absent object may be re-added after an exact-hash 404 and a successful atomic claim.

Use rebuild when switching to a clean/new TorrServer database, or when you intentionally want to restore source-history releases that were previously confirmed but are now missing. No full TorrServer list is fetched.

Example:

    sudo systemctl stop torr-arr-importer@radarr-1080.timer
    sudo -u torrimport /opt/torr-arr-importer/importer.py \
      --config /etc/torr-arr-importer/radarr-1080.toml --rebuild
    sudo systemctl start torr-arr-importer@radarr-1080.timer

Run rebuild for each relevant Arr instance. Because the instances share SQLite claims and import history, later instances skip hashes already claimed or confirmed by an earlier instance.

**The database does not need to be deleted for rebuild.** Do not remove the shared state file; clearing it erases intentional-removal memory for every instance.

## Why multiple releases of one movie/series are retained

Arr often focuses on the final chosen download in a conventional workflow. However, users can manually Grab different releases over time. Each unique infohash is treated as its own torrent. The importer deduplicates repeated history rows for the same hash, not distinct hashes for the same title.

That means different versions of one movie or series can all be retained when grabbed separately.


## Radarr/Sonarr blocklisting after terminal TorrServer failure

Radarr's native failed-history path was live-confirmed on MINI-Ubuntu on 2026-10-29. Sonarr's v1.3.5 path also ran live that day: five failed series-release choices logged `SONARR_BLOCKLIST_BLOCKED`. The next importer cycle verified replacement additions for Outer Banks S01, Outer Banks S03 and Dark S03. The native blocklist feature is considered live-validated for both apps; replacement search and results remain dependent on each application's settings and the releases available to it.

Every Radarr example TOML explicitly sets `radarr_blocklist_enabled = true`; every Sonarr example TOML explicitly sets `sonarr_blocklist_enabled = true`. Use the matching explicit setting in each active profile. Missing keys default to `true` for backward compatibility, not as a replacement for visible operational configuration. Set the corresponding flag to `false` only when intentionally disabling that application's blocklist behavior.

The importer acts only on `pending_adds` rows whose TorrServer workflow reached `status = 'failed'` and whose `attempt_count` is at least `max_add_attempts`. A permanent API rejection before that attempt limit is reached is not sufficient. Pre-add preparation failures (for example, an expired download URL) are excluded. The importer calls the corresponding application's native `POST /api/v3/history/failed/{arr_history_id}` endpoint; Arr runs its own failed-download and blocklist logic. Any replacement search follows that application's settings.

Look for these log events:

- `RADARR_BLOCKLIST_BLOCKED` / `SONARR_BLOCKLIST_BLOCKED`: native failed-history action returned successfully.
- `RADARR_BLOCKLIST_ALREADY_PRESENT` / `SONARR_BLOCKLIST_ALREADY_PRESENT`: after an ambiguous request, a blocklist entry with the same source release title was found.
- `*_BLOCKLIST_VERIFY_PENDING`: the request outcome is ambiguous; the importer is performing read-only checks and does not resend the failed-history request.
- `*_BLOCKLIST_FAILED`: the required identity is missing, Arr rejected the operation, or verification remained inconclusive after three successful checks.
- `*_BLOCKLIST_SKIPPED`: the corresponding flag is disabled, or a terminal row has fewer attempts than `max_add_attempts`.

For ambiguous-result recovery, Radarr looks up `/api/v3/blocklist/movie?movieId=...`; Sonarr uses its paged `/api/v3/blocklist?seriesIds=...` response and inspects its `records` array. Both compare the source release title because the public blocklist resources do not expose the torrent infohash; this is not exact-hash confirmation. The failed-history POST is not repeated automatically, to avoid duplicate side effects.

Each application's status/error/verification counters are kept in separate SQLite columns and migrated in place. On first migration, pre-existing failed rows are marked `legacy_skipped`; do not reset the database. Explicitly re-arming an exhausted TorrServer attempt with `--retry-failed` resets that instance's state.

The blocklist outcome is appended to the existing grouped terminal Apprise failure notification, not sent as a separate message. If Apprise is disabled, the result remains in the service logs. Both Radarr and Sonarr native blocklist paths are live-confirmed; GitHub Actions run #139 covers the v1.3.5 code and ambiguous-result recovery tests.

## Seerr Watchlist tracking (v1.3.0)

When seerr_watchlist_enabled = true, terminal TorrServer failures in pending_adds and permanent preparation errors in terminal_events are registered in the administrator's Seerr Watchlist. The feature adds an attention marker only; it does not create a Seerr media request or trigger a Radarr/Sonarr search.

Useful local journal events:
- SEERR_WATCHLIST_ADDED: added to the Seerr Watchlist.
- SEERR_WATCHLIST_ALREADY_PRESENT: Seerr returned 409 and the exact administrator Watchlist entry was verified.
- SEERR_WATCHLIST_FAILED: registration failed or the TMDb ID is missing.
- SEERR_WATCHLIST_SUMMARY: per-run counts.

The Watchlist state is stored in the existing SQLite database. Do not delete the database to reset notification behavior. Retryable Seerr errors can be retried on later timer runs.

**Telegram behavior:** there is no separate Watchlist warning. The result is added to the single final critical transfer-failure message: the text says the item was added/already present only when that status is confirmed, and reports a registration problem otherwise. The user is also given the Arr card link and advised to choose another release. If Seerr is temporarily unavailable, the message reports that registration could not be confirmed and that arr2torr will retry it; no duplicate follow-up message is sent.

## Why a release was not added

Use the HISTORY, HASH_SYNC and per-hash events. There is no TorrServer SNAPSHOT stage in v1.4.3.

| Log/result | Meaning and next check |
|---|---|
| skipped_no_data / skipped_no_hash / skipped_no_url | The Arr history record does not contain the data needed to identify or transfer the chosen torrent. |
| SKIPPED_PRESENT | Exact-hash get returned usable FileStats; the hash was added to shared verified history. |
| PENDING_EXISTING / PENDING_METADATA | Exact-hash get found an object but its file structure is not ready. The importer queues it for repeated in-run get checks and does not send a duplicate add. |
| ADD_ACCEPTED_PENDING | TorrServer acknowledged add, but the immediate response did not contain usable FileStats. It enters the shared in-run queue. |
| PENDING_GET_MISSING | Exact-hash get returned 404. The log reports consecutive observations; the first 404 after an accepted add does not immediately trigger another add. |
| PENDING_GET_FAILED / TORRSERVER_GET_FAILED | The read failed for a reason other than 404. This is an unknown observation, not evidence that the torrent is absent. |
| ADD_REJECTED / ADD_UNCERTAIN | The add was rejected or its outcome is unknown. An uncertain outcome joins the current run's read-only get carousel. |
| candidates=0 | No eligible new hashes were found. If there is also no pending work due for observation, TorrServer receives no request. |



## API and authentication errors

- Arr API calls use X-Api-Key; check that each config contains the key for the correct Arr instance.
- Arr URLs must be base URLs; the importer appends /api/v3/history and /api/v3/movie/{id} or /api/v3/series/{id}.
- The TorrServer URL must point to the receiving server and its /torrents API must be reachable from the service account's host.
- A Prowlarr download URL may contain an API key in its query string. The importer redacts common API-key query parameters in logs and does not save the original downloadUrl into TorrServer metadata.
- HTTP 401/403 and other permanent 4xx failures are not retried repeatedly. HTTP 408, 429, 5xx and transient network failures are retryable.

## Apprise notifications (terminal-only)

The importer sends one user-facing notification type: a grouped final critical message (type=failure). There is **no notification for pending or retry_wait** and no separate Seerr Watchlist alert. Automatic retries remain visible in the local journal but are silent in Telegram until the failure is terminal or a permanent preparation error prevents the add.

Each final item includes the media title, selected release title where available, a human-readable reason, attempts used or a permanent-error explanation, the recommendation to choose another release, an optional direct Radarr/Sonarr card link, and the Seerr Watchlist result if that integration is enabled. Large batches are split only as needed to respect message limits; records without TMDb IDs are not merged together.

Delivery state is stored additively in the existing state.db (notification_attempt_count, notification_next_retry_at, notification_last_error, and notification_attempted_at on terminal rows). A row is marked delivered only after Apprise returns HTTP 2xx. Failed sends are retried using persisted delays of 1, 5, 15, 30 and then 60 minutes (one-hour cap), and survive process restarts. Delivery failure does not alter import state or fail the importer solely by itself. This is at-least-once delivery: a timed-out request may have been accepted by Apprise before the response was lost, so a retry can occasionally duplicate a message.

Check local diagnostics:

    journalctl -u torr-arr-importer@radarr-1080.service -n 150 --no-pager
    grep -E 'APPRISE_(SENT|FAILED|SKIPPED|TERMINAL_)' /var/log/torr-arr-importer/radarr-1080.log

A valid configuration is opt-in and contains notifications_enabled = true, apprise_url, apprise_config_key = "arr-stack", a stable service_name, a short timeout and notification_tag_critical = "critical". The old notification_tag_warning field is still accepted for compatibility but is no longer used to send user notifications. Telegram credentials and topic IDs belong only in Apprise.

## Timers and overlapping runs

Every instance has an independent systemd timer and lock file. The default interval is five minutes. If the four instances are enabled together, their default timer settings may align; use per-instance timer overrides or enable them at staggered times to distribute API load.

If a service is running longer than expected:

    systemctl status torr-arr-importer@radarr-1080.service --no-pager
    journalctl -u torr-arr-importer@radarr-1080.service -n 200 --no-pager

A lock conflict indicates a run of the same configured instance is already active. Do not point different instances at the same explicit lock file; their default lock names differ by instance.

## What the importer will not fix

This service transfers the selected release and the safe metadata subset into TorrServer. It does not resolve a bad indexer result, configure Arr Quality Profiles or Custom Formats, manufacture missing IDs, generate NFO, or materialize the STRM tree. Those belong to the indexer/Arr configuration and downstream library-generation stages.

For the current field mapping and known gaps, see [Architecture](ARCHITECTURE.md) and [Roadmap](../ROADMAP.md).


## v1.5.0 worker and slot diagnostics

The installed production executable is v1.5.0. The following event names and slot table describe the active code path. Timer activation is tracked separately in the [Roadmap](../ROADMAP.md).

- `VERIFY_QUEUED`: an unresolved exact hash has been handed to its own worker.
- `VERIFY_SLOT_QUOTA_FULL`: all usable slots owned by this profile are occupied or draining. The producer sends no initial GET/ADD for the waiting candidate and waits only for this profile's capacity.
- `VERIFY_SLOT_WAIT`: the producer is waiting for one of its own workers to release a slot.
- `VERIFY_SLOTS_RECOVERED`: abandoned leases owned by this profile were recovered after acquiring its ProcessLock; no add/verification attempt is charged.
- `VERIFY_WORKER_FINISHED`: the worker result and slot-release outcome.
- `VERIFY_SLOT_LEASE_LOST` / `VERIFY_SLOT_RELEASE_FAILED`: ownership/release invariant violations requiring investigation; do not start other same-profile runs while these remain unexplained.
- `SHUTDOWN_REQUESTED`: SIGTERM/SIGINT was received. Candidate production stops; active workers defer and release their owned slots before the profile lock is released.

The authoritative slot counters are profile-scoped: occupied and available-free rows must be queried with the relevant `instance_id`. Do not add counts across profiles to make a scheduling decision. The sum of configured profile quotas is informational only.

When a profile's quota is decreased, occupied excess rows are marked draining and are not reassigned. After worker completion, the draining row is deleted. On restart, only the profile that owns an abandoned lease may recover it. The other profile slot rows must remain unchanged.

On a confirmed FileStats result, the worker commits `torrent_file_stats`/`imports`/pending-row removal, releases its slot, then sends `action=drop`. A drop failure remains a durable retry; it is not evidence that the worker slot is still occupied.
