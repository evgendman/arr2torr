# Architecture and state model

This document records the installed v1.5.0 state model. The MINI-Ubuntu production executable is v1.5.0, installed 2026-12-12; its Git blob matches PR #11 head `9f2c9c884e3bff54372b5e9c49af5a3902835428`. Automated validation passed (105 tests plus 15 subtests; 100/100 repeated concurrency scenarios) and GitHub Actions run [#208](https://github.com/evgendman/arr2torr/actions/runs/48989890525) passed on Python 3.11/3.12/3.14. A live Radarr-1080 quota sweep 1→2→3→4→2 validated dynamic slot ownership, capacity enforcement and graceful shutdown. The other three profiles were not included in the live sweep. Production configuration is now `max_in_flight = 3` in each of the four profile TOMLs, and all four timers are active. The verified rollback snapshot is `/var/backups/torr-arr-importer/pre-final-v1.5.0-quota3-20261212T225753+0500`; its SQLite backup passed `integrity_check`, and all six checksums passed. The first runs of Radarr-4K, Sonarr-1080 and Sonarr-4K exited successfully; the initial Radarr-1080 run continued processing backlog during the last inspection. The v1.4.3/v1.4.4 deployment records below are historical.

## 1. Source of truth

The importer reads the available history in one configured Radarr or Sonarr instance on each timer run. It does not depend on a webhook, an event cursor or a folder watcher. Arr history remains the discovery source for newly grabbed releases.

The shared SQLite database records two durable facts:

- `imports`: hashes previously confirmed with usable `FileStats`, including hashes deliberately removed by the user after confirmation;
- `pending_adds`: hashes whose existence/readiness is still unresolved, including the number of actual `add` submissions and their retry state;
- `torrent_file_stats` (v1.4.4): exact, validated FileStats snapshots plus checksum and durable `action=drop` retry state.

For each newly verified hash, v1.4.4 writes `torrent_file_stats`, inserts the successful `imports` row and removes its pending row in one SQLite transaction. Only after commit does it request TorrServer `action=drop`. The stored file list is in the original TorrServer FileStats order; that order is consumed by Kodi/Elementum `oindex`. The database table does not store a playback URL or mutable TorrServer metadata.

The importer does not maintain or fetch a full inventory of TorrServer. It asks TorrServer only about specific new or unresolved hashes. If Arr history and SQLite contain no work requiring observation or due cache-drop retries, the run makes no TorrServer API request.

The practical retention boundary remains Arr history itself: a Grab no longer present in the source history cannot be newly rediscovered from that source alone.

## 2. Reading Arr history

The importer calls:

    GET /api/v3/history?page=1&pageSize=1000&sortKey=date&sortDirection=descending
    X-Api-Key: <ARR_API_KEY>
    Accept: application/json

It continues through additional pages while the response's totalRecords indicates that more records remain. history_page_size is limited to 1–1000.

For each record, the importer:

1. keeps only eventType == "grabbed" (case-insensitive);
2. requires a data object;
3. requires data.torrentInfoHash and data.downloadUrl;
4. reads the release title, Arr media ID, history ID, download ID and selected Arr metadata into the in-memory Grab record;
5. normalizes the hash to lowercase and deduplicates history by hash, keeping the newest record.

The importer does not search Prowlarr/JacRed for the release again. The selected release is already represented by the history record.

## 3. Resolve the release URL

In the tested configuration, the Arr field data.downloadUrl often looks like a local Prowlarr download endpoint:

    http://127.0.0.1:9696/<indexer-id>/download?apikey=...&link=...

Before making the request, the importer recognizes the Prowlarr proxy shape `/{indexer-id}/download` with `apikey`, `link` and `file` query parameters and replaces only `file` with Prowlarr's short default value `t`. A full Arr release title in this parameter can make the request target exceed HTTP server limits and cause HTTP 414 before Prowlarr can decrypt and use `link`. The Prowlarr API key, protected `link` and all other query values are preserved. Other direct indexer URLs and magnet links are not rewritten.

The Prowlarr endpoint may return an HTTP redirect to a magnet link. The importer follows up to five HTTP redirect hops. Redirect status codes 301, 302, 303, 307 and 308 are supported. If the URL is already a magnet, it is used directly. If a direct HTTP(S) endpoint does not redirect, it is left for TorrServer to consume. The short `file=t` value may be reflected in Prowlarr's own activity/attachment label; the original Arr release title is still carried separately in the TorrServer `title` field. This does not rename Arr history, trigger a download-client action or create a local torrent file.

The resolved link is not saved into the custom metadata payload or SQLite. For redirect-to-magnet responses, the original Prowlarr API key is not passed onward as the TorrServer `link`.

## 4. Hash-addressed TorrServer access

The importer does not call `POST /torrents {"action":"list"}` in ordinary processing or rebuild mode. Instead it calls:

    POST /torrents
    Content-Type: application/json

    {"action":"get","hash":"<exact-infohash>"}

This request is made only for a new Arr hash or a hash that remains in a non-terminal pending state. Before the first get, the importer atomically claims the hash in the shared SQLite database. A competing Arr instance therefore skips the hash instead of issuing a duplicate get or add.

The v1.4.2/v1.4.3 design, retained by v1.4.4, uses a **sliding verification window capped at five in-flight hashes per importer instance**. Existing eligible pending hashes are considered before new candidates. When a hash is confirmed, terminally failed, or deferred after its bounded observation window, its slot is released and the next eligible hash can enter; the importer does not build an unbounded in-memory queue and wait for it serially. The cap is per instance, so four concurrent instances can have up to 20 in-flight hashes in aggregate. The shared SQLite claim prevents duplicate work on the same hash across instances.

Each in-flight hash is polled by exact-hash `action=get` at the configured interval. Each hash has its own `verification_timeout_sec` deadline (default 120 seconds), measured from entry into active verification. A timeout ends that hash's current observation window and releases its slot; it does not block the rest of the queue.

Relevant outcomes:

- **Usable FileStats:** persist the exact ordered file list and its SHA-256 in `torrent_file_stats`, promote the hash into shared `imports` and remove its pending row in one transaction; after commit, send `action=drop`.
- **Drop accepted:** mark the file-stat row `cache_drop_status = 'dropped'`; TorrServer database membership is retained.
- **Drop fails or the process is interrupted:** leave a durable pending/in-progress marker. Later importer runs retry at most five due or stale drops; failed retries are delayed five minutes.
- **Object exists but FileStats are incomplete:** retain the row and continue polling within the bounded window; do not submit a duplicate add.
- **Verification window expires:** increment the separate `verification_attempt_count` once for the window. Attempts one and two enter `verification_retry_wait` for a later run of the owning instance; the third exhausted window becomes terminal `failed`.
- **HTTP 404 for a new candidate:** prepare media/link data, atomically claim the hash, then submit one `action=add`.
- **HTTP 404 after a previously accepted add:** do not immediately resend. Count at most one missing observation per importer execution; two observations on separate runs are required before the bounded add-retry path.

Network errors, HTTP 5xx, rate limiting and authentication/configuration errors are unknown service observations, not evidence that a torrent is absent or defective. They do not consume add or verification attempts. After three consecutive TorrServer API errors in one run, a per-run circuit breaker stops further API work and defers unresolved hashes; a successful response resets the error streak.

TorrServer MatriX.145 `action=get` can invoke its database-backed reload path when a hash exists in the TorrServer database but is not active in memory. Such a response commonly reports `Torrent in db` without usable FileStats. The same run's subsequent carousel reads observe the reload; the importer does not send a duplicate metadata-activation `add`.

If a process is interrupted, persisted active-window markers for that source are recovered without charging a verification attempt; the item is rechecked in a later run.

## 5. Candidate and pending-state model

Let:

- **A** = unique infohashes with usable Grabbed records in the current Arr history;
- **I** = hashes in the shared SQLite verified-import history;
- **P** = hashes represented in the shared SQLite `pending_adds` table, including retry-wait and terminal rows.

In normal mode, a hash in **I** is excluded without querying TorrServer. A hash in **P** is handled only through its existing state and owning Arr instance; terminal `failed` rows are not silently re-armed. New candidates are:

    New candidates = A − I − P

For each source instance, the importer admits eligible work into the five-slot sliding window. Existing pending rows that are due for observation take priority; once a slot is released, the next eligible pending hash or new candidate is admitted. Separate instance runs may operate concurrently, but the shared SQLite claim prevents the same hash from being processed by two instances at once.

Each hash enters active verification with its own `verification_timeout_sec` deadline (default 120 seconds). Repeated exact-hash `get` observations within that window do not each consume an attempt.

- Usable FileStats promote the hash to `imports` and remove its pending row immediately.
- An incomplete object remains in the active window until it becomes ready or that hash's deadline expires.
- On the first or second expired verification window, increment `verification_attempt_count`, move the row to `verification_retry_wait`, release its slot and defer it to the next run of the owning instance.
- The third expired verification window makes the row terminal `failed`; it is not re-added merely because FileStats did not appear.
- Network/service errors release active slots and defer unresolved work without charging add or verification attempts. The per-run circuit breaker prevents a service-wide failure from generating an unbounded request burst.
- After an accepted add, two HTTP 404 observations on separate importer runs are required before the bounded add-retry path is considered.

Only actual `action=add` submissions increment `attempt_count` (maximum three). Atomic claims and read-only `get` observations do not consume add attempts. The separate `verification_attempt_count` (maximum three) measures expired observation windows, not individual GET requests.

A successful import means a non-empty `FileStats` list for the exact expected hash, with positive unique file IDs and unique safe relative paths. HTTP 200, an echoed hash, database membership or a status string alone is never sufficient.

Rebuild mode ignores **I** for that execution but still uses exact-hash `get` to avoid duplicating a ready object. It does not truncate or recreate SQLite. A rebuild is the explicit operator-controlled exception to the intentional-removal safeguard.

## 6. Shared import history and multiple Arr instances

Every systemd instance uses its own configuration and default lock file, but the configuration examples share:

    /var/lib/torr-arr-importer/state.db

The shared database coordinates Radarr/Sonarr 1080p/4K instances. If two instances see the same new hash, both may discover it in their own Arr histories, but only one can atomically claim the shared pending row and submit \`add\`. Other instances see the shared claim and skip duplicate work.

A hash confirmed in \`imports\` is not queried again in ordinary mode, regardless of which Arr instance first observed it. If a user deliberately removes that torrent from TorrServer, normal timer runs do not resurrect it because the verified hash remains in SQLite. Use \`--rebuild\` only when intentionally repopulating a clean/new TorrServer or otherwise overriding this safeguard.

The v1.3.3 \`imports\` table did not record the verification method. The candidate does not automatically reclassify old success rows or resurrect missing hashes; the 32 historical rows created under that weaker rule are deliberately retained as legacy history and are not a current release follow-up.


## 7. Fetch identity metadata from Arr

History records can have empty or zero provider IDs. For a candidate, the importer uses the media ID from the history record to request a detail object.

Radarr:

    GET /api/v3/movie/{movieId}
    X-Api-Key: <RADARR_API_KEY>

Sonarr:

    GET /api/v3/series/{seriesId}
    X-Api-Key: <SONARR_API_KEY>

Within one run, responses are cached by Arr media ID to avoid repeated detail calls for multiple release hashes from the same movie or series.

## 8. TorrServer add request and stored data

The importer adds a candidate through:

    POST /torrents
    Content-Type: application/json

Conceptual payload:

    {
      "action": "add",
      "link": "magnet:?xt=urn:btih:<infohash>",
      "title": "<Arr sourceTitle>",
      "category": "movie",
      "data": "{\"source\":\"radarr-1080\",\"type\":\"movie\", ...}",
      "save_to_db": true
    }

For a Radarr instance, the category is movie; for Sonarr, tv. The importer validates that the configured Arr type and category agree.

The current TorrServer data payload contains this subset when the value is available:

| Key | Meaning |
|---|---|
| source | Name of the importer instance, e.g. radarr-1080 |
| type | movie or tv |
| target_quality | Configured lane: 1080 or 2160 |
| imdbid, tmdbid, tvdbid | Provider IDs from Arr's movie/series detail response |
| arr_media_id | Arr movie or series record ID |
| arr_history_id | History event ID representing the newest Grabbed record for that hash |
| download_id | Arr download ID, if present |
| indexer | Indexer name from history, if present |
| indexer_id | Indexer ID from history, if present |
| release_group | Release group from history, if present |
| arr_custom_format_score | Custom Format score from history, if present |

The entire history data object is not persisted. In particular, the Prowlarr downloadUrl and nzbInfoUrl are excluded to avoid leaking URL credentials. The history quality, languages and full customFormats arrays are currently read by the code but are not written into the TorrServer data payload; fuller metadata preservation is a roadmap item.

target_quality is descriptive configuration data. It represents which Arr lane chose the release; it does not measure stream dimensions and must not be treated as a substitute for video metadata.

## 9. Duplicate, retry and failure behavior

- One newest Arr history row is retained per hash before candidate selection.
- Only usable FileStats for the exact hash satisfy the success contract.
- New and non-terminal pending hashes are inspected using exact-hash `action=get`; ordinary processing does not retrieve the full TorrServer inventory.
- Each importer instance has a sliding verification window of at most five in-flight hashes. The cap is per instance, while shared SQLite claims prevent duplicate cross-instance work.
- Present-but-incomplete and DB-only objects remain in the active verification window; MatriX.145 `action=get` may initiate a database-backed reload. No separate metadata-activation add is sent.
- An expired FileStats verification window increments `verification_attempt_count` once. The first two expirations defer the row to `verification_retry_wait`; the third makes it terminal `failed`.
- A 404 after an earlier accepted add is observed on two separate importer runs before the existing bounded add-retry policy is entered.
- Only actual add submissions increment `attempt_count` and count against `max_add_attempts`. Hash reservations and read-only get observations do not consume add attempts.
- Network/API errors do not prove a release is defective and do not consume add or verification attempts. A per-run circuit breaker opens after three consecutive TorrServer API errors and defers unresolved work; a successful response resets the streak.
- Release-specific permanent input errors and exhausted add/verification limits can trigger terminal Radarr/Sonarr failed-download handling. Network, authorization and service-wide configuration failures must not trigger release blocklisting.
- Automatic HTTP retries are disabled for the side-effecting TorrServer `action=add`; uncertain results are reconciled by later exact-hash reads.
- API-like URL query credentials are redacted in logs/exceptions.
- Each instance has its own process lock. The shared SQLite pending claim prevents overlapping Arr instances from adding the same hash concurrently.
- Successful new/pending imports are recorded in SQLite only after usable FileStats are observed for the exact hash.
- `--dry-run` prints candidate decisions and media identifiers but does not call TorrServer or alter import/pending state.

## 10. Notification state and failure summaries

The implemented terminal-only behavior sends no messages for pending or retry_wait attempts. Once a failure is terminal—or a permanent preparation error prevents the TorrServer add—the importer creates a grouped critical/failure message with media title, selected release title, a plain-language cause, attempts used or a permanent-error explanation, a recommendation to choose another release, and an optional Arr card link. If Seerr Watchlist is enabled, the same message includes the latest registration result. No separate warnings message or Seerr notification is emitted.

Terminal notification state is extended in place in the existing SQLite DB:
- notification_attempted_at is set only after a successful 2xx response from Apprise.
- notification_attempt_count, notification_next_retry_at and notification_last_error retain delivery retry state when Apprise is unavailable.
- Retry delays increase (1, 5, 15, 30 and then 60 minutes, one-hour cap) and survive process restarts.
- Permanent errors before an add are deduplicated in terminal_events; failed verification attempts are persisted in pending_adds.
- Distinct terminal rows without TMDb IDs remain distinct messages; the notification path does not merge them by a missing identifier.

The optional arr_ui_url is a browser-facing base URL, separate from arr_url (the API base). A link is built from the Arr titleSlug and the instance type (/movie/<slug> for Radarr or /series/<slug> for Sonarr); if either value is unavailable, the alert omits the link.

Apprise delivery is at-least-once. If a request times out after Apprise has already accepted it, retrying may duplicate the message; strict exactly-once delivery cannot be inferred from a timed-out HTTP request. Delivery failures are logged locally and do not change import/retry state or trigger recursive alerts. The legacy notification_tag_warning setting is still parsed for compatibility, but current user-facing alerts use only notification_tag_critical.

## 11. Component boundaries

    Seerr -> Radarr/Sonarr -> Prowlarr / indexer
                     |
                     | Grabbed history + downloadUrl
                     v
              torr-arr-importer
                     |
                     | TorrServer API: add + category + data
                     v
                  TorrServer
                     |
                     | FileStats / play URLs / ffprobe metadata
                     v
                 torr2strm
                     |
                     v
             STRM/NFO media trees

The importer is responsible for moving a selected release and its identity data. A downstream STRM/NFO builder is responsible for turning TorrServer's inventory into media-library paths and files.

## 12. v1.5.0: per-profile workers and slot ownership

This section describes the installed v1.5.0 scheduler runtime.

Each TOML profile provides its own `max_in_flight` quota. The shared `verification_slots` table is partitioned by owner and keyed by `(instance_id, slot_no)`. The quota of one profile does not influence another profile's slots. There is no global concurrency cap; the total configured capacity is a derived sum only.

A profile reconciles only its own rows. Increasing a quota adds free rows; decreasing it deletes excess free rows and marks excess occupied rows `retire_when_free`. Draining rows are not assignable, and are deleted when their current worker releases them. If a later quota increase includes a draining row again, that row becomes active for that profile.

The producer reserves one owned free slot before the initial exact-hash GET or possible ADD. If none is free, that candidate receives no GET/ADD until one of the same profile's workers releases a slot. Idle rows belonging to other profiles are never borrowed. A global active-hash uniqueness constraint prevents duplicate verification without transferring ownership.

Every unresolved hash has its own worker, SQLite connection and TorrServer HTTP client. Worker polling is independent of later candidate discovery, Arr metadata fetches, URL resolution and ADD preparation. Workers issue sequential exact-hash GET requests, so one worker cannot overlap its own hash polls.

After a worker confirms valid FileStats, it atomically commits the FileStats row, successful import and pending-row deletion. It releases its owned verification slot immediately after commit and then issues `action=drop`. A slow/failed drop therefore does not consume verification capacity; its durable retry state remains in `torrent_file_stats`.

Each profile holds its ProcessLock for the full run. On startup, after acquiring that lock, it recovers only its own abandoned occupied rows, clears the related `verification_started_at` without charging attempts, and leaves all other profiles untouched. Graceful SIGTERM/SIGINT stops new candidates, signals workers to defer safely and joins them before releasing the profile lock.
