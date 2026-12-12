#!/usr/bin/env python3
"""torr-arr-importer v1

Polling synchronizer between a Radarr/Sonarr history and TorrServer.
No webhook and no blackhole dependency.
Standard-library only.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sqlite3
import fcntl
import uuid
import threading
import queue
import signal
import hashlib
import re
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


VERSION = "1.5.0"
DEFAULT_PAGE_SIZE = 1000
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_IN_FLIGHT = 5
MAX_VERIFICATION_ATTEMPTS = 3
FILE_STATS_SCHEMA_VERSION = 1
MAX_PENDING_CACHE_DROPS_PER_RUN = 5
CACHE_DROP_RETRY_DELAY_SEC = 300
CACHE_DROP_STALE_SEC = 900
SHUTDOWN_EVENT = threading.Event()


class ImporterError(RuntimeError):
    pass


class HttpStatusError(ImporterError):
    def __init__(self, code: int, method: str, url: str, body: str = "") -> None:
        self.code = code
        self.method = method
        self.url = url
        self.body = body
        super().__init__(f"HTTP {code} {method} {redact_url(url)}: {body[:500]}")


class NetworkError(ImporterError):
    pass


def redact_url(url: str) -> str:
    # Never expose API keys or other query credentials in logs/exceptions.
    return re.sub(r"([?&](?:apikey|api_key|key)=)[^&]*", r"\1<redacted>", url, flags=re.IGNORECASE)


def normalize_prowlarr_download_url(url: str) -> str:
    """Shorten the non-essential file label on a Prowlarr indexer proxy URL.

    Prowlarr builds /{indexer_id}/download URLs with apikey, encrypted link and
    file query parameters. Arr may populate file with the entire release title,
    making the proxy URL exceed HTTP request-target limits before Prowlarr can
    decrypt link and return the actual magnet/torrent. In this post-Grab importer
    workflow, the release title is carried separately in the TorrServer payload;
    Prowlarr's file label can safely use its own default value, "t".

    Only the Prowlarr proxy URL shape is changed. All query parameters and values
    other than file are retained. The value "t" may be reflected in Prowlarr's
    own activity/attachment label; it does not change Arr history or the
    TorrServer title supplied by the importer.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url

    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return url
    if not re.search(r"/\d+/download/?$", parts.path, flags=re.IGNORECASE):
        return url

    query = parse_qsl(parts.query, keep_blank_values=True)
    names = {name.casefold() for name, _ in query}
    if not {"apikey", "link", "file"}.issubset(names):
        return url

    rewritten = [
        (name, "t" if name.casefold() == "file" else value)
        for name, value in query
    ]
    if all(
        old_value == new_value
        for (_, old_value), (_, new_value) in zip(query, rewritten)
    ):
        return url

    return urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path,
        urlencode(rewritten),
        parts.fragment,
    ))


def is_retryable_http(code: int) -> bool:
    return code == 408 or code == 429 or 500 <= code <= 599


class NoRedirectHandler(HTTPRedirectHandler):
    def _no_redirect(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = _no_redirect
    http_error_302 = _no_redirect
    http_error_303 = _no_redirect
    http_error_307 = _no_redirect
    http_error_308 = _no_redirect


NO_REDIRECT_OPENER = build_opener(NoRedirectHandler())


@dataclass(frozen=True)
class Config:
    name: str
    arr_type: str               # radarr | sonarr
    arr_url: str
    arr_api_key: str
    torrserver_url: str
    category: str               # movie | tv
    target_quality: int         # 1080 | 2160 (metadata only)
    state_db: str
    history_page_size: int = DEFAULT_PAGE_SIZE
    timeout: int = DEFAULT_TIMEOUT
    user_agent: str = "torr-arr-importer/1.5.0"
    log_level: str = "INFO"
    log_file: str = ""
    retry_count: int = 2
    retry_delay: float = 1.0
    resolve_download_url: bool = True
    lock_file: str = ""
    verification_timeout_sec: int = 120
    verification_poll_interval_sec: float = 3.0
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT
    retry_backoff_sec: int = 60
    max_add_attempts: int = 3
    radarr_blocklist_enabled: bool = True
    sonarr_blocklist_enabled: bool = True
    arr_ui_url: str = ""
    notifications_enabled: bool = False
    apprise_url: str = ""
    apprise_config_key: str = "arr-stack"
    service_name: str = ""
    notification_timeout_sec: int = 5
    notification_tag_critical: str = "critical"
    notification_tag_warning: str = "warnings"
    seerr_watchlist_enabled: bool = False
    seerr_url: str = ""
    seerr_api_key: str = ""

    def normalized(self) -> "Config":
        arr_type = self.arr_type.strip().lower()
        category = self.category.strip().lower()
        if arr_type not in {"radarr", "sonarr"}:
            raise ValueError("arr_type must be 'radarr' or 'sonarr'")
        expected = {"radarr": "movie", "sonarr": "tv"}[arr_type]
        if category != expected:
            raise ValueError(f"category={category!r} does not match arr_type={arr_type!r}; expected {expected!r}")
        if self.target_quality not in (1080, 2160):
            raise ValueError("target_quality must be 1080 or 2160")
        lock_file = self.lock_file.strip() or f"/var/lib/torr-arr-importer/{self.name}.lock"
        if self.history_page_size < 1 or self.history_page_size > 1000:
            raise ValueError("history_page_size must be between 1 and 1000")
        if not 10 <= self.verification_timeout_sec <= 900:
            raise ValueError("verification_timeout_sec must be between 10 and 900")
        if not 0.2 <= self.verification_poll_interval_sec <= 30:
            raise ValueError("verification_poll_interval_sec must be between 0.2 and 30")
        if self.max_in_flight < 1:
            raise ValueError("max_in_flight must be at least 1")
        if not 1 <= self.retry_backoff_sec <= 86400:
            raise ValueError("retry_backoff_sec must be between 1 and 86400")
        if not 1 <= self.max_add_attempts <= 10:
            raise ValueError("max_add_attempts must be between 1 and 10")
        if not 1 <= self.notification_timeout_sec <= 30:
            raise ValueError("notification_timeout_sec must be between 1 and 30")

        arr_ui_url = self.arr_ui_url.strip().rstrip("/")
        apprise_url = self.apprise_url.strip().rstrip("/")
        seerr_url = self.seerr_url.strip().rstrip("/")
        seerr_api_key = self.seerr_api_key.strip()
        for label, value in (
            ("arr_ui_url", arr_ui_url),
            ("apprise_url", apprise_url),
            ("seerr_url", seerr_url),
        ):
            if not value:
                continue
            parts = urlsplit(value)
            if (
                parts.scheme not in {"http", "https"} or not parts.netloc
                or parts.username or parts.password or parts.query or parts.fragment
            ):
                raise ValueError(
                    f"{label} must be an HTTP(S) base URL without credentials, query or fragment"
                )

        config_key = self.apprise_config_key.strip()
        critical_tag = self.notification_tag_critical.strip()
        warning_tag = self.notification_tag_warning.strip()
        service_name = self.service_name.strip() or f"arr2torr / {self.name}"
        if self.notifications_enabled:
            if not apprise_url:
                raise ValueError("apprise_url is required when notifications_enabled=true")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", config_key):
                raise ValueError("apprise_config_key must contain only letters, digits, '_' or '-'")
            if not critical_tag or not warning_tag:
                raise ValueError("notification tags must not be empty")
        if self.seerr_watchlist_enabled:
            if not seerr_url:
                raise ValueError("seerr_url is required when seerr_watchlist_enabled=true")
            if not seerr_api_key or seerr_api_key.lower() in {
                "put_seerr_api_key_here", "changeme", "replace_me", "your_api_key"
            }:
                raise ValueError("seerr_api_key must contain a real key when seerr_watchlist_enabled=true")
            if not self.notifications_enabled:
                raise ValueError("notifications_enabled must be true when seerr_watchlist_enabled=true")
        return replace(
            self, arr_type=arr_type, category=category, lock_file=lock_file,
            arr_ui_url=arr_ui_url, apprise_url=apprise_url, seerr_url=seerr_url,
            seerr_api_key=seerr_api_key,
            apprise_config_key=config_key, service_name=service_name,
            notification_tag_critical=critical_tag, notification_tag_warning=warning_tag,
        )


@dataclass(frozen=True)
class Grab:
    history_id: int
    movie_id: int | None
    series_id: int | None
    source_title: str
    date: str | None
    data: dict[str, Any]
    quality: dict[str, Any]
    languages: list[dict[str, Any]]
    custom_formats: list[dict[str, Any]]
    custom_format_score: int | None
    download_id: str | None

    @property
    def hash(self) -> str:
        value = self.data.get("torrentInfoHash")
        return str(value).strip().lower() if value else ""

    @property
    def download_url(self) -> str:
        return str(self.data.get("downloadUrl") or "").strip()

    @property
    def arr_media_id(self) -> int | None:
        return self.movie_id if self.movie_id is not None else self.series_id


class HttpClient:
    def __init__(self, timeout: int, user_agent: str, api_key: str | None = None,
                 basic_user: str | None = None, basic_password: str | None = None) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.api_key = api_key
        self.basic_user = basic_user
        self.basic_password = basic_password

    def _request_once(self, method: str, url: str, payload: Any | None = None,
                      api_key: bool = False) -> Any:
        headers = {
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if api_key and self.api_key:
            headers["X-Api-Key"] = self.api_key
        if self.basic_user is not None:
            token = base64.b64encode(f"{self.basic_user}:{self.basic_password or ''}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"

        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                if not body:
                    return None
                return json.loads(body.decode("utf-8"))
        except HTTPError as exc:
            body = exc.read(4096).decode("utf-8", errors="replace")
            raise HttpStatusError(exc.code, method, url, body) from exc
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", str(exc))
            raise NetworkError(f"Network error {method} {redact_url(url)}: {reason}") from exc
        except json.JSONDecodeError as exc:
            raise ImporterError(f"Invalid JSON response from {method} {url}") from exc

    def request_json(self, method: str, url: str, payload: Any | None = None,
                     api_key: bool = False, retry_count: int = 0, retry_delay: float = 1.0) -> Any:
        attempts = max(0, int(retry_count)) + 1
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._request_once(method, url, payload=payload, api_key=api_key)
            except HttpStatusError as exc:
                last = exc
                # Do not retry permanent client/authentication errors such as 401/403.
                if not is_retryable_http(exc.code) or attempt >= attempts:
                    raise
                delay = max(0.0, retry_delay)
                logging.warning(
                    "RETRY method=%s url=%s status=%d attempt=%d/%d delay=%.1fs",
                    method, redact_url(url), exc.code, attempt + 1, attempts, delay
                )
                time.sleep(delay)
            except (URLError, TimeoutError, OSError) as exc:
                last = exc
                if attempt >= attempts:
                    raise
                delay = max(0.0, retry_delay)
                logging.warning(
                    "RETRY method=%s url=%s error=%s attempt=%d/%d delay=%.1fs",
                    method, redact_url(url), exc, attempt + 1, attempts, delay
                )
                time.sleep(delay)
            except ImporterError as exc:
                # Non-HTTP application/data errors are not made better by retrying.
                raise
        assert last is not None
        raise last


    def resolve_link(self, url: str, max_redirects: int = 5) -> str:
        """Resolve a download URL, shortening only recognized Prowlarr proxy labels.

        Prowlarr's non-essential file label can contain a full release title and
        make the request target exceed HTTP limits. Normalize that label before
        the first GET; leave other URLs, encrypted link values and credentials
        semantically unchanged. Non-redirect HTTP(S) URLs are returned unchanged
        after normalization so TorrServer can consume direct .torrent URLs.
        """
        current = normalize_prowlarr_download_url(url)
        for _ in range(max_redirects + 1):
            if current.lower().startswith("magnet:"):
                return current
            request = Request(current, headers={"User-Agent": self.user_agent}, method="GET")
            try:
                with NO_REDIRECT_OPENER.open(request, timeout=self.timeout) as response:
                    # A direct HTTP(S) response is left for TorrServer to consume.
                    return current
            except HTTPError as exc:
                if exc.code not in {301, 302, 303, 307, 308}:
                    raise ImporterError(f"HTTP {exc.code} resolving download URL") from exc
                location = exc.headers.get("Location")
                exc.close()
                if not location:
                    raise ImporterError("HTTP redirect without Location while resolving download URL")
                current = location
        raise ImporterError("Too many redirects while resolving download URL")


class StateDB:
    """Shared success history plus restart-safe state for asynchronous add attempts."""

    def __init__(self, path: str, *, initialize: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if initialize:
            # Profile runs share one database. Serialize first-use schema work.
            init_lock_path = self.path.with_name(self.path.name + ".init.lock")
            with init_lock_path.open("a") as init_lock:
                fcntl.flock(init_lock.fileno(), fcntl.LOCK_EX)
                try:
                    self._open_connection()
                    self.conn.execute("PRAGMA journal_mode=WAL")
                    self.conn.execute("PRAGMA synchronous=NORMAL")
                    self._init()
                except Exception:
                    if hasattr(self, "conn"):
                        self.conn.close()
                    raise
                finally:
                    fcntl.flock(init_lock.fileno(), fcntl.LOCK_UN)
        else:
            # Verification workers open their own thread-affine connection.
            # The producer has already initialized the shared schema.
            self._open_connection()
            self.conn.execute("PRAGMA synchronous=NORMAL")

    def _open_connection(self) -> None:
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")

    def _init(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS imports (
                hash TEXT PRIMARY KEY,
                imported_at TEXT NOT NULL,
                source TEXT NOT NULL,
                arr_history_id INTEGER,
                arr_media_id INTEGER,
                download_id TEXT,
                title TEXT,
                imdb_id TEXT,
                tmdb_id TEXT,
                tvdb_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_imports_source ON imports(source);
            CREATE TABLE IF NOT EXISTS pending_adds (
                hash TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                arr_history_id INTEGER,
                arr_media_id INTEGER,
                download_id TEXT,
                title TEXT,
                media_title TEXT,
                title_slug TEXT,
                imdb_id TEXT,
                tmdb_id TEXT,
                tvdb_id TEXT,
                requested_at TEXT NOT NULL,
                deadline_at TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                last_checked_at TEXT,
                last_status TEXT,
                metadata_activation_attempt INTEGER,
                verification_attempt_count INTEGER NOT NULL DEFAULT 0,
                verification_started_at TEXT,
                terminal_reason TEXT,
                missing_observations INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                next_retry_at TEXT,
                notification_attempted_at TEXT,
                notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                notification_next_retry_at TEXT,
                notification_last_error TEXT,
                seerr_watchlist_status TEXT,
                seerr_watchlist_last_error TEXT,
                seerr_watchlist_error_fingerprint TEXT,
                seerr_watchlist_error_notified_fingerprint TEXT,
                seerr_watchlist_warning_notified_at TEXT,
                radarr_blocklist_status TEXT,
                radarr_blocklist_last_error TEXT,
                radarr_blocklist_verify_misses INTEGER NOT NULL DEFAULT 0,
                sonarr_blocklist_status TEXT,
                sonarr_blocklist_last_error TEXT,
                sonarr_blocklist_verify_misses INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_pending_source_status
                ON pending_adds(source, status);
            CREATE TABLE IF NOT EXISTS notification_state (
                state_key TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS torrent_file_stats (
                hash TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                files_json TEXT NOT NULL,
                files_sha256 TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                cache_drop_status TEXT NOT NULL DEFAULT 'pending',
                cache_drop_attempt_count INTEGER NOT NULL DEFAULT 0,
                cache_drop_started_at TEXT,
                cache_drop_last_attempt_at TEXT,
                cache_drop_next_retry_at TEXT,
                cache_drop_last_error TEXT,
                cache_dropped_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_torrent_file_stats_cache_drop
                ON torrent_file_stats(cache_drop_status, cache_drop_next_retry_at, captured_at);
            CREATE TABLE IF NOT EXISTS verification_slots (
                instance_id TEXT NOT NULL,
                slot_no INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'free'
                    CHECK (status IN ('free', 'occupied')),
                torrent_hash TEXT,
                claim_token TEXT,
                run_id TEXT,
                lease_started_at TEXT,
                heartbeat_at TEXT,
                retire_when_free INTEGER NOT NULL DEFAULT 0
                    CHECK (retire_when_free IN (0, 1)),
                PRIMARY KEY (instance_id, slot_no)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_verification_slots_active_hash
                ON verification_slots(torrent_hash)
                WHERE status = 'occupied' AND torrent_hash IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_verification_slots_owner_state
                ON verification_slots(instance_id, status, retire_when_free, slot_no);
            CREATE TABLE IF NOT EXISTS terminal_events (
                event_key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                arr_type TEXT NOT NULL,
                category TEXT NOT NULL,
                arr_media_id INTEGER,
                media_title TEXT,
                release_title TEXT,
                title_slug TEXT,
                stage TEXT NOT NULL,
                attempt_count INTEGER,
                max_attempts INTEGER,
                reason TEXT NOT NULL,
                tmdb_id TEXT,
                tvdb_id TEXT,
                created_at TEXT NOT NULL,
                notification_attempted_at TEXT,
                notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                notification_next_retry_at TEXT,
                notification_last_error TEXT,
                seerr_watchlist_status TEXT,
                seerr_watchlist_last_error TEXT,
                seerr_watchlist_error_fingerprint TEXT,
                seerr_watchlist_error_notified_fingerprint TEXT,
                seerr_watchlist_warning_notified_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_terminal_events_source
                ON terminal_events(source, notification_attempted_at);
            """
        )
        # Multiple importer profiles share this database and may start together.
        # Serialize schema inspection + ALTER TABLE so another process cannot add
        # a column after this process inspected the old schema.
        self.conn.execute("BEGIN IMMEDIATE")
        columns = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(pending_adds)").fetchall()
        }
        added_notification_marker = "notification_attempted_at" not in columns
        added_radarr_blocklist_marker = "radarr_blocklist_status" not in columns
        added_sonarr_blocklist_marker = "sonarr_blocklist_status" not in columns
        migrations = {
            "media_title": "TEXT",
            "title_slug": "TEXT",
            "metadata_activation_attempt": "INTEGER",
            "verification_attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "verification_started_at": "TEXT",
            "terminal_reason": "TEXT",
            "missing_observations": "INTEGER NOT NULL DEFAULT 0",
            "notification_attempted_at": "TEXT",
            "notification_attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "notification_next_retry_at": "TEXT",
            "notification_last_error": "TEXT",
            "seerr_watchlist_status": "TEXT",
            "seerr_watchlist_last_error": "TEXT",
            "seerr_watchlist_error_fingerprint": "TEXT",
            "seerr_watchlist_error_notified_fingerprint": "TEXT",
            "seerr_watchlist_warning_notified_at": "TEXT",
            "radarr_blocklist_status": "TEXT",
            "radarr_blocklist_last_error": "TEXT",
            "radarr_blocklist_verify_misses": "INTEGER NOT NULL DEFAULT 0",
            "sonarr_blocklist_status": "TEXT",
            "sonarr_blocklist_last_error": "TEXT",
            "sonarr_blocklist_verify_misses": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, column_type in migrations.items():
            if column not in columns:
                self.conn.execute(f"ALTER TABLE pending_adds ADD COLUMN {column} {column_type}")
        terminal_columns = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(terminal_events)").fetchall()
        }
        terminal_migrations = {
            "tmdb_id": "TEXT",
            "tvdb_id": "TEXT",
            "notification_attempt_count": "INTEGER NOT NULL DEFAULT 0",
            "notification_next_retry_at": "TEXT",
            "notification_last_error": "TEXT",
            "seerr_watchlist_status": "TEXT",
            "seerr_watchlist_last_error": "TEXT",
            "seerr_watchlist_error_fingerprint": "TEXT",
            "seerr_watchlist_error_notified_fingerprint": "TEXT",
            "seerr_watchlist_warning_notified_at": "TEXT",
        }
        for column, column_type in terminal_migrations.items():
            if column not in terminal_columns:
                self.conn.execute(f"ALTER TABLE terminal_events ADD COLUMN {column} {column_type}")
        if added_notification_marker:
            # Suppress notifications for failures that predate this feature.
            self.conn.execute(
                "UPDATE pending_adds SET notification_attempted_at = ? WHERE status = 'failed'",
                (datetime.now(timezone.utc).isoformat(),),
            )
        if added_radarr_blocklist_marker:
            # Do not retrospectively mark a batch of pre-upgrade failed rows as failed in Radarr.
            self.conn.execute(
                "UPDATE pending_adds SET radarr_blocklist_status = 'legacy_skipped' WHERE status = 'failed'"
            )
        if added_sonarr_blocklist_marker:
            # Do not retroactively invoke Sonarr for terminal failures that predate this feature.
            self.conn.execute(
                "UPDATE pending_adds SET sonarr_blocklist_status = 'legacy_skipped' WHERE status = 'failed'"
            )
        self.conn.commit()

    def contains(self, torrent_hash: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM imports WHERE hash = ?", (torrent_hash,)).fetchone()
        return row is not None

    def all_hashes(self) -> set[str]:
        rows = self.conn.execute("SELECT hash FROM imports").fetchall()
        return {str(row["hash"]).lower() for row in rows}

    def add(self, grab: Grab, source: str, media: dict[str, Any]) -> None:
        """Legacy helper retained for callers/tests; production adds use begin/confirm_pending."""
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO imports
                  (hash, imported_at, source, arr_history_id, arr_media_id, download_id,
                   title, imdb_id, tmdb_id, tvdb_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grab.hash,
                    iso_now(),
                    source,
                    grab.history_id,
                    grab.arr_media_id,
                    str(grab.data.get("downloadId") or grab.download_id or "") or None,
                    grab.source_title,
                    str(media.get("imdbId") or "") or None,
                    str(media.get("tmdbId") or "") or None,
                    str(media.get("tvdbId") or "") or None,
                ),
            )

    def pending_rows(self, source: str | None = None) -> list[dict[str, Any]]:
        if source is None:
            rows = self.conn.execute("SELECT * FROM pending_adds ORDER BY requested_at").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pending_adds WHERE source = ? ORDER BY requested_at", (source,)
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_hashes(self) -> set[str]:
        rows = self.conn.execute("SELECT hash FROM pending_adds").fetchall()
        return {str(row["hash"]).strip().lower() for row in rows}

    def begin_pending(
        self,
        grab: Grab,
        source: str,
        media: dict[str, Any],
        verification_timeout_sec: int,
        *,
        allow_known: bool = False,
    ) -> int:
        """Atomically claim a hash and persist intent before the add request.

        Returns zero if another run already owns an unresolved attempt or if a
        retry is not due. A caller must not submit the add in that case.
        """
        now_dt = datetime.now(timezone.utc)
        requested_at = now_dt.isoformat()
        deadline_at = (now_dt + timedelta(seconds=verification_timeout_sec)).isoformat()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if not allow_known:
                already_imported = self.conn.execute(
                    "SELECT 1 FROM imports WHERE hash = ?", (grab.hash,)
                ).fetchone()
                if already_imported:
                    self.conn.commit()
                    return 0
            existing = self.conn.execute(
                "SELECT attempt_count, status, next_retry_at FROM pending_adds WHERE hash = ?",
                (grab.hash,),
            ).fetchone()
            if existing:
                existing_status = str(existing["status"] or "")
                if existing_status in {"pending", "failed"}:
                    self.conn.commit()
                    return 0
                if existing_status == "retry_wait":
                    due = parse_iso_datetime(existing["next_retry_at"])
                    if due is None or due > now_dt:
                        self.conn.commit()
                        return 0
                attempt_count = int(existing["attempt_count"]) + 1
            else:
                attempt_count = 1

            self.conn.execute(
                """
                INSERT INTO pending_adds
                  (hash, source, arr_history_id, arr_media_id, download_id, title,
                   media_title, title_slug, imdb_id, tmdb_id, tvdb_id, requested_at,
                   deadline_at, attempt_count, status, last_checked_at, last_status,
                   last_error, next_retry_at, notification_attempted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL,
                        'request-started', NULL, NULL, NULL)
                ON CONFLICT(hash) DO UPDATE SET
                  source=excluded.source,
                  arr_history_id=excluded.arr_history_id,
                  arr_media_id=excluded.arr_media_id,
                  download_id=excluded.download_id,
                  title=excluded.title,
                  media_title=excluded.media_title,
                  title_slug=excluded.title_slug,
                  imdb_id=excluded.imdb_id,
                  tmdb_id=excluded.tmdb_id,
                  tvdb_id=excluded.tvdb_id,
                  requested_at=excluded.requested_at,
                  deadline_at=excluded.deadline_at,
                  attempt_count=excluded.attempt_count,
                  status='pending',
                  last_checked_at=NULL,
                  last_status='request-started',
                  last_error=NULL,
                  next_retry_at=NULL,
                  notification_attempted_at=NULL,
                  seerr_watchlist_status=NULL,
                  seerr_watchlist_last_error=NULL,
                  seerr_watchlist_error_fingerprint=NULL,
                  seerr_watchlist_error_notified_fingerprint=NULL,
                  seerr_watchlist_warning_notified_at=NULL,
                  radarr_blocklist_status=NULL,
                  radarr_blocklist_last_error=NULL,
                  radarr_blocklist_verify_misses=0,
                  sonarr_blocklist_status=NULL,
                  sonarr_blocklist_last_error=NULL,
                  sonarr_blocklist_verify_misses=0
                """,
                (
                    grab.hash, source, grab.history_id, grab.arr_media_id,
                    str(grab.data.get("downloadId") or grab.download_id or "") or None,
                    grab.source_title,
                    str(media.get("title") or "") or None,
                    str(media.get("titleSlug") or "") or None,
                    str(media.get("imdbId") or "") or None,
                    str(media.get("tmdbId") or "") or None,
                    str(media.get("tvdbId") or "") or None,
                    requested_at, deadline_at, attempt_count,
                ),
            )
            self.conn.commit()
            return attempt_count
        except Exception:
            self.conn.rollback()
            raise

    def claim_pending(
        self,
        grab: Grab,
        source: str,
        media: dict[str, Any],
        verification_timeout_sec: int,
        *,
        allow_known: bool = False,
    ) -> bool:
        """Atomically reserve a hash without counting an add attempt.

        A claim is used before an add or while tracking a live but incomplete
        object. Only start_add_attempt() increments the add-attempt counter.
        """
        now_dt = datetime.now(timezone.utc)
        now_text = now_dt.isoformat()
        deadline_text = (now_dt + timedelta(seconds=verification_timeout_sec)).isoformat()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if not allow_known and self.conn.execute(
                "SELECT 1 FROM imports WHERE hash = ?", (grab.hash,)
            ).fetchone():
                self.conn.commit()
                return False

            existing = self.conn.execute(
                "SELECT source, status, next_retry_at FROM pending_adds WHERE hash = ?",
                (grab.hash,),
            ).fetchone()
            if existing:
                if str(existing["source"] or "") != source:
                    self.conn.commit()
                    return False
                status = str(existing["status"] or "")
                if status in {"pending", "failed"}:
                    self.conn.commit()
                    return False
                if status != "retry_wait":
                    self.conn.commit()
                    return False
                due = parse_iso_datetime(existing["next_retry_at"])
                if due is None or due > now_dt:
                    self.conn.commit()
                    return False
                cur = self.conn.execute(
                    """
                    UPDATE pending_adds
                    SET arr_history_id=?, arr_media_id=?, download_id=?, title=?,
                        media_title=COALESCE(?, media_title),
                        title_slug=COALESCE(?, title_slug),
                        imdb_id=COALESCE(?, imdb_id),
                        tmdb_id=COALESCE(?, tmdb_id),
                        tvdb_id=COALESCE(?, tvdb_id),
                        status='pending', requested_at=?, deadline_at=?,
                        next_retry_at=NULL, last_checked_at=NULL,
                        last_status='retry-due-claim', last_error=NULL,
                        missing_observations=0
                    WHERE hash=? AND source=? AND status='retry_wait'
                    """,
                    (
                        grab.history_id, grab.arr_media_id,
                        str(grab.data.get("downloadId") or grab.download_id or "") or None,
                        grab.source_title,
                        str(media.get("title") or "") or None,
                        str(media.get("titleSlug") or "") or None,
                        str(media.get("imdbId") or "") or None,
                        str(media.get("tmdbId") or "") or None,
                        str(media.get("tvdbId") or "") or None,
                        now_text, deadline_text, grab.hash, source,
                    ),
                )
                self.conn.commit()
                return cur.rowcount == 1

            self.conn.execute(
                """
                INSERT INTO pending_adds
                  (hash, source, arr_history_id, arr_media_id, download_id, title,
                   media_title, title_slug, imdb_id, tmdb_id, tvdb_id, requested_at,
                   deadline_at, attempt_count, status, last_checked_at, last_status,
                   last_error, next_retry_at, missing_observations)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending',
                        NULL, 'candidate-claimed', NULL, NULL, 0)
                """,
                (
                    grab.hash, source, grab.history_id, grab.arr_media_id,
                    str(grab.data.get("downloadId") or grab.download_id or "") or None,
                    grab.source_title,
                    str(media.get("title") or "") or None,
                    str(media.get("titleSlug") or "") or None,
                    str(media.get("imdbId") or "") or None,
                    str(media.get("tmdbId") or "") or None,
                    str(media.get("tvdbId") or "") or None,
                    now_text, deadline_text,
                ),
            )
            self.conn.commit()
            return True
        except Exception:
            self.conn.rollback()
            raise

    def release_unsubmitted_claim(self, torrent_hash: str) -> bool:
        """Release only a fresh reservation when preparation failed before any add."""
        with self.conn:
            cur = self.conn.execute(
                """
                DELETE FROM pending_adds
                WHERE hash=? AND status IN ('pending', 'verification_retry_wait') AND attempt_count=0
                  AND last_status='candidate-claimed'
                """,
                (torrent_hash,),
            )
        return cur.rowcount == 1

    def start_add_attempt(
        self, torrent_hash: str, max_attempts: int, verification_timeout_sec: int,
    ) -> int:
        """Count an actual add submission, never a read-only get or reservation."""
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        deadline_text = (now + timedelta(seconds=verification_timeout_sec)).isoformat()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET attempt_count=attempt_count+1, requested_at=?, deadline_at=?,
                    last_checked_at=NULL, last_status='add-request-started',
                    last_error=NULL, next_retry_at=NULL, missing_observations=0
                WHERE hash=? AND status='pending' AND attempt_count < ?
                """,
                (now_text, deadline_text, torrent_hash, max_attempts),
            )
            if cur.rowcount != 1:
                return 0
            row = self.conn.execute(
                "SELECT attempt_count FROM pending_adds WHERE hash=?", (torrent_hash,)
            ).fetchone()
            return int(row["attempt_count"])

    def record_missing_observation(self, torrent_hash: str, reason: str) -> int:
        """Record one consecutive 404 observation for an already-pending hash."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET missing_observations=missing_observations+1,
                    last_checked_at=?, last_status='action-get-404', last_error=?
                WHERE hash=? AND status IN ('pending', 'verification_retry_wait')
                """,
                (iso_now(), reason[:1000], torrent_hash),
            )
            row = self.conn.execute(
                "SELECT missing_observations FROM pending_adds WHERE hash=?",
                (torrent_hash,),
            ).fetchone()
        return int(row["missing_observations"]) if row else 0

    def update_pending_media(self, torrent_hash: str, media: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET media_title=COALESCE(?, media_title),
                    title_slug=COALESCE(?, title_slug),
                    imdb_id=COALESCE(?, imdb_id),
                    tmdb_id=COALESCE(?, tmdb_id),
                    tvdb_id=COALESCE(?, tvdb_id)
                WHERE hash=?
                """,
                (
                    str(media.get("title") or "") or None,
                    str(media.get("titleSlug") or "") or None,
                    str(media.get("imdbId") or "") or None,
                    str(media.get("tmdbId") or "") or None,
                    str(media.get("tvdbId") or "") or None,
                    torrent_hash,
                ),
            )

    def metadata_activation_attempt(self, torrent_hash: str) -> int | None:
        row = self.conn.execute(
            "SELECT metadata_activation_attempt FROM pending_adds WHERE hash = ?",
            (torrent_hash,),
        ).fetchone()
        return as_int(row["metadata_activation_attempt"]) if row is not None else None

    def mark_metadata_activation_attempt(self, torrent_hash: str, attempt_count: int) -> bool:
        """Atomically allow one DB-only metadata activation request per verification attempt."""
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET metadata_activation_attempt = ?, last_checked_at = ?,
                    last_status = 'metadata-activation-requested'
                WHERE hash = ? AND status = 'pending' AND attempt_count = ?
                  AND (metadata_activation_attempt IS NULL OR metadata_activation_attempt != ?)
                """,
                (attempt_count, iso_now(), torrent_hash, attempt_count, attempt_count),
            )
        return cur.rowcount == 1

    def observe_pending(
        self,
        torrent_hash: str,
        observed_status: str,
        error: str | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET last_checked_at = ?, last_status = ?, last_error = COALESCE(?, last_error),
                    missing_observations = 0
                WHERE hash = ? AND status IN ('pending', 'verification_retry_wait')
                """,
                (iso_now(), observed_status[:200], error[:1000] if error else None, torrent_hash),
            )

    def resume_verification(self, torrent_hash: str, verification_timeout_sec: int, observed_status: str) -> None:
        """Resume observation of an already-present hash without resending its magnet."""
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=verification_timeout_sec)).isoformat()
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET status = 'pending', deadline_at = ?, last_checked_at = ?,
                    last_status = ?, last_error = NULL, next_retry_at = NULL,
                    missing_observations = 0,
                    notification_attempted_at = NULL,
                    radarr_blocklist_status = NULL,
                    radarr_blocklist_last_error = NULL,
                    radarr_blocklist_verify_misses = 0,
                     sonarr_blocklist_status = NULL,
                     sonarr_blocklist_last_error = NULL,
                     sonarr_blocklist_verify_misses = 0
                WHERE hash = ? AND status IN ('pending', 'retry_wait', 'verification_retry_wait')
                """,
                (deadline, iso_now(), observed_status[:200], torrent_hash),
            )

    def fail_pending(
        self,
        torrent_hash: str,
        reason: str,
        max_attempts: int,
        retry_backoff_sec: int,
        *,
        permanent: bool = False,
        terminal_reason: str | None = None,
    ) -> str:
        row = self.conn.execute(
            "SELECT attempt_count FROM pending_adds WHERE hash = ?", (torrent_hash,)
        ).fetchone()
        if row is None:
            return "missing"
        attempts = int(row["attempt_count"])
        retry = not permanent and attempts < max_attempts
        status = "retry_wait" if retry else "failed"
        if retry:
            backoff = min(3600, retry_backoff_sec * (2 ** max(0, attempts - 1)))
            next_retry_at = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
        else:
            next_retry_at = None
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET status = ?, last_checked_at = ?, last_status = 'verification-failed',
                    last_error = ?, next_retry_at = ?, verification_started_at = NULL,
                    terminal_reason = ?
                WHERE hash = ?
                """,
                (
                    status, iso_now(), reason[:1000], next_retry_at,
                    terminal_reason or ("add_attempts_exhausted" if status == "failed" and not permanent else None),
                    torrent_hash,
                ),
            )
        return status

    def recover_interrupted_verifications(self, source: str) -> int:
        """Release windows left marked active by a process that exited unexpectedly.

        An interrupted window is resumed from scratch next run and does not consume
        one of the three verification attempts.
        """
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET verification_started_at = NULL,
                    last_checked_at = ?,
                    last_status = 'verification-interrupted-recovered'
                WHERE source = ? AND status = 'pending'
                  AND verification_started_at IS NOT NULL
                """,
                (iso_now(), source),
            )
        return cur.rowcount

    def recover_abandoned_verification_slots(self, instance_id: str) -> int:
        """Recover abandoned leases only after this profile acquired ProcessLock.

        ProcessLock is held for the complete run. A second live process for the
        same profile cannot enter startup reconciliation, so any occupied rows
        owned by this profile after lock acquisition belong to an exited run.
        """
        owner = str(instance_id).strip()
        if not owner:
            raise ValueError("instance_id must not be empty")
        now = iso_now()
        recovered = 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            abandoned = self.conn.execute(
                """SELECT slot_no, torrent_hash, retire_when_free
                   FROM verification_slots
                   WHERE instance_id = ? AND status = 'occupied'
                   ORDER BY slot_no""",
                (owner,),
            ).fetchall()
            for row in abandoned:
                torrent_hash = str(row["torrent_hash"] or "")
                if torrent_hash:
                    self.conn.execute(
                        """UPDATE pending_adds
                           SET verification_started_at = NULL,
                               last_checked_at = ?,
                               last_status = 'verification-worker-interrupted-recovered'
                           WHERE hash = ? AND source = ? AND status = 'pending'""",
                        (now, torrent_hash, owner),
                    )
                if int(row["retire_when_free"] or 0):
                    self.conn.execute(
                        "DELETE FROM verification_slots WHERE instance_id = ? AND slot_no = ?",
                        (owner, int(row["slot_no"])),
                    )
                else:
                    self.conn.execute(
                        """UPDATE verification_slots
                           SET status = 'free', torrent_hash = NULL,
                               claim_token = NULL, run_id = NULL,
                               lease_started_at = NULL, heartbeat_at = NULL
                           WHERE instance_id = ? AND slot_no = ?""",
                        (owner, int(row["slot_no"])),
                    )
                recovered += 1
            self.conn.commit()
            return recovered
        except Exception:
            self.conn.rollback()
            raise

    def reconcile_verification_slots(self, instance_id: str, desired_slots: int) -> None:
        """Resize only this profile's slot rows to its configured quota.

        Occupied excess rows are marked draining and remain reserved for their
        current worker. They are deleted only when that worker releases them.
        """
        owner = str(instance_id).strip()
        desired = int(desired_slots)
        if not owner:
            raise ValueError("instance_id must not be empty")
        if desired < 1:
            raise ValueError("desired_slots must be at least 1")

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # When a profile's quota increases, slots now inside its configured
            # range cease to be excess; all other profile rows remain untouched.
            self.conn.execute(
                """UPDATE verification_slots SET retire_when_free = 0
                   WHERE instance_id = ? AND slot_no <= ?""",
                (owner, desired),
            )
            for slot_no in range(1, desired + 1):
                self.conn.execute(
                    """INSERT OR IGNORE INTO verification_slots
                       (instance_id, slot_no, status, retire_when_free)
                       VALUES (?, ?, 'free', 0)""",
                    (owner, slot_no),
                )
            self.conn.execute(
                """DELETE FROM verification_slots
                   WHERE instance_id = ? AND slot_no > ? AND status = 'free'""",
                (owner, desired),
            )
            self.conn.execute(
                """UPDATE verification_slots SET retire_when_free = 1
                   WHERE instance_id = ? AND slot_no > ? AND status = 'occupied'""",
                (owner, desired),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def claim_verification_slot(
        self, instance_id: str, torrent_hash: str, run_id: str,
    ) -> tuple[int, str] | str:
        """Atomically claim one free slot belonging only to instance_id.

        Returns (slot_no, claim_token), 'already_claimed' for a hash active in
        any profile, or 'no_free_slot' when this profile has no usable slot.
        """
        owner = str(instance_id).strip()
        torrent_hash = str(torrent_hash).strip().lower()
        if not owner or not torrent_hash:
            raise ValueError("instance_id and torrent_hash must not be empty")

        now = iso_now()
        claim_token = uuid.uuid4().hex
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing_hash = self.conn.execute(
                """SELECT instance_id, slot_no FROM verification_slots
                   WHERE status = 'occupied' AND torrent_hash = ?""",
                (torrent_hash,),
            ).fetchone()
            if existing_hash is not None:
                self.conn.commit()
                return "already_claimed"

            # Occupied draining rows still consume concurrency until their
            # current workers finish. Otherwise a quota decrease could admit
            # replacement work into a freed low-numbered row while excess
            # workers are still draining, temporarily exceeding the new quota.
            active_capacity = self.conn.execute(
                """SELECT COUNT(*) FROM verification_slots
                   WHERE instance_id = ? AND retire_when_free = 0""",
                (owner,),
            ).fetchone()[0]
            occupied_count = self.conn.execute(
                """SELECT COUNT(*) FROM verification_slots
                   WHERE instance_id = ? AND status = 'occupied'""",
                (owner,),
            ).fetchone()[0]
            if int(occupied_count) >= int(active_capacity):
                self.conn.commit()
                return "no_free_slot"

            free_slot = self.conn.execute(
                """SELECT slot_no FROM verification_slots
                   WHERE instance_id = ? AND status = 'free'
                     AND retire_when_free = 0
                   ORDER BY slot_no LIMIT 1""",
                (owner,),
            ).fetchone()
            if free_slot is None:
                self.conn.commit()
                return "no_free_slot"

            slot_no = int(free_slot["slot_no"])
            cur = self.conn.execute(
                """UPDATE verification_slots
                   SET status = 'occupied', torrent_hash = ?, claim_token = ?,
                       run_id = ?, lease_started_at = ?, heartbeat_at = ?
                   WHERE instance_id = ? AND slot_no = ?
                     AND status = 'free' AND retire_when_free = 0""",
                (torrent_hash, claim_token, str(run_id), now, now, owner, slot_no),
            )
            if cur.rowcount != 1:
                self.conn.rollback()
                return "no_free_slot"
            self.conn.commit()
            return slot_no, claim_token
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return "already_claimed"
        except Exception:
            self.conn.rollback()
            raise

    def heartbeat_verification_slot(
        self, instance_id: str, slot_no: int, claim_token: str,
    ) -> bool:
        with self.conn:
            cur = self.conn.execute(
                """UPDATE verification_slots SET heartbeat_at = ?
                   WHERE instance_id = ? AND slot_no = ?
                     AND status = 'occupied' AND claim_token = ?""",
                (iso_now(), instance_id, int(slot_no), claim_token),
            )
        return cur.rowcount == 1

    def release_verification_slot(
        self, instance_id: str, slot_no: int, claim_token: str,
    ) -> bool:
        """Release only a matching owned lease; delete it when draining."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                """SELECT retire_when_free FROM verification_slots
                   WHERE instance_id = ? AND slot_no = ?
                     AND status = 'occupied' AND claim_token = ?""",
                (instance_id, int(slot_no), claim_token),
            ).fetchone()
            if row is None:
                self.conn.commit()
                return False
            if int(row["retire_when_free"] or 0):
                self.conn.execute(
                    "DELETE FROM verification_slots WHERE instance_id = ? AND slot_no = ?",
                    (instance_id, int(slot_no)),
                )
            else:
                self.conn.execute(
                    """UPDATE verification_slots
                       SET status = 'free', torrent_hash = NULL, claim_token = NULL,
                           run_id = NULL, lease_started_at = NULL, heartbeat_at = NULL
                       WHERE instance_id = ? AND slot_no = ? AND claim_token = ?""",
                    (instance_id, int(slot_no), claim_token),
                )
            self.conn.commit()
            return True
        except Exception:
            self.conn.rollback()
            raise

    def verification_slot_counts(self, instance_id: str) -> tuple[int, int]:
        """Return (occupied, available-free) counts for exactly one profile."""
        row = self.conn.execute(
            """SELECT
                 SUM(CASE WHEN status = 'occupied' THEN 1 ELSE 0 END) AS occupied,
                 SUM(CASE WHEN status = 'free' AND retire_when_free = 0 THEN 1 ELSE 0 END) AS free
               FROM verification_slots WHERE instance_id = ?""",
            (instance_id,),
        ).fetchone()
        return int(row["occupied"] or 0), int(row["free"] or 0)

    def begin_verification_window(self, torrent_hash: str) -> str:
        """Persist the beginning of one bounded FileStats observation window."""
        now = iso_now()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET status = 'pending', verification_started_at = ?,
                    last_checked_at = ?, last_status = 'verification-window-started'
                WHERE hash = ? AND status IN ('pending', 'verification_retry_wait')
                """,
                (now, now, torrent_hash),
            )
        return now if cur.rowcount == 1 else ""

    def defer_verification(
        self, torrent_hash: str, status: str, error: str | None = None,
    ) -> None:
        """Release an active window without consuming a torrent-verification attempt."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET verification_started_at = NULL, last_checked_at = ?,
                    last_status = ?, last_error = COALESCE(?, last_error)
                WHERE hash = ? AND status = 'pending'
                """,
                (iso_now(), status[:200], error[:1000] if error else None, torrent_hash),
            )

    def complete_verification_timeout(
        self, torrent_hash: str, retry_backoff_sec: int,
        max_attempts: int = MAX_VERIFICATION_ATTEMPTS,
    ) -> tuple[str, int]:
        """Charge one expired verification window; the worker then releases its slot."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                """
                SELECT verification_attempt_count FROM pending_adds
                WHERE hash = ? AND status = 'pending'
                """,
                (torrent_hash,),
            ).fetchone()
            if row is None:
                self.conn.commit()
                return "missing", 0
            attempts = int(row["verification_attempt_count"] or 0) + 1
            status = "failed" if attempts >= max_attempts else "verification_retry_wait"
            terminal_reason = "verification_attempts_exhausted" if status == "failed" else None
            next_retry_at = (
                (datetime.now(timezone.utc) + timedelta(seconds=retry_backoff_sec)).isoformat()
                if status == "verification_retry_wait" else None
            )
            self.conn.execute(
                """
                UPDATE pending_adds
                SET verification_attempt_count = ?, status = ?,
                    verification_started_at = NULL, last_checked_at = ?,
                    last_status = ?, last_error = ?,
                    terminal_reason = ?, next_retry_at = ?,
                    notification_attempted_at = CASE WHEN ? = 'failed' THEN NULL
                                                      ELSE notification_attempted_at END,
                    radarr_blocklist_status = CASE WHEN ? = 'failed' THEN NULL
                                                   ELSE radarr_blocklist_status END,
                    sonarr_blocklist_status = CASE WHEN ? = 'failed' THEN NULL
                                                   ELSE sonarr_blocklist_status END
                WHERE hash = ?
                """,
                (
                    attempts, status, iso_now(),
                    "verification-attempts-exhausted" if status == "failed" else "verification-timeout-deferred",
                    "FileStats did not become usable during the bounded verification window",
                    terminal_reason, next_retry_at, status, status, status, torrent_hash,
                ),
            )
            self.conn.commit()
            return status, attempts
        except Exception:
            self.conn.rollback()
            raise

    def defer_add_service_error(self, torrent_hash: str, reason: str) -> None:
        """Undo an add count when TorrServer definitively rejected the API request itself."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE pending_adds
                SET attempt_count = MAX(0, attempt_count - 1),
                    status = 'pending', verification_started_at = NULL,
                    last_checked_at = ?, last_status = 'add-service-error',
                    last_error = ?, next_retry_at = NULL
                WHERE hash = ? AND status = 'pending'
                """,
                (iso_now(), reason[:1000], torrent_hash),
            )

    def confirm_pending(
        self, torrent_hash: str, record: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Persist validated FileStats and promote the pending hash atomically.

        The FileStats row is committed before the caller can issue action=drop.
        If serialization or SQLite persistence fails, the transaction rolls back
        and the pending row remains available for a later verification run.
        """
        files = normalized_file_stats(record, torrent_hash)
        files_json = json.dumps(
            files, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        files_sha256 = hashlib.sha256(files_json.encode("utf-8")).hexdigest()
        captured_at = iso_now()

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT * FROM pending_adds WHERE hash = ?", (torrent_hash,)
            ).fetchone()
            if row is None:
                self.conn.rollback()
                return None
            value = dict(row)

            self.conn.execute(
                """
                INSERT INTO torrent_file_stats
                  (hash, schema_version, files_json, files_sha256, captured_at,
                   cache_drop_status, cache_drop_attempt_count, cache_drop_started_at,
                   cache_drop_last_attempt_at, cache_drop_next_retry_at,
                   cache_drop_last_error, cache_dropped_at)
                VALUES (?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, NULL, NULL, NULL)
                ON CONFLICT(hash) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    files_json = excluded.files_json,
                    files_sha256 = excluded.files_sha256,
                    captured_at = excluded.captured_at,
                    cache_drop_status = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN 'in_progress' ELSE 'pending' END,
                    cache_drop_attempt_count = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN torrent_file_stats.cache_drop_attempt_count ELSE 0 END,
                    cache_drop_started_at = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN torrent_file_stats.cache_drop_started_at ELSE NULL END,
                    cache_drop_last_attempt_at = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN torrent_file_stats.cache_drop_last_attempt_at ELSE NULL END,
                    cache_drop_next_retry_at = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN torrent_file_stats.cache_drop_next_retry_at ELSE NULL END,
                    cache_drop_last_error = CASE
                        WHEN torrent_file_stats.cache_drop_status = 'in_progress'
                        THEN torrent_file_stats.cache_drop_last_error ELSE NULL END,
                    cache_dropped_at = NULL
                """,
                (
                    torrent_hash, FILE_STATS_SCHEMA_VERSION, files_json,
                    files_sha256, captured_at,
                ),
            )
            self.conn.execute(
                """
                INSERT OR IGNORE INTO imports
                  (hash, imported_at, source, arr_history_id, arr_media_id, download_id,
                   title, imdb_id, tmdb_id, tvdb_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    value["hash"], captured_at, value["source"], value["arr_history_id"],
                    value["arr_media_id"], value["download_id"], value["title"],
                    value["imdb_id"], value["tmdb_id"], value["tvdb_id"],
                ),
            )
            self.conn.execute("DELETE FROM pending_adds WHERE hash = ?", (torrent_hash,))
            self.conn.commit()
            return value
        except Exception:
            self.conn.rollback()
            raise

    def clear_pending_for_imported(self, torrent_hash: str) -> None:
        """Remove a stale competing claim for a hash already confirmed by another profile."""
        with self.conn:
            self.conn.execute(
                """
                DELETE FROM pending_adds
                WHERE hash = ?
                  AND EXISTS (SELECT 1 FROM imports WHERE imports.hash = pending_adds.hash)
                """,
                (torrent_hash,),
            )

    def pending_cache_drop_hashes(self, limit: int = MAX_PENDING_CACHE_DROPS_PER_RUN) -> list[str]:
        now = iso_now()
        stale_before = (
            datetime.now(timezone.utc) - timedelta(seconds=CACHE_DROP_STALE_SEC)
        ).isoformat()
        rows = self.conn.execute(
            """
            SELECT hash
            FROM torrent_file_stats
            WHERE
                (cache_drop_status = 'pending'
                 AND (cache_drop_next_retry_at IS NULL OR cache_drop_next_retry_at <= ?))
                OR
                (cache_drop_status = 'in_progress' AND cache_drop_started_at < ?)
            ORDER BY captured_at, hash
            LIMIT ?
            """,
            (now, stale_before, max(0, int(limit))),
        ).fetchall()
        return [str(row["hash"]) for row in rows]

    def claim_cache_drop(self, torrent_hash: str) -> bool:
        now = iso_now()
        stale_before = (
            datetime.now(timezone.utc) - timedelta(seconds=CACHE_DROP_STALE_SEC)
        ).isoformat()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE torrent_file_stats
                SET cache_drop_status = 'in_progress',
                    cache_drop_attempt_count = cache_drop_attempt_count + 1,
                    cache_drop_started_at = ?,
                    cache_drop_last_attempt_at = ?,
                    cache_drop_last_error = NULL
                WHERE hash = ?
                  AND (
                    (cache_drop_status = 'pending'
                     AND (cache_drop_next_retry_at IS NULL OR cache_drop_next_retry_at <= ?))
                    OR
                    (cache_drop_status = 'in_progress' AND cache_drop_started_at < ?)
                  )
                """,
                (now, now, torrent_hash, now, stale_before),
            )
        return cur.rowcount == 1

    def complete_cache_drop(self, torrent_hash: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE torrent_file_stats
                SET cache_drop_status = 'dropped',
                    cache_drop_started_at = NULL,
                    cache_drop_next_retry_at = NULL,
                    cache_drop_last_error = NULL,
                    cache_dropped_at = ?
                WHERE hash = ? AND cache_drop_status = 'in_progress'
                """,
                (iso_now(), torrent_hash),
            )

    def defer_cache_drop(self, torrent_hash: str, error: str) -> None:
        now = datetime.now(timezone.utc)
        retry_at = (now + timedelta(seconds=CACHE_DROP_RETRY_DELAY_SEC)).isoformat()
        with self.conn:
            self.conn.execute(
                """
                UPDATE torrent_file_stats
                SET cache_drop_status = 'pending',
                    cache_drop_started_at = NULL,
                    cache_drop_next_retry_at = ?,
                    cache_drop_last_error = ?
                WHERE hash = ? AND cache_drop_status = 'in_progress'
                """,
                (retry_at, str(error).replace("\n", " ")[:1000], torrent_hash),
            )

    def rearm_failed_for_new_grab(
        self, grab: Grab, source: str, verification_timeout_sec: int,
    ) -> bool:
        """Re-arm a terminal failure only for a newer Radarr Grab of the same hash."""
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        deadline_text = (now + timedelta(seconds=verification_timeout_sec)).isoformat()
        download_id = str(grab.data.get("downloadId") or grab.download_id or "") or None
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET arr_history_id = ?, arr_media_id = ?, download_id = ?, title = ?,
                    requested_at = ?, deadline_at = ?, attempt_count = 0,
                    metadata_activation_attempt = NULL,
                    verification_attempt_count = 0, verification_started_at = NULL,
                    terminal_reason = NULL,
                    status = 'retry_wait', last_checked_at = NULL,
                    last_status = 'new-radarr-grab', last_error = NULL,
                    next_retry_at = ?,
                    notification_attempted_at = NULL, notification_attempt_count = 0,
                    notification_next_retry_at = NULL, notification_last_error = NULL,
                    seerr_watchlist_status = NULL, seerr_watchlist_last_error = NULL,
                    seerr_watchlist_error_fingerprint = NULL,
                    seerr_watchlist_error_notified_fingerprint = NULL,
                    seerr_watchlist_warning_notified_at = NULL,
                    radarr_blocklist_status = NULL, radarr_blocklist_last_error = NULL,
                    radarr_blocklist_verify_misses = 0,
                     sonarr_blocklist_status = NULL,
                     sonarr_blocklist_last_error = NULL,
                     sonarr_blocklist_verify_misses = 0
                WHERE hash = ? AND source = ? AND status = 'failed'
                  AND COALESCE(arr_history_id, 0) < ?
                """,
                (
                    grab.history_id, grab.arr_media_id, download_id, grab.source_title,
                    now_text, deadline_text, now_text, grab.hash, source, grab.history_id,
                ),
            )
        return cur.rowcount == 1

    def requeue_failed(self, source: str) -> int:
        """Explicitly re-arm exhausted, never-confirmed attempts for operator-directed retry."""
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE pending_adds
                SET status = 'retry_wait', attempt_count = 0, next_retry_at = ?,
                    metadata_activation_attempt = NULL,
                    verification_attempt_count = 0, verification_started_at = NULL,
                    terminal_reason = NULL,
                    last_error = 'Manually re-queued with --retry-failed',
                    notification_attempted_at = NULL,
                    seerr_watchlist_status = NULL,
                    seerr_watchlist_last_error = NULL,
                    seerr_watchlist_error_fingerprint = NULL,
                    seerr_watchlist_error_notified_fingerprint = NULL,
                    seerr_watchlist_warning_notified_at = NULL,
                    radarr_blocklist_status = NULL,
                    radarr_blocklist_last_error = NULL,
                    radarr_blocklist_verify_misses = 0,
                     sonarr_blocklist_status = NULL,
                     sonarr_blocklist_last_error = NULL,
                     sonarr_blocklist_verify_misses = 0
                WHERE source = ? AND status = 'failed'
                """,
                (iso_now(), source),
            )
        return cur.rowcount

    def radarr_blocklist_candidates(self, source: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM pending_adds
            WHERE source = ? AND status = 'failed'
              AND (radarr_blocklist_status IS NULL
                   OR radarr_blocklist_status IN ('retry', 'request_started', 'verify_pending'))
            ORDER BY requested_at
            """,
            (source,),
        ).fetchall()
        return [dict(row) for row in rows]

    def set_radarr_blocklist_state(
        self,
        torrent_hash: str,
        status: str,
        *,
        error: str | None = None,
        verify_misses: int | None = None,
    ) -> None:
        with self.conn:
            if verify_misses is None:
                self.conn.execute(
                    """
                    UPDATE pending_adds
                    SET radarr_blocklist_status = ?, radarr_blocklist_last_error = ?
                    WHERE hash = ?
                    """,
                    (status, error[:1000] if error else None, torrent_hash),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE pending_adds
                    SET radarr_blocklist_status = ?, radarr_blocklist_last_error = ?,
                        radarr_blocklist_verify_misses = ?
                    WHERE hash = ?
                    """,
                    (status, error[:1000] if error else None, verify_misses, torrent_hash),
                )

    def sonarr_blocklist_candidates(self, source: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM pending_adds
            WHERE source = ? AND status = 'failed'
              AND (sonarr_blocklist_status IS NULL
                   OR sonarr_blocklist_status IN ('retry', 'request_started', 'verify_pending'))
            ORDER BY requested_at
            """,
            (source,),
        ).fetchall()
        return [dict(row) for row in rows]

    def set_sonarr_blocklist_state(
        self,
        torrent_hash: str,
        status: str,
        *,
        error: str | None = None,
        verify_misses: int | None = None,
    ) -> None:
        with self.conn:
            if verify_misses is None:
                self.conn.execute(
                    """
                    UPDATE pending_adds
                    SET sonarr_blocklist_status = ?, sonarr_blocklist_last_error = ?
                    WHERE hash = ?
                    """,
                    (status, error[:1000] if error else None, torrent_hash),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE pending_adds
                    SET sonarr_blocklist_status = ?, sonarr_blocklist_last_error = ?,
                        sonarr_blocklist_verify_misses = ?
                    WHERE hash = ?
                    """,
                    (status, error[:1000] if error else None, verify_misses, torrent_hash),
                )

    def record_terminal_event(
        self,
        event_key: str,
        source: str,
        arr_type: str,
        category: str,
        arr_media_id: int | None,
        media_title: str | None,
        release_title: str | None,
        title_slug: str | None,
        stage: str,
        reason: str,
        tmdb_id: str | int | None = None,
        tvdb_id: str | int | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO terminal_events
                  (event_key, source, arr_type, category, arr_media_id, media_title,
                   release_title, title_slug, stage, attempt_count, max_attempts,
                   reason, tmdb_id, tvdb_id, created_at, notification_attempted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, NULL)
                """,
                (
                    event_key, source, arr_type, category, arr_media_id, media_title,
                    release_title, title_slug, stage, reason[:1000],
                    str(tmdb_id).strip() if tmdb_id not in (None, "") else None,
                    str(tvdb_id).strip() if tvdb_id not in (None, "") else None,
                    iso_now(),
                ),
            )

    def unnotified_terminal_failures(self, source: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM pending_adds
            WHERE source = ? AND status = 'failed'
              AND notification_attempted_at IS NULL
              AND (notification_next_retry_at IS NULL OR notification_next_retry_at <= ?)
            ORDER BY requested_at
            """,
            (source, iso_now()),
        ).fetchall()
        return [
            {**dict(row), "record_table": "pending_adds", "record_key": str(row["hash"])}
            for row in rows
        ]

    def unnotified_terminal_events(self, source: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM terminal_events
            WHERE source = ? AND notification_attempted_at IS NULL
              AND (notification_next_retry_at IS NULL OR notification_next_retry_at <= ?)
            ORDER BY created_at
            """,
            (source, iso_now()),
        ).fetchall()
        return [
            {**dict(row), "record_table": "terminal_events", "record_key": str(row["event_key"])}
            for row in rows
        ]

    def mark_notification_delivered(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        now = iso_now()
        with self.conn:
            for record in records:
                table = str(record.get("record_table") or "")
                if table == "pending_adds":
                    key_column = "hash"
                elif table == "terminal_events":
                    key_column = "event_key"
                else:
                    raise ValueError("Unknown terminal-notification record table")
                self.conn.execute(
                    f"""
                    UPDATE {table}
                    SET notification_attempted_at = ?,
                        notification_next_retry_at = NULL,
                        notification_last_error = NULL
                    WHERE {key_column} = ? AND source = ?
                    """,
                    (now, str(record.get("record_key") or ""), str(record.get("source") or "")),
                )

    def schedule_notification_retry(self, records: list[dict[str, Any]], error: str) -> int:
        """Durably re-queue undelivered terminal notifications using bounded exponential backoff."""
        longest_delay = 0
        now = datetime.now(timezone.utc)
        with self.conn:
            for record in records:
                table = str(record.get("record_table") or "")
                if table == "pending_adds":
                    key_column = "hash"
                elif table == "terminal_events":
                    key_column = "event_key"
                else:
                    raise ValueError("Unknown terminal-notification record table")
                key = str(record.get("record_key") or "")
                source = str(record.get("source") or "")
                row = self.conn.execute(
                    f"SELECT notification_attempt_count FROM {table} WHERE {key_column} = ? AND source = ?",
                    (key, source),
                ).fetchone()
                if row is None:
                    continue
                attempt = int(row["notification_attempt_count"] or 0) + 1
                delay = notification_delivery_retry_delay(attempt)
                retry_at = (now + timedelta(seconds=delay)).isoformat()
                self.conn.execute(
                    f"""
                    UPDATE {table}
                    SET notification_attempt_count = ?,
                        notification_next_retry_at = ?,
                        notification_last_error = ?
                    WHERE {key_column} = ? AND source = ? AND notification_attempted_at IS NULL
                    """,
                    (attempt, retry_at, safe_notification_text(error, 100), key, source),
                )
                longest_delay = max(longest_delay, delay)
        return longest_delay

    def notification_fingerprint(self, state_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT fingerprint FROM notification_state WHERE state_key = ?",
            (state_key,),
        ).fetchone()
        return str(row["fingerprint"]) if row else None

    def set_notification_fingerprint(self, state_key: str, fingerprint: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO notification_state(state_key, fingerprint, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                  fingerprint=excluded.fingerprint, updated_at=excluded.updated_at
                """,
                (state_key, fingerprint, iso_now()),
            )

    def seerr_watchlist_candidates(self, source: str) -> list[dict[str, Any]]:
        pending = self.conn.execute(
            """
            SELECT 'pending_adds' AS record_table, hash AS record_key, source,
                   title AS release_title, media_title, tmdb_id, tvdb_id,
                   seerr_watchlist_status, seerr_watchlist_last_error,
                   seerr_watchlist_error_fingerprint,
                   seerr_watchlist_error_notified_fingerprint,
                   seerr_watchlist_warning_notified_at
            FROM pending_adds
            WHERE source = ? AND status = 'failed'
            """,
            (source,),
        ).fetchall()
        terminal = self.conn.execute(
            """
            SELECT 'terminal_events' AS record_table, event_key AS record_key, source,
                   release_title, media_title, tmdb_id, tvdb_id,
                   seerr_watchlist_status, seerr_watchlist_last_error,
                   seerr_watchlist_error_fingerprint,
                   seerr_watchlist_error_notified_fingerprint,
                   seerr_watchlist_warning_notified_at
            FROM terminal_events
            WHERE source = ?
            """,
            (source,),
        ).fetchall()
        result = [dict(row) for row in [*pending, *terminal]]
        result.sort(key=lambda row: str(row.get("record_key") or ""))
        return result

    def set_seerr_watchlist_state(
        self,
        record: dict[str, Any],
        status: str,
        *,
        error: str | None = None,
        error_fingerprint: str | None = None,
        clear_notified_error: bool = False,
    ) -> None:
        table = str(record.get("record_table") or "")
        if table == "pending_adds":
            key_column = "hash"
        elif table == "terminal_events":
            key_column = "event_key"
        else:
            raise ValueError("Unknown Seerr Watchlist state table")
        key = str(record.get("record_key") or "")
        if not key:
            raise ValueError("Missing Seerr Watchlist state key")
        with self.conn:
            self.conn.execute(
                f"""
                UPDATE {table}
                SET seerr_watchlist_status = ?,
                    seerr_watchlist_last_error = ?,
                    seerr_watchlist_error_fingerprint = ?,
                    seerr_watchlist_error_notified_fingerprint =
                      CASE WHEN ? THEN NULL ELSE seerr_watchlist_error_notified_fingerprint END
                WHERE {key_column} = ? AND source = ?
                """,
                (status, error[:1000] if error else None, error_fingerprint,
                 1 if clear_notified_error else 0, key, str(record.get("source") or "")),
            )

    def seerr_watchlist_warning_rows(self, source: str) -> list[dict[str, Any]]:
        return [
            row for row in self.seerr_watchlist_candidates(source)
            if row.get("seerr_watchlist_status") in {"added", "already_present"}
            and not row.get("seerr_watchlist_warning_notified_at")
        ]

    def seerr_watchlist_error_rows(self, source: str) -> list[dict[str, Any]]:
        return [
            row for row in self.seerr_watchlist_candidates(source)
            if row.get("seerr_watchlist_status") in {"error", "missing_tmdb_id"}
            and row.get("seerr_watchlist_error_fingerprint")
            and row.get("seerr_watchlist_error_fingerprint")
                != row.get("seerr_watchlist_error_notified_fingerprint")
        ]

    def mark_seerr_watchlist_warnings_notified(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        now = iso_now()
        with self.conn:
            for record in records:
                table = str(record.get("record_table") or "")
                key_column = "hash" if table == "pending_adds" else "event_key" if table == "terminal_events" else ""
                if not key_column:
                    raise ValueError("Unknown Seerr Watchlist state table")
                self.conn.execute(
                    f"UPDATE {table} SET seerr_watchlist_warning_notified_at = ? "
                    f"WHERE {key_column} = ? AND source = ?",
                    (now, str(record.get("record_key") or ""), str(record.get("source") or "")),
                )

    def mark_seerr_watchlist_errors_notified(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        with self.conn:
            for record in records:
                table = str(record.get("record_table") or "")
                key_column = "hash" if table == "pending_adds" else "event_key" if table == "terminal_events" else ""
                if not key_column:
                    raise ValueError("Unknown Seerr Watchlist state table")
                self.conn.execute(
                    f"UPDATE {table} SET seerr_watchlist_error_notified_fingerprint = seerr_watchlist_error_fingerprint "
                    f"WHERE {key_column} = ? AND source = ?",
                    (str(record.get("record_key") or ""), str(record.get("source") or "")),
                )

    def close(self) -> None:
        self.conn.close()


def normalize_url(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def permanent_preparation_error(exc: Exception) -> bool:
    if isinstance(exc, HttpStatusError):
        return 400 <= exc.code < 500 and not is_retryable_http(exc.code)
    match = re.search(r"\bHTTP\s+(\d{3})\b", str(exc), flags=re.IGNORECASE)
    if not match:
        return False
    code = int(match.group(1))
    return 400 <= code < 500 and not is_retryable_http(code)


def arr_card_url(cfg: Config, title_slug: str | None) -> str | None:
    if not cfg.arr_ui_url or not title_slug:
        return None
    parts = urlsplit(cfg.arr_ui_url)
    if parts.scheme not in {"http", "https"} or not parts.netloc or parts.username or parts.password:
        return None
    endpoint = "movie" if cfg.arr_type == "radarr" else "series"
    slug = quote(str(title_slug).strip(), safe="-._~")
    if not slug:
        return None
    base_path = parts.path.rstrip("/")
    path = f"{base_path}/{endpoint}/{slug}" if base_path else f"/{endpoint}/{slug}"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def safe_notification_text(value: Any, max_length: int = 220) -> str:
    text_value = str(value or "").replace("\x00", " ")
    text_value = re.sub(r"(?i)\b(?:api[_-]?key|token|password|authorization)\s*[:=]\s*\S+", "<secret-redacted>", text_value)
    text_value = re.sub(r"(?i)magnet:\?\S+", "<magnet-redacted>", text_value)
    text_value = re.sub(r"https?://\S+", "<URL-redacted>", text_value)
    text_value = re.sub(r"\b[a-fA-F0-9]{40,64}\b", "<hash-redacted>", text_value)
    text_value = re.sub(r"\s+", " ", text_value).strip()
    return text_value[:max_length] or "не указана"


def apprise_notify(cfg: Config, title: str, body: str, notify_type: str, tag: str) -> bool:
    if not cfg.notifications_enabled:
        return False
    endpoint = cfg.apprise_url.rstrip("/") + "/notify/" + quote(cfg.apprise_config_key, safe="")
    payload = json.dumps(
        {"title": title, "body": body, "type": notify_type, "tag": tag},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": cfg.user_agent},
        method="POST",
    )
    try:
        with urlopen(request, timeout=cfg.notification_timeout_sec) as response:
            response.read(2048)
            status = int(response.getcode())
        if 200 <= status < 300:
            logging.info("APPRISE_SENT source=%s tag=%s status=%d", cfg.name, tag, status)
            return True
        logging.warning("APPRISE_FAILED source=%s tag=%s http_status=%d", cfg.name, tag, status)
    except HTTPError as exc:
        logging.warning("APPRISE_FAILED source=%s tag=%s http_status=%d", cfg.name, tag, exc.code)
    except Exception as exc:
        # Do not send a notification about notification delivery failures.
        logging.warning(
            "APPRISE_FAILED source=%s tag=%s error_type=%s",
            cfg.name, tag, type(exc).__name__,
        )
    return False


def seerr_error_fingerprint(error: str) -> str:
    normalized = safe_notification_text(error, 800).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def seerr_watchlist_contains(cfg: Config, client: HttpClient, tmdb_id: int, media_type: str) -> bool:
    """Verify a 409 against the local Seerr Watchlist for administrator user ID 1."""
    for page in range(1, 1001):
        url = normalize_url(cfg.seerr_url, f"/api/v1/user/1/watchlist?page={page}")
        response = client.request_json(
            "GET", url, api_key=True,
            retry_count=cfg.retry_count, retry_delay=cfg.retry_delay,
        )
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise ImporterError("Invalid response while verifying Seerr Watchlist duplicate")
        for item in response["results"]:
            if not isinstance(item, dict):
                continue
            requester = item.get("requestedBy")
            requester_id = requester.get("id") if isinstance(requester, dict) else requester
            if as_int(requester_id) != 1:
                continue
            if as_int(item.get("tmdbId")) == tmdb_id and str(
                item.get("mediaType") or item.get("type") or ""
            ).strip().lower() == media_type:
                return True
        total_pages = as_int(response.get("totalPages"))
        if total_pages is not None:
            if page >= max(1, total_pages):
                break
        elif not response["results"] or len(response["results"]) < 20:
            break
    else:
        raise ImporterError("Seerr Watchlist duplicate verification exceeded 1000 pages")
    return False


def _seerr_watchlist_record_error(
    cfg: Config, db: StateDB, record: dict[str, Any], status: str, error: str
) -> None:
    safe_error = safe_notification_text(error, 800)
    fingerprint = seerr_error_fingerprint(safe_error)
    unchanged = (
        record.get("seerr_watchlist_status") == status
        and record.get("seerr_watchlist_error_fingerprint") == fingerprint
    )
    db.set_seerr_watchlist_state(record, status, error=safe_error, error_fingerprint=fingerprint)
    if not unchanged:
        media_title = safe_notification_text(
            record.get("media_title") or record.get("release_title") or "Неизвестный элемент", 160
        )
        logging.error(
            "SEERR_WATCHLIST_FAILED source=%s type=%s title=%r tmdb=%s error=%s",
            cfg.name, cfg.category, media_title, record.get("tmdb_id") or "missing", safe_error,
        )
    else:
        logging.debug(
            "SEERR_WATCHLIST_RETRY source=%s type=%s tmdb=%s status=%s",
            cfg.name, cfg.category, record.get("tmdb_id") or "missing", status,
        )


def _seerr_watchlist_success(
    cfg: Config, db: StateDB, record: dict[str, Any], status: str
) -> None:
    db.set_seerr_watchlist_state(
        record, status, error=None, error_fingerprint=None, clear_notified_error=True,
    )
    logging.info(
        "SEERR_WATCHLIST_%s source=%s type=%s title=%r tmdb=%s",
        "ADDED" if status == "added" else "ALREADY_PRESENT",
        cfg.name, cfg.category,
        safe_notification_text(record.get("media_title") or record.get("release_title") or "Unknown", 160),
        record.get("tmdb_id"),
    )


def process_radarr_blocklist(cfg: Config, arr: HttpClient, db: StateDB) -> None:
    """Use Radarr's native failed-history action to blocklist terminally failed grabs."""
    if cfg.arr_type != "radarr":
        return
    if not cfg.radarr_blocklist_enabled:
        logging.info("RADARR_BLOCKLIST_SKIPPED source=%s reason=disabled", cfg.name)
        return

    def title_key(value: Any) -> str:
        return " ".join(str(value or "").split()).casefold()

    for row in db.radarr_blocklist_candidates(cfg.name):
        torrent_hash = str(row.get("hash") or "").strip().lower()
        media_id = as_int(row.get("arr_media_id"))
        history_id = as_int(row.get("arr_history_id"))
        release_title = str(row.get("title") or "").strip()
        media_title = safe_notification_text(
            row.get("media_title") or row.get("title") or "Unknown", 160
        )
        safe_release_title = safe_notification_text(release_title or "Unknown", 200)
        current_status = str(row.get("radarr_blocklist_status") or "")
        attempt_count = int(row.get("attempt_count") or 0)
        verification_attempt_count = int(row.get("verification_attempt_count") or 0)
        terminal_reason = str(row.get("terminal_reason") or "")
        terminal_eligible = (
            attempt_count >= cfg.max_add_attempts
            or verification_attempt_count >= MAX_VERIFICATION_ATTEMPTS
            or terminal_reason == "permanent_release_rejection"
        )

        # A release-specific permanent rejection or three exhausted FileStats
        # windows is terminal even when fewer than three add calls were needed.
        if current_status not in {"request_started", "verify_pending"} and not terminal_eligible:
            reason = (
                f"configured attempt limit has not been exhausted; "
                f"add attempts {attempt_count}/{cfg.max_add_attempts}, "
                f"FileStats windows {verification_attempt_count}/{MAX_VERIFICATION_ATTEMPTS}"
            )
            db.set_radarr_blocklist_state(
                torrent_hash, "skipped_attempt_limit", error=reason, verify_misses=0
            )
            logging.warning(
                "RADARR_BLOCKLIST_SKIPPED source=%s media_id=%s history_id=%s title=%r release=%r attempts=%d/%d reason=attempt-limit-not-exhausted",
                cfg.name, media_id or "missing", history_id or "missing",
                media_title, safe_release_title, attempt_count, cfg.max_add_attempts,
            )
            continue

        if not torrent_hash or not media_id or not history_id or not release_title:
            reason = "required Radarr history/media/release identity is missing"
            db.set_radarr_blocklist_state(torrent_hash, "failed", error=reason)
            logging.error(
                "RADARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r reason=%s",
                cfg.name, media_id or "missing", history_id or "missing",
                media_title, safe_release_title, reason,
            )
            continue

        # Once a non-idempotent failed-history request may have been sent, never resend
        # it blindly. Radarr's BlocklistResource does not expose the torrent infohash,
        # so recovery can only compare the exact source title for that movie.
        if current_status in {"request_started", "verify_pending"}:
            url = normalize_url(cfg.arr_url, "/api/v3/blocklist/movie") + "?" + urlencode(
                {"movieId": media_id}
            )
            try:
                response = arr.request_json(
                    "GET", url, api_key=True,
                    retry_count=cfg.retry_count, retry_delay=cfg.retry_delay,
                )
                if not isinstance(response, list):
                    raise ImporterError("Radarr movie blocklist response is not an array")
                found = any(
                    isinstance(item, dict)
                    and title_key(item.get("sourceTitle")) == title_key(release_title)
                    for item in response
                )
            except Exception as exc:
                safe_error = safe_notification_text(str(exc), 500)
                db.set_radarr_blocklist_state(
                    torrent_hash, "verify_pending", error=safe_error
                )
                logging.warning(
                    "RADARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r reason=lookup-error error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, safe_error,
                )
                continue

            if found:
                db.set_radarr_blocklist_state(
                    torrent_hash, "already_present", error=None, verify_misses=0
                )
                logging.info(
                    "RADARR_BLOCKLIST_ALREADY_PRESENT source=%s media_id=%s history_id=%s title=%r release=%r evidence=source-title-match_after_ambiguous_request",
                    cfg.name, media_id, history_id, media_title, safe_release_title,
                )
                continue

            misses = int(row.get("radarr_blocklist_verify_misses") or 0) + 1
            if misses >= 3:
                error = (
                    "Radarr accepted no verifiable blocklist evidence after three checks; "
                    "the request result was ambiguous, and it was not resent to avoid duplicate side effects"
                )
                db.set_radarr_blocklist_state(
                    torrent_hash, "failed", error=error, verify_misses=misses
                )
                logging.error(
                    "RADARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r verify_misses=%d error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, misses, error,
                )
            else:
                db.set_radarr_blocklist_state(
                    torrent_hash, "verify_pending", error=row.get("radarr_blocklist_last_error"),
                    verify_misses=misses,
                )
                logging.warning(
                    "RADARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r verify_misses=%d/3",
                    cfg.name, media_id, history_id, media_title, safe_release_title, misses,
                )
            continue

        # Persist the intent before the side effect. If the process dies after the
        # HTTP request, the next run performs a read-only verification instead of
        # sending a second failed-history event that could trigger another search.
        db.set_radarr_blocklist_state(torrent_hash, "request_started", error=None, verify_misses=0)
        url = normalize_url(cfg.arr_url, f"/api/v3/history/failed/{history_id}")
        try:
            arr.request_json("POST", url, api_key=True, retry_count=0)
        except HttpStatusError as exc:
            safe_error = safe_notification_text(str(exc), 500)
            if is_retryable_http(exc.code):
                db.set_radarr_blocklist_state(
                    torrent_hash, "verify_pending", error=safe_error, verify_misses=0
                )
                logging.warning(
                    "RADARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r http_status=%s error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, exc.code, safe_error,
                )
            else:
                db.set_radarr_blocklist_state(torrent_hash, "failed", error=safe_error)
                logging.error(
                    "RADARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r http_status=%s error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, exc.code, safe_error,
                )
            continue
        except Exception as exc:
            safe_error = safe_notification_text(str(exc), 500)
            db.set_radarr_blocklist_state(
                torrent_hash, "verify_pending", error=safe_error, verify_misses=0
            )
            logging.warning(
                "RADARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r error=%s",
                cfg.name, media_id, history_id, media_title, safe_release_title, safe_error,
            )
            continue

        # Radarr handles the failed-history event synchronously and returns only after
        # the native failure/blocklist path has run. No unsupported /blocklist POST is used.
        db.set_radarr_blocklist_state(torrent_hash, "blocked", error=None, verify_misses=0)
        logging.info(
            "RADARR_BLOCKLIST_BLOCKED source=%s media_id=%s history_id=%s title=%r release=%r",
            cfg.name, media_id, history_id, media_title, safe_release_title,
        )


def process_sonarr_blocklist(cfg: Config, arr: HttpClient, db: StateDB) -> None:
    """Use Sonarr's native failed-history action to blocklist terminally failed grabs."""
    if cfg.arr_type != "sonarr":
        return
    if not cfg.sonarr_blocklist_enabled:
        logging.info("SONARR_BLOCKLIST_SKIPPED source=%s reason=disabled", cfg.name)
        return

    def title_key(value: Any) -> str:
        return " ".join(str(value or "").split()).casefold()

    for row in db.sonarr_blocklist_candidates(cfg.name):
        torrent_hash = str(row.get("hash") or "").strip().lower()
        media_id = as_int(row.get("arr_media_id"))
        history_id = as_int(row.get("arr_history_id"))
        release_title = str(row.get("title") or "").strip()
        media_title = safe_notification_text(
            row.get("media_title") or row.get("title") or "Unknown", 160
        )
        safe_release_title = safe_notification_text(release_title or "Unknown", 200)
        current_status = str(row.get("sonarr_blocklist_status") or "")
        attempt_count = int(row.get("attempt_count") or 0)
        verification_attempt_count = int(row.get("verification_attempt_count") or 0)
        terminal_reason = str(row.get("terminal_reason") or "")
        terminal_eligible = (
            attempt_count >= cfg.max_add_attempts
            or verification_attempt_count >= MAX_VERIFICATION_ATTEMPTS
            or terminal_reason == "permanent_release_rejection"
        )

        # A release-specific permanent rejection or three exhausted FileStats
        # windows is terminal even when fewer than three add calls were needed.
        if current_status not in {"request_started", "verify_pending"} and not terminal_eligible:
            reason = (
                f"configured attempt limit has not been exhausted; "
                f"add attempts {attempt_count}/{cfg.max_add_attempts}, "
                f"FileStats windows {verification_attempt_count}/{MAX_VERIFICATION_ATTEMPTS}"
            )
            db.set_sonarr_blocklist_state(
                torrent_hash, "skipped_attempt_limit", error=reason, verify_misses=0
            )
            logging.warning(
                "SONARR_BLOCKLIST_SKIPPED source=%s media_id=%s history_id=%s title=%r release=%r attempts=%d/%d reason=attempt-limit-not-exhausted",
                cfg.name, media_id or "missing", history_id or "missing",
                media_title, safe_release_title, attempt_count, cfg.max_add_attempts,
            )
            continue

        if not torrent_hash or not media_id or not history_id or not release_title:
            reason = "required Sonarr history/media/release identity is missing"
            db.set_sonarr_blocklist_state(torrent_hash, "failed", error=reason)
            logging.error(
                "SONARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r reason=%s",
                cfg.name, media_id or "missing", history_id or "missing",
                media_title, safe_release_title, reason,
            )
            continue

        # Once a non-idempotent failed-history request may have been sent, never resend
        # it blindly. Sonarr's BlocklistResource does not expose the torrent infohash,
        # so recovery can only compare the exact source title for that series.
        if current_status in {"request_started", "verify_pending"}:
            url = normalize_url(cfg.arr_url, "/api/v3/blocklist") + "?" + urlencode(
                {"seriesIds": media_id, "page": 1, "pageSize": 1000}
            )
            try:
                response = arr.request_json(
                    "GET", url, api_key=True,
                    retry_count=cfg.retry_count, retry_delay=cfg.retry_delay,
                )
                # Sonarr exposes a paged resource with the matching entries in "records".
                # Accept a bare list as a defensive compatibility path for older builds.
                if isinstance(response, dict) and isinstance(response.get("records"), list):
                    records = response["records"]
                elif isinstance(response, list):
                    records = response
                else:
                    raise ImporterError("Sonarr blocklist response does not contain a records array")
                found = any(
                    isinstance(item, dict)
                    and title_key(item.get("sourceTitle")) == title_key(release_title)
                    for item in records
                )
            except Exception as exc:
                safe_error = safe_notification_text(str(exc), 500)
                db.set_sonarr_blocklist_state(
                    torrent_hash, "verify_pending", error=safe_error
                )
                logging.warning(
                    "SONARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r reason=lookup-error error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, safe_error,
                )
                continue

            if found:
                db.set_sonarr_blocklist_state(
                    torrent_hash, "already_present", error=None, verify_misses=0
                )
                logging.info(
                    "SONARR_BLOCKLIST_ALREADY_PRESENT source=%s media_id=%s history_id=%s title=%r release=%r evidence=source-title-match_after_ambiguous_request",
                    cfg.name, media_id, history_id, media_title, safe_release_title,
                )
                continue

            misses = int(row.get("sonarr_blocklist_verify_misses") or 0) + 1
            if misses >= 3:
                error = (
                    "Sonarr accepted no verifiable blocklist evidence after three checks; "
                    "the request result was ambiguous, and it was not resent to avoid duplicate side effects"
                )
                db.set_sonarr_blocklist_state(
                    torrent_hash, "failed", error=error, verify_misses=misses
                )
                logging.error(
                    "SONARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r verify_misses=%d error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, misses, error,
                )
            else:
                db.set_sonarr_blocklist_state(
                    torrent_hash, "verify_pending", error=row.get("sonarr_blocklist_last_error"),
                    verify_misses=misses,
                )
                logging.warning(
                    "SONARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r verify_misses=%d/3",
                    cfg.name, media_id, history_id, media_title, safe_release_title, misses,
                )
            continue

        # Persist the intent before the side effect. If the process dies after the
        # HTTP request, the next run performs a read-only verification instead of
        # sending a second failed-history event that could trigger another search.
        db.set_sonarr_blocklist_state(torrent_hash, "request_started", error=None, verify_misses=0)
        url = normalize_url(cfg.arr_url, f"/api/v3/history/failed/{history_id}")
        try:
            arr.request_json("POST", url, api_key=True, retry_count=0)
        except HttpStatusError as exc:
            safe_error = safe_notification_text(str(exc), 500)
            if is_retryable_http(exc.code):
                db.set_sonarr_blocklist_state(
                    torrent_hash, "verify_pending", error=safe_error, verify_misses=0
                )
                logging.warning(
                    "SONARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r http_status=%s error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, exc.code, safe_error,
                )
            else:
                db.set_sonarr_blocklist_state(torrent_hash, "failed", error=safe_error)
                logging.error(
                    "SONARR_BLOCKLIST_FAILED source=%s media_id=%s history_id=%s title=%r release=%r http_status=%s error=%s",
                    cfg.name, media_id, history_id, media_title, safe_release_title, exc.code, safe_error,
                )
            continue
        except Exception as exc:
            safe_error = safe_notification_text(str(exc), 500)
            db.set_sonarr_blocklist_state(
                torrent_hash, "verify_pending", error=safe_error, verify_misses=0
            )
            logging.warning(
                "SONARR_BLOCKLIST_VERIFY_PENDING source=%s media_id=%s history_id=%s title=%r release=%r error=%s",
                cfg.name, media_id, history_id, media_title, safe_release_title, safe_error,
            )
            continue

        # Sonarr handles the failed-history event synchronously and returns only after
        # its native failed-download/blocklist path has run. No unsupported POST is used.
        db.set_sonarr_blocklist_state(torrent_hash, "blocked", error=None, verify_misses=0)
        logging.info(
            "SONARR_BLOCKLIST_BLOCKED source=%s media_id=%s history_id=%s title=%r release=%r",
            cfg.name, media_id, history_id, media_title, safe_release_title,
        )


def process_seerr_watchlist(cfg: Config, db: StateDB) -> None:
    """Mirror terminal TorrServer failures into the administrator's Seerr Watchlist."""
    if not cfg.seerr_watchlist_enabled:
        return
    client = HttpClient(cfg.timeout, cfg.user_agent, api_key=cfg.seerr_api_key)
    records = db.seerr_watchlist_candidates(cfg.name)
    considered = added = already_present = errors = 0

    for record in records:
        status = str(record.get("seerr_watchlist_status") or "")
        if status in {"added", "already_present"}:
            continue
        tmdb_id = as_int(record.get("tmdb_id"))
        if tmdb_id is None or tmdb_id <= 0:
            if status != "missing_tmdb_id":
                _seerr_watchlist_record_error(
                    cfg, db, record, "missing_tmdb_id",
                    "TMDb ID is missing or invalid in arr2torr state; no external lookup was attempted",
                )
                errors += 1
            continue

        media_type = "tv" if cfg.category == "tv" else "movie"
        considered += 1
        try:
            client.request_json(
                "POST", normalize_url(cfg.seerr_url, "/api/v1/watchlist"),
                payload={"tmdbId": tmdb_id, "mediaType": media_type},
                api_key=True, retry_count=cfg.retry_count, retry_delay=cfg.retry_delay,
            )
        except HttpStatusError as exc:
            if exc.code == 409:
                try:
                    present = seerr_watchlist_contains(cfg, client, tmdb_id, media_type)
                except Exception as verify_error:
                    _seerr_watchlist_record_error(
                        cfg, db, record, "error",
                        f"HTTP 409 from Seerr; duplicate verification failed: {verify_error}",
                    )
                    errors += 1
                    continue
                if present:
                    _seerr_watchlist_success(cfg, db, record, "already_present")
                    already_present += 1
                    continue
                _seerr_watchlist_record_error(
                    cfg, db, record, "error",
                    f"HTTP 409 from Seerr but exact item was not found in the administrator Watchlist: {exc.body}",
                )
                errors += 1
                continue
            _seerr_watchlist_record_error(cfg, db, record, "error", f"Seerr POST failed: {exc}")
            errors += 1
            continue
        except Exception as exc:
            _seerr_watchlist_record_error(cfg, db, record, "error", f"Seerr POST failed: {exc}")
            errors += 1
            continue

        _seerr_watchlist_success(cfg, db, record, "added")
        added += 1

    logging.info(
        "SEERR_WATCHLIST_SUMMARY source=%s candidates=%d requests=%d added=%d already_present=%d errors=%d",
        cfg.name, len(records), considered, added, already_present, errors,
    )


def notification_delivery_retry_delay(attempt: int) -> int:
    # Retry delivery independently from torrent adds. The systemd timer may make
    # actual retries less frequent; state survives restarts and an Apprise outage.
    delays = (60, 300, 900, 1800, 3600)
    return delays[min(max(1, int(attempt)) - 1, len(delays) - 1)]


def human_failure_reason(value: Any) -> str:
    raw = str(value or "").strip()
    lowered = raw.lower()
    http = re.search(r"\bHTTP\s+(\d{3})\b", raw, flags=re.IGNORECASE)
    code = int(http.group(1)) if http else None

    if code == 410 and ("download url" in lowered or "resolving" in lowered):
        return "ссылка на выбранную раздачу больше недоступна (HTTP 410); запрос добавления в TorrServer не выполнялся"
    if code in {401, 403}:
        return f"сервис отклонил запрос из-за авторизации (HTTP {code})"
    if code == 404 and ("download" in lowered or "url" in lowered):
        return "ссылка на выбранную раздачу не найдена (HTTP 404)"
    if "verification deadline expired" in lowered:
        if "absent-from-list" in lowered:
            return "TorrServer не подтвердил появление раздачи в своём списке за отведённое время"
        return "TorrServer не подтвердил готовность раздачи за отведённое время"
    if "connection refused" in lowered:
        return "не удалось подключиться к TorrServer: соединение отклонено"
    if "timed out" in lowered or "timeout" in lowered:
        if "download url" in lowered or "resolve" in lowered:
            return "истекло время ожидания при получении ссылки на раздачу"
        return "истекло время ожидания ответа от TorrServer"
    if "name or service not known" in lowered or "temporary failure in name resolution" in lowered:
        return "не удалось определить адрес одного из сервисов"
    if code is not None:
        return f"сервис вернул HTTP {code}"
    return safe_notification_text(raw, 180)


def human_seerr_error(value: Any) -> str:
    raw = str(value or "").strip()
    lowered = raw.lower()
    http = re.search(r"\bHTTP\s+(\d{3})\b", raw, flags=re.IGNORECASE)
    code = int(http.group(1)) if http else None
    if code in {401, 403}:
        return f"Seerr отклонил авторизацию (HTTP {code})"
    if code is not None and code >= 500:
        return f"Seerr временно недоступен (HTTP {code}); arr2torr повторит регистрацию"
    if "timeout" in lowered or "timed out" in lowered or "urlerror" in lowered:
        return "Seerr не ответил; arr2torr повторит регистрацию"
    return safe_notification_text(raw, 160)


def terminal_notification_block(cfg: Config, row: dict[str, Any], *, preparation: bool = False) -> str:
    media_title = safe_notification_text(
        row.get("media_title") or row.get("title") or row.get("release_title") or "Неизвестное медиа",
        160,
    )
    release_title = safe_notification_text(row.get("release_title") or row.get("title") or "", 200)
    media_label = "Фильм" if cfg.category == "movie" else "Сериал"
    lines = [f"{media_label}: {media_title}"]
    if release_title and release_title != media_title:
        lines.append(f"Выбранная раздача: {release_title}")

    lines.append("Не удалось добавить выбранную раздачу в TorrServer.")
    reason = row.get("reason") if preparation else (row.get("reason") or row.get("last_error"))
    lines.append(f"Причина: {human_failure_reason(reason)}")

    if not preparation:
        attempts = int(row.get("attempt_count") or 0)
        verification_attempts = int(row.get("verification_attempt_count") or 0)
        terminal_reason = str(row.get("terminal_reason") or "")
        if terminal_reason == "verification_attempts_exhausted":
            lines.append(
                f"Файловая структура не получена за {verification_attempts} попытки "
                f"проверки (максимум {MAX_VERIFICATION_ATTEMPTS}); "
                f"запросов добавления было {attempts}."
            )
        elif terminal_reason == "permanent_release_rejection":
            lines.append("TorrServer отклонил данные этой раздачи как некорректные.")
        else:
            lines.append(f"Автоматические попытки закончились ({attempts} из {cfg.max_add_attempts}).")

    arr_label = "Radarr" if cfg.arr_type == "radarr" else "Sonarr"
    lines.append(f"Советуем выбрать другую раздачу в {arr_label} и нажать Grab.")

    if cfg.seerr_watchlist_enabled:
        status = str(row.get("seerr_watchlist_status") or "")
        if status == "added":
            lines.append(f"{media_label} добавлен в Watchlist администратора Seerr." if cfg.category == "movie" else "Сериал добавлен в Watchlist администратора Seerr.")
        elif status == "already_present":
            lines.append(f"{media_label} уже есть в Watchlist администратора Seerr." if cfg.category == "movie" else "Сериал уже есть в Watchlist администратора Seerr.")
        elif status == "missing_tmdb_id":
            lines.append(f"Не удалось добавить {media_label.lower()} в Watchlist Seerr: в данных нет TMDb ID.")
        elif status == "error":
            seerr_error = human_seerr_error(row.get("seerr_watchlist_last_error"))
            lines.append(f"Не удалось добавить {media_label.lower()} в Watchlist Seerr: {seerr_error}.")
        else:
            lines.append(f"Не удалось проверить статус {media_label.lower()} в Watchlist Seerr; arr2torr попробует снова.")

    link = arr_card_url(cfg, row.get("title_slug"))
    if link:
        lines.append(f"Карточка в {arr_label}: {link}")
    # The configured blocklist result is deliberately the final item in the alert.
    blocklist_label = "Radarr" if cfg.arr_type == "radarr" else "Sonarr"
    blocklist_enabled = (
        cfg.radarr_blocklist_enabled if cfg.arr_type == "radarr"
        else cfg.sonarr_blocklist_enabled
    )
    state_prefix = "radarr" if cfg.arr_type == "radarr" else "sonarr"
    blocklist_status = str(row.get(f"{state_prefix}_blocklist_status") or "")
    if not preparation and blocklist_enabled:
        blocklist_error = safe_notification_text(
            row.get(f"{state_prefix}_blocklist_last_error") or "", 120
        )
        if blocklist_status == "blocked":
            if cfg.arr_type == "radarr":
                lines.append("Блок-лист Radarr: релиз добавлен; Radarr сможет исключить эту раздачу при дальнейшем поиске.")
            else:
                lines.append("Блок-лист Sonarr: команда принята; Sonarr сможет исключить эту раздачу при дальнейшем поиске.")
        elif blocklist_status == "already_present":
            lines.append(f"Блок-лист {blocklist_label}: запись с таким названием релиза уже найдена; точный infohash через API подтвердить нельзя.")
        elif blocklist_status in {"request_started", "verify_pending", "retry"}:
            lines.append(f"Блок-лист {blocklist_label}: команда отправлена или её результат пока не подтверждён; импортёр проверяет результат и не отправляет повторную команду автоматически.")
            if blocklist_error:
                lines.append(f"Проверка блок-листа: {blocklist_error}")
        elif blocklist_status == "failed":
            lines.append(f"Блок-лист {blocklist_label}: не удалось подтвердить блокировку этой раздачи.")
            if blocklist_error:
                lines.append(f"Причина блокировки: {blocklist_error}")
        elif blocklist_status == "legacy_skipped":
            lines.append(f"Блок-лист {blocklist_label}: эта ошибка относится к периоду до обновления; автоматическая блокировка задним числом не выполнялась.")
        elif blocklist_status == "skipped_attempt_limit":
            lines.append(f"Блок-лист {blocklist_label}: блокировка не выполнялась, поскольку зарегистрировано меньше попыток, чем настроенный лимит; условие исчерпания попыток не выполнено.")
    return "\n".join(lines)


def chunk_terminal_records(
    cfg: Config, records: list[dict[str, Any]], limit: int = 3250
) -> list[list[dict[str, Any]]]:
    """Split a large terminal batch into the fewest messages that fit the Telegram-size budget."""
    service = safe_notification_text(cfg.service_name or cfg.name, 140)
    intro = f"{service}\nОкончательные ошибки передачи в TorrServer: {len(records)}."
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for record in records:
        candidate_rows = current + [record]
        candidate = intro + "\n\n" + "\n\n".join(
            terminal_notification_block(cfg, item, preparation=item.get("record_table") == "terminal_events")
            for item in candidate_rows
        )
        if current and len(candidate) > limit:
            chunks.append(current)
            current = [record]
        else:
            current.append(record)
    if current:
        chunks.append(current)
    return chunks


def terminal_notification_body(
    cfg: Config, records: list[dict[str, Any]], total_count: int, part: int, parts: int
) -> str:
    service = safe_notification_text(cfg.service_name or cfg.name, 140)
    lines = [service, f"Окончательные ошибки передачи в TorrServer: {total_count}."]
    if parts > 1:
        lines.append(f"Часть {part} из {parts}.")
    lines.extend(
        terminal_notification_block(cfg, row, preparation=row.get("record_table") == "terminal_events")
        for row in records
    )
    return "\n\n".join(lines)


def dispatch_notifications(cfg: Config, db: StateDB) -> None:
    # Interim retry states stay in the journal. Telegram is reserved for terminal,
    # actionable failures, one grouped critical message per batch.
    records = [
        *db.unnotified_terminal_failures(cfg.name),
        *db.unnotified_terminal_events(cfg.name),
    ]
    if not records:
        return
    if not cfg.notifications_enabled:
        logging.info(
            "APPRISE_SKIPPED source=%s reason=notifications-disabled terminal_items=%d",
            cfg.name, len(records),
        )
        return

    chunks = chunk_terminal_records(cfg, records)
    for index, chunk in enumerate(chunks, start=1):
        body = terminal_notification_body(cfg, chunk, len(records), index, len(chunks))
        suffix = f" (часть {index}/{len(chunks)})" if len(chunks) > 1 else ""
        noun = "раздачу" if len(records) == 1 else "выбранные раздачи"
        title = f"{cfg.service_name} — Не удалось добавить {noun} в TorrServer{suffix}"
        if apprise_notify(cfg, title, body, "failure", cfg.notification_tag_critical):
            db.mark_notification_delivered(chunk)
            logging.info(
                "APPRISE_TERMINAL_DELIVERED source=%s items=%d part=%d/%d",
                cfg.name, len(chunk), index, len(chunks),
            )
        else:
            delay = db.schedule_notification_retry(chunk, "apprise_delivery_failed")
            logging.warning(
                "APPRISE_TERMINAL_RETRY_QUEUED source=%s items=%d part=%d/%d retry_in_sec=%d",
                cfg.name, len(chunk), index, len(chunks), delay,
            )


def as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fetch_history(cfg: Config, arr: HttpClient) -> list[Grab]:
    all_records: list[dict[str, Any]] = []
    page = 1
    while True:
        query = urlencode({
            "page": page,
            "pageSize": cfg.history_page_size,
            "sortKey": "date",
            "sortDirection": "descending",
        })
        url = normalize_url(cfg.arr_url, "/api/v3/history") + "?" + query
        response = arr.request_json("GET", url, api_key=True, retry_count=cfg.retry_count, retry_delay=cfg.retry_delay)
        if not isinstance(response, dict):
            raise ImporterError("Arr history response is not an object")
        records = response.get("records") or []
        if not isinstance(records, list):
            raise ImporterError("Arr history response has invalid records")
        all_records.extend(r for r in records if isinstance(r, dict))
        total = as_int(response.get("totalRecords")) or len(all_records)
        logging.debug("history page=%d returned=%d total=%d", page, len(records), total)
        if len(all_records) >= total or not records:
            break
        page += 1

    grabs: dict[str, Grab] = {}
    grabbed_records = 0
    skipped_no_data = 0
    skipped_no_hash = 0
    skipped_no_url = 0
    for record in all_records:
        if str(record.get("eventType") or "").lower() != "grabbed":
            continue
        grabbed_records += 1
        data = record.get("data")
        if not isinstance(data, dict):
            skipped_no_data += 1
            continue
        torrent_hash = str(data.get("torrentInfoHash") or "").strip().lower()
        download_url = str(data.get("downloadUrl") or "").strip()
        if not torrent_hash:
            skipped_no_hash += 1
            continue
        if not download_url:
            skipped_no_url += 1
            continue
        grab = Grab(
            history_id=as_int(record.get("id")) or 0,
            movie_id=as_int(record.get("movieId")),
            series_id=as_int(record.get("seriesId")),
            source_title=str(record.get("sourceTitle") or ""),
            date=str(record.get("date") or "") or None,
            data=data,
            quality=record.get("quality") if isinstance(record.get("quality"), dict) else {},
            languages=record.get("languages") if isinstance(record.get("languages"), list) else [],
            custom_formats=record.get("customFormats") if isinstance(record.get("customFormats"), list) else [],
            custom_format_score=as_int(record.get("customFormatScore")),
            download_id=str(record.get("downloadId") or "") or None,
        )
        # Keep the newest history record for each hash.
        previous = grabs.get(grab.hash)
        if previous is None or (grab.date or "") > (previous.date or ""):
            grabs[grab.hash] = grab
    duplicate_count = grabbed_records - skipped_no_data - skipped_no_hash - skipped_no_url - len(grabs)
    logging.info(
        "HISTORY source=%s records=%d grabbed=%d unique_hashes=%d duplicates=%d skipped_no_data=%d skipped_no_hash=%d skipped_no_url=%d",
        cfg.name, len(all_records), grabbed_records, len(grabs), max(0, duplicate_count), skipped_no_data, skipped_no_hash, skipped_no_url
    )
    return list(grabs.values())


def fetch_torrserver(cfg: Config, ts: HttpClient) -> list[dict[str, Any]]:
    url = normalize_url(cfg.torrserver_url, "/torrents")
    response = ts.request_json("POST", url, payload={"action": "list"}, retry_count=cfg.retry_count, retry_delay=cfg.retry_delay)
    if not isinstance(response, list):
        raise ImporterError("TorrServer list response is not an array")
    return [r for r in response if isinstance(r, dict)]


def extract_ts_hashes(records: Iterable[dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    for record in records:
        value = str(record.get("hash") or "").strip().lower()
        if value:
            result.add(value)
    return result


def fetch_torrserver_item(cfg: Config, ts: HttpClient, torrent_hash: str) -> dict[str, Any]:
    """Read the live torrent object without submitting another add request."""
    url = normalize_url(cfg.torrserver_url, "/torrents")
    response = ts.request_json(
        "POST", url, payload={"action": "get", "hash": torrent_hash},
        retry_count=cfg.retry_count, retry_delay=cfg.retry_delay,
    )
    if not isinstance(response, dict):
        raise ImporterError("TorrServer get response is not an object")
    response_hash = str(response.get("hash") or "").strip().lower()
    if response_hash != torrent_hash:
        raise ImporterError(
            f"TorrServer get returned hash={response_hash or 'missing'}, expected {torrent_hash}"
        )
    return response


def torrserver_status(record: dict[str, Any] | None) -> str:
    if not isinstance(record, dict):
        return "absent-from-list"
    return str(record.get("stat_string") or record.get("statString") or "unknown").strip()


def is_db_only_record(record: dict[str, Any] | None) -> bool:
    return torrserver_status(record).casefold() == "torrent in db"


def parse_iso_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def file_stats_problem(record: dict[str, Any] | None) -> str | None:
    """Explain why a TorrServer record does not contain a usable file structure."""
    if not isinstance(record, dict):
        return "record-missing"
    stats = None
    for key in ("file_stats", "FileStats", "fileStats"):
        if key in record:
            stats = record.get(key)
            break
    if not isinstance(stats, list) or not stats:
        return "file-stats-missing-or-empty"

    seen_ids: set[int] = set()
    seen_paths: set[str] = set()
    for index, entry in enumerate(stats, start=1):
        if not isinstance(entry, dict):
            return f"file-stats-entry-{index}-not-an-object"
        file_id = as_int(entry.get("id", entry.get("ID")))
        if file_id is None or file_id <= 0:
            return f"file-stats-entry-{index}-invalid-id"
        if file_id in seen_ids:
            return f"file-stats-entry-{index}-duplicate-id"
        seen_ids.add(file_id)

        raw_path = entry.get("path", entry.get("Path"))
        if not isinstance(raw_path, str) or not raw_path.strip():
            return f"file-stats-entry-{index}-invalid-path"
        if "\x00" in raw_path or "\\" in raw_path or re.match(r"^[A-Za-z]:", raw_path):
            return f"file-stats-entry-{index}-unsafe-path"
        path = PurePosixPath(raw_path)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            return f"file-stats-entry-{index}-unsafe-path"
        normalized_path = str(path)
        if normalized_path in seen_paths:
            return f"file-stats-entry-{index}-duplicate-path"
        seen_paths.add(normalized_path)
    return None


def verification_evidence(record: dict[str, Any] | None) -> str | None:
    """Accept success only after a non-empty, safe TorrServer FileStats structure is available."""
    if file_stats_problem(record) is None:
        return "usable-file-stats"
    return None


def normalized_file_stats(
    record: dict[str, Any] | None, expected_hash: str,
) -> list[dict[str, Any]]:
    """Return the compact FileStats contract consumed by downstream STRM builders.

    Array order is preserved because Kodi/Elementum uses the original FileStats
    order as its zero-based oindex. The explicit order field is therefore not
    required in this shared arr2torr table.
    """
    if not isinstance(record, dict):
        raise ValueError("TorrServer FileStats record is not an object")
    actual_hash = str(record.get("hash") or "").strip().lower()
    if actual_hash != str(expected_hash).strip().lower():
        raise ValueError(
            f"TorrServer FileStats hash mismatch: got {actual_hash or 'missing'}, "
            f"expected {expected_hash}"
        )
    problem = file_stats_problem(record)
    if problem is not None:
        raise ValueError(f"TorrServer FileStats are not usable: {problem}")

    raw_files = None
    for key in ("file_stats", "FileStats", "fileStats"):
        if key in record:
            raw_files = record.get(key)
            break
    if not isinstance(raw_files, list) or not raw_files:
        raise ValueError("TorrServer FileStats are missing or empty")

    files: list[dict[str, Any]] = []
    for index, item in enumerate(raw_files, start=1):
        file_id = as_int(item.get("id", item.get("ID")))
        path = str(item.get("path", item.get("Path"))).strip()
        raw_length = item.get("length", item.get("Length", item.get("size", item.get("Size", 0))))
        length = as_int(raw_length)
        if length is None or length < 0:
            raise ValueError(f"TorrServer FileStats entry {index} has an invalid length")
        files.append({"id": file_id, "path": path, "length": length})
    return files


def pending_deadline(row: dict[str, Any]) -> datetime | None:
    return parse_iso_datetime(row.get("deadline_at"))


def pending_retry_due(row: dict[str, Any], source: str, now: datetime, max_attempts: int) -> bool:
    if row.get("source") != source or row.get("status") != "retry_wait":
        return False
    if int(row.get("attempt_count") or 0) >= max_attempts:
        return False
    due = parse_iso_datetime(row.get("next_retry_at"))
    return due is not None and due <= now


def verification_retry_due(row: dict[str, Any], source: str, now: datetime) -> bool:
    if row.get("source") != source or row.get("status") != "verification_retry_wait":
        return False
    due = parse_iso_datetime(row.get("next_retry_at"))
    return due is not None and due <= now


def fetch_media(cfg: Config, arr: HttpClient, grab: Grab) -> dict[str, Any]:
    media_id = grab.arr_media_id
    if not media_id:
        return {}
    endpoint = "movie" if cfg.arr_type == "radarr" else "series"
    url = normalize_url(cfg.arr_url, f"/api/v3/{endpoint}/{media_id}")
    response = arr.request_json("GET", url, api_key=True, retry_count=cfg.retry_count, retry_delay=cfg.retry_delay)
    if not isinstance(response, dict):
        raise ImporterError(f"Invalid {cfg.arr_type} media response for id={media_id}")
    return response


def non_sensitive_data(cfg: Config, grab: Grab, media: dict[str, Any]) -> str:
    # Deliberately exclude downloadUrl/nzbInfoUrl from persistent data and logs because
    # the former may contain a Prowlarr API key.
    payload: dict[str, Any] = {
        "source": cfg.name,
        "type": cfg.category,
        "target_quality": cfg.target_quality,
        "imdbid": media.get("imdbId") or None,
        "tmdbid": media.get("tmdbId") or None,
        "tvdbid": media.get("tvdbId") or None,
        "arr_media_id": grab.arr_media_id,
        "arr_history_id": grab.history_id,
        "download_id": grab.download_id,
        "indexer": grab.data.get("indexer") or None,
        "indexer_id": grab.data.get("indexerId") or None,
        "release_group": grab.data.get("releaseGroup") or None,
        "arr_custom_format_score": grab.custom_format_score,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class ProcessLock:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.handle = None

    def __enter__(self) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            self.handle = None
            raise ImporterError(f"another importer instance is already running: {self.path}") from exc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None


def is_release_permanent_add_rejection(exc: HttpStatusError) -> bool:
    """Only TorrServer HTTP 400 input/parse failures condemn this specific release.

    Authentication, routing and service-side failures are operational and must
    not blocklist a media release.
    """
    return exc.code == 400


def add_to_torrserver(cfg: Config, ts: HttpClient, grab: Grab, media: dict[str, Any], resolved_link: str | None = None) -> dict[str, Any]:
    if not grab.download_url:
        raise ImporterError(f"hash={grab.hash} has no downloadUrl")
    link = resolved_link if resolved_link is not None else (
        ts.resolve_link(grab.download_url)
        if cfg.resolve_download_url
        else normalize_prowlarr_download_url(grab.download_url)
    )
    payload = {
        "action": "add",
        "link": link,
        "title": grab.source_title,
        "category": cfg.category,
        "data": non_sensitive_data(cfg, grab, media),
        "save_to_db": True,
    }
    url = normalize_url(cfg.torrserver_url, "/torrents")
    response = ts.request_json("POST", url, payload=payload, retry_count=0)
    if not isinstance(response, dict):
        raise ImporterError(f"TorrServer add returned unexpected response for hash={grab.hash}")
    response_hash = str(response.get("hash") or "").strip().lower()
    stat = str(response.get("stat_string") or "").strip()
    if response_hash and response_hash != grab.hash:
        raise ImporterError(f"TorrServer returned hash={response_hash}, expected {grab.hash}")
    # The tested TorrServer returns stat_string='Torrent added' for this operation.
    # Accept any 200 response containing the expected hash; if hash is omitted, be conservative.
    if not response_hash:
        raise ImporterError(f"TorrServer add did not return hash; stat={stat!r}")
    return response


def drop_torrent_cache(
    cfg: Config, ts: HttpClient, db: StateDB, torrent_hash: str,
) -> bool:
    """Unconditionally release TorrServer's runtime object after FileStats persist.

    The saved TorrServer DB record is retained by action=drop. Failed/ambiguous
    requests are kept in a durable retry queue; concurrent importer profiles
    cannot claim the same drop at the same time.
    """
    if not db.claim_cache_drop(torrent_hash):
        return False
    url = normalize_url(cfg.torrserver_url, "/torrents")
    try:
        ts.request_json(
            "POST", url, payload={"action": "drop", "hash": torrent_hash},
            retry_count=0,
        )
    except Exception as exc:
        db.defer_cache_drop(torrent_hash, str(exc))
        logging.warning(
            "CACHE_DROP_FAILED source=%s hash=%s retry_in_sec=%d error=%s",
            cfg.name, torrent_hash, CACHE_DROP_RETRY_DELAY_SEC, exc,
        )
        return False

    db.complete_cache_drop(torrent_hash)
    logging.info(
        "CACHE_DROPPED source=%s hash=%s action=drop db_record_preserved=true",
        cfg.name, torrent_hash,
    )
    return True


def confirm_verified_pending(
    cfg: Config, ts: HttpClient, db: StateDB,
    torrent_hash: str, record: dict[str, Any],
    slot_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persist FileStats, release its verification slot, then issue action=drop."""
    completed = db.confirm_pending(torrent_hash, record)
    if completed is None:
        return None

    if slot_state is not None:
        released = db.release_verification_slot(
            cfg.name, int(slot_state["slot_no"]), str(slot_state["claim_token"]),
        )
        slot_state["released"] = released
        if not released:
            # The durable drop row remains pending and will be retried next run.
            logging.error(
                "VERIFY_SLOT_RELEASE_FAILED source=%s hash=%s; immediate cache drop deferred",
                cfg.name, torrent_hash,
            )
            return completed

    # action=drop and its retry lifecycle are deliberately outside verification
    # slot occupancy. The FileStats/import transaction is already committed.
    drop_torrent_cache(cfg, ts, db, torrent_hash)
    return completed


def verification_worker(
    cfg: Config,
    torrent_hash: str,
    attempt_count: int,
    add_submitted_in_run: bool,
    slot_no: int,
    claim_token: str,
    deadline: float,
    note_torrserver_error,
    note_torrserver_success,
    circuit_is_open,
    result_sink,
) -> None:
    """Poll one exact hash using a worker-owned SQLite connection and HTTP client."""
    worker_db: StateDB | None = None
    slot_released = False
    result: dict[str, Any] = {
        "hash": torrent_hash,
        "status": "worker-error",
        "attempt_count": int(attempt_count),
        "slot_no": int(slot_no),
        "claim_token": str(claim_token),
        "terminal": False,
        "slot_released": False,
    }
    try:
        # This connection is created in the worker thread and never shared.
        worker_db = StateDB(cfg.state_db, initialize=False)
        worker_ts = HttpClient(cfg.timeout, cfg.user_agent)
        # Match the configured verification cadence: the producer's first GET
        # is followed by the worker's first poll after one poll interval.
        next_poll_at = time.monotonic() + cfg.verification_poll_interval_sec

        while True:
            if SHUTDOWN_EVENT.is_set():
                worker_db.defer_verification(
                    torrent_hash, "verification-shutdown-deferred",
                    "Importer received a graceful shutdown signal",
                )
                result["status"] = "shutdown-deferred"
                break

            if circuit_is_open():
                worker_db.defer_verification(
                    torrent_hash, "verification-circuit-open",
                    "TorrServer service circuit opened after consecutive API failures",
                )
                result["status"] = "circuit-deferred"
                break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                state, attempts = worker_db.complete_verification_timeout(
                    torrent_hash, cfg.retry_backoff_sec,
                )
                result["status"] = state
                result["verification_attempts"] = attempts
                result["terminal"] = state == "failed"
                logging.warning(
                    "PENDING_WAIT_TIMEOUT source=%s hash=%s timeout_sec=%d "
                    "verification_attempts=%d/%d add_attempts=%d state=%s next_check=%s",
                    cfg.name, torrent_hash, cfg.verification_timeout_sec, attempts,
                    MAX_VERIFICATION_ATTEMPTS, attempt_count, state,
                    "terminal" if state == "failed" else "next-run",
                )
                break

            poll_delay = next_poll_at - time.monotonic()
            if poll_delay > 0:
                SHUTDOWN_EVENT.wait(min(poll_delay, remaining))
                if SHUTDOWN_EVENT.is_set():
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    continue

            if not worker_db.heartbeat_verification_slot(
                cfg.name, slot_no, claim_token,
            ):
                # A lease token mismatch means this worker no longer owns the slot.
                result["status"] = "slot-lease-lost"
                logging.error(
                    "VERIFY_SLOT_LEASE_LOST source=%s hash=%s slot=%d",
                    cfg.name, torrent_hash, slot_no,
                )
                break

            try:
                details = fetch_torrserver_item(cfg, worker_ts, torrent_hash)
                next_poll_at = time.monotonic() + cfg.verification_poll_interval_sec
            except HttpStatusError as exc:
                if exc.code == 404:
                    note_torrserver_success()
                    if add_submitted_in_run:
                        worker_db.defer_verification(
                            torrent_hash, "verify-get-404-after-add-in-run",
                        )
                        result["status"] = "missing-after-add-in-run"
                    else:
                        misses = worker_db.record_missing_observation(
                            torrent_hash, str(exc),
                        )
                        logging.warning(
                            "PENDING_GET_MISSING source=%s hash=%s observations=%d/2 "
                            "add_attempts=%d",
                            cfg.name, torrent_hash, misses, attempt_count,
                        )
                        if misses >= 2:
                            state = worker_db.fail_pending(
                                torrent_hash,
                                "TorrServer returned HTTP 404 on two separate importer runs "
                                "after an earlier add; the hash may have failed to initialize "
                                "or may have been deliberately removed",
                                cfg.max_add_attempts, cfg.retry_backoff_sec,
                            )
                            result["status"] = state
                            result["terminal"] = state == "failed"
                            logging.warning(
                                "PENDING_MISSING_RESOLVED source=%s hash=%s state=%s attempts=%d",
                                cfg.name, torrent_hash, state, attempt_count,
                            )
                        else:
                            worker_db.defer_verification(
                                torrent_hash, "verification-missing-deferred",
                            )
                            result["status"] = "missing-deferred"
                    break

                note_torrserver_error(str(exc))
                worker_db.defer_verification(
                    torrent_hash, "verification-service-error", str(exc),
                )
                result["status"] = "service-error"
                logging.warning(
                    "VERIFY_DEFERRED_SERVICE_ERROR source=%s hash=%s attempts_not_charged=true error=%s",
                    cfg.name, torrent_hash, safe_notification_text(str(exc), 400),
                )
                break
            except Exception as exc:
                note_torrserver_error(str(exc))
                worker_db.defer_verification(
                    torrent_hash, "verification-service-error", str(exc),
                )
                result["status"] = "service-error"
                logging.warning(
                    "VERIFY_DEFERRED_SERVICE_ERROR source=%s hash=%s attempts_not_charged=true error=%s",
                    cfg.name, torrent_hash, safe_notification_text(str(exc), 400),
                )
                break

            note_torrserver_success()
            evidence = verification_evidence(details)
            if evidence:
                completed = worker_db.confirm_pending(torrent_hash, details)
                if completed is not None:
                    result["status"] = "verified"
                    # Release immediately after the DB commit and before the
                    # cache-drop HTTP request, which is not verification work.
                    slot_released = worker_db.release_verification_slot(
                        cfg.name, slot_no, claim_token,
                    )
                    result["slot_released"] = slot_released
                    if slot_released:
                        drop_torrent_cache(cfg, worker_ts, worker_db, torrent_hash)
                    else:
                        logging.error(
                            "VERIFY_SLOT_RELEASE_FAILED source=%s hash=%s; "
                            "durable cache drop will be retried",
                            cfg.name, torrent_hash,
                        )
                else:
                    result["status"] = "already-resolved"
                logging.info(
                    "ADDED source=%s hash=%s verification=%s recovery=independent-worker",
                    cfg.name, torrent_hash, evidence,
                )
                break

            detail_status = torrserver_status(details)
            problem = file_stats_problem(details)
            worker_db.observe_pending(
                torrent_hash, "action-get-incomplete: " + detail_status + "; " + str(problem),
            )
            result["status"] = "pending"
            logging.debug(
                "PENDING_METADATA source=%s hash=%s status=%s file_stats=%s",
                cfg.name, torrent_hash, detail_status, problem,
            )

    except Exception as exc:
        if result.get("status") == "verified":
            # SQLite commit and slot release already succeeded. A cache-drop
            # transport problem must not turn a verified import into a worker
            # failure; its durable retry marker remains pending.
            result["drop_error"] = str(exc)
        else:
            result["status"] = "worker-error"
            result["error"] = str(exc)
        logging.exception(
            "VERIFY_WORKER_FAILED source=%s hash=%s error=%s",
            cfg.name, torrent_hash, exc,
        )
        if worker_db is not None:
            try:
                worker_db.defer_verification(
                    torrent_hash, "verification-worker-error", str(exc),
                )
            except Exception:
                logging.exception(
                    "VERIFY_WORKER_DEFER_FAILED source=%s hash=%s",
                    cfg.name, torrent_hash,
                )
    finally:
        if worker_db is not None:
            if not slot_released:
                try:
                    slot_released = worker_db.release_verification_slot(
                        cfg.name, slot_no, claim_token,
                    )
                    if not slot_released and result["status"] != "slot-lease-lost":
                        logging.error(
                            "VERIFY_SLOT_RELEASE_FAILED source=%s hash=%s slot=%d",
                            cfg.name, torrent_hash, slot_no,
                        )
                except Exception as exc:
                    result.setdefault("error", str(exc))
                    logging.exception(
                        "VERIFY_SLOT_RELEASE_EXCEPTION source=%s hash=%s slot=%d",
                        cfg.name, torrent_hash, slot_no,
                    )
            try:
                worker_db.close()
            except Exception as exc:
                result.setdefault("error", str(exc))
                logging.exception(
                    "VERIFY_WORKER_DB_CLOSE_FAILED source=%s hash=%s",
                    cfg.name, torrent_hash,
                )
        result["slot_released"] = slot_released
        # Always tell the producer the worker has finished. If its own DB
        # release/close path failed, the producer can recover the owned lease
        # after this thread has exited instead of waiting for a later run.
        result_sink.put(result)


def process_pending_cache_drops(
    cfg: Config, ts: HttpClient, db: StateDB,
) -> int:
    """Retry a small bounded batch of previously failed/interrupted cache drops."""
    attempted = 0
    hashes = db.pending_cache_drop_hashes(MAX_PENDING_CACHE_DROPS_PER_RUN)
    for torrent_hash in hashes:
        if not db.claim_cache_drop(torrent_hash):
            continue
        url = normalize_url(cfg.torrserver_url, "/torrents")
        attempted += 1
        try:
            ts.request_json(
                "POST", url,
                payload={"action": "drop", "hash": torrent_hash},
                retry_count=0,
            )
        except Exception as exc:
            db.defer_cache_drop(torrent_hash, str(exc))
            logging.warning(
                "CACHE_DROP_RETRY_FAILED source=%s hash=%s retry_in_sec=%d error=%s",
                cfg.name, torrent_hash, CACHE_DROP_RETRY_DELAY_SEC, exc,
            )
        else:
            db.complete_cache_drop(torrent_hash)
            logging.info(
                "CACHE_DROP_RETRIED source=%s hash=%s action=drop db_record_preserved=true",
                cfg.name, torrent_hash,
            )
    return attempted


def run(cfg: Config, rebuild: bool = False, dry_run: bool = False, retry_failed: bool = False) -> int:
    cfg = cfg.normalized()
    started = time.monotonic()
    logging.info(
        "START source=%s type=%s category=%s target_quality=%s mode=%s",
        cfg.name, cfg.arr_type, cfg.category, cfg.target_quality,
        "dry-run" if dry_run else ("rebuild" if rebuild else "normal"),
    )

    lock = ProcessLock(cfg.lock_file)
    lock.__enter__()
    arr: HttpClient | None = None
    ts: HttpClient | None = None
    db: StateDB | None = None
    verification_threads: list[threading.Thread] = []
    worker_results: queue.Queue = queue.Queue()
    run_id = f"{os.getpid()}-{uuid.uuid4().hex}"
    try:
        arr = HttpClient(cfg.timeout, cfg.user_agent, api_key=cfg.arr_api_key)
        ts = HttpClient(cfg.timeout, cfg.user_agent)
        db = StateDB(cfg.state_db)
        if not dry_run:
            recovered_slots = db.recover_abandoned_verification_slots(cfg.name)
            db.reconcile_verification_slots(cfg.name, cfg.max_in_flight)
            if recovered_slots:
                logging.warning(
                    "VERIFY_SLOTS_RECOVERED source=%s slots=%d attempts_not_charged=true",
                    cfg.name, recovered_slots,
                )
        if not dry_run:
            process_pending_cache_drops(cfg, ts, db)
        try:
            grabs = fetch_history(cfg, arr)
        except ImporterError:
            logging.exception("SYNC_FAILED source=%s stage=history", cfg.name)
            return 2

        imported_hashes = db.all_hashes()
        if retry_failed and not dry_run:
            requeued = db.requeue_failed(cfg.name)
            logging.warning("RETRY_FAILED source=%s requeued=%d", cfg.name, requeued)

        grabs_by_hash = {grab.hash.lower(): grab for grab in grabs if grab.hash}
        media_cache: dict[int, dict[str, Any]] = {}
        added = failed = submitted = skipped_present = present_incomplete = 0
        torrserver_health = {"consecutive_errors": 0, "circuit_open": False}
        torrserver_health_lock = threading.Lock()

        def note_torrserver_error(reason: str) -> None:
            opened = False
            count = 0
            with torrserver_health_lock:
                torrserver_health["consecutive_errors"] += 1
                count = torrserver_health["consecutive_errors"]
                if count >= 3 and not torrserver_health["circuit_open"]:
                    torrserver_health["circuit_open"] = True
                    opened = True
            if opened:
                logging.error(
                    "TORRSERVER_CIRCUIT_OPEN source=%s consecutive_errors=%d "
                    "reason=%s; remaining candidates deferred",
                    cfg.name, count, safe_notification_text(reason, 240),
                )

        def note_torrserver_success() -> None:
            with torrserver_health_lock:
                torrserver_health["consecutive_errors"] = 0

        def circuit_is_open() -> bool:
            with torrserver_health_lock:
                return bool(torrserver_health["circuit_open"])

        def media_for(grab: Grab, pending: dict[str, Any] | None = None) -> dict[str, Any]:
            media_id = grab.arr_media_id
            if media_id and media_id in media_cache:
                return media_cache[media_id]

            saved = pending or {}
            has_saved_media = any(
                saved.get(key) not in (None, "")
                for key in ("media_title", "title_slug", "imdb_id", "tmdb_id", "tvdb_id")
            )
            if has_saved_media:
                media = {
                    "title": saved.get("media_title"),
                    "titleSlug": saved.get("title_slug"),
                    "imdbId": saved.get("imdb_id"),
                    "tmdbId": saved.get("tmdb_id"),
                    "tvdbId": saved.get("tvdb_id"),
                }
            else:
                media = fetch_media(cfg, arr, grab)
            if media_id:
                media_cache[media_id] = media
            return media

        def prepare_add(
            grab: Grab, pending: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any], str] | None:
            nonlocal failed
            media: dict[str, Any] = {}
            try:
                media = media_for(grab, pending)
                if not grab.download_url:
                    raise ImporterError(f"hash={grab.hash} has no downloadUrl")
                resolved_link = (
                    ts.resolve_link(grab.download_url)
                    if cfg.resolve_download_url
                    else normalize_prowlarr_download_url(grab.download_url)
                )
                return media, resolved_link
            except Exception as exc:
                failed += 1
                logging.error(
                    "FAILED source=%s hash=%s title=%r stage=prepare error=%s",
                    cfg.name, grab.hash, grab.source_title, exc,
                )
                if permanent_preparation_error(exc):
                    db.record_terminal_event(
                        event_key=f"{cfg.name}:{grab.hash}:prepare",
                        source=cfg.name,
                        arr_type=cfg.arr_type,
                        category=cfg.category,
                        arr_media_id=grab.arr_media_id,
                        media_title=str(media.get("title") or "") or None,
                        release_title=grab.source_title or None,
                        title_slug=str(media.get("titleSlug") or "") or None,
                        stage="prepare",
                        reason=str(exc),
                        tmdb_id=media.get("tmdbId"),
                        tvdb_id=media.get("tvdbId"),
                    )
                return None

        def submit_add(
            grab: Grab, media: dict[str, Any], resolved_link: str,
            slot_state: dict[str, Any],
        ) -> int:
            """Submit one add; return its attempt number when verification remains pending."""
            nonlocal submitted, added, failed
            attempt = db.start_add_attempt(
                grab.hash, cfg.max_add_attempts, cfg.verification_timeout_sec,
            )
            if attempt == 0:
                logging.info(
                    "ADD_SKIPPED source=%s hash=%s reason=attempt-limit-or-claim-lost",
                    cfg.name, grab.hash,
                )
                return 0
            logging.info(
                "ADD source=%s hash=%s title=%r imdb=%s tmdb=%s attempt=%d",
                cfg.name, grab.hash, grab.source_title, media.get("imdbId") or "",
                media.get("tmdbId") or "", attempt,
            )
            try:
                response = add_to_torrserver(
                    cfg, ts, grab, media, resolved_link=resolved_link,
                )
            except HttpStatusError as exc:
                if is_release_permanent_add_rejection(exc):
                    note_torrserver_success()
                    state = db.fail_pending(
                        grab.hash, str(exc), cfg.max_add_attempts,
                        cfg.retry_backoff_sec, permanent=True,
                        terminal_reason="permanent_release_rejection",
                    )
                    failed += 1
                    logging.error(
                        "ADD_REJECTED source=%s hash=%s http_status=%d state=%s "
                        "terminal_reason=permanent_release_rejection error=%s",
                        cfg.name, grab.hash, exc.code, state, exc,
                    )
                    return 0
                if 400 <= exc.code < 500 and not is_retryable_http(exc.code):
                    note_torrserver_error(f"HTTP {exc.code} on action=add")
                    db.defer_add_service_error(grab.hash, str(exc))
                    logging.error(
                        "ADD_SERVICE_ERROR source=%s hash=%s http_status=%d "
                        "attempt_not_counted=true error=%s",
                        cfg.name, grab.hash, exc.code, exc,
                    )
                    return 0
                note_torrserver_error(str(exc))
                db.observe_pending(grab.hash, "add-outcome-uncertain", str(exc))
                logging.warning(
                    "ADD_UNCERTAIN source=%s hash=%s error=%s; reconcile in current run",
                    cfg.name, grab.hash, exc,
                )
                return attempt
            except Exception as exc:
                note_torrserver_error(str(exc))
                db.observe_pending(grab.hash, "add-outcome-uncertain", str(exc))
                logging.warning(
                    "ADD_UNCERTAIN source=%s hash=%s error=%s; reconcile in current run",
                    cfg.name, grab.hash, exc,
                )
                return attempt

            submitted += 1
            note_torrserver_success()
            evidence = verification_evidence(response)
            if evidence:
                completed = confirm_verified_pending(
                    cfg, ts, db, grab.hash, response, slot_state=slot_state,
                )
                if completed is not None:
                    imported_hashes.add(grab.hash)
                    added += 1
                logging.info(
                    "ADDED source=%s hash=%s verification=%s immediate=true",
                    cfg.name, grab.hash, evidence,
                )
                return 0

            response_status = str(
                response.get("stat_string") or response.get("statString") or "accepted"
            )
            db.observe_pending(grab.hash, "add-accepted: " + response_status)
            logging.info(
                "ADD_ACCEPTED_PENDING source=%s hash=%s stat=%s attempt=%d "
                "verification=queued-in-run",
                cfg.name, grab.hash, response_status, attempt,
            )
            return attempt

        if dry_run:
            pending_map = {row["hash"]: row for row in db.pending_rows()}
            dry_candidates: list[tuple[Grab, str]] = []
            now = datetime.now(timezone.utc)
            for grab in grabs:
                if not rebuild and grab.hash in imported_hashes:
                    continue
                pending = pending_map.get(grab.hash)
                if pending is not None:
                    if pending_retry_due(pending, cfg.name, now, cfg.max_add_attempts):
                        dry_candidates.append((grab, "retry-after-backoff"))
                    continue
                dry_candidates.append((grab, "rebuild" if rebuild else "new-hash"))

            for grab, reason in dry_candidates:
                try:
                    media = media_for(grab)
                except Exception as exc:
                    logging.warning(
                        "DRY_RUN_PREPARE_FAILED source=%s hash=%s error=%s",
                        cfg.name, grab.hash, exc,
                    )
                    continue
                logging.info(
                    "DRY_RUN source=%s hash=%s title=%r imdb=%s tmdb=%s reason=%s",
                    cfg.name, grab.hash, grab.source_title, media.get("imdbId") or "",
                    media.get("tmdbId") or "", reason,
                )
            logging.info(
                "DONE source=%s candidates=%d submitted=0 added=0 failed=0 pending=%d "
                "duration=%.2fs dry_run=true torrserver_requests=0",
                cfg.name, len(dry_candidates), len(db.pending_rows()),
                time.monotonic() - started,
            )
            return 0

        # A terminal failure may be re-armed only by a strictly newer Arr Grab
        # for the same hash. Keep the existing explicit operator-selection rule.
        for pending in db.pending_rows(source=cfg.name):
            h = str(pending.get("hash") or "").lower()
            if h in imported_hashes:
                db.clear_pending_for_imported(h)
                logging.info(
                    "PENDING_CLEARED source=%s hash=%s reason=already-in-import-history",
                    cfg.name, h,
                )
                continue
            if str(pending.get("status") or "") != "failed":
                continue
            current_grab = grabs_by_hash.get(h)
            old_history_id = as_int(pending.get("arr_history_id")) or 0
            new_history_id = as_int(current_grab.history_id) if current_grab else None
            if (
                current_grab is not None and old_history_id > 0
                and new_history_id is not None and new_history_id > old_history_id
                and db.rearm_failed_for_new_grab(
                    current_grab, cfg.name, cfg.verification_timeout_sec,
                )
            ):
                logging.warning(
                    "REARMED_NEW_GRAB source=%s hash=%s previous_history_id=%d "
                    "current_history_id=%d",
                    cfg.name, h, old_history_id, new_history_id,
                )

        recovered = db.recover_interrupted_verifications(cfg.name)
        if recovered:
            logging.warning(
                "VERIFY_INTERRUPTED_RECOVERED source=%s items=%d attempts_not_charged=true",
                cfg.name, recovered,
            )

        pending_snapshot = {str(row["hash"]).lower(): row for row in db.pending_rows(source=cfg.name)}
        candidates: list[tuple[str, Grab | None, dict[str, Any] | None, str]] = []

        # Existing unresolved work has priority over new history candidates.
        now = datetime.now(timezone.utc)
        for h, row in pending_snapshot.items():
            state = str(row.get("status") or "")
            if state == "pending":
                candidates.append((h, grabs_by_hash.get(h), row, "existing-pending"))
            elif state == "retry_wait" and pending_retry_due(row, cfg.name, now, cfg.max_add_attempts):
                candidates.append((h, grabs_by_hash.get(h), row, "retry-add"))
            elif state == "verification_retry_wait" and verification_retry_due(row, cfg.name, now):
                candidates.append((h, grabs_by_hash.get(h), row, "retry-verification"))

        # New Grabbed hashes follow the pending backlog. The atomic shared claim
        # below protects hashes already owned by another Arr profile.
        for grab in grabs:
            h = grab.hash.lower()
            if not h or h in pending_snapshot or (not rebuild and h in imported_hashes):
                continue
            candidates.append((h, grab, None, "new-candidate"))

        terminal_failure_hashes: set[str] = set()

        def begin_window(
            h: str, attempt_count: int, slot_state: dict[str, Any],
            *, add_submitted_in_run: bool = False,
        ) -> bool:
            started_at = db.begin_verification_window(h)
            if not started_at:
                logging.info(
                    "VERIFY_WINDOW_SKIPPED source=%s hash=%s reason=state-changed",
                    cfg.name, h,
                )
                return False
            if SHUTDOWN_EVENT.is_set() or circuit_is_open():
                db.defer_verification(
                    h,
                    "verification-shutdown-deferred" if SHUTDOWN_EVENT.is_set()
                    else "verification-circuit-open",
                    "Worker was not started because the run is stopping or the service circuit is open",
                )
                return False

            deadline = time.monotonic() + cfg.verification_timeout_sec
            thread = threading.Thread(
                target=verification_worker,
                name=f"arr2torr-verify-{cfg.name}-{h[:8]}",
                args=(
                    cfg, h, attempt_count, add_submitted_in_run,
                    int(slot_state["slot_no"]), str(slot_state["claim_token"]),
                    deadline, note_torrserver_error, note_torrserver_success,
                    circuit_is_open, worker_results,
                ),
            )
            try:
                thread.start()
            except Exception:
                db.defer_verification(
                    h, "verification-worker-start-failed",
                    "Could not start the per-hash FileStats worker",
                )
                logging.exception(
                    "VERIFY_WORKER_START_FAILED source=%s hash=%s",
                    cfg.name, h,
                )
                return False
            verification_threads.append(thread)
            occupied, _free = db.verification_slot_counts(cfg.name)
            logging.info(
                "VERIFY_QUEUED source=%s hash=%s add_attempts=%d "
                "verification_attempts=%d timeout_sec=%d poll_interval_sec=%.1f "
                "active=%d configured=%d",
                cfg.name, h, max(0, int(attempt_count)),
                int((pending_snapshot.get(h) or {}).get("verification_attempt_count") or 0),
                cfg.verification_timeout_sec, cfg.verification_poll_interval_sec,
                occupied, cfg.max_in_flight,
            )
            return True

        def start_candidate(
            candidate: tuple[str, Grab | None, dict[str, Any] | None, str],
        ) -> str:
            nonlocal added, failed, submitted, skipped_present, present_incomplete
            h, grab, pending, reason = candidate
            row = pending or {}
            state = str(row.get("status") or "")
            attempt_count = int(row.get("attempt_count") or 0)
            is_retry_add = reason == "retry-add"

            if is_retry_add and grab is None:
                logging.warning(
                    "RETRY_SKIPPED source=%s hash=%s reason=no-current-arr-grab",
                    cfg.name, h,
                )
                return "skipped"

            # A profile reserves only one of its own rows before the first exact
            # GET. There is deliberately no shared global capacity to borrow.
            claim = db.claim_verification_slot(cfg.name, h, run_id)
            if claim == "already_claimed":
                logging.info(
                    "GET_SKIPPED source=%s hash=%s reason=hash-already-claimed",
                    cfg.name, h,
                )
                return "skipped"
            if claim == "no_free_slot":
                occupied, _free = db.verification_slot_counts(cfg.name)
                logging.info(
                    "VERIFY_SLOT_QUOTA_FULL source=%s hash=%s active=%d configured=%d "
                    "action=get-add=not-sent queued=true",
                    cfg.name, h, occupied, cfg.max_in_flight,
                )
                return "no-slot"

            slot_no, claim_token = claim
            slot_state: dict[str, Any] = {
                "slot_no": slot_no,
                "claim_token": claim_token,
                "released": False,
            }
            handed_to_worker = False
            try:
                # Create the shared pending claim only after an owned slot has
                # been reserved. If the quota is full, the candidate remains
                # purely queued and can be retried later without a stranded
                # pending row that would look like another run's active claim.
                if pending is None:
                    if grab is None or not db.claim_pending(
                        grab, cfg.name, {}, cfg.verification_timeout_sec, allow_known=rebuild,
                    ):
                        logging.info(
                            "GET_SKIPPED source=%s hash=%s reason=shared-pending-or-import-claim",
                            cfg.name, h,
                        )
                        return "skipped"

                if SHUTDOWN_EVENT.is_set():
                    db.defer_verification(
                        h, "verification-shutdown-deferred",
                        "Importer received a graceful shutdown signal",
                    )
                    return "stopped"

                try:
                    details = fetch_torrserver_item(cfg, ts, h)
                except HttpStatusError as exc:
                    if exc.code == 404:
                        note_torrserver_success()
                        missing_guard_required = (
                            attempt_count > 0
                            or int(row.get("missing_observations") or 0) > 0
                            or (
                                state == "verification_retry_wait"
                                and int(row.get("verification_attempt_count") or 0) > 0
                            )
                        )
                        if state in {"pending", "verification_retry_wait"} and missing_guard_required:
                            misses = db.record_missing_observation(h, str(exc))
                            logging.warning(
                                "PENDING_GET_MISSING source=%s hash=%s observations=%d/2 attempts=%d",
                                cfg.name, h, misses, attempt_count,
                            )
                            if misses >= 2:
                                resolved = db.fail_pending(
                                    h,
                                    "TorrServer returned HTTP 404 on two separate importer runs "
                                    "after an earlier add; the hash may have failed to initialize "
                                    "or may have been deliberately removed",
                                    cfg.max_add_attempts, cfg.retry_backoff_sec,
                                )
                                logging.warning(
                                    "PENDING_MISSING_RESOLVED source=%s hash=%s state=%s attempts=%d",
                                    cfg.name, h, resolved, attempt_count,
                                )
                                if resolved == "failed":
                                    failed += 1
                                    terminal_failure_hashes.add(h)
                            return "handled"

                        if grab is None:
                            logging.warning(
                                "PENDING_MISSING_NO_ARR_RECORD source=%s hash=%s attempts=%d",
                                cfg.name, h, attempt_count,
                            )
                            return "handled"
                        prepared = prepare_add(grab, row)
                        if prepared is None:
                            if pending is None:
                                db.release_unsubmitted_claim(h)
                            return "handled"
                        media, resolved_link = prepared
                        if is_retry_add and not db.claim_pending(
                            grab, cfg.name, media, cfg.verification_timeout_sec,
                            allow_known=rebuild,
                        ):
                            logging.info(
                                "RETRY_SKIPPED source=%s hash=%s reason=claim-not-available",
                                cfg.name, h,
                            )
                            return "handled"
                        if circuit_is_open() or SHUTDOWN_EVENT.is_set():
                            db.defer_verification(
                                h,
                                "verification-shutdown-deferred" if SHUTDOWN_EVENT.is_set()
                                else "verification-circuit-open",
                            )
                            return "handled"
                        db.update_pending_media(h, media)
                        attempt = submit_add(grab, media, resolved_link, slot_state)
                        if attempt:
                            handed_to_worker = begin_window(
                                h, attempt, slot_state, add_submitted_in_run=True,
                            )
                        elif str(next(
                            (r for r in db.pending_rows(source=cfg.name) if r["hash"] == h), {}
                        ).get("status") or "") == "failed":
                            terminal_failure_hashes.add(h)
                        return "started-worker" if handed_to_worker else "handled"

                    # A non-404 read failure does not prove that the hash is absent.
                    note_torrserver_error(str(exc))
                    if state == "retry_wait":
                        db.defer_verification(h, "retry-get-service-error", str(exc))
                    else:
                        db.defer_verification(h, "action-get-service-error", str(exc))
                    logging.warning(
                        "TORRSERVER_GET_FAILED source=%s hash=%s http_status=%d error=%s",
                        cfg.name, h, exc.code, exc,
                    )
                    return "handled"
                except Exception as exc:
                    note_torrserver_error(str(exc))
                    db.defer_verification(h, "action-get-service-error", str(exc))
                    logging.warning(
                        "TORRSERVER_GET_FAILED source=%s hash=%s error=%s",
                        cfg.name, h, exc,
                    )
                    return "handled"

                note_torrserver_success()
                evidence = verification_evidence(details)
                if evidence:
                    completed = confirm_verified_pending(
                        cfg, ts, db, h, details, slot_state=slot_state,
                    )
                    if completed is not None:
                        imported_hashes.add(h)
                        added += 1
                    if reason == "new-candidate":
                        skipped_present += 1
                    logging.info(
                        "ADDED source=%s hash=%s verification=%s recovery=action-get",
                        cfg.name, h, evidence,
                    )
                    return "handled"

                detail_status = torrserver_status(details)
                problem = file_stats_problem(details)
                if state in {"retry_wait", "verification_retry_wait"}:
                    db.resume_verification(h, cfg.verification_timeout_sec, detail_status)
                else:
                    db.observe_pending(
                        h, "action-get-incomplete: " + detail_status + "; " + str(problem),
                    )
                if reason == "new-candidate":
                    try:
                        media = media_for(grab) if grab is not None else {}
                        db.update_pending_media(h, media)
                    except Exception as exc:
                        logging.warning(
                            "PENDING_METADATA_LOOKUP_FAILED source=%s hash=%s error=%s",
                            cfg.name, h, exc,
                        )
                    present_incomplete += 1

                handed_to_worker = begin_window(h, attempt_count, slot_state)
                if handed_to_worker:
                    logging.info(
                        "PENDING_METADATA source=%s hash=%s status=%s file_stats=%s",
                        cfg.name, h, detail_status, problem,
                    )
                    return "started-worker"
                return "handled"
            finally:
                # A started worker owns the slot. Every other outcome releases
                # it here, including preparation, API and immediate-success paths.
                if not handed_to_worker and not slot_state["released"]:
                    try:
                        slot_state["released"] = db.release_verification_slot(
                            cfg.name, slot_no, claim_token,
                        )
                    except Exception:
                        logging.exception(
                            "VERIFY_SLOT_RELEASE_EXCEPTION source=%s hash=%s slot=%d",
                            cfg.name, h, slot_no,
                        )

        def collect_worker_results() -> None:
            """Collect completed workers and recover any lease they could not release."""
            nonlocal added, failed
            while True:
                try:
                    result = worker_results.get_nowait()
                except queue.Empty:
                    break
                h = str(result.get("hash") or "")
                if result.get("status") == "verified":
                    imported_hashes.add(h)
                    added += 1
                if result.get("terminal"):
                    failed += 1
                    terminal_failure_hashes.add(h)

                if not result.get("slot_released") and result.get("status") != "slot-lease-lost":
                    # Worker DB open/close can fail. Retry cleanup only after its
                    # thread has exited, using the producer's own connection.
                    try:
                        db.defer_verification(
                            h, "verification-worker-state-unavailable",
                            str(result.get("error") or "Worker did not release its lease"),
                        )
                        db.release_verification_slot(
                            cfg.name, int(result["slot_no"]), str(result["claim_token"]),
                        )
                        result["slot_released"] = True
                    except Exception:
                        logging.exception(
                            "VERIFY_WORKER_FALLBACK_RELEASE_FAILED source=%s hash=%s",
                            cfg.name, h,
                        )
                logging.info(
                    "VERIFY_WORKER_FINISHED source=%s hash=%s result=%s slot_released=%s",
                    cfg.name, h, result.get("status"), bool(result.get("slot_released")),
                )

        def wait_for_own_slot() -> bool:
            """Wait while this profile's workers run; never borrow foreign slots."""
            while not SHUTDOWN_EVENT.is_set() and not circuit_is_open():
                # Results are queued only after a worker has closed its own
                # SQLite connection. Collect them even while other workers
                # remain active, so one worker setup failure does not hold an
                # otherwise free profile slot until every other hash completes.
                collect_worker_results()
                occupied, free = db.verification_slot_counts(cfg.name)
                if free > 0:
                    return True
                if occupied == 0:
                    # No owned worker can release capacity (for example, all
                    # remaining rows are draining); leave work for the next run.
                    return False
                if not any(worker.is_alive() for worker in verification_threads):
                    # Every worker thread has exited. Any remaining occupied
                    # own-profile row is an orphan: recover it while this run
                    # still holds the profile ProcessLock.
                    for worker in verification_threads:
                        worker.join()
                    collect_worker_results()
                    orphaned = db.recover_abandoned_verification_slots(cfg.name)
                    if orphaned:
                        logging.error(
                            "VERIFY_ORPHANED_SLOTS_RECOVERED source=%s slots=%d "
                            "attempts_not_charged=true",
                            cfg.name, orphaned,
                        )
                    occupied, free = db.verification_slot_counts(cfg.name)
                    return free > 0
                logging.debug(
                    "VERIFY_SLOT_WAIT source=%s active=%d configured=%d",
                    cfg.name, occupied, cfg.max_in_flight,
                )
                SHUTDOWN_EVENT.wait(0.1)
            return False

        # Producer and per-hash workers are independent. Blocking preparation
        # of candidate B cannot delay workers already polling candidate A.
        for candidate in candidates:
            if SHUTDOWN_EVENT.is_set() or circuit_is_open():
                break
            while True:
                started_candidate = start_candidate(candidate)
                if started_candidate != "no-slot":
                    break
                if not wait_for_own_slot():
                    break
            if started_candidate == "no-slot":
                # This candidate remains queued/unsubmitted; no initial GET/ADD
                # is sent until one of this profile's own slots becomes free.
                break

        # Do not release the profile ProcessLock while any worker is alive.
        for worker in verification_threads:
            worker.join()

        collect_worker_results()
        # Last safety net for a worker that exited without publishing a result.
        # All worker threads are joined, and ProcessLock is still held; recovery
        # is restricted to this profile's own occupied slot rows.
        orphaned_slots = db.recover_abandoned_verification_slots(cfg.name)
        if orphaned_slots:
            logging.error(
                "VERIFY_ORPHANED_SLOTS_RECOVERED source=%s slots=%d "
                "attempts_not_charged=true",
                cfg.name, orphaned_slots,
            )

        if terminal_failure_hashes:
            logging.warning(
                "TERMINAL_RELEASE_FAILURES source=%s count=%d",
                cfg.name, len(terminal_failure_hashes),
            )

        pending_count = len(db.pending_rows())
        known_count = sum(1 for grab in grabs if grab.hash in imported_hashes)
        logging.info(
            "HASH_SYNC source=%s arr_grabbed=%d import_history_known=%d "
            "pending=%d submitted=%d added=%d failed=%d skipped_present=%d "
            "present_incomplete=%d mode=%s",
            cfg.name, len(grabs), known_count, pending_count, submitted, added,
            failed, skipped_present, present_incomplete,
            "rebuild" if rebuild else "normal",
        )

        process_radarr_blocklist(cfg, arr, db)
        process_sonarr_blocklist(cfg, arr, db)
        if cfg.seerr_watchlist_enabled:
            process_seerr_watchlist(cfg, db)
        dispatch_notifications(cfg, db)
        pending_count = len(db.pending_rows())
        logging.info(
            "DONE source=%s submitted=%d added=%d failed=%d pending=%d "
            "skipped_present=%d present_incomplete=%d duration=%.2fs",
            cfg.name, submitted, added, failed, pending_count,
            skipped_present, present_incomplete, time.monotonic() - started,
        )
        return 0 if failed == 0 else 1
    finally:
        if any(worker.is_alive() for worker in verification_threads):
            SHUTDOWN_EVENT.set()
        for worker in verification_threads:
            worker.join()
        SHUTDOWN_EVENT.clear()
        if db is not None:
            db.close()
        lock.__exit__(None, None, None)

def load_toml(path: str) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError as exc:
        raise ImporterError("Python 3.11+ with tomllib is required") from exc
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def config_from_file(path: str) -> Config:
    raw = load_toml(path)
    # Allow a flat TOML file for simple deployment.
    cfg = Config(
        name=str(raw["name"]),
        arr_type=str(raw["arr_type"]),
        arr_url=str(raw["arr_url"]),
        arr_api_key=str(raw["arr_api_key"]),
        torrserver_url=str(raw["torrserver_url"]),
        category=str(raw["category"]),
        target_quality=int(raw["target_quality"]),
        state_db=str(raw.get("state_db", "/var/lib/torr-arr-importer/state.db")),
        history_page_size=int(raw.get("history_page_size", DEFAULT_PAGE_SIZE)),
        timeout=int(raw.get("timeout", DEFAULT_TIMEOUT)),
        user_agent=str(raw.get("user_agent", "torr-arr-importer/1.5.0")),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        log_file=str(raw.get("log_file", "")),
        retry_count=int(raw.get("retry_count", 2)),
        retry_delay=float(raw.get("retry_delay", 1.0)),
        resolve_download_url=bool(raw.get("resolve_download_url", True)),
        lock_file=str(raw.get("lock_file", "")),
        verification_timeout_sec=int(raw.get("verification_timeout_sec", 120)),
        verification_poll_interval_sec=float(raw.get("verification_poll_interval_sec", 3.0)),
        max_in_flight=int(raw.get("max_in_flight", DEFAULT_MAX_IN_FLIGHT)),
        retry_backoff_sec=int(raw.get("retry_backoff_sec", 60)),
        max_add_attempts=int(raw.get("max_add_attempts", 3)),
        radarr_blocklist_enabled=bool(raw.get("radarr_blocklist_enabled", True)),
        sonarr_blocklist_enabled=bool(raw.get("sonarr_blocklist_enabled", True)),
        arr_ui_url=str(raw.get("arr_ui_url", "")),
        notifications_enabled=bool(raw.get("notifications_enabled", False)),
        apprise_url=str(raw.get("apprise_url", "")),
        apprise_config_key=str(raw.get("apprise_config_key", "arr-stack")),
        service_name=str(raw.get("service_name", "")),
        notification_timeout_sec=int(raw.get("notification_timeout_sec", 5)),
        notification_tag_critical=str(raw.get("notification_tag_critical", "critical")),
        notification_tag_warning=str(raw.get("notification_tag_warning", "warnings")),
        seerr_watchlist_enabled=bool(raw.get("seerr_watchlist_enabled", False)),
        seerr_url=str(raw.get("seerr_url", "")),
        seerr_api_key=str(raw.get("seerr_api_key", "")),
    )
    return cfg.normalized()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synchronize Radarr/Sonarr Grab history into TorrServer")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--config", required=True, help="Path to TOML config")
    parser.add_argument("--rebuild", action="store_true", help="Ignore import history and restore all ARR grabs missing on TorrServer")
    parser.add_argument("--dry-run", action="store_true", help="Show candidates without adding or modifying state")
    parser.add_argument("--retry-failed", action="store_true", help="Re-queue exhausted, unverified add attempts for this instance")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Override configured log level")
    args = parser.parse_args(argv)
    if args.dry_run and args.retry_failed:
        parser.error("--retry-failed cannot be combined with --dry-run")

    try:
        cfg = config_from_file(args.config)
        level = args.log_level or cfg.log_level
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        root = logging.getLogger()
        root.setLevel(getattr(logging, level))
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)
        if cfg.log_file:
            file_handler = logging.FileHandler(cfg.log_file, encoding="utf-8")
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)

        # A systemd stop sends SIGTERM. Let the run stop candidate production,
        # signal workers through SHUTDOWN_EVENT, and join them before releasing
        # its profile lock.
        SHUTDOWN_EVENT.clear()
        previous_handlers = {}
        def request_graceful_shutdown(signum, _frame):
            logging.warning(
                "SHUTDOWN_REQUESTED source=%s signal=%s; active workers will defer safely",
                cfg.name, signum,
            )
            SHUTDOWN_EVENT.set()

        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, request_graceful_shutdown)
            return run(cfg, rebuild=args.rebuild, dry_run=args.dry_run, retry_failed=args.retry_failed)
        finally:
            for sig, previous in previous_handlers.items():
                signal.signal(sig, previous)
    except Exception as exc:
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(levelname)s %(message)s")
        logging.exception("FATAL error=%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
