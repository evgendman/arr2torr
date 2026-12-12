# arr2torr

**Move selected Radarr and Sonarr releases to TorrServer for streaming — without waiting for a full download.**

arr2torr is the project and documentation home for **torr-arr-importer**, a polling service that transfers releases selected with **Grab** in Radarr or Sonarr directly to the TorrServer API. It is intended for a media workflow where the user wants to start streaming from TorrServer, then expose those streams to a media library through STRM files or another integration.

**Production baseline (2026-12-12): torr-arr-importer v1.4.4 is installed on MINI-Ubuntu** at `/opt/torr-arr-importer/importer.py`; SHA-256 `b4261c0e0af0e0e564bf6af3704758c174901998f63ebbf8df8c9b08e983c3f3`. The pre-upgrade executable and SQLite backup were verified under `/var/backups/torr-arr-importer/pre-v1.4.4-20261212T153714+0500`. The isolated Radarr-1080 run persisted three FileStats snapshots and completed three cache drops; the post-run database check returned `integrity_check=ok` (imports=4472, pending_adds=1381, terminal_events=2, FileStats rows=3, dropped=3). All four importer timers remain stopped intentionally while the v1.5.0 scheduler redesign is prepared. v1.5.0 is a development candidate and has not been installed on production.

## Why this exists

Radarr and Sonarr are commonly configured for conventional downloading: a release is sent to a download client, the media is downloaded, and only then can it be imported into a library. That is a good model for a permanent local collection, but it is not always the desired experience.

TorrServer offers another route: it can open a torrent and stream the selected video without requiring the whole file to finish downloading first. The stream can be used directly, or surfaced in clients through a filesystem/web representation or STRM links.

The missing link is transferring the *chosen* release from an Arr application to TorrServer. torr-arr-importer fills that gap by reading the Arr history API and calling TorrServer's own API. It does not implement a second indexer, search for releases again, or download media files itself.

## The user experience

A typical workflow looks like this:

    User requests a film or series in Seerr
                   |
                   v
           Radarr or Sonarr
                   |
          user chooses a release
             and presses Grab
                   |
                   v
           Arr history records
             a Grabbed event
                   |
                   v
      torr-arr-importer timer runs
                   |
                   +---- reads Arr history
                   +---- resolves the original download URL
                   +---- adds the hash to TorrServer with metadata
                   |
                   v
               TorrServer
                   |
          +--------+---------+
          |                  |
     direct stream URL   STRM/media-library
                             |
                             v
                       Jellyfin/Kodi/etc.

With the usual five-minute timer, a successfully grabbed release is normally transferred on the next polling cycle. Playback still depends on TorrServer being reachable and on torrent metadata, peers and network conditions; this is not a guarantee that every torrent will start instantly.

## What the importer does

- Reads Radarr/Sonarr **history**, not their search results.
- Processes records whose event type is **Grabbed**.
- Identifies each torrent by its BitTorrent infohash (the history field data.torrentInfoHash).
- Handles the paginated /api/v3/history response and scans available history on each run, so it does not rely on a fragile “last processed timestamp”.
- Deduplicates repeated history records for the same infohash, keeping the newest record.
- Checks only relevant hashes through exact-hash TorrServer `action=get`; ordinary and rebuild processing do not fetch the full TorrServer inventory.
- Resolves the Arr history data.downloadUrl. In the tested Prowlarr setup, this URL redirects to the original magnet link.
- Adds the torrent through TorrServer's /torrents API, including the Arr title, media category and a safe subset of Arr metadata in data.
- Uses one shared SQLite database across all importer instances for verified imports and restart-safe pending attempts.
- Requires usable `FileStats` for the exact hash before recording a successful import; an HTTP acknowledgement or status string alone is not success.
- In v1.4.4, persists the validated file inventory in a dedicated `torrent_file_stats` table in the shared SQLite database before issuing TorrServer `action=drop`; the TorrServer database record is retained.
- Keeps drop attempts in a durable retry queue. A failed or interrupted drop is retried in a later importer run; only five due drops are retried per invocation.
- Atomically claims new hashes in shared SQLite and checks only relevant exact hashes with TorrServer `action=get`; ordinary and rebuild processing do not call `action=list`.
- The installed v1.4.4 uses a five-slot in-run verification window per profile. The unreleased v1.5.0 candidate replaces that scheduler with independent per-hash FileStats workers and a separate TOML `max_in_flight` quota for each profile. There is no global cap or cross-profile slot borrowing in v1.5.0.
- Gives each hash its own `verification_timeout_sec` deadline (default 120 seconds). The first two expired windows enter `verification_retry_wait`; the third becomes terminal `failed`. Read-only GET polls do not consume add attempts.
- Defers service/network failures without charging torrent-failure counters and opens a per-run circuit breaker after three consecutive TorrServer API errors.
- Recognizes long Prowlarr `/{indexer_id}/download` proxy URLs and shortens only the non-essential `file` query value to `t`, preserving the protected link and other parameters.
- Disables automatic HTTP retries for the side-effecting `action=add`; bounded retries are governed by the persistent SQLite state machine.
- Supports non-mutating --dry-run, deliberate --rebuild, and explicit --retry-failed for exhausted unverified attempts.
- For Radarr and Sonarr, sends eligible terminal release-specific failures to the respective native failed-download/blocklist path after add-attempt exhaustion, verification-attempt exhaustion or a permanent release-specific rejection; independently configurable per instance.
- Uses separate per-instance configuration and lock files, while sharing the import-history database.
- Redacts API-key-like URL parameters from logs and exceptions.

## Asynchronous add verification, FileStats persistence and cache release (v1.4.4)

TorrServer may acknowledge an add request before metadata acquisition completes. The immediate response is inspected, but only a validated, non-empty `FileStats` structure for the exact expected infohash can confirm success. An HTTP 200 response, an echoed hash, or a status such as `Torrent added`, `Torrent working` or `Torrent in db` is not sufficient.

The importer checks eligible existing pending hashes and new Arr candidates through exact-hash `action=get`. It submits `action=add` only when the hash is absent and the retry policy allows it. Existing due pending work is prioritized. Each importer instance runs a sliding window capped at five active hashes; when one hash succeeds, reaches terminal failure or is deferred, its slot is released for the next candidate.

Each active hash has its own `verification_timeout_sec` deadline (default 120 seconds). One expired observation window increments `verification_attempt_count` once. The first two expired windows persist `verification_retry_wait` for the next run of the owning instance; the third produces terminal `failed`. This counter is separate from `attempt_count`, which increments only for an actual TorrServer `action=add` submission (maximum three). Repeated GET polls do not consume either add attempts or multiple verification attempts.

A present-but-incomplete object is never blindly re-added. In TorrServer MatriX.145, `action=get` can trigger asynchronous recovery of a database-only object; subsequent reads can observe the transition. After a previously accepted add, two HTTP 404 observations on separate importer runs are required before the bounded add-retry path is considered. A 404 in the same run as the add is not counted toward that threshold.

Network, authorization, configuration and service-wide errors are not evidence that a selected release is defective. They do not consume add or verification attempts; after three consecutive TorrServer API errors in one run, the circuit breaker defers remaining work until a later run. A process interruption also does not charge a verification attempt for an unfinished window.

Only usable, non-empty `FileStats` for the exact hash can create a successful-import record. Entries must have positive unique file IDs and unique safe relative paths. In v1.4.4 the normalized file list (ID, path, length; original array order preserved) and SHA-256 are committed to `torrent_file_stats` in the same SQLite transaction that promotes the hash to `imports`. Only after that commit does arr2torr send an unconditional TorrServer `action=drop`. Drop status and retry metadata are stored with the FileStats row; a failed/ambiguous request or interrupted process is retried later, in batches of at most five. `action=drop` closes the active runtime object but does not delete the saved TorrServer DB record; it can interrupt a playback session already using that object.

Existing `imports` rows are not backfilled and are not bulk-reactivated during migration. The new table is populated only when this version actually observes and validates FileStats. Confirmed hashes are not queried again during ordinary runs, preserving the safeguard against resurrecting torrents deliberately removed by the user. `--rebuild` remains the explicit operator-controlled exception.

## v1.5.0 development candidate: independent workers and per-profile quotas

The v1.5.0 candidate starts from the deployed v1.4.4 code and changes only the verification scheduler/slot ownership model:

- Each profile keeps its own TOML `max_in_flight` value. The shared SQLite `verification_slots` table uses composite key `(instance_id, slot_no)`; rows belong to one profile only.
- There is no shared global pool, fixed global cap or cross-profile borrowing. The aggregate capacity is only the calculated sum of the four configured profile quotas.
- A profile reserves one of its own slots before the first exact-hash GET or an ADD that can lead to unresolved verification. With no own free slot, the candidate receives no initial GET/ADD.
- Candidate preparation runs independently from per-hash FileStats workers. Every worker owns its SQLite connection and TorrServer client.
- Per-profile quota increases create that profile's rows; decreases delete excess free rows and drain excess occupied rows. Only the owning profile recovers abandoned leases.
- After valid FileStats are committed with the import state, the worker releases its verification slot and then sends `action=drop`. Durable drop retries are independent from verification capacity.

**This is an unreleased development candidate, not the current production behavior.** The installed version remains v1.4.4, and all four production timers remain stopped while v1.5.0 is reviewed and tested.

## Final-failure Apprise notifications (introduced in v1.3.2; retained in v1.4.3)

Notifications are opt-in and use the shared Apprise API; arr2torr never stores Telegram tokens, chat IDs or topic IDs. **There are no Telegram messages while an item is still waiting for an automatic add/verification retry.** The importer waits until the failure is terminal (all configured add attempts are exhausted, or a permanent error makes retry impossible).

The final message goes to the critical tag and brings the entire action-oriented summary together: movie/series title, selected release, plain-language reason, attempts used, recommendation to choose another release in Radarr/Sonarr, and a direct Arr card link when available. When Seerr Watchlist integration is enabled, the same message reports whether the media was added, was already listed, or could not be registered. There is no second warning or Watchlist message for the same failure.

Terminal notification state is stored in the existing SQLite database and is migrated in place. An unsuccessful Apprise request leaves the message pending and schedules another attempt with increasing delays (1, 5, 15, 30 and then 60 minutes, capped at one hour). A successful 2xx response marks the notification delivered. This is at-least-once delivery: if Apprise accepts a request but its response is lost, a retry can result in a duplicate. Delivery failures never change the TorrServer import result. Notifications remain disabled in example configs by default. See [Installation and configuration](docs/INSTALLATION.md) and [Operations](docs/OPERATIONS.md).

## Automatic Radarr/Sonarr blocklisting after terminal transfer failure (v1.3.5)

Every Radarr example TOML explicitly sets `radarr_blocklist_enabled = true`, and every Sonarr example TOML explicitly sets `sonarr_blocklist_enabled = true`. Keep the matching flag explicit in each active config so the policy is visible without inspecting importer code. Both flags default to `true` for backward compatibility with existing configs; set a flag to `false` only to deliberately disable blocklisting for that instance.

Once a release reaches terminal TorrServer add/verification failure after all configured attempts, arr2torr calls the corresponding Arr application's native `POST /api/v3/history/failed/{historyId}` endpoint for that exact Grab history record. Radarr and Sonarr then use their own failed-download and blocklist pipeline; replacement searching depends on each application's settings.

- Intermediate failures waiting for retry are not blocklisted.
- Errors before the TorrServer add (such as an expired Grab download URL) are not treated as dead TorrServer releases.
- Radarr and Sonarr have independent flags and independent persisted state. Sonarr's flag is `sonarr_blocklist_enabled`; Radarr's is `radarr_blocklist_enabled`.
- State is saved in separate Radarr/Sonarr SQLite columns and migrated in place. Existing terminal failures are marked as pre-upgrade during the corresponding migration and are not sent to the Arr application retroactively.
- Outcomes are appended to the existing grouped terminal Apprise message and recorded in logs (`RADARR_BLOCKLIST_*` or `SONARR_BLOCKLIST_*`). There is no separate blocklist-only notification.
- If a failed-history request has an ambiguous HTTP/network result, the importer does not repeat the non-idempotent POST blindly. It checks the matching Arr blocklist on later runs and compares the release source title. Neither public blocklist resource exposes enough information to prove an exact infohash match in this recovery path.
- **Radarr:** seven terminally failed release choices reached `RADARR_BLOCKLIST_BLOCKED`; three grouped critical Apprise notifications were acknowledged with HTTP 200, and five replacement releases were verified.
- **Sonarr:** five terminally failed series-release choices reached `SONARR_BLOCKLIST_BLOCKED`; replacement releases for Outer Banks S01, Outer Banks S03 and Dark S03 then reached `ADDED verification=usable-file-stats`. No alternative addition for Love, Death & Robots S02/S03 was observed in the reviewed log window. This does not negate the confirmed blocklist actions: replacement search and available results depend on Sonarr's own configuration and the releases available to it.


## Seerr Watchlist for terminal transfer failures (v1.3.0)

The optional Seerr integration registers a movie or whole series in the administrator's personal Seerr Watchlist after a TorrServer transfer reaches terminal failure. It is an attention marker for manual review, **not** a Seerr media request: it does not ask Seerr to search/download the title and does not deliberately change Radarr/Sonarr monitoring or trigger their search commands.

- Controlled by `seerr_watchlist_enabled`, which defaults to `false`.
- Requires `seerr_url` and `seerr_api_key`. API-key requests use Seerr's administrator account (user ID 1) unless an explicit user override is sent; this integration does not send one.
- Reads terminal `failed` rows from `pending_adds` and permanent `terminal_events` for the current Arr instance. `pending` and `retry_wait` are ignored.
- Uses only the TMDb ID already stored in arr2torr. Missing IDs are recorded and reported; there is no separate metadata lookup.
- The Seerr registration result is included in the same final critical transfer-failure message; there is no separate warnings or Seerr notification. A successful or verified-existing Watchlist entry is described naturally, while registration errors are reported honestly and are retried by the integration where applicable.
- Watchlist processing state is stored in additional SQLite columns and is migrated in place. The import history and original TorrServer failure state remain intact.
- The Seerr Watchlist is used as an administrator reminder list for failed transfers; it does not create a Seerr media request.

The setting is off in all example configs until a real key is supplied and the operator enables it. Configure only the two active 1080p profiles unless the 4K instances are intentionally brought into use.

## What it deliberately does not do

arr2torr does **not**:

- download or seed the media itself;
- run a BitTorrent client or replace TorrServer;
- watch the Blackhole directory for .torrent or .magnet files;
- receive or require Arr webhooks;
- search Prowlarr/JacRed again after a Grab event;
- create STRM or NFO files itself;
- treat target_quality as a measurement of actual video resolution;
- automatically restore a torrent that the user deliberately removed from TorrServer during normal operation.

Those boundaries are intentional. The importer handles **selection-to-TorrServer transfer**. Media-file layout and STRM/NFO generation belong in the downstream library layer.

## Multiple Arr instances

A single Python program can serve as many Radarr/Sonarr instances as needed. A common setup has four independent Arr instances: 1080p and 4K versions of Radarr, plus 1080p and 4K versions of Sonarr.

Each instance has its own TOML configuration, systemd service/timer instance, log and process lock. All instances share the same state database:

    /var/lib/torr-arr-importer/state.db

That shared history makes the instances cooperate instead of duplicating work. If the same infohash appears in different Arr histories, instances coordinate through atomic SQLite claims and verified-import history. The importer checks only exact hashes that are new or unresolved; it does not fetch or compare a full TorrServer inventory.

The configured target_quality is stored as descriptive metadata from the source instance. It helps preserve which Arr lane selected the release, but it is **not** proof of the actual video resolution. A downstream STRM builder should inspect real stream metadata if the physical quality bucket must be accurate.

## How candidates are selected

The v1.4.4 importer does not read a full TorrServer inventory to construct candidates. It uses Arr history and the shared SQLite state.

For one configured Arr instance, define:

- **A** — distinct usable hashes in that source's Grabbed history;
- **I** — hashes in the shared successful-import history, confirmed by usable FileStats;
- **P** — hashes already represented in `pending_adds`, including unresolved, retry-waiting and terminal rows;
- **P_due** — non-terminal pending hashes owned by this instance whose observation or retry is eligible now, after their deadlines/backoff.

New candidates are:

    New candidates = A − I − P

Eligible work for the current run is the union of due pending work and new candidates:

    Eligible work = P_due ∪ New candidates

A hash in **I** is excluded without querying TorrServer, preserving the deliberate-removal safeguard. A terminal `failed` row in **P** is historical state, not active queue work; it is not silently re-armed. A hash claimed by another instance is not claimed or added again. When a pending verification window expires, the hash is deferred for a later run of its owning instance.

On the installed v1.4.4 runtime, only the hashes admitted into the current instance's five-slot sliding window are queried through exact-hash TorrServer `action=get`. In the unreleased v1.5.0 candidate, the same eligibility rules are processed by independent per-hash workers, each admitted under its profile's own `max_in_flight` quota. `action=add` is sent only when the exact hash is absent and the persisted retry policy permits another submission. No complete TorrServer list is fetched.

For an intentional historical resynchronization, `--rebuild` ignores **I** for that execution but still uses exact-hash checks and shared pending claims. It does not erase SQLite state or remove the deliberate-removal memory for other hashes.

See [Architecture and state model](docs/ARCHITECTURE.md) and [Operations](docs/OPERATIONS.md) for the full state machine.

## Blackhole: why it is configured, but not the transport

Radarr/Sonarr still need a configured download client before a release can complete the normal Grab workflow. In this setup, a Torrent Blackhole client acts as that placeholder so Arr records the Grab event and its download metadata.

The importer does **not** read the files that Blackhole writes. The transport is API-to-API:

1. Arr records the event in history.
2. The importer reads data.downloadUrl from the history entry.
3. The URL is resolved to a magnet where the source returns a redirect.
4. The importer sends TorrServer the magnet plus title, category and metadata.

The Prowlarr URL can contain its API key. The importer resolves the redirect and passes the resulting magnet to TorrServer; it does not persist the credential-bearing downloadUrl into TorrServer's data.

## API overview

| Role | Endpoint | Purpose |
|---|---|---|
| Radarr history | GET /api/v3/history?page=1&pageSize=1000&sortKey=date&sortDirection=descending | Find Grabbed movie releases |
| Sonarr history | GET /api/v3/history?page=1&pageSize=1000&sortKey=date&sortDirection=descending | Find Grabbed series releases |
| Radarr media details | GET /api/v3/movie/{movieId} | Resolve IMDb/TMDb identity and related metadata |
| Sonarr series details | GET /api/v3/series/{seriesId} | Resolve IMDb/TMDb/TVDb identity and related metadata |
| TorrServer get | POST /torrents with {"action":"get","hash":"..."} | Inspect one new or unresolved infohash; no full library snapshot |
| TorrServer add | POST /torrents with {"action":"add",...} | Add a torrent and preserve metadata |

The Arr API key is sent in the X-Api-Key header. The exact download URL is used only to obtain the magnet/direct torrent link; it is not stored in TorrServer data.

The current stored data subset includes source instance name, media type, target-quality lane, IMDb/TMDb/TVDb IDs where known, Arr media and history IDs, download ID, indexer details, release group and custom-format score. Some other fields present in Arr history, such as the full language and Custom Formats arrays, are not yet written into TorrServer data; see the roadmap.

## Installation and operations

- [Installation and configuration](docs/INSTALLATION.md)
- [Architecture and metadata mapping](docs/ARCHITECTURE.md)
- [Torrent lifecycle and state transitions](docs/TORRENT-LIFECYCLE.md)
- [Operations, rebuilds and troubleshooting](docs/OPERATIONS.md)
- [Roadmap and validation status](ROADMAP.md)
- [Version history](CHANGELOG.md)

## Current runtime and publication status

**Installed runtime (2026-12-12): torr-arr-importer v1.4.4** is installed on MINI-Ubuntu at `/opt/torr-arr-importer/importer.py`; SHA-256 `b4261c0e0af0e0e564bf6af3704758c174901998f63ebbf8df8c9b08e983c3f3`. The pre-upgrade executable and SQLite backup were verified under `/var/backups/torr-arr-importer/pre-v1.4.4-20261212T153714+0500`.

**v1.4.4 isolated production validation (2026-12-12):** the Radarr-1080 run confirmed three hashes, persisted three FileStats snapshots and completed three TorrServer cache drops. The post-run SQLite check returned `integrity_check=ok` (imports=4472, pending_adds=1381, terminal_events=2, FileStats rows=3, drop status dropped=3). All four systemd timers remain stopped intentionally while the v1.5.0 scheduler redesign is prepared.

**Latest published stable release:** v1.4.3. Its tag-specific GitHub Actions [run #198](https://github.com/evgendman/arr2torr/actions/runs/48575060570) passed on Python 3.11, 3.12 and 3.14 (77 tests, compile and exact tag/version check). The annotated [`v1.4.3` tag](https://github.com/evgendman/arr2torr/releases/tag/v1.4.3) points to release commit `759ca9cb18ca35a2a25da2719fb7484f7128457a`; PR #8 was merged into `main` on 2026-12-10. v1.4.4 is installed and isolated-live-validated, but has not been separately tagged or published as a GitHub Release.

**v1.5.0 development candidate:** the clean local branch `feature/v1.5.0-approved-per-profile-slots` starts directly from v1.4.4 commit `67c5655980411ae9acc9f341ee99026f35525321`. It implements the approved per-profile slot architecture and passes 105 unit tests plus 15 subtests on Python 3.14.4; ten concurrency/capacity/shutdown/drop/worker-finalization scenarios passed ten rounds (100/100). GitHub Actions run [#207](https://github.com/evgendman/arr2torr/actions/runs/48985028637) passed on Python 3.11/3.12/3.14 (compile, tests and version check); the final source review and deployment gates remain pending. v1.5.0 has not been installed on production, tagged or released.

**Historical v1.4.3 production checkpoint (2026-12-10):** Radarr-1080 completed with `submitted=1 added=344 failed=0`; Radarr-4K, Sonarr-1080 and Sonarr-4K each completed with `submitted=0 added=0 failed=0`. The then-current shared SQLite check returned `integrity_check=ok`, imports=3746, pending_adds=1148 (all terminal `failed` rows), terminal_events=2 and no active `pending` rows. All four timers were enabled and had future scheduled executions at that historical checkpoint; they were stopped intentionally after the v1.4.4 isolated validation on 2026-12-12.

**Closed v1.4.3 follow-ups (2026-12-10; not release gates):** optional CPU/request-count benchmarks and a v1.3.5 executable A/B comparison were not performed, and no performance improvement is claimed; the 32 v1.3.3-era rows remain intentionally preserved as legacy history rather than being mass-reclassified; downstream processing was separately exercised end-to-end on 2026-10-21.
