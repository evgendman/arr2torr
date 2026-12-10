# Torrent lifecycle and state transitions

**Status:** lifecycle reference and v1.4.2 implementation record, reviewed 2026-12-10.  
**Runtime baseline:** torr-arr-importer v1.4.1 with TorrServer MatriX.145.  
**Implementation:** prepared in feature/bounded-pending-queue-v1.4.2; 70 local tests pass on Python 3.14.4. It has not yet been installed or live-validated on MINI-Ubuntu.

This document is the lifecycle reference for one Arr Grabbed release as it moves through arr2torr, TorrServer and the shared importer database. It deliberately separates the behavior that exists in v1.4.1 from the agreed target behavior; planned rules below are not claims about the currently deployed implementation.

## 1. What counts as success

For arr2torr, a transfer is successful only when TorrServer exposes a usable, non-empty `FileStats` structure for the exact expected infohash and the importer validates its entries (positive unique file IDs, unique paths and safe relative paths).

The following are intermediate observations, not success:

- an HTTP 200 response from `action=add`;
- an echoed infohash;
- `Torrent added`, `Torrent getting info`, `Torrent working` or `Torrent in db` without usable `FileStats`;
- an entry's presence in TorrServer's database.

After validation, arr2torr moves the hash from `pending_adds` to the shared `imports` success history. Normal runs then skip that hash, preserving the deliberate-removal safeguard. `--rebuild` is the explicit operator-controlled exception.

This is an arr2torr hand-off contract. It does not prove that the torrent will remain active or that a downstream STRM file will play successfully; downstream playback/readiness checks belong to the torr2strm and playback stages.

## 2. Two different lifecycles: TorrServer and arr2torr

### 2.1 TorrServer lifecycle

For arr2torr's `action=add` request, TorrServer MatriX.145 performs the following sequence:

1. It parses the supplied magnet, URL or torrent reference and creates an active torrent object.
2. If parsing or synchronous object creation fails, the API returns an error before the asynchronous metadata stage. No database save is performed by this request.
3. If object creation succeeds, TorrServer returns an acknowledgement (normally HTTP 200) while `GotInfo()` continues asynchronously.
4. Only after `GotInfo()` succeeds does TorrServer call `SaveTorrentToDB()` when `save_to_db=true`.
5. If metadata acquisition times out or the active object closes before `GotInfo()` succeeds, the background routine exits without saving the torrent to the TorrServer database.

Therefore, HTTP 200 from `action=add` means that the request was accepted and an active object was created; it does not prove that metadata acquisition or database persistence completed.

After a successful save, TorrServer's active in-memory object and its persistent database record are separate things:

- The active object can be closed after `TorrentDisconnectTimeout` when idle. On MINI-Ubuntu the observed setting is 30 seconds.
- Closing the active object does not by itself mean that the saved database record was deleted.
- A later exact-hash `action=get` for a database-only record can return `Torrent in db` while starting asynchronous reactivation. A later `get` may observe the active object and usable `FileStats`.

The importer must therefore distinguish a missing database record from a database-only record whose active object is being restored.

### 2.2 arr2torr persistent state

All Arr profiles share one SQLite database. The main lifecycle records are:

| Store / status | Meaning |
|---|---|
| `imports` | The exact hash has passed the usable-`FileStats` success contract. |
| `pending_adds.status = pending` | Work is unresolved: an add was submitted or an existing/incomplete object is being verified. The row is not a success. |
| `pending_adds.status = retry_wait` | The previously accepted hash was observed missing on two separate importer runs and is waiting for the bounded add-retry policy. |
| `pending_adds.status = failed` | The TorrServer transfer reached a terminal failure. This row remains available for terminal handling and operator review. |
| `terminal_events` | A permanent preparation failure occurred before a TorrServer add could be attempted (for example, an unusable or expired Arr download URL). This is separate from `pending_adds`. |

`last_status` is diagnostic text, not the primary lifecycle state. Values such as `add-accepted: Torrent added`, `action-get-incomplete: Torrent in db`, `action-get-404` and `verification-timeout-deferred` explain the last observation but do not replace `pending_adds.status`.

The status `retry_wait` currently describes the **absent-hash / retry-add** path. The target design adds a distinct logical state for **present-but-incomplete / retry-verification**; it must not overload `retry_wait` and accidentally resubmit `action=add`.

## 3. Current v1.4.1 behavior

This section documents the existing implementation, not the v1.4.2 target.

### 3.1 Add-attempt counter

`attempt_count` counts actual `action=add` submissions. Read-only `action=get` calls, hash claims, `Torrent in db` observations and verification timeouts do not increment it.

The configured `max_add_attempts` is 3.

### 3.2 Accepted add, then HTTP 404

After an accepted add, a later `action=get` may return HTTP 404. That is ambiguous: TorrServer may have failed to initialize and persist the torrent, or the user may have deliberately removed it.

The v1.4.1 safeguard is:

1. A 404 in the same importer execution as the add is not counted.
2. At most one missing observation is counted per importer execution.
3. Two 404 observations on separate importer runs are required before the hash enters the add retry path.
4. If fewer than three add submissions have been made, the row enters `retry_wait`; after the third add attempt, the row becomes `failed`.

Network errors and HTTP 5xx responses are unknown observations, not proof that the hash is absent.

### 3.3 Present, but without usable FileStats

In v1.4.1, a present-but-incomplete object enters the in-run verification queue. Each queue entry has an individual `verification_timeout_sec` deadline (currently defaulting to 120 seconds).

When the deadline expires, the item is removed from that run's carousel but remains `pending`. The timeout does not increment `attempt_count`, create a metadata-verification attempt counter, trigger terminal blocklisting or make the row `failed`.

This is the reason a hash can remain `pending` indefinitely even when `attempt_count=3`: the three attempts govern `action=add`, not successful retrieval of `FileStats`.

### 3.4 Queue construction defect observed in v1.4.1

The current implementation builds the verification queue before starting its polling carousel. The per-hash deadline starts when the hash is enqueued, not when it actually begins receiving repeated verification polls. A large initial candidate set can therefore consume much or all of a hash's deadline before the carousel starts.

The carousel also processes the accumulated set sequentially. This makes the 30-second TorrServer idle timeout relevant: a database-only object can be reactivated by `get`, then close again before the importer returns to it.

## 4. Agreed target behavior for v1.4.2

### 4.1 Sliding in-flight window: five items per importer instance

The limit is **five items in active work per arr2torr instance**.

- An item enters the window when that instance starts its unresolved TorrServer check/add/verification work for the hash.
- The window includes existing pending hashes and new candidates; do not first collect hundreds of candidates into an unbounded verification queue.
- As soon as one item is confirmed, terminally failed, or deferred after its bounded verification window, its slot is released and the next eligible candidate may enter.
- One slow item must not hold the other four slots or stop the next candidate from being admitted when another slot is free.
- The limit is per instance, not global. With four simultaneously running Radarr/Sonarr 1080p/4K instances, the theoretical aggregate is at most 20 in-flight items.
- No global semaphore is required for this design. Shared SQLite claims continue to prevent two instances from independently adding the same hash.

Five is a cap on active work, not a cap on the number of rows stored in `pending_adds`.

### 4.2 Keep add attempts and FileStats verification attempts separate

The target design has two independent counters:

| Counter | Counts | Limit |
|---|---|---:|
| `attempt_count` (existing field; retain its current meaning) | Actual `action=add` submissions | 3 |
| `verification_attempt_count` (new field) | Expired bounded verification windows for a present-but-incomplete torrent | 3 |

One verification attempt is **one bounded observation window for one hash**, not one HTTP request. During that window, arr2torr may poll the exact hash repeatedly through `action=get` at the configured interval. Polls do not each consume an attempt.

The numeric duration of one verification window remains a configuration decision. v1.4.1 currently defaults `verification_timeout_sec` to 120 seconds; whether v1.4.2 retains that value must be confirmed before implementation.

### 4.3 What happens when a verification window expires

If a hash is present in TorrServer but still has no usable `FileStats` when its bounded observation window expires:

1. End that hash's current verification window.
2. Increment `verification_attempt_count` exactly once.
3. Release its in-flight slot immediately.
4. If the count is 1 or 2, persist a distinct `verification_retry_wait` logical state. Do not send another `action=add`. Recheck the hash on the next scheduled run of its owning Arr instance.
5. If the third verification window expires without usable `FileStats`, set the row to terminal `failed`.

A successful `FileStats` response at any point wins: confirm the hash, move it to `imports`, and remove its pending row.

A present-but-incomplete object is not re-added merely because one verification window expired. A later `action=get` is the correct continuation because TorrServer may retain the database record and reactivate it.

### 4.4 Network and TorrServer service failures do not condemn a release

A failed read caused by a connection timeout, network failure, HTTP 5xx or rate limiting is not evidence that the torrent itself is unusable.

- Do not increment `verification_attempt_count` for such an observation.
- Release the active slot and defer that hash for a later run instead of letting it occupy one of the five slots indefinitely.
- Do not turn a service-wide outage or credential/configuration problem into a release-specific Arr blocklist decision.
- After three consecutive TorrServer API errors in one importer run, the per-run circuit breaker opens: remaining active windows are released/deferred without attempt increments, and no further candidates are sent to TorrServer in that run. Any successful TorrServer response resets the consecutive-error counter. The breaker is not persisted between timer runs.

On startup, the importer clears any persisted active-window marker for the current source and resumes the hash from a fresh bounded window. An interrupted window does not consume a verification attempt. This deliberately prefers an extra verification window over treating a process/service interruption as proof that the torrent is defective.

### 4.5 Repeated service errors and per-run circuit breaker

- Three consecutive TorrServer API failures open the circuit for the current importer execution.
- A successful exact-hash response (including a valid HTTP 404 observation) resets the consecutive-error streak.
- When the circuit opens, all active verification slots are released and deferred without incrementing `verification_attempt_count`; remaining candidates are left unclaimed for the next run.
- The circuit does not persist across timer runs. It is a request-storm guard, not a long-lived service-disable flag.

### 4.6 Missing hash remains a different branch

HTTP 404 after a previously accepted add is not a present-but-incomplete verification timeout. Preserve the existing deliberate-removal safeguard:

- ignore a 404 returned in the same importer execution as the add;
- require two missing-hash observations on separate importer runs;
- only then consider a retry add, provided a current Arr Grab/download URL is available;
- count only the subsequent actual `action=add` as an add attempt;
- after three actual add submissions, a confirmed missing hash becomes terminal `failed`.

A `verification_retry_wait` item that is later found absent must transition to this missing-hash/add-retry branch; it must not stay forever in verification retry.

### 4.7 Synchronous rejection must be classified by cause

A synchronous TorrServer rejection before a torrent object is created is different from asynchronous metadata acquisition failure. A malformed magnet, invalid infohash, unsupported link or invalid torrent file can be a release-specific permanent failure.

However, not every non-retryable HTTP 4xx proves that a release is bad. For example, an authentication/authorization error can indicate a service configuration problem. The implementation must distinguish:

- **release-specific permanent input/rejection errors** — terminal for that release and eligible for Arr's failed-download / alternative-release path;
- **service/configuration errors** — operational failures; do not blocklist the release as defective;
- **transient or ambiguous outcomes** (network errors, timeouts, 408, 429, 5xx) — reconcile with exact-hash `action=get`; do not assume the add did not happen.

The current v1.4.1 classifier treats non-retryable 4xx as permanent at the pending-row level. Tightening the distinction above is part of the target work.

### 4.8 Terminal handling and Arr replacement search

A terminal release-specific failure should reach the existing Radarr/Sonarr native failed-download handling and blocklist/search behavior when enabled. The terminal trigger must cover either:

- exhaustion of the three actual add attempts for a hash that remains absent; or
- exhaustion of the three FileStats verification windows for a hash that remains present but unusable; or
- a release-specific permanent synchronous rejection.

The current blocklist gate is tied to `attempt_count >= max_add_attempts`. It must be revised so that a terminal verification failure can trigger the Arr failure path even when only one `action=add` was needed. Operational/service failures must not trigger this path. Terminal actions and notifications must remain idempotent and must not be sent twice for the same terminal event.

## 5. Target state-transition summary

| Event / observation | Target arr2torr state | Counter effect | Slot effect |
|---|---|---|---|
| Hash has usable `FileStats` | `imports` | None | Release immediately |
| New hash is claimed and being checked/added | `pending` | None yet | Occupies one of five slots |
| Add accepted, FileStats not ready | `pending` | `attempt_count` +1 for the actual add | Remains in window for verification |
| Present object / `Torrent in db`, FileStats absent | `pending` during current window | No add-count change | Occupies one slot |
| Present-but-incomplete window expires (attempt 1 or 2) | `verification_retry_wait` | `verification_attempt_count` +1 | Release immediately; revisit next run |
| Third present-but-incomplete window expires | `failed` | `verification_attempt_count` reaches 3 | Release; terminal handling |
| Accepted add later absent; first 404 in a run | `pending` | Record one missing observation | Release/defer according to run policy |
| Absent on two separate runs; add attempts remain | `retry_wait` | No increment until another actual add | Release; retry on a later run |
| Absent on two separate runs after three add submissions | `failed` | `attempt_count` is 3 | Release; terminal handling |
| Network / HTTP 5xx / rate-limit read error | Deferred unresolved state | No verification-attempt increment | Release; retry later |
| Release-specific permanent synchronous rejection | `failed` | No artificial add retries | Release; terminal handling |
| Service/configuration error | Operationally deferred, not a release failure | No torrent-failure counter | Release / pause affected work |

## 6. Implementation checklist

The v1.4.2 implementation should:

- [ ] Replace the unbounded build-then-poll queue with a sliding in-flight window of five items per instance.
- [ ] Ensure existing pending items and new candidates both use the same five slots.
- [ ] Admit the next eligible candidate immediately when a slot is freed.
- [ ] Add a persistent FileStats verification-attempt counter separate from `attempt_count`.
- [ ] Add a distinct persisted verification-retry state, separate from absent-hash `retry_wait`.
- [ ] Give each verification window a bounded deadline that starts when the item actually enters active verification, not when a large queue is being constructed.
- [ ] After a window expires, release the slot; defer attempts one and two to the next owning-instance run; mark the third timeout terminal.
- [ ] Do not consume verification attempts on network, HTTP 5xx or rate-limit errors; recover unfinished work safely after process restart.
- [ ] Preserve the two-separate-run 404 safeguard and deliberate-removal protection.
- [ ] Refine permanent-error classification so release-specific rejection is not confused with authentication, configuration or service-wide failure.
- [ ] Expand terminal Arr blocklisting/notification triggers to include exhausted FileStats verification, while keeping service-wide errors out of the release-failure path.
- [ ] Keep shared SQLite atomic claims and successful-import history; migrate the existing database in place without resetting rows.
- [ ] Preserve `--rebuild`, `--retry-failed`, Seerr Watchlist and grouped Apprise notification semantics.

## 7. Required regression tests and open decisions

Acceptance tests must cover:

1. Five items may be in active work for one instance; a sixth is admitted only after a slot is released.
2. Four simultaneous profiles can each use five slots (up to 20 total) without duplicate claims for the same hash.
3. A verified item, a terminal failure and a timed-out/deferred item each release their slot immediately.
4. A slow or permanently incomplete item cannot block admission of later candidates.
5. Verification timeouts one and two persist a retry for the next run; timeout three produces `failed`.
6. Repeated `action=get` polls within one bounded window count as one verification attempt, not many.
7. Network failures, HTTP 5xx and rate limiting do not consume verification attempts or trigger Arr blocklisting.
8. The two-run 404 safeguard still distinguishes a missing/removed hash from a present-but-incomplete DB record.
9. An accepted add whose TorrServer metadata acquisition fails and is never persisted can reach the bounded three-add terminal path.
10. A permanent release-specific synchronous rejection is terminal; an authentication/configuration failure is not misclassified as a bad release.
11. A process restart cannot leave a permanent slot reservation or incorrectly consume a verification attempt.
12. A third verification timeout triggers the native Arr terminal path exactly once, even if `attempt_count` is less than three.
13. Confirmed imports remain protected from automatic resurrection after deliberate TorrServer removal.

Current implementation reuses the existing per-profile timing configuration (source defaults: 120-second verification window, 3-second polling interval and 60-second retry backoff). Before production deployment, verify the live Radarr-1080 values and inspect the first run's elapsed time and request cadence.

## 8. Related design records

- [Roadmap and v1.4.2 implementation plan](../ROADMAP.md#v142-planned--bounded-work-window-and-finite-filestats-verification)
- [Operations and troubleshooting](OPERATIONS.md)
- [Architecture](ARCHITECTURE.md)
