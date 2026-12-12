# Torrent lifecycle and state transitions

**Production baseline:** torr-arr-importer v1.4.4 is installed and isolated-live-tested on MINI-Ubuntu (2026-12-12).
**Scheduler candidate:** v1.5.0 introduces independent per-hash verification workers and one shared five-row SQLite slot pool; not yet deployed.
**TorrServer behavior examined:** MatriX.145.

This document describes the deployed v1.4.4 lifecycle and the v1.5.0 scheduler candidate. Exact deployment state and acceptance gates are recorded in [ROADMAP.md](../ROADMAP.md).

## 1. What counts as success

A transfer is successful for arr2torr only when TorrServer exposes a usable, non-empty `FileStats` structure for the exact expected infohash and the importer validates its entries (positive unique file IDs, unique paths and safe relative paths).

These are intermediate observations, not success:

- an HTTP 200 response from `action=add`;
- an echoed infohash;
- `Torrent added`, `Torrent getting info`, `Torrent working` or `Torrent in db` without usable `FileStats`;
- presence in TorrServer's persistent database alone.

In v1.4.4, after validation arr2torr persists the normalized FileStats and SHA-256 in `torrent_file_stats`, moves the hash from `pending_adds` into shared `imports`, and commits all three operations in one transaction. Only after commit does it issue `action=drop`. Normal runs then skip the hash, preserving the deliberate-removal safeguard. `--rebuild` is the explicit operator-controlled exception.

This is the arr2torr-to-TorrServer hand-off contract. It does not prove that downstream STRM/NFO generation or Jellyfin playback succeeds.

## 2. TorrServer lifecycle relevant to the importer

For `action=add`, TorrServer MatriX.145 parses the magnet/URL/reference and creates an active torrent object. It normally acknowledges the request before asynchronous metadata acquisition completes. When metadata is obtained, it can persist the torrent if `save_to_db=true`.

A saved database record and the active in-memory object are separate:

- an idle active object may close after TorrServer's configured disconnect timeout;
- closing the active object does not itself delete its saved database record;
- a later exact-hash `action=get` can return `Torrent in db` while initiating database-backed reactivation;
- subsequent exact-hash reads may observe the active object with usable FileStats.

Therefore, the importer must not treat a database-only object as missing or send a duplicate add merely because FileStats are not immediately ready.

## 3. Shared SQLite states

All four Arr profiles share one SQLite database.

| Store / status | Meaning |
|---|---|
| `imports` | Exact infohash passed the usable-FileStats success contract. |
| `torrent_file_stats` | The ordered file ID/path/length list, schema version, SHA-256, capture timestamp and durable drop lifecycle for a hash verified by v1.4.4 or later. |
| verification_slots | v1.5.0 global semaphore with exactly five rows; each row is owned by one profile and at most one active hash/worker. |
| `torrent_file_stats.cache_drop_status = pending` | FileStats are committed; the immediate drop failed or is due for retry. |
| `torrent_file_stats.cache_drop_status = in_progress` | One importer has claimed the drop request; claims older than 15 minutes are recoverable after interruption. |
| `torrent_file_stats.cache_drop_status = dropped` | TorrServer acknowledged the drop request; its database record remains. |
| `pending_adds.status = pending` | Active unresolved add/verification work. |
| `pending_adds.status = verification_retry_wait` | A present-but-incomplete hash exhausted one or two verification windows and is deferred to the next run of its owning instance. |
| `pending_adds.status = retry_wait` | A hash accepted previously was observed missing on two separate runs and is waiting for the bounded add-retry policy. |
| `pending_adds.status = failed` | Terminal release failure retained for blocklist/notification handling and operator review. |
| `terminal_events` | Permanent preparation failure before a TorrServer add could be attempted (for example, an unusable or expired Arr download URL). |

`last_status` is diagnostic text, not the primary lifecycle state. A row in `pending_adds` is not automatically active work: `failed` rows are terminal history and are not processed as ordinary pending candidates. Inspect counts grouped by `source, status` rather than treating `COUNT(*)` from `pending_adds` as queue depth.

## 4. Normal importer flow

1. Read the configured Arr history and keep the newest Grabbed record per infohash.
2. Read shared SQLite state. Confirmed imports and terminal failures are not blindly re-armed.
3. Process due pending rows owned by this Arr instance before admitting new candidates.
4. Check only relevant exact hashes with TorrServer `action=get`; ordinary and rebuild processing do not call the full-inventory `action=list`.
5. If a candidate is absent and the retry policy permits it, prepare the release metadata and send one `action=add`.
6. Inspect the immediate response. If valid FileStats are already present, confirm the import. Otherwise hand the hash to a dedicated verification worker in v1.5.0; the worker polls independently of subsequent candidate preparation.
7. Promote a hash to `imports` only after the exact-hash FileStats success contract is satisfied.
8. Persist FileStats, `imports` and pending-row removal atomically. After commit, issue `action=drop`; failed/interrupted drops are recorded for later retry.

### 4.1 Prowlarr download URL normalization

For recognized Prowlarr proxy URLs shaped like `/{numeric_indexer_id}/download` (including an optional reverse-proxy prefix) and carrying `apikey`, `link` and `file` query parameters, v1.4.3 replaces only the non-essential `file` value with `t` before the resolution GET or direct TorrServer add path.

The API key, protected `link`, all other query parameters and the infohash are preserved. Magnets, direct indexer URLs and other non-Prowlarr URLs are left unchanged. The original Arr release title remains the separate TorrServer `title`. This change addresses the production HTTP 414 case without renaming the selected Arr release.

### 4.2 Independent workers and shared global slots (v1.5.0 candidate)

All Arr instances share exactly five rows in the SQLite verification_slots table. The slot_no primary key is global, not scoped to an instance. A row records its owner, active hash, claim token, run ID and lease/heartbeat. The hard limit is five active verification hashes total across Radarr-1080, Radarr-4K, Sonarr-1080 and Sonarr-4K; there is no per-profile setting, no master profile and no borrowing.

The producer reserves a free slot from the five-slot global pool before the initial exact-hash GET that may lead to a new ADD and unresolved verification. If FileStats are not ready, that hash is assigned to one worker thread, with its own DB connection, client and claim token. The worker polls only that exact hash, at the configured interval, while the producer continues candidate preparation and later ADDs. This removes the old synchronous scheduler gap in which a later slow candidate could prevent an already-active hash from being checked.

When a hash is confirmed, becomes terminal, expires or is deferred, its worker releases the exact global slot lease. FileStats/import commit and action=drop remain ordered; the durable drop retry queue is not part of slot ownership. The per-profile process lock makes an occupied row from an earlier process an abandoned lease on the next run; the profile recovers it without consuming a verification attempt. It never recovers a lease owned by another profile.

### 4.3 Independent add and verification counters

| Counter | What it counts | Limit |
|---|---|---:|
| `attempt_count` | Actual TorrServer `action=add` submissions | 3 |
| `verification_attempt_count` | Expired bounded verification windows for a present-but-incomplete hash | 3 |

One verification attempt is one observation window for one hash, not one HTTP request. Repeated exact-hash GET polls within the same window do not consume additional attempts.

Each hash has its own `verification_timeout_sec` deadline (source default 120 seconds), measured from entry into active verification.

### 4.4 Present but incomplete FileStats

If a hash is present in TorrServer but still has no usable FileStats when its window expires:

1. Increment `verification_attempt_count` once.
2. Release the active slot.
3. On expiration one or two, persist `verification_retry_wait` and recheck on the next scheduled run of the owning Arr instance.
4. On expiration three, set the row to terminal `failed`.

Do not send another `action=add` merely because a verification window expired. A later exact-hash `action=get` is the continuation because TorrServer may retain a database record and reactivate it.

### 4.5 Accepted add later returns HTTP 404

This is different from a present-but-incomplete verification timeout:

- ignore a 404 returned in the same importer execution as the add;
- count at most one missing observation per importer execution;
- require two missing-hash observations on separate importer runs before considering a retry add;
- count only the subsequent actual `action=add` as another add attempt;
- after three actual add submissions, a confirmed missing hash becomes terminal `failed`.

If a `verification_retry_wait` item is later found absent, it enters this missing-hash/add-retry branch rather than remaining in verification retry indefinitely.

### 4.6 Network, service errors and process interruption

A connection failure, timeout, HTTP 5xx, rate limit or authentication/configuration error is not proof that an individual release is defective.

- These observations do not increment `attempt_count` or `verification_attempt_count`.
- Active slots are released and unresolved work is deferred.
- After three consecutive TorrServer API errors in one importer run, the per-run circuit breaker stops further TorrServer requests and defers remaining work. A successful response resets the consecutive-error count.
- An interrupted verification window is recovered on the next run without charging an attempt.

Service-wide errors must not cause Radarr/Sonarr release blocklisting.

### 4.7 Terminal handling and notifications

Eligible terminal release-specific failures can reach the configured native Radarr/Sonarr failed-download and blocklist path. Terminal causes include exhaustion of the three actual add submissions, exhaustion of the three FileStats verification windows, or a release-specific permanent synchronous rejection. Service/configuration errors are excluded.

The grouped Apprise critical notification is terminal-only. Pending and retry-wait states are silent. Delivery state is persisted in SQLite; an item is marked delivered only after an Apprise HTTP 2xx response. Failed delivery is retried using persisted backoff. Seerr Watchlist status, when enabled, is included in the same terminal message rather than sent as a separate warning.

## 5. FileStats persistence and runtime-cache release (v1.4.4)

The `torrent_file_stats` row is keyed by canonical lowercase infohash and contains:
- `schema_version`: the serialized file-list contract version;
- `files_json`: array of `id`, `path`, and `length` objects, preserving TorrServer's original array order;
- `files_sha256`: checksum of the exact compact JSON representation;
- `captured_at`: time when the validated FileStats were committed;
- `cache_drop_status`, attempt count, claim/attempt/retry timestamps, last error and completion timestamp.

The SQLite transaction that writes FileStats also creates the successful `imports` record and removes `pending_adds`. A validation or transaction failure prevents the drop request. Once the commit succeeds, arr2torr makes an unconditional `action=drop` request. The TorrServer database membership record is retained; the active runtime object is closed.

A failed/ambiguous request returns to `pending` with a five-minute delay. A later importer invocation retries no more than five due/stale drops. An `in_progress` lease older than 15 minutes is assumed interrupted and may be claimed again. Drop requests are not sent concurrently by two importer profiles for the same row.

The policy deliberately accepts that `drop` can interrupt an active reader. A subsequent request may reactivate the saved torrent, but the upstream API does not promise transparent continuation of an existing playback connection.

The migration creates the table in place and never backfills old `imports` rows. It does not enumerate TorrServer or activate any old torrent. Manual additions and hashes with no stored FileStats continue to use their normal TorrServer path.

## 6. State transition summary

| Event / observation | arr2torr state | Counter effect | Queue effect |
|---|---|---|---|
| Exact hash has usable FileStats | `imports` | None | Remove hash immediately |
| New hash is claimed/checked | `pending` | None until an actual add | Occupies one of five slots while unresolved |
| TorrServer accepts add without FileStats | `pending` | `attempt_count` +1 | Remains in verification window |
| Present object / `Torrent in db`, FileStats absent | `pending` | No add-count change | Occupies one slot |
| Verification window expires (attempt 1 or 2) | `verification_retry_wait` | `verification_attempt_count` +1 | Release; revisit next run |
| Third verification window expires | `failed` | `verification_attempt_count` reaches 3 | Release; terminal handling |
| Accepted add later missing; first 404 in a run | `pending` | Record one missing observation | Defer; do not immediately re-add |
| Missing on two separate runs; add attempts remain | `retry_wait` | No increment until next actual add | Retry on a later owning-instance run |
| Missing after three actual adds | `failed` | `attempt_count` is 3 | Terminal handling |
| Network / HTTP 5xx / rate-limit / auth error | Deferred unresolved state | No torrent-failure counter | Release; retry later |
| Release-specific permanent input rejection | `failed` | No artificial add retries | Terminal handling |

## 7. Production validation and scope boundaries

The v1.4.4 production baseline and v1.5.0 scheduler acceptance gates are documented in [ROADMAP.md](../ROADMAP.md). On 2026-12-12 the isolated three-hash v1.4.4 run persisted three FileStats rows and completed three cache drops; SQLite integrity_check returned ok. All four importer timers remain stopped intentionally.

The 2026-12-10 functional validation confirms the importer-to-TorrServer hand-off and usable FileStats. That batch did not re-test downstream torr2strm file generation, Jellyfin ingestion or playback; the existing end-to-end chain was separately exercised on 2026-10-21. Repeating downstream playback for each importer release is not a publication gate.
