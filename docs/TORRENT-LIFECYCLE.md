# Torrent lifecycle and state transitions

**Installed runtime:** torr-arr-importer v1.5.0 is installed on MINI-Ubuntu (2026-12-12). The source matches PR #11 head `9f2c9c884e3bff54372b5e9c49af5a3902835428`. Automated tests and supported-version CI passed; the live Radarr-1080 quota sweep 1→2→3→4→2 confirmed dynamic slot caps, queue/resume and graceful shutdown. All four production profiles now use `max_in_flight = 3` and all four systemd timers are active. A verified rollback snapshot was created; its SQLite backup passed `integrity_check` and all six checksums passed.
**Queue/state model:** v1.5.0 independent per-hash workers with owner-partitioned per-profile slots.
**TorrServer behavior examined:** MatriX.145.

Sections 1–7 describe the lifecycle and durable state transitions retained in v1.5.0. The v1.5.0 section below records its independent-worker scheduler. Detailed chronology is recorded in [ROADMAP.md](../ROADMAP.md).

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
6. Inspect the immediate response. If valid FileStats are already present, confirm the import. Otherwise queue the hash for bounded verification.
7. Promote a hash to `imports` only after the exact-hash FileStats success contract is satisfied.
8. Persist FileStats, `imports` and pending-row removal atomically. After commit, issue `action=drop`; failed/interrupted drops are recorded for later retry.

### 4.1 Prowlarr download URL normalization

For recognized Prowlarr proxy URLs shaped like `/{numeric_indexer_id}/download` (including an optional reverse-proxy prefix) and carrying `apikey`, `link` and `file` query parameters, v1.4.3 replaces only the non-essential `file` value with `t` before the resolution GET or direct TorrServer add path.

The API key, protected `link`, all other query parameters and the infohash are preserved. Magnets, direct indexer URLs and other non-Prowlarr URLs are left unchanged. The original Arr release title remains the separate TorrServer `title`. This change addresses the production HTTP 414 case without renaming the selected Arr release.

### 4.2 Five-slot sliding verification window

In v1.4.x, each importer instance used a five-slot sliding window for active unresolved work. This describes the previous scheduler, not the current v1.5.0 worker model. From v1.5.0 onward the effective cap is the profile's own configured `max_in_flight` and slots are owned per profile.

When a hash is confirmed, becomes terminal or is deferred, its slot is released immediately and the next eligible hash can enter. The importer does not construct an unbounded verification queue and then process it serially.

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

The 2026-12-12 v1.4.4 production installation and isolated run are documented in [ROADMAP.md](../ROADMAP.md). The latest isolated check returned `integrity_check=ok`, imports=4472, pending_adds=1381, terminal_events=2, three FileStats rows and three completed cache drops. All four importer timers were left stopped intentionally. The 2026-12-10 v1.4.3 production counts above in the roadmap are historical, not the current database state.

The 2026-12-10 functional validation confirms the importer-to-TorrServer hand-off and usable FileStats. That batch did not re-test downstream torr2strm file generation, Jellyfin ingestion or playback; the existing end-to-end chain was separately exercised on 2026-10-21. Repeating downstream playback for each importer release is not a publication gate.


## 8. v1.5.0: per-profile FileStats workers

This section describes the installed v1.5.0 slot/worker model.

- Each Radarr/Sonarr profile has an independent TOML `max_in_flight` quota.
- Shared SQLite slot rows use the composite primary key `(instance_id, slot_no)`. The owner may only manage its own rows.
- There is no global pool, global cap or borrowing. Total capacity is the derived sum of the per-profile quotas only.
- A slot is reserved from the current profile before the initial exact-hash GET/possible ADD. If no own slot is available, no GET/ADD is issued for the candidate until an own slot is released.
- Candidate preparation and FileStats worker polling are independent. Every worker owns its SQLite connection and TorrServer HTTP client and polls one exact hash sequentially.
- Quota decreases delete excess free rows and mark occupied excess rows draining. They are deleted after worker release; an owner-only restart recovery removes abandoned draining rows.
- After valid FileStats are committed atomically with the import and pending-row changes, the worker releases its slot and sends `action=drop`. The durable drop retry is independent of worker-slot occupancy.
- Graceful shutdown stops candidate production and joins workers after safe deferral. Hard-kill recovery is restricted to the same profile after it acquires its ProcessLock.

Use the v1.5.0 slot/worker model for operational diagnostics. On MINI-Ubuntu, all four profiles are configured with quota 3 and all four timers are active; the [Roadmap](../ROADMAP.md) records the deployment and validation evidence.
