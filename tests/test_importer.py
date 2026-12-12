import json
import sqlite3
import sys
import threading
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import importer


HASH1 = "c5c30def765f38a51d5f514c099bccc9ca6d076f"
HASH2 = "1dfc7ee3eafcd29f763c430b0d73846e30785d91"


def make_grab(torrent_hash=HASH1, history_id=1, title="Example Movie"):
    data = {
        "torrentInfoHash": torrent_hash,
        "downloadUrl": f"magnet:?xt=urn:btih:{torrent_hash}",
        "downloadId": f"download-{history_id}",
    }
    return importer.Grab(
        history_id=history_id,
        movie_id=123 + history_id,
        series_id=None,
        source_title=title,
        date="2026-10-19T12:00:00Z",
        data=data,
        quality={},
        languages=[],
        custom_formats=[],
        custom_format_score=0,
        download_id=f"download-{history_id}",
    )


def ready_record(torrent_hash, title="Example Movie"):
    return {
        "hash": torrent_hash,
        "title": title,
        "stat": 3,
        "stat_string": "Torrent working",
        "file_stats": [{"id": 1, "path": "Example.mkv", "length": 1024}],
    }


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ProwlarrDownloadUrlTests(unittest.TestCase):
    def make_proxy_url(self, *, path="/7/download", file_value="A very long release title"):
        query = urlencode([
            ("apikey", "test-prowlarr-key"),
            ("link", "protected-link-value+with/slash=="),
            ("file", file_value),
            ("extra", "keep this value"),
        ])
        return f"http://localhost:9696{path}?{query}"

    def test_long_release_title_is_replaced_with_t_and_other_query_values_survive(self):
        original = self.make_proxy_url(file_value="Bloodsport | " + ("audio track " * 120))
        normalized = importer.normalize_prowlarr_download_url(original)

        self.assertNotEqual(normalized, original)
        self.assertLess(len(normalized), len(original))
        self.assertEqual(parse_qs(urlsplit(normalized).query), {
            "apikey": ["test-prowlarr-key"],
            "link": ["protected-link-value+with/slash=="],
            "file": ["t"],
            "extra": ["keep this value"],
        })
        self.assertEqual(urlsplit(normalized).path, "/7/download")

    def test_reverse_proxy_prefix_is_supported(self):
        original = self.make_proxy_url(path="/prowlarr/7/download")
        normalized = importer.normalize_prowlarr_download_url(original)
        self.assertEqual(parse_qs(urlsplit(normalized).query)["file"], ["t"])
        self.assertEqual(urlsplit(normalized).path, "/prowlarr/7/download")

    def test_add_uses_normalized_prowlarr_url_when_resolve_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            self.assertFalse(cfg.resolve_download_url)
            grab = make_grab()
            grab.data["downloadUrl"] = self.make_proxy_url(
                file_value="Bloodsport | " + ("audio track " * 120)
            )
            client = importer.HttpClient(timeout=5, user_agent="arr2torr-test")
            expected = importer.normalize_prowlarr_download_url(grab.download_url)

            with mock.patch.object(
                client,
                "request_json",
                return_value={"hash": HASH1, "stat_string": "Torrent added"},
            ) as request_mock:
                importer.add_to_torrserver(cfg, client, grab, {})

            payload = request_mock.call_args.kwargs["payload"]
            self.assertEqual(payload["link"], expected)
            self.assertEqual(parse_qs(urlsplit(payload["link"]).query)["file"], ["t"])

    def test_non_prowlarr_download_url_is_unchanged(self):
        urls = [
            "https://indexer.example/download?file=Long+release+title",
            "https://indexer.example/7/download?link=opaque&file=Long+release+title",
            "magnet:?xt=urn:btih:" + HASH1,
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(importer.normalize_prowlarr_download_url(url), url)

    def test_already_short_file_value_is_left_byte_for_byte_unchanged(self):
        original = self.make_proxy_url(file_value="t")
        self.assertEqual(importer.normalize_prowlarr_download_url(original), original)

    def test_missing_prowlarr_query_signature_is_not_rewritten(self):
        original = "http://localhost:9696/7/download?apikey=key&file=Long+title"
        self.assertEqual(importer.normalize_prowlarr_download_url(original), original)

    def test_resolve_link_uses_shortened_url_before_http_request(self):
        original = self.make_proxy_url(file_value="Bloodsport | " + ("voice track " * 100))
        expected_request_url = importer.normalize_prowlarr_download_url(original)
        magnet = "magnet:?xt=urn:btih:" + HASH1
        redirect = importer.HTTPError(
            expected_request_url, 301, "Moved Permanently",
            {"Location": magnet}, None,
        )
        client = importer.HttpClient(timeout=5, user_agent="arr2torr-test")
        with mock.patch.object(importer.NO_REDIRECT_OPENER, "open", side_effect=redirect) as open_mock:
            result = client.resolve_link(original)

        self.assertEqual(result, magnet)
        request = open_mock.call_args.args[0]
        self.assertEqual(request.full_url, expected_request_url)
        self.assertEqual(parse_qs(urlsplit(request.full_url).query)["file"], ["t"])



def make_config(root):
    return importer.Config(
        name="radarr-1080",
        arr_type="radarr",
        arr_url="http://127.0.0.1:7878",
        arr_api_key="test-key",
        torrserver_url="http://127.0.0.1:8092",
        category="movie",
        target_quality=1080,
        state_db=str(root / "state.db"),
        lock_file=str(root / "radarr-1080.lock"),
        resolve_download_url=False,
        verification_timeout_sec=10,
        verification_poll_interval_sec=0.2,
        retry_backoff_sec=1,
        max_add_attempts=3,
        radarr_blocklist_enabled=True,
        sonarr_blocklist_enabled=True,
    )


class VerificationSlotTests(unittest.TestCase):
    def open_db(self, root):
        return importer.StateDB(str(root / "state.db"))

    def test_profiles_have_independent_quotas_and_composite_primary_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.open_db(root)
            db.reconcile_verification_slots("radarr-1080", 6)
            db.reconcile_verification_slots("sonarr-4k", 3)

            info = db.conn.execute("PRAGMA table_info(verification_slots)").fetchall()
            primary_key = [
                row["name"] for row in sorted(info, key=lambda row: row["pk"])
                if int(row["pk"]) > 0
            ]
            self.assertEqual(primary_key, ["instance_id", "slot_no"])
            self.assertEqual(
                db.conn.execute("SELECT COUNT(*) FROM verification_slots").fetchone()[0],
                9,
            )
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (0, 6))
            self.assertEqual(db.verification_slot_counts("sonarr-4k"), (0, 3))

            for index in range(6):
                claim = db.claim_verification_slot(
                    "radarr-1080", f"{index + 1:040x}", "radarr-run",
                )
                self.assertIsInstance(claim, tuple)
            for index in range(3):
                claim = db.claim_verification_slot(
                    "sonarr-4k", f"{index + 20:040x}", "sonarr-run",
                )
                self.assertIsInstance(claim, tuple)

            self.assertEqual(
                db.claim_verification_slot("radarr-1080", "a" * 40, "overflow"),
                "no_free_slot",
            )
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (6, 0))
            self.assertEqual(db.verification_slot_counts("sonarr-4k"), (3, 0))
            db.close()

    def test_duplicate_hash_is_global_but_foreign_slots_cannot_be_claimed_or_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.open_db(Path(tmp))
            db.reconcile_verification_slots("radarr-1080", 2)
            db.reconcile_verification_slots("sonarr-1080", 2)
            claim = db.claim_verification_slot("radarr-1080", HASH1, "radarr-run")
            self.assertIsInstance(claim, tuple)
            slot_no, token = claim

            self.assertEqual(
                db.claim_verification_slot("sonarr-1080", HASH1, "sonarr-run"),
                "already_claimed",
            )
            self.assertFalse(
                db.release_verification_slot("sonarr-1080", slot_no, token)
            )
            self.assertFalse(
                db.heartbeat_verification_slot("sonarr-1080", slot_no, token)
            )
            self.assertTrue(
                db.heartbeat_verification_slot("radarr-1080", slot_no, token)
            )
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (1, 1))
            self.assertEqual(db.verification_slot_counts("sonarr-1080"), (0, 2))
            db.close()

    def test_same_profile_slot_claim_is_atomic_under_concurrent_contenders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.open_db(root)
            db.reconcile_verification_slots("radarr-1080", 1)
            db.close()

            barrier = threading.Barrier(2)
            results = []
            result_lock = threading.Lock()

            def contender(torrent_hash):
                worker_db = importer.StateDB(str(root / "state.db"), initialize=False)
                try:
                    barrier.wait(timeout=3)
                    result = worker_db.claim_verification_slot(
                        "radarr-1080", torrent_hash, "same-profile-run",
                    )
                    with result_lock:
                        results.append(result)
                finally:
                    worker_db.close()

            threads = [
                threading.Thread(target=contender, args=("1" * 40,)),
                threading.Thread(target=contender, args=("2" * 40,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

            self.assertEqual(sum(isinstance(result, tuple) for result in results), 1)
            self.assertEqual(results.count("no_free_slot"), 1)

    def test_quota_decrease_drains_occupied_excess_slots_and_deletes_free_excess(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.open_db(Path(tmp))
            db.reconcile_verification_slots("radarr-1080", 4)
            claims = [
                db.claim_verification_slot("radarr-1080", f"{i:040x}", "run")
                for i in range(1, 4)
            ]
            self.assertTrue(all(isinstance(claim, tuple) for claim in claims))

            db.reconcile_verification_slots("radarr-1080", 2)
            rows = db.conn.execute(
                """SELECT slot_no, status, retire_when_free
                   FROM verification_slots WHERE instance_id = 'radarr-1080'
                   ORDER BY slot_no"""
            ).fetchall()
            self.assertEqual(
                [(row["slot_no"], row["status"], row["retire_when_free"]) for row in rows],
                [(1, "occupied", 0), (2, "occupied", 0), (3, "occupied", 1)],
            )

            slot3, token3 = claims[2]
            self.assertTrue(db.release_verification_slot("radarr-1080", slot3, token3))
            rows = db.conn.execute(
                """SELECT slot_no FROM verification_slots
                   WHERE instance_id = 'radarr-1080' ORDER BY slot_no"""
            ).fetchall()
            self.assertEqual([row["slot_no"] for row in rows], [1, 2])
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (2, 0))
            db.close()

    def test_quota_decrease_counts_draining_workers_until_they_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.open_db(Path(tmp))
            db.reconcile_verification_slots("radarr-1080", 4)
            claims = [
                db.claim_verification_slot("radarr-1080", f"{i:040x}", "run")
                for i in range(1, 4)
            ]
            self.assertTrue(all(isinstance(claim, tuple) for claim in claims))

            db.reconcile_verification_slots("radarr-1080", 2)
            slot1, token1 = claims[0]
            slot3, token3 = claims[2]

            # Freeing one non-draining slot must not admit a third active
            # verification while two current workers (one draining) remain.
            self.assertTrue(db.release_verification_slot("radarr-1080", slot1, token1))
            self.assertEqual(
                db.claim_verification_slot("radarr-1080", "9" * 40, "new-run"),
                "no_free_slot",
            )
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (2, 1))

            # Once the excess draining worker exits, the profile may use the
            # free in-quota row, never exceeding its new quota of two.
            self.assertTrue(db.release_verification_slot("radarr-1080", slot3, token3))
            replacement = db.claim_verification_slot(
                "radarr-1080", "9" * 40, "new-run",
            )
            self.assertIsInstance(replacement, tuple)
            self.assertEqual(db.verification_slot_counts("radarr-1080"), (2, 0))
            db.close()

    def test_profile_toml_max_in_flight_values_are_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = Path(__file__).resolve().parents[1] / "config"
            expected = {
                "radarr-1080": 2,
                "radarr-4k": 3,
                "sonarr-1080": 4,
                "sonarr-4k": 7,
            }
            loaded = {}
            for name, value in expected.items():
                original = (config_dir / f"{name}.toml.example").read_text()
                updated = []
                for line in original.splitlines():
                    if line.startswith("max_in_flight = "):
                        line = f"max_in_flight = {value} # test override"
                    updated.append(line)
                config_path = root / f"{name}.toml"
                config_path.write_text("\n".join(updated) + "\n")
                loaded[name] = importer.config_from_file(str(config_path)).max_in_flight

            self.assertEqual(loaded, expected)
            with self.assertRaises(ValueError):
                importer.replace(make_config(root), max_in_flight=0).normalized()

    def test_restart_recovery_deletes_abandoned_draining_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.open_db(root)
            db.reconcile_verification_slots("radarr-1080", 3)
            claims = [
                db.claim_verification_slot("radarr-1080", f"{index:040x}", "interrupted-run")
                for index in range(1, 4)
            ]
            self.assertTrue(all(isinstance(claim, tuple) for claim in claims))
            db.reconcile_verification_slots("radarr-1080", 2)
            draining = db.conn.execute(
                """SELECT retire_when_free FROM verification_slots
                   WHERE instance_id='radarr-1080' AND slot_no=3"""
            ).fetchone()
            self.assertEqual(draining["retire_when_free"], 1)
            db.close()

            restarted = self.open_db(root)
            self.assertEqual(restarted.recover_abandoned_verification_slots("radarr-1080"), 3)
            restarted.reconcile_verification_slots("radarr-1080", 2)
            slot_numbers = [
                row["slot_no"] for row in restarted.conn.execute(
                    "SELECT slot_no FROM verification_slots WHERE instance_id='radarr-1080' ORDER BY slot_no"
                )
            ]
            self.assertEqual(slot_numbers, [1, 2])
            self.assertEqual(restarted.verification_slot_counts("radarr-1080"), (0, 2))
            restarted.close()

    def test_quota_increase_adds_only_own_rows_and_revives_own_draining_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.open_db(Path(tmp))
            db.reconcile_verification_slots("radarr-1080", 1)
            db.reconcile_verification_slots("sonarr-1080", 2)
            claim = db.claim_verification_slot("radarr-1080", HASH1, "run")
            self.assertIsInstance(claim, tuple)
            slot_no, token = claim

            db.reconcile_verification_slots("radarr-1080", 3)
            self.assertTrue(db.heartbeat_verification_slot("radarr-1080", slot_no, token))
            rows = db.conn.execute(
                "SELECT slot_no, retire_when_free FROM verification_slots WHERE instance_id=? ORDER BY slot_no",
                ("radarr-1080",),
            ).fetchall()
            self.assertEqual([(r["slot_no"], r["retire_when_free"]) for r in rows], [(1, 0), (2, 0), (3, 0)])
            self.assertEqual(db.verification_slot_counts("sonarr-1080"), (0, 2))
            self.assertEqual(
                db.conn.execute(
                    "SELECT COUNT(*) FROM verification_slots WHERE instance_id='sonarr-1080'"
                ).fetchone()[0],
                2,
            )
            db.close()

    def test_reconciliation_recovers_only_calling_profile_leases_without_charging_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.open_db(root)
            db.reconcile_verification_slots("radarr-1080", 2)
            db.reconcile_verification_slots("sonarr-4k", 2)

            grab = make_grab(HASH1, 10, "Interrupted candidate")
            self.assertTrue(db.claim_pending(grab, "radarr-1080", {}, 10))
            self.assertTrue(db.begin_verification_window(HASH1))
            radarr_claim = db.claim_verification_slot("radarr-1080", HASH1, "old-radarr-run")
            sonarr_claim = db.claim_verification_slot("sonarr-4k", "7" * 40, "live-sonarr-run")
            self.assertIsInstance(radarr_claim, tuple)
            self.assertIsInstance(sonarr_claim, tuple)
            db.close()

            recovered = self.open_db(root)
            self.assertEqual(recovered.recover_abandoned_verification_slots("radarr-1080"), 1)
            recovered.reconcile_verification_slots("radarr-1080", 2)
            pending = recovered.pending_rows("radarr-1080")
            self.assertEqual(len(pending), 1)
            self.assertIsNone(pending[0]["verification_started_at"])
            self.assertEqual(pending[0]["last_status"], "verification-worker-interrupted-recovered")
            self.assertEqual(pending[0]["verification_attempt_count"], 0)
            self.assertEqual(pending[0]["attempt_count"], 0)
            self.assertEqual(recovered.verification_slot_counts("radarr-1080"), (0, 2))
            self.assertEqual(recovered.verification_slot_counts("sonarr-4k"), (1, 1))

            foreign = recovered.conn.execute(
                """SELECT instance_id, status, torrent_hash FROM verification_slots
                   WHERE instance_id='sonarr-4k' AND status='occupied'"""
            ).fetchone()
            self.assertEqual(
                (foreign["instance_id"], foreign["status"], foreign["torrent_hash"]),
                ("sonarr-4k", "occupied", "7" * 40),
            )
            recovered.close()

    def test_profile_process_lock_prevents_recovery_while_same_profile_is_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_path = str(root / "radarr-1080.lock")
            first_lock = importer.ProcessLock(lock_path)
            first_lock.__enter__()
            try:
                db = self.open_db(root)
                db.reconcile_verification_slots("radarr-1080", 1)
                claim = db.claim_verification_slot("radarr-1080", HASH1, "live-run")
                self.assertIsInstance(claim, tuple)

                second_lock = importer.ProcessLock(lock_path)
                with self.assertRaises(importer.ImporterError):
                    second_lock.__enter__()
                self.assertEqual(db.verification_slot_counts("radarr-1080"), (1, 0))
                db.close()
            finally:
                first_lock.__exit__(None, None, None)

            second_lock = importer.ProcessLock(lock_path)
            with second_lock:
                db = self.open_db(root)
                self.assertEqual(db.recover_abandoned_verification_slots("radarr-1080"), 1)
                db.reconcile_verification_slots("radarr-1080", 1)
                self.assertEqual(db.verification_slot_counts("radarr-1080"), (0, 1))
                db.close()


class VerificationEvidenceTests(unittest.TestCase):
    def test_hash_presence_without_file_stats_is_not_success(self):
        record = {
            "hash": HASH1,
            "stat": 0,
            "stat_string": "Torrent added",
        }
        self.assertIsNone(importer.verification_evidence(record))

    def test_valid_file_stats_are_success_evidence(self):
        self.assertEqual(importer.verification_evidence(ready_record(HASH1)), "usable-file-stats")
        self.assertEqual(
            importer.verification_evidence({
                "hash": HASH1, "FileStats": [{"ID": 1, "Path": "Season 1/Episode 1.mkv"}],
            }),
            "usable-file-stats",
        )
        self.assertIsNone(importer.verification_evidence(None))

    def test_empty_or_malformed_file_stats_are_rejected(self):
        invalid_stats = [
            [],
            [{"id": 0, "path": "movie.mkv"}],
            [{"id": 1, "path": "movie.mkv"}, {"id": 1, "path": "other.mkv"}],
            [{"id": 1, "path": "movie.mkv"}, {"id": 2, "path": "movie.mkv"}],
            [{"id": 1, "path": "../outside.mkv"}],
            [{"id": 1, "path": "/absolute/movie.mkv"}],
            [{"id": 1, "path": "C:/outside/movie.mkv"}],
            [{"id": 1, "path": r"folder\\movie.mkv"}],
            [{"id": 1, "path": ""}],
            ["not-a-file-object"],
        ]
        for stats in invalid_stats:
            with self.subTest(stats=stats):
                self.assertIsNone(
                    importer.verification_evidence({"hash": HASH1, "file_stats": stats})
                )

class FileStatsPersistenceTests(unittest.TestCase):
    def make_pending(self, db, torrent_hash=HASH1):
        grab = make_grab(torrent_hash)
        self.assertTrue(db.claim_pending(grab, "radarr-1080", {}, 120))
        return grab

    def test_confirmation_stores_ordered_filestats_and_drop_state_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            self.make_pending(db)
            record = ready_record(HASH1)
            record["file_stats"] = [
                {"id": 8, "path": "Season 1/Episode 2.mkv", "length": 2048},
                {"id": 3, "path": "Season 1/Episode 1.mkv", "length": 1024},
            ]

            confirmed = db.confirm_pending(HASH1, record)
            self.assertIsNotNone(confirmed)
            self.assertIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows(), [])

            stored = db.conn.execute(
                "SELECT * FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()
            self.assertIsNotNone(stored)
            self.assertEqual(stored["schema_version"], importer.FILE_STATS_SCHEMA_VERSION)
            files = json.loads(stored["files_json"])
            self.assertEqual(files, [
                {"id": 8, "path": "Season 1/Episode 2.mkv", "length": 2048},
                {"id": 3, "path": "Season 1/Episode 1.mkv", "length": 1024},
            ])
            self.assertEqual(
                stored["files_sha256"],
                importer.hashlib.sha256(stored["files_json"].encode("utf-8")).hexdigest(),
            )
            self.assertEqual(stored["cache_drop_status"], "pending")
            db.close()

    def test_sqlite_commit_failure_rolls_back_file_stats_and_never_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.make_pending(db)
            db.conn.execute(
                """
                CREATE TRIGGER reject_import_insert
                BEFORE INSERT ON imports
                BEGIN
                    SELECT RAISE(ABORT, 'simulated SQLite write failure');
                END;
                """
            )
            db.conn.commit()
            ts = mock.Mock()

            with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated SQLite write failure"):
                importer.confirm_verified_pending(
                    cfg, ts, db, HASH1, ready_record(HASH1),
                )

            self.assertNotIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows()[0]["hash"], HASH1)
            self.assertEqual(
                db.conn.execute("SELECT COUNT(*) FROM torrent_file_stats").fetchone()[0],
                0,
            )
            ts.request_json.assert_not_called()
            db.close()

    def test_invalid_or_wrong_hash_filestats_leave_pending_row_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            self.make_pending(db)
            bad = ready_record(HASH1)
            bad["hash"] = HASH2

            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                db.confirm_pending(HASH1, bad)

            unsafe = ready_record(HASH1)
            unsafe["file_stats"] = [{"id": 1, "path": "../outside.mkv", "length": 100}]
            with self.assertRaisesRegex(ValueError, "not usable"):
                db.confirm_pending(HASH1, unsafe)

            self.assertNotIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows()[0]["hash"], HASH1)
            self.assertEqual(
                db.conn.execute("SELECT COUNT(*) FROM torrent_file_stats").fetchone()[0],
                0,
            )
            db.close()

    def test_v143_database_gets_additive_filestats_table_without_rewriting_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "state.db")
            db = importer.StateDB(db_path)
            imported = make_grab(HASH2, 22, "Legacy Imported Movie")
            pending = make_grab(HASH1, 21, "Legacy Pending Movie")
            db.add(imported, "sonarr-1080", {"tmdbId": 654})
            db.claim_pending(pending, "radarr-1080", {"tmdbId": 321}, 120)
            db.conn.execute("DROP TABLE torrent_file_stats")
            db.conn.commit()
            db.close()

            migrated = importer.StateDB(db_path)
            self.assertEqual(migrated.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(migrated.all_hashes(), {HASH2})
            self.assertEqual(migrated.pending_rows()[0]["hash"], HASH1)
            self.assertEqual(
                migrated.conn.execute("SELECT COUNT(*) FROM torrent_file_stats").fetchone()[0],
                0,
            )
            migrated.close()

    def test_new_verification_does_not_steal_an_in_progress_drop_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertTrue(db.claim_cache_drop(HASH1))

            # An explicit rebuild/re-verification may update the immutable
            # inventory while another profile is completing the current drop.
            self.assertTrue(db.claim_pending(
                grab, "radarr-1080", {}, 120, allow_known=True,
            ))
            db.confirm_pending(HASH1, ready_record(HASH1))

            row = db.conn.execute(
                "SELECT cache_drop_status, cache_drop_attempt_count "
                "FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()
            self.assertEqual(row["cache_drop_status"], "in_progress")
            self.assertEqual(row["cache_drop_attempt_count"], 1)
            self.assertFalse(db.claim_cache_drop(HASH1))
            db.complete_cache_drop(HASH1)
            self.assertEqual(
                db.conn.execute(
                    "SELECT cache_drop_status FROM torrent_file_stats WHERE hash = ?",
                    (HASH1,),
                ).fetchone()[0],
                "dropped",
            )
            db.close()

    def test_reverification_rearms_a_previously_dropped_cache_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertTrue(db.claim_cache_drop(HASH1))
            db.complete_cache_drop(HASH1)

            self.assertTrue(db.claim_pending(
                grab, "radarr-1080", {}, 120, allow_known=True,
            ))
            db.confirm_pending(HASH1, ready_record(HASH1))
            row = db.conn.execute(
                "SELECT cache_drop_status, cache_drop_attempt_count, cache_dropped_at "
                "FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()
            self.assertEqual(row["cache_drop_status"], "pending")
            self.assertEqual(row["cache_drop_attempt_count"], 0)
            self.assertIsNone(row["cache_dropped_at"])
            db.close()


    def test_cache_drop_claim_is_exclusive_and_success_is_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))

            self.assertTrue(db.claim_cache_drop(HASH1))
            self.assertFalse(db.claim_cache_drop(HASH1))
            db.complete_cache_drop(HASH1)
            self.assertFalse(db.claim_cache_drop(HASH1))
            self.assertEqual(db.pending_cache_drop_hashes(), [])
            row = db.conn.execute(
                "SELECT cache_drop_status, cache_drop_attempt_count, cache_dropped_at "
                "FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()
            self.assertEqual(row["cache_drop_status"], "dropped")
            self.assertEqual(row["cache_drop_attempt_count"], 1)
            self.assertIsNotNone(row["cache_dropped_at"])
            db.close()

    def test_failed_drop_is_deferred_then_can_be_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertTrue(db.claim_cache_drop(HASH1))
            db.defer_cache_drop(HASH1, "simulated timeout")
            self.assertEqual(db.pending_cache_drop_hashes(), [])

            db.conn.execute(
                "UPDATE torrent_file_stats SET cache_drop_next_retry_at = ? WHERE hash = ?",
                (importer.iso_now(), HASH1),
            )
            db.conn.commit()
            self.assertEqual(db.pending_cache_drop_hashes(), [HASH1])
            self.assertTrue(db.claim_cache_drop(HASH1))
            db.close()

    def test_drop_request_is_sent_only_after_file_stats_are_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "state.db")
            cfg = make_config(Path(tmp))
            db = importer.StateDB(db_path)
            self.make_pending(db)
            ts = mock.Mock()

            def request(*args, **kwargs):
                check = sqlite3.connect(db_path)
                try:
                    row = check.execute(
                        "SELECT files_json, cache_drop_status FROM torrent_file_stats WHERE hash = ?",
                        (HASH1,),
                    ).fetchone()
                    pending = check.execute(
                        "SELECT COUNT(*) FROM pending_adds WHERE hash = ?", (HASH1,)
                    ).fetchone()[0]
                finally:
                    check.close()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row[0])[0]["path"], "Example.mkv")
                self.assertEqual(row[1], "in_progress")
                self.assertEqual(pending, 0)
                self.assertEqual(kwargs["payload"], {"action": "drop", "hash": HASH1})
                self.assertEqual(kwargs["retry_count"], 0)
                return None

            ts.request_json.side_effect = request
            completed = importer.confirm_verified_pending(
                cfg, ts, db, HASH1, ready_record(HASH1),
            )
            self.assertIsNotNone(completed)
            ts.request_json.assert_called_once()
            state = db.conn.execute(
                "SELECT cache_drop_status FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()[0]
            self.assertEqual(state, "dropped")
            db.close()

    def test_drop_http_error_keeps_durable_retry_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            ts = mock.Mock()
            ts.request_json.side_effect = importer.HttpStatusError(
                503, "POST", "http://127.0.0.1:8092/torrents", "temporary",
            )

            self.assertFalse(importer.drop_torrent_cache(cfg, ts, db, HASH1))
            row = db.conn.execute(
                "SELECT cache_drop_status, cache_drop_last_error, cache_drop_next_retry_at "
                "FROM torrent_file_stats WHERE hash = ?", (HASH1,)
            ).fetchone()
            self.assertEqual(row["cache_drop_status"], "pending")
            self.assertIn("HTTP 503", row["cache_drop_last_error"])
            self.assertIsNotNone(row["cache_drop_next_retry_at"])
            db.close()


    def test_pending_drop_queue_retries_the_action_on_a_later_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertTrue(db.claim_cache_drop(HASH1))
            db.defer_cache_drop(HASH1, "initial timeout")
            db.conn.execute(
                "UPDATE torrent_file_stats SET cache_drop_next_retry_at = ? WHERE hash = ?",
                (importer.iso_now(), HASH1),
            )
            db.conn.commit()

            ts = mock.Mock()
            ts.request_json.return_value = None
            self.assertEqual(importer.process_pending_cache_drops(cfg, ts, db), 1)
            ts.request_json.assert_called_once_with(
                "POST", "http://127.0.0.1:8092/torrents",
                payload={"action": "drop", "hash": HASH1}, retry_count=0,
            )
            self.assertEqual(
                db.conn.execute(
                    "SELECT cache_drop_status FROM torrent_file_stats WHERE hash = ?",
                    (HASH1,),
                ).fetchone()[0],
                "dropped",
            )
            db.close()

    def test_interrupted_in_progress_drop_becomes_claimable_after_stale_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            self.make_pending(db)
            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertTrue(db.claim_cache_drop(HASH1))
            stale = (
                importer.datetime.now(importer.timezone.utc)
                - importer.timedelta(seconds=importer.CACHE_DROP_STALE_SEC + 1)
            ).isoformat()
            db.conn.execute(
                "UPDATE torrent_file_stats SET cache_drop_started_at = ? WHERE hash = ?",
                (stale, HASH1),
            )
            db.conn.commit()
            self.assertEqual(db.pending_cache_drop_hashes(), [HASH1])
            self.assertTrue(db.claim_cache_drop(HASH1))
            db.close()


class PendingStateTests(unittest.TestCase):
    def test_three_file_stats_windows_fail_independently_of_add_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            db.claim_pending(grab, "radarr-1080", {}, 10)
            self.assertEqual(db.start_add_attempt(HASH1, 3, 10), 1)

            for expected, expected_state in (
                (1, "verification_retry_wait"),
                (2, "verification_retry_wait"),
                (3, "failed"),
            ):
                if expected > 1:
                    db.conn.execute(
                        "UPDATE pending_adds SET next_retry_at = ? WHERE hash = ?",
                        (importer.iso_now(), HASH1),
                    )
                    db.conn.commit()
                    self.assertTrue(db.begin_verification_window(HASH1))
                state, count = db.complete_verification_timeout(HASH1, 1)
                self.assertEqual((state, count), (expected_state, expected))

            row = db.pending_rows()[0]
            self.assertEqual(row["attempt_count"], 1)
            self.assertEqual(row["verification_attempt_count"], 3)
            self.assertEqual(row["terminal_reason"], "verification_attempts_exhausted")
            self.assertIsNone(row["verification_started_at"])
            db.close()

    def test_v141_database_migrates_in_place_without_resetting_pending_or_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "state.db")
            db = importer.StateDB(db_path)
            pending_grab = make_grab(HASH1, 21, "Pending Legacy Movie")
            imported_grab = make_grab(HASH2, 22, "Imported Legacy Movie")
            db.claim_pending(pending_grab, "radarr-1080", {"tmdbId": 321}, 120)
            db.start_add_attempt(HASH1, 3, 120)
            db.add(imported_grab, "sonarr-1080", {"tmdbId": 654})
            db.close()

            # Downgrade only the three v1.4.2 columns to emulate a v1.4.1 database.
            legacy = sqlite3.connect(db_path)
            for column in (
                "verification_attempt_count",
                "verification_started_at",
                "terminal_reason",
            ):
                legacy.execute(f"ALTER TABLE pending_adds DROP COLUMN {column}")
            legacy.commit()
            legacy.close()

            migrated = importer.StateDB(db_path)
            columns = {
                row["name"]
                for row in migrated.conn.execute("PRAGMA table_info(pending_adds)").fetchall()
            }
            self.assertTrue({
                "verification_attempt_count", "verification_started_at", "terminal_reason",
            }.issubset(columns))
            row = migrated.pending_rows("radarr-1080")[0]
            self.assertEqual(row["hash"], HASH1)
            self.assertEqual(row["attempt_count"], 1)
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["verification_attempt_count"], 0)
            self.assertIsNone(row["verification_started_at"])
            self.assertIsNone(row["terminal_reason"])
            self.assertEqual(migrated.all_hashes(), {HASH2})
            migrated.close()

    def test_interrupted_verification_recovery_does_not_consume_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            db.claim_pending(grab, "radarr-1080", {}, 10)
            db.begin_verification_window(HASH1)
            self.assertEqual(db.recover_interrupted_verifications("radarr-1080"), 1)
            row = db.pending_rows()[0]
            self.assertEqual(row["verification_attempt_count"], 0)
            self.assertIsNone(row["verification_started_at"])
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["last_status"], "verification-interrupted-recovered")
            db.close()

    def test_pending_hash_is_not_imported_until_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            db.begin_pending(grab, "radarr-1080", {"imdbId": "tt123"}, 120)
            self.assertNotIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows()[0]["status"], "pending")

            columns = {
                row["name"]
                for row in db.conn.execute("PRAGMA table_info(pending_adds)").fetchall()
            }
            self.assertNotIn("downloadUrl", columns)
            self.assertNotIn("magnet:", repr(db.pending_rows()))

            db.confirm_pending(HASH1, ready_record(HASH1))
            self.assertIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows(), [])
            db.close()

    def test_second_instance_cannot_claim_same_pending_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 1)
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 0)
            self.assertEqual(len(db.pending_rows()), 1)
            db.close()

    def test_verified_import_cannot_be_claimed_again_from_a_stale_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            db.add(grab, "radarr-1080", {"imdbId": "tt123"})
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 0)
            self.assertEqual(db.pending_rows(), [])
            db.close()

    def test_failed_attempt_uses_backoff_and_attempt_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = importer.StateDB(str(Path(tmp) / "state.db"))
            grab = make_grab()
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 1)
            self.assertEqual(db.fail_pending(HASH1, "timeout", 3, 1), "retry_wait")

            db.conn.execute(
                "UPDATE pending_adds SET next_retry_at = ? WHERE hash = ?",
                (importer.iso_now(), HASH1),
            )
            db.conn.commit()
            self.assertTrue(
                importer.pending_retry_due(
                    db.pending_rows()[0], "radarr-1080",
                    importer.datetime.now(importer.timezone.utc), 3,
                )
            )
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 2)
            self.assertEqual(db.fail_pending(HASH1, "timeout again", 3, 1), "retry_wait")

            db.conn.execute(
                "UPDATE pending_adds SET next_retry_at = ? WHERE hash = ?",
                (importer.iso_now(), HASH1),
            )
            db.conn.commit()
            self.assertEqual(db.begin_pending(grab, "radarr-1080", {}, 120), 3)
            self.assertEqual(db.fail_pending(HASH1, "last timeout", 3, 1), "failed")
            self.assertFalse(
                importer.pending_retry_due(
                    db.pending_rows()[0], "radarr-1080",
                    importer.datetime.now(importer.timezone.utc), 3,
                )
            )
            db.close()


class BatchVerificationTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(importer, "drop_torrent_cache", return_value=True)
        self.drop_cache_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def get_404(self, _cfg, _ts, torrent_hash):
        raise importer.HttpStatusError(
            404, "POST", "http://127.0.0.1:8092/torrents", f"not found: {torrent_hash}",
        )

    def test_immediate_add_file_stats_confirms_without_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver") as list_mock,
                mock.patch.object(
                    importer, "fetch_torrserver_item", side_effect=self.get_404,
                ) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"imdbId": "tt123"}),
                mock.patch.object(
                    importer, "add_to_torrserver", return_value=ready_record(HASH1),
                ) as add_mock,
                mock.patch.object(importer.time, "sleep") as sleep_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            get_mock.assert_called_once_with(mock.ANY, mock.ANY, HASH1)
            add_mock.assert_called_once()
            list_mock.assert_not_called()
            sleep_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.all_hashes(), {HASH1})
            self.assertEqual(db.pending_rows(), [])
            db.close()
            self.assertEqual(self.drop_cache_mock.call_count, 1)
            self.assertEqual(self.drop_cache_mock.call_args.args[-1], HASH1)


    def test_add_acknowledgement_is_polled_in_run_until_file_stats_appear(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            calls = 0

            def get_item(_cfg, _ts, torrent_hash):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise self.get_404(_cfg, _ts, torrent_hash)
                if calls == 2:
                    return {"hash": HASH1, "stat": 1, "stat_string": "Torrent getting info"}
                return ready_record(HASH1)

            clock = FakeClock()
            def advance_wait(seconds):
                clock.sleep(seconds)
                return False
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver") as list_mock,
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"imdbId": "tt123"}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    return_value={"hash": HASH1, "stat_string": "Torrent added"},
                ) as add_mock,
                mock.patch.object(importer.time, "monotonic", side_effect=clock.monotonic),
                mock.patch.object(importer.SHUTDOWN_EVENT, "wait", side_effect=advance_wait) as wait_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(get_mock.call_count, 3)
            add_mock.assert_called_once()
            list_mock.assert_not_called()
            self.assertGreaterEqual(wait_mock.call_count, 2)
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.all_hashes(), {HASH1})
            self.assertEqual(db.pending_rows(), [])
            db.close()
    def test_next_timer_run_confirms_pending_hash_by_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            self.assertTrue(db.claim_pending(grab, cfg.name, {"imdbId": "tt123"}, 10))
            self.assertEqual(db.start_add_attempt(HASH1, 3, 10), 1)
            db.observe_pending(HASH1, "add-accepted: Torrent added")
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver") as list_mock,
                mock.patch.object(
                    importer, "fetch_torrserver_item", return_value=ready_record(HASH1),
                ) as get_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            get_mock.assert_called_once_with(mock.ANY, mock.ANY, HASH1)
            add_mock.assert_not_called()
            list_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.all_hashes(), {HASH1})
            self.assertEqual(db.pending_rows(), [])
            db.close()
            self.assertEqual(self.drop_cache_mock.call_count, 1)
            self.assertEqual(self.drop_cache_mock.call_args.args[-1], HASH1)


    def test_present_incomplete_or_db_only_object_is_polled_until_its_own_timeout(self):
        for status in ("Torrent working", "Torrent in db"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                cfg = make_config(Path(tmp))
                grab = make_grab()
                existing = {"hash": HASH1, "stat": 5, "stat_string": status}
                clock = FakeClock()
                def advance_wait(seconds):
                    clock.sleep(seconds)
                    return False
                with (
                    mock.patch.object(importer, "fetch_history", return_value=[grab]),
                    mock.patch.object(importer, "fetch_torrserver") as list_mock,
                    mock.patch.object(importer, "fetch_torrserver_item", return_value=existing) as get_mock,
                    mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                    mock.patch.object(importer, "add_to_torrserver") as add_mock,
                    mock.patch.object(importer.time, "monotonic", side_effect=clock.monotonic),
                    mock.patch.object(importer.SHUTDOWN_EVENT, "wait", side_effect=advance_wait),
                ):
                    rc = importer.run(cfg)

                self.assertEqual(rc, 0)
                self.assertGreater(get_mock.call_count, 1)
                add_mock.assert_not_called()
                list_mock.assert_not_called()
                db = importer.StateDB(cfg.state_db)
                self.assertNotIn(HASH1, db.all_hashes())
                row = db.pending_rows()[0]
                self.assertEqual(row["status"], "verification_retry_wait")
                self.assertEqual(row["attempt_count"], 0)
                self.assertEqual(row["verification_attempt_count"], 1)
                self.assertIsNotNone(row["next_retry_at"])
                self.assertEqual(row["tmdb_id"], "123")
                self.assertEqual(row["last_status"], "verification-timeout-deferred")
                db.close()

    def test_existing_ready_hash_is_recorded_and_not_queried_on_idle_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(
                    importer, "fetch_torrserver_item", return_value=ready_record(HASH1),
                ) as get_mock,
                mock.patch.object(importer, "fetch_torrserver") as list_mock,
                mock.patch.object(importer, "fetch_media") as media_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                self.assertEqual(importer.run(cfg), 0)
                get_mock.assert_called_once()
                db = importer.StateDB(cfg.state_db)
                self.assertIn(HASH1, db.all_hashes())
                db.close()

                get_mock.reset_mock()
                self.assertEqual(importer.run(cfg), 0)
                get_mock.assert_not_called()
                list_mock.assert_not_called()
                media_mock.assert_not_called()
                add_mock.assert_not_called()

    def test_no_work_means_no_torrserver_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.add(grab, cfg.name, {})
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver") as list_mock,
                mock.patch.object(importer, "fetch_torrserver_item") as get_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            list_mock.assert_not_called()
            get_mock.assert_not_called()
            add_mock.assert_not_called()

    def test_cross_instance_pending_claim_blocks_duplicate_get_and_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            self.assertTrue(db.claim_pending(grab, "sonarr-1080", {}, 10))
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item") as get_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            get_mock.assert_not_called()
            add_mock.assert_not_called()

    def test_first_404_after_accepted_add_is_not_immediately_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.claim_pending(grab, cfg.name, {}, 10)
            db.start_add_attempt(HASH1, 3, 10)
            db.observe_pending(HASH1, "add-accepted: Torrent added")
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            add_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows()[0]
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["missing_observations"], 1)
            self.assertEqual(row["attempt_count"], 1)
            db.close()

    def test_second_404_moves_attempt_to_bounded_retry_without_same_run_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.claim_pending(grab, cfg.name, {}, 10)
            db.start_add_attempt(HASH1, 3, 10)
            db.record_missing_observation(HASH1, "first 404")
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            add_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows()[0]
            self.assertEqual(row["status"], "retry_wait")
            self.assertEqual(row["attempt_count"], 1)
            db.close()



    def test_due_retry_checks_exact_hash_then_increments_only_real_add_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.claim_pending(grab, cfg.name, {"imdbId": "tt123"}, 10)
            db.start_add_attempt(HASH1, 3, 10)
            db.conn.execute(
                "UPDATE pending_adds SET status='retry_wait', next_retry_at=?, missing_observations=2 WHERE hash=?",
                (
                    (importer.datetime.now(importer.timezone.utc) - importer.timedelta(seconds=2)).isoformat(),
                    HASH1,
                ),
            )
            db.conn.commit()
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"imdbId": "tt123"}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    return_value={"hash": HASH1, "stat_string": "Torrent added"},
                ) as add_mock,
                mock.patch.object(importer.time, "sleep"),
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(get_mock.call_count, 2)  # pre-add check + in-run reconciliation
            add_mock.assert_called_once()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows()[0]
            self.assertEqual(row["attempt_count"], 2)
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["missing_observations"], 0)
            db.close()
    def test_new_candidate_is_claimed_before_first_get_and_queued_after_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            calls = 0

            def inspect_claim_before_get(_cfg, _ts, torrent_hash):
                nonlocal calls
                calls += 1
                if calls == 1:
                    db = importer.StateDB(cfg.state_db)
                    try:
                        rows = db.pending_rows(cfg.name)
                        self.assertEqual(len(rows), 1)
                        self.assertEqual(rows[0]["hash"], torrent_hash)
                        self.assertEqual(rows[0]["status"], "pending")
                        self.assertEqual(rows[0]["attempt_count"], 0)
                    finally:
                        db.close()
                raise self.get_404(_cfg, _ts, torrent_hash)

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(
                    importer, "fetch_torrserver_item", side_effect=inspect_claim_before_get,
                ) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    return_value={"hash": HASH1, "stat_string": "Torrent added"},
                ) as add_mock,
                mock.patch.object(importer.SHUTDOWN_EVENT, "wait", return_value=False) as wait_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(get_mock.call_count, 2)
            add_mock.assert_called_once()
            # The post-add 404 is observed by the dedicated worker after its
            # configured first-poll interval, not by a producer-side carousel.
            wait_mock.assert_called_once()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows()[0]
            self.assertEqual(row["attempt_count"], 1)
            # The post-add 404 inside this same run is not a distinct-run
            # missing observation; the next timer run must establish that.
            self.assertEqual(row["missing_observations"], 0)
            db.close()
    def test_transient_get_error_releases_slot_without_spending_verification_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(
                    importer, "fetch_torrserver_item",
                    side_effect=importer.NetworkError("temporary connection failure"),
                ) as get_mock,
                mock.patch.object(importer, "fetch_media") as media_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(get_mock.call_count, 1)
            media_mock.assert_not_called()
            add_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            self.assertNotIn(HASH1, db.all_hashes())
            row = db.pending_rows()[0]
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["attempt_count"], 0)
            self.assertEqual(row["verification_attempt_count"], 0)
            self.assertEqual(row["last_status"], "action-get-service-error")
            db.close()

    def test_add_http_400_is_terminal_release_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    side_effect=importer.HttpStatusError(
                        400, "POST", "http://127.0.0.1:8092/torrents", "error parse link",
                    ),
                ),
                mock.patch.object(importer, "process_radarr_blocklist") as blocklist_mock,
            ):
                self.assertEqual(importer.run(cfg), 1)

            blocklist_mock.assert_called_once()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["attempt_count"], 1)
            self.assertEqual(row["verification_attempt_count"], 0)
            self.assertEqual(row["terminal_reason"], "permanent_release_rejection")
            db.close()

    def test_add_auth_error_is_operational_not_a_release_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    side_effect=importer.HttpStatusError(
                        401, "POST", "http://127.0.0.1:8092/torrents", "Unauthorized",
                    ),
                ),
                mock.patch.object(importer, "process_radarr_blocklist") as blocklist_mock,
            ):
                self.assertEqual(importer.run(cfg), 0)

            blocklist_mock.assert_called_once()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["attempt_count"], 0)
            self.assertEqual(row["verification_attempt_count"], 0)
            self.assertIsNone(row["terminal_reason"])
            self.assertEqual(row["last_status"], "add-service-error")
            db.close()

    def test_rebuild_can_readd_known_hash_but_normal_mode_never_queries_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.add(grab, cfg.name, {})
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item") as get_normal,
                mock.patch.object(importer, "add_to_torrserver") as add_normal,
            ):
                self.assertEqual(importer.run(cfg), 0)
                get_normal.assert_not_called()
                add_normal.assert_not_called()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    return_value={"hash": HASH1, "stat_string": "Torrent added"},
                ) as add_rebuild,
            ):
                self.assertEqual(importer.run(cfg, rebuild=True), 0)
                add_rebuild.assert_called_once()

    def test_add_request_has_no_automatic_http_retries(self):
        cfg = make_config(Path("."))
        grab = make_grab()
        ts = mock.Mock()
        ts.request_json.return_value = {"hash": HASH1, "stat_string": "Torrent added"}
        importer.add_to_torrserver(
            cfg, ts, grab, {}, resolved_link=grab.download_url,
        )
        self.assertEqual(ts.request_json.call_args.kwargs["retry_count"], 0)



    def test_independent_workers_confirm_each_hash_as_soon_as_file_stats_are_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grabs = [
                make_grab(HASH1, 1, "Fast Movie"),
                make_grab(HASH2, 2, "Slow Movie"),
            ]
            calls = {HASH1: 0, HASH2: 0}
            calls_lock = threading.Lock()

            def get_item(_cfg, _ts, torrent_hash):
                with calls_lock:
                    calls[torrent_hash] += 1
                    count = calls[torrent_hash]
                if count == 1:
                    raise self.get_404(_cfg, _ts, torrent_hash)
                if torrent_hash == HASH1 and count >= 2:
                    return ready_record(HASH1, "Fast Movie")
                if torrent_hash == HASH2 and count >= 3:
                    return ready_record(HASH2, "Slow Movie")
                return {
                    "hash": torrent_hash, "stat": 1,
                    "stat_string": "Torrent getting info",
                }

            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    side_effect=lambda _cfg, _ts, grab, _media, resolved_link=None: {
                        "hash": grab.hash, "stat_string": "Torrent added",
                    },
                ) as add_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(add_mock.call_count, 2)
            self.assertGreaterEqual(calls[HASH1], 2)
            self.assertGreaterEqual(calls[HASH2], 3)
            self.assertEqual(get_mock.call_count, sum(calls.values()))
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.all_hashes(), {HASH1, HASH2})
            self.assertEqual(db.pending_rows(), [])
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()
            self.assertEqual(self.drop_cache_mock.call_count, 2)
            self.assertEqual(
                {call.args[-1] for call in self.drop_cache_mock.call_args_list},
                {HASH1, HASH2},
            )

    def test_worker_result_is_published_even_if_close_reports_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            main_thread_id = threading.get_ident()
            worker_close_errors = []
            original_close = importer.StateDB.close
            calls = 0

            def close_with_error(db):
                if threading.get_ident() != main_thread_id:
                    original_close(db)
                    worker_close_errors.append(threading.get_ident())
                    raise RuntimeError("simulated worker SQLite close error")
                return original_close(db)

            def get_item(_cfg, _ts, torrent_hash):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                return ready_record(HASH1)

            with (
                mock.patch.object(importer.StateDB, "close", new=close_with_error),
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(importer, "drop_torrent_cache", return_value=True),
            ):
                self.assertEqual(importer.run(cfg), 0)

            self.assertEqual(len(worker_close_errors), 1)
            db = importer.StateDB(cfg.state_db)
            self.assertIn(HASH1, db.all_hashes())
            self.assertEqual(db.pending_rows(), [])
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_worker_releases_slot_before_failed_cache_drop_is_queued_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            drop_observed = threading.Event()
            observed = {}

            def failed_drop(_cfg, _ts, worker_db, torrent_hash):
                # The FileStats/import transaction must already be durable and
                # the verification slot must already be free before drop work.
                observed["slot_counts"] = worker_db.verification_slot_counts(cfg.name)
                observed["files"] = worker_db.conn.execute(
                    "SELECT 1 FROM torrent_file_stats WHERE hash=?", (torrent_hash,),
                ).fetchone()
                observed["imported"] = worker_db.conn.execute(
                    "SELECT 1 FROM imports WHERE hash=?", (torrent_hash,),
                ).fetchone()
                observed["pending"] = worker_db.conn.execute(
                    "SELECT 1 FROM pending_adds WHERE hash=?", (torrent_hash,),
                ).fetchone()
                self.assertTrue(worker_db.claim_cache_drop(torrent_hash))
                worker_db.defer_cache_drop(torrent_hash, "simulated action=drop timeout")
                drop_observed.set()
                return False

            calls = 0
            def get_item(_cfg, _ts, torrent_hash):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                return ready_record(HASH1)

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(importer, "drop_torrent_cache", side_effect=failed_drop),
            ):
                self.assertEqual(importer.run(cfg), 0)

            self.assertTrue(drop_observed.is_set())
            self.assertEqual(observed["slot_counts"], (0, cfg.max_in_flight))
            self.assertIsNotNone(observed["files"])
            self.assertIsNotNone(observed["imported"])
            self.assertIsNone(observed["pending"])

            db = importer.StateDB(cfg.state_db)
            row = db.conn.execute(
                "SELECT cache_drop_status, cache_drop_last_error, cache_drop_next_retry_at "
                "FROM torrent_file_stats WHERE hash=?",
                (HASH1,),
            ).fetchone()
            self.assertEqual(row["cache_drop_status"], "pending")
            self.assertEqual(row["cache_drop_last_error"], "simulated action=drop timeout")
            self.assertIsNotNone(row["cache_drop_next_retry_at"])
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_worker_opens_its_own_sqlite_connection_in_its_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            producer_thread_id = threading.get_ident()
            worker_thread_ids = []
            original_state_db = importer.StateDB

            def state_db_factory(path, *, initialize=True):
                if not initialize:
                    worker_thread_ids.append(threading.get_ident())
                return original_state_db(path, initialize=initialize)

            calls = 0
            def get_item(_cfg, _ts, torrent_hash):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                return ready_record(HASH1)

            with (
                mock.patch.object(importer, "StateDB", side_effect=state_db_factory),
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
            ):
                self.assertEqual(importer.run(cfg), 0)

            self.assertEqual(len(worker_thread_ids), 1)
            self.assertNotEqual(worker_thread_ids[0], producer_thread_id)
            db = original_state_db(cfg.state_db)
            self.assertIn(HASH1, db.all_hashes())
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_worker_sqlite_open_failure_uses_producer_fallback_to_release_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            original_state_db = importer.StateDB
            def state_db_factory(path, *, initialize=True):
                if not initialize:
                    raise RuntimeError("simulated worker SQLite open failure")
                return original_state_db(path, initialize=initialize)

            with (
                mock.patch.object(importer, "StateDB", side_effect=state_db_factory),
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", return_value={
                    "hash": HASH1, "stat": 1, "stat_string": "Torrent in db",
                }),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
            ):
                self.assertEqual(importer.run(cfg), 0)

            db = original_state_db(cfg.state_db)
            pending = db.pending_rows(cfg.name)
            self.assertEqual(len(pending), 1)
            self.assertIsNone(pending[0]["verification_started_at"])
            self.assertEqual(pending[0]["last_status"], "verification-worker-state-unavailable")
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_graceful_shutdown_defers_worker_and_leaves_later_candidate_unsubmitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cfg = importer.replace(cfg, max_in_flight=1)
            grabs = [
                make_grab(HASH1, 1, "Active Candidate"),
                make_grab(HASH2, 2, "Later Candidate"),
            ]
            calls = {HASH1: 0, HASH2: 0}
            calls_lock = threading.Lock()

            def get_item(_cfg, _ts, torrent_hash):
                with calls_lock:
                    calls[torrent_hash] += 1
                    count = calls[torrent_hash]
                if torrent_hash == HASH1 and count == 1:
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                if torrent_hash == HASH1 and count == 2:
                    importer.SHUTDOWN_EVENT.set()
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent getting info",
                    }
                raise AssertionError(f"Unexpected TorrServer GET for {torrent_hash}")

            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                self.assertEqual(importer.run(cfg), 0)

            add_mock.assert_not_called()
            self.assertEqual(calls[HASH1], 2)
            self.assertEqual(calls[HASH2], 0)
            db = importer.StateDB(cfg.state_db)
            pending = db.pending_rows(cfg.name)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["hash"], HASH1)
            self.assertIsNone(pending[0]["verification_started_at"])
            self.assertEqual(pending[0]["last_status"], "verification-shutdown-deferred")
            self.assertEqual(pending[0]["attempt_count"], 0)
            self.assertEqual(pending[0]["verification_attempt_count"], 0)
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()
            self.assertFalse(importer.SHUTDOWN_EVENT.is_set())

    def test_full_own_quota_does_not_borrow_idle_slots_from_another_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            cfg = importer.replace(cfg, max_in_flight=1)
            grabs = [
                make_grab(HASH1, 1, "Slot Owner"),
                make_grab(HASH2, 2, "Waiting Candidate"),
            ]
            db = importer.StateDB(cfg.state_db)
            db.reconcile_verification_slots("sonarr-4k", 3)
            db.close()

            worker_poll_entered = threading.Event()
            allow_worker_to_finish = threading.Event()
            first_hash_committed = threading.Event()
            second_hash_get_seen = threading.Event()
            events = []
            calls = {HASH1: 0, HASH2: 0}
            calls_lock = threading.Lock()

            def get_item(_cfg, _ts, torrent_hash):
                with calls_lock:
                    calls[torrent_hash] += 1
                    count = calls[torrent_hash]
                    events.append(("get", torrent_hash, time.monotonic()))
                if torrent_hash == HASH1 and count == 1:
                    return {
                        "hash": HASH1, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                if torrent_hash == HASH1 and count == 2:
                    worker_poll_entered.set()
                    if not allow_worker_to_finish.wait(timeout=5):
                        raise AssertionError("test did not release first hash worker")
                    return ready_record(HASH1, "Slot Owner")
                if torrent_hash == HASH2:
                    # At this point A has committed and freed the only Radarr
                    # slot. Sonarr's three free rows must still remain untouched.
                    second_hash_get_seen.set()
                    return self.get_404(_cfg, _ts, torrent_hash)
                raise AssertionError(f"Unexpected GET for {torrent_hash}")

            def observed_drop(_cfg, _ts, worker_db, torrent_hash):
                if torrent_hash == HASH1:
                    self.assertEqual(worker_db.verification_slot_counts(cfg.name), (0, 1))
                    self.assertEqual(worker_db.verification_slot_counts("sonarr-4k"), (0, 3))
                    first_hash_committed.set()
                return True

            self.drop_cache_mock.side_effect = observed_drop
            run_result = {}
            run_errors = []

            def execute():
                try:
                    run_result["rc"] = importer.run(cfg)
                except Exception as exc:
                    run_errors.append(exc)

            run_thread = threading.Thread(target=execute)
            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    side_effect=lambda _cfg, _ts, grab, _media, resolved_link=None: {
                        "hash": grab.hash, "stat_string": "Torrent added",
                    },
                ),
            ):
                run_thread.start()
                self.assertTrue(worker_poll_entered.wait(timeout=3))
                # B has been considered by the producer, but cannot issue GET
                # while Radarr's sole slot is occupied. The three Sonarr rows
                # are free, yet are deliberately not borrowed.
                self.assertFalse(second_hash_get_seen.wait(timeout=0.3))
                allow_worker_to_finish.set()
                self.assertTrue(first_hash_committed.wait(timeout=3))
                run_thread.join(timeout=5)

            self.assertFalse(run_thread.is_alive())
            self.assertEqual(run_errors, [])
            self.assertEqual(run_result.get("rc"), 0)
            self.assertTrue(second_hash_get_seen.is_set())
            first_drop_at = next(
                (event for event in events if event[0] == "get" and event[1] == HASH2),
                None,
            )
            self.assertIsNotNone(first_drop_at)
            db = importer.StateDB(cfg.state_db)
            self.assertIn(HASH1, db.all_hashes())
            self.assertTrue(any(row["hash"] == HASH2 for row in db.pending_rows(cfg.name)))
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, 1))
            self.assertEqual(db.verification_slot_counts("sonarr-4k"), (0, 3))
            db.close()

    def test_torrserver_circuit_breaker_stops_repeated_service_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            hashes = [f"{i:040x}" for i in range(1, 8)]
            grabs = [make_grab(h, i, f"Movie {i}") for i, h in enumerate(hashes, 1)]
            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(
                    importer, "fetch_torrserver_item",
                    side_effect=importer.NetworkError("TorrServer unavailable"),
                ) as get_mock,
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(get_mock.call_count, 3)
            db = importer.StateDB(cfg.state_db)
            rows = db.pending_rows(cfg.name)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row["status"] == "pending" for row in rows))
            self.assertTrue(all(row["attempt_count"] == 0 for row in rows))
            self.assertTrue(all(row["verification_attempt_count"] == 0 for row in rows))
            self.assertTrue(all(row["last_status"] == "action-get-service-error" for row in rows))
            db.close()

    def test_verification_retry_wait_absence_requires_two_run_observations_before_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.claim_pending(grab, cfg.name, {}, 10)
            with db.conn:
                db.conn.execute(
                    """
                    UPDATE pending_adds
                    SET status='verification_retry_wait',
                        verification_attempt_count=1,
                        next_retry_at=?
                    WHERE hash=?
                    """,
                    (importer.iso_now(), HASH1),
                )
            db.close()

            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=self.get_404),
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
            ):
                self.assertEqual(importer.run(cfg), 0)
            add_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["status"], "verification_retry_wait")
            self.assertEqual(row["verification_attempt_count"], 1)
            self.assertEqual(row["missing_observations"], 1)
            db.close()

    def test_profile_in_flight_limit_never_exceeds_configured_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cfg = importer.replace(cfg, max_in_flight=5)
            hashes = [f"{i:040x}" for i in range(1, 8)]
            grabs = [make_grab(h, i, f"Movie {i}") for i, h in enumerate(hashes, 1)]
            calls = {h: 0 for h in hashes}
            max_active = []
            calls_lock = threading.Lock()

            original_claim = importer.StateDB.claim_verification_slot
            def tracked_claim(db, owner, torrent_hash, run_id):
                result = original_claim(db, owner, torrent_hash, run_id)
                row = db.conn.execute(
                    "SELECT COUNT(*) FROM verification_slots "
                    "WHERE instance_id=? AND status='occupied'",
                    (owner,),
                ).fetchone()
                max_active.append(int(row[0]))
                return result

            def get_item(_cfg, _ts, torrent_hash):
                with calls_lock:
                    calls[torrent_hash] += 1
                    count = calls[torrent_hash]
                if count == 1:
                    return {
                        "hash": torrent_hash, "stat": 1,
                        "stat_string": "Torrent in db",
                    }
                return ready_record(torrent_hash)

            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item) as get_mock,
                mock.patch.object(importer, "fetch_media", return_value={"tmdbId": 123}),
                mock.patch.object(importer.StateDB, "claim_verification_slot", tracked_claim),
            ):
                rc = importer.run(cfg)

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(get_mock.call_count, 12)
            self.assertEqual(max(max_active), cfg.max_in_flight)
            self.assertLessEqual(max(max_active), cfg.max_in_flight)
            self.assertTrue(all(value >= 1 for value in calls.values()), f"calls={calls}; max_active={max_active}")
            self.assertEqual(sum(calls.values()), get_mock.call_count)
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(set(db.all_hashes()), set(hashes))
            self.assertEqual(db.pending_rows(), [])
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_active_worker_polls_while_later_candidate_preparation_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cfg = importer.replace(cfg, verification_timeout_sec=12)
            grabs = [
                make_grab(HASH1, 1, "First Movie"),
                make_grab(HASH2, 2, "Second Movie"),
            ]
            calls = {HASH1: 0, HASH2: 0}
            calls_lock = threading.Lock()
            second_metadata_entered = threading.Event()
            allow_second_metadata = threading.Event()
            first_ready_and_dropped = threading.Event()
            events = []

            def get_item(_cfg, _ts, torrent_hash):
                with calls_lock:
                    calls[torrent_hash] += 1
                    count = calls[torrent_hash]
                    events.append(("get", torrent_hash, time.monotonic()))
                if count == 1:
                    raise self.get_404(_cfg, _ts, torrent_hash)
                if torrent_hash == HASH1 and count >= 3:
                    return ready_record(HASH1, "First Movie")
                if torrent_hash == HASH2 and count >= 2:
                    return ready_record(HASH2, "Second Movie")
                return {
                    "hash": torrent_hash, "stat": 1,
                    "stat_string": "Torrent getting info",
                }

            def fetch_media(_cfg, _arr, grab):
                if grab.hash == HASH2:
                    second_metadata_entered.set()
                    if not allow_second_metadata.wait(timeout=5):
                        raise AssertionError("test did not release second candidate preparation")
                return {"tmdbId": 123}

            def observed_drop(_cfg, _ts, worker_db, torrent_hash):
                if torrent_hash == HASH1:
                    self.assertIsNotNone(worker_db.conn.execute(
                        "SELECT 1 FROM torrent_file_stats WHERE hash=?", (HASH1,),
                    ).fetchone())
                    self.assertIsNotNone(worker_db.conn.execute(
                        "SELECT 1 FROM imports WHERE hash=?", (HASH1,),
                    ).fetchone())
                    self.assertIsNone(worker_db.conn.execute(
                        "SELECT 1 FROM pending_adds WHERE hash=?", (HASH1,),
                    ).fetchone())
                    slots = worker_db.verification_slot_counts(cfg.name)
                    self.assertEqual(slots[0], 1)  # Only the second candidate owns a slot.
                    events.append(("drop", torrent_hash, time.monotonic()))
                    first_ready_and_dropped.set()
                else:
                    events.append(("drop", torrent_hash, time.monotonic()))
                return True

            self.drop_cache_mock.side_effect = observed_drop
            original_run = importer.run
            run_result = {}
            run_errors = []

            def run_in_thread():
                try:
                    run_result["rc"] = original_run(cfg)
                except Exception as exc:
                    run_errors.append(exc)

            run_thread = threading.Thread(target=run_in_thread)
            start = time.monotonic()
            with (
                mock.patch.object(importer, "fetch_history", return_value=grabs),
                mock.patch.object(importer, "fetch_torrserver_item", side_effect=get_item),
                mock.patch.object(importer, "fetch_media", side_effect=fetch_media),
                mock.patch.object(
                    importer, "add_to_torrserver",
                    side_effect=lambda _cfg, _ts, grab, _media, resolved_link=None: {
                        "hash": grab.hash, "stat_string": "Torrent added",
                    },
                ),
            ):
                run_thread.start()
                self.assertTrue(second_metadata_entered.wait(timeout=3))
                # Candidate B's metadata request is blocked. A's worker must
                # continue polling, commit FileStats and dispatch action=drop.
                self.assertTrue(first_ready_and_dropped.wait(timeout=3))
                self.assertGreaterEqual(calls[HASH1], 3)
                allow_second_metadata.set()
                run_thread.join(timeout=5)

            self.assertFalse(run_thread.is_alive())
            self.assertEqual(run_errors, [])
            self.assertEqual(run_result.get("rc"), 0)
            self.assertLess(
                next(t for event, h, t in events if event == "drop" and h == HASH1),
                next(t for event, h, t in events if event == "drop" and h == HASH2),
            )
            self.assertGreaterEqual(calls[HASH1], 3)
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.all_hashes(), {HASH1, HASH2})
            self.assertEqual(db.pending_rows(), [])
            self.assertEqual(db.verification_slot_counts(cfg.name), (0, cfg.max_in_flight))
            db.close()

    def test_present_file_stats_reset_consecutive_missing_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            grab = make_grab()
            db = importer.StateDB(cfg.state_db)
            db.claim_pending(grab, cfg.name, {}, 10)
            db.start_add_attempt(HASH1, 3, 10)
            db.record_missing_observation(HASH1, "previous 404")
            db.close()

            incomplete = {"hash": HASH1, "stat": 1, "stat_string": "Torrent getting info"}
            clock = FakeClock()
            def advance_wait(seconds):
                clock.sleep(seconds)
                return False
            with (
                mock.patch.object(importer, "fetch_history", return_value=[grab]),
                mock.patch.object(importer, "fetch_torrserver_item", return_value=incomplete) as get_mock,
                mock.patch.object(importer, "add_to_torrserver") as add_mock,
                mock.patch.object(importer.time, "monotonic", side_effect=clock.monotonic),
                mock.patch.object(importer.SHUTDOWN_EVENT, "wait", side_effect=advance_wait),
            ):
                self.assertEqual(importer.run(cfg), 0)
            self.assertGreater(get_mock.call_count, 1)
            add_mock.assert_not_called()
            db = importer.StateDB(cfg.state_db)
            self.assertEqual(db.pending_rows()[0]["missing_observations"], 0)
            db.close()
    def test_concurrent_initializers_serialize_schema_migrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = importer.sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE imports (
                    hash TEXT PRIMARY KEY, imported_at TEXT NOT NULL, source TEXT NOT NULL,
                    arr_history_id INTEGER, arr_media_id INTEGER, download_id TEXT, title TEXT,
                    imdb_id TEXT, tmdb_id TEXT, tvdb_id TEXT
                );
                CREATE INDEX idx_imports_source ON imports(source);
                CREATE TABLE pending_adds (
                    hash TEXT PRIMARY KEY, source TEXT NOT NULL, arr_history_id INTEGER,
                    arr_media_id INTEGER, download_id TEXT, title TEXT, imdb_id TEXT,
                    tmdb_id TEXT, tvdb_id TEXT, requested_at TEXT NOT NULL,
                    deadline_at TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending', last_checked_at TEXT,
                    last_status TEXT, last_error TEXT, next_retry_at TEXT,
                    notification_attempted_at TEXT
                );
                CREATE INDEX idx_pending_source_status ON pending_adds(source, status);
                CREATE TABLE notification_state (
                    state_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE terminal_events (
                    event_key TEXT PRIMARY KEY, source TEXT NOT NULL, arr_type TEXT NOT NULL,
                    category TEXT NOT NULL, arr_media_id INTEGER, media_title TEXT,
                    release_title TEXT, title_slug TEXT, stage TEXT NOT NULL,
                    attempt_count INTEGER, max_attempts INTEGER, reason TEXT NOT NULL,
                    created_at TEXT NOT NULL, notification_attempted_at TEXT
                );
                CREATE INDEX idx_terminal_events_source
                    ON terminal_events(source, notification_attempted_at);
                """
            )
            conn.close()

            start = threading.Barrier(2)
            initialized_columns = []
            errors = []

            def initialize():
                try:
                    start.wait(timeout=5)
                    db = importer.StateDB(str(db_path))
                    columns = {
                        row["name"]
                        for row in db.conn.execute("PRAGMA table_info(pending_adds)").fetchall()
                    }
                    db.close()
                    initialized_columns.append(columns)
                except Exception as exc:  # collect thread failures for the assertion below
                    errors.append(exc)

            threads = [threading.Thread(target=initialize) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            self.assertEqual(len(initialized_columns), 2)
            self.assertIn("seerr_watchlist_status", initialized_columns[0])
            self.assertIn("seerr_watchlist_warning_notified_at", initialized_columns[0])
            self.assertIn("metadata_activation_attempt", initialized_columns[0])
            self.assertIn("missing_observations", initialized_columns[0])
            self.assertEqual(initialized_columns[0], initialized_columns[1])

    def test_v11_database_migrates_in_place_and_baselines_old_failed_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            conn = importer.sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE imports (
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
                CREATE INDEX idx_imports_source ON imports(source);
                CREATE TABLE pending_adds (
                    hash TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    arr_history_id INTEGER,
                    arr_media_id INTEGER,
                    download_id TEXT,
                    title TEXT,
                    imdb_id TEXT,
                    tmdb_id TEXT,
                    tvdb_id TEXT,
                    requested_at TEXT NOT NULL,
                    deadline_at TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_checked_at TEXT,
                    last_status TEXT,
                    last_error TEXT,
                    next_retry_at TEXT
                );
                CREATE INDEX idx_pending_source_status ON pending_adds(source, status);
                INSERT INTO pending_adds
                  (hash, source, title, requested_at, deadline_at, attempt_count, status, last_error)
                VALUES
                  ('c5c30def765f38a51d5f514c099bccc9ca6d076f',
                   'radarr-1080', 'Old.Release.1080p',
                   '2026-10-20T12:00:00+00:00', '2026-10-20T12:02:00+00:00',
                   3, 'failed', 'old terminal failure');
                """
            )
            conn.commit()
            conn.close()

            db = importer.StateDB(str(db_path))
            row = db.pending_rows("radarr-1080")[0]
            self.assertEqual(row["title"], "Old.Release.1080p")
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["attempt_count"], 3)
            self.assertIsNotNone(row["notification_attempted_at"])
            self.assertEqual(row["radarr_blocklist_status"], "legacy_skipped")
            self.assertIn("media_title", {
                item["name"] for item in db.conn.execute("PRAGMA table_info(pending_adds)")
            })
            self.assertIn("metadata_activation_attempt", {
                item["name"] for item in db.conn.execute("PRAGMA table_info(pending_adds)")
            })
            self.assertIn("missing_observations", {
                item["name"] for item in db.conn.execute("PRAGMA table_info(pending_adds)")
            })
            self.assertEqual(db.unnotified_terminal_failures("radarr-1080"), [])
            self.assertIsNotNone(
                db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='notification_state'"
                ).fetchone()
            )
            self.assertIsNotNone(
                db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='terminal_events'"
                ).fetchone()
            )
            db.close()


class SeerrWatchlistTests(unittest.TestCase):
    def make_seerr_config(self, root, *, arr_type="radarr"):
        cfg = make_config(root)
        if arr_type == "sonarr":
            cfg = importer.replace(
                cfg,
                name="sonarr-1080",
                arr_type="sonarr",
                category="tv",
                lock_file=str(Path(root) / "sonarr-1080.lock"),
            )
        return importer.replace(
            cfg,
            notifications_enabled=True,
            apprise_url="http://192.168.0.14:8000",
            apprise_config_key="arr-stack",
            service_name=f"arr2torr / {arr_type} test",
            notification_tag_critical="critical",
            notification_tag_warning="warnings",
            seerr_watchlist_enabled=True,
            seerr_url="http://192.168.0.14:5055",
            seerr_api_key="test-seerr-key",
        ).normalized()

    def add_failed_pending(self, db, cfg, *, torrent_hash=HASH1, tmdb_id=12345,
                           media_title="Example Media", release_title="Example.Release"):
        grab = make_grab(torrent_hash, 1, release_title)
        db.begin_pending(
            grab, cfg.name,
            {"title": media_title, "tmdbId": tmdb_id, "tvdbId": 54321},
            120,
        )
        self.assertEqual(db.fail_pending(torrent_hash, "TorrServer verification failed", 1, 1), "failed")

    def fake_client_factory(self, actions, calls):
        class FakeClient:
            def __init__(self, timeout, user_agent, api_key=None, **_kwargs):
                self.api_key = api_key

            def request_json(self, method, url, payload=None, api_key=False,
                             retry_count=0, retry_delay=1.0):
                calls.append({
                    "method": method,
                    "url": url,
                    "payload": payload,
                    "api_key_header": api_key,
                    "api_key": self.api_key,
                })
                if not actions:
                    raise AssertionError(f"Unexpected HTTP call: {method} {url}")
                action = actions.pop(0)
                if isinstance(action, Exception):
                    raise action
                return action

        return FakeClient

    def test_feature_is_off_by_default_and_enabled_requires_real_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp)).normalized()
            self.assertFalse(cfg.seerr_watchlist_enabled)
            with self.assertRaisesRegex(ValueError, "seerr_url"):
                importer.replace(cfg, seerr_watchlist_enabled=True).normalized()
            valid = importer.replace(
                cfg,
                notifications_enabled=True,
                apprise_url="http://192.168.0.14:8000",
                seerr_watchlist_enabled=True,
                seerr_url="http://192.168.0.14:5055",
                seerr_api_key="test-seerr-key",
            ).normalized()
            self.assertEqual(valid.seerr_url, "http://192.168.0.14:5055")
            with self.assertRaisesRegex(ValueError, "real key"):
                importer.replace(valid, seerr_api_key="PUT_SEERR_API_KEY_HERE").normalized()

    def test_existing_terminal_events_schema_migrates_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = importer.sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE terminal_events (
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
                    created_at TEXT NOT NULL,
                    notification_attempted_at TEXT
                );
                INSERT INTO terminal_events
                  (event_key, source, arr_type, category, media_title, release_title,
                   stage, reason, created_at)
                VALUES ('legacy-event', 'radarr-1080', 'radarr', 'movie',
                        'Legacy Movie', 'Legacy.Release', 'prepare', 'old failure',
                        '2026-10-20T12:00:00+00:00');
                """
            )
            conn.commit()
            conn.close()

            db = importer.StateDB(str(db_path))
            columns = {
                row["name"]
                for row in db.conn.execute("PRAGMA table_info(terminal_events)").fetchall()
            }
            for column in (
                "tmdb_id", "tvdb_id", "notification_attempt_count",
                "notification_next_retry_at", "notification_last_error",
                "seerr_watchlist_status", "seerr_watchlist_error_fingerprint",
                "seerr_watchlist_error_notified_fingerprint",
                "seerr_watchlist_warning_notified_at",
            ):
                self.assertIn(column, columns)
            legacy = db.conn.execute(
                "SELECT media_title, reason FROM terminal_events WHERE event_key='legacy-event'"
            ).fetchone()
            self.assertEqual(legacy["media_title"], "Legacy Movie")
            self.assertEqual(legacy["reason"], "old failure")
            db.close()

    def test_movie_post_adds_once_without_a_separate_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.add_failed_pending(db, cfg, media_title="The Example Movie")
            calls, sent = [], []
            FakeClient = self.fake_client_factory([{"id": 99}], calls)
            with (
                mock.patch.object(importer, "HttpClient", FakeClient),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda _cfg, title, body, typ, tag: sent.append(
                                      {"title": title, "body": body, "type": typ, "tag": tag}
                                  ) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
                importer.process_seerr_watchlist(cfg, db)

            posts = [call for call in calls if call["method"] == "POST"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0]["url"], "http://192.168.0.14:5055/api/v1/watchlist")
            self.assertEqual(posts[0]["payload"], {"tmdbId": 12345, "mediaType": "movie"})
            self.assertTrue(posts[0]["api_key_header"])
            self.assertEqual(posts[0]["api_key"], "test-seerr-key")
            self.assertEqual(sent, [])
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["seerr_watchlist_status"], "added")
            self.assertIsNone(row["seerr_watchlist_warning_notified_at"])
            db.close()

    def test_series_post_requests_the_whole_series_at_title_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp), arr_type="sonarr")
            db = importer.StateDB(cfg.state_db)
            grab = importer.Grab(
                history_id=1, movie_id=None, series_id=44,
                source_title="Example.Series.S02E03", date=None,
                data={"torrentInfoHash": HASH1, "downloadUrl": f"magnet:?xt=urn:btih:{HASH1}"},
                quality={}, languages=[], custom_formats=[], custom_format_score=None, download_id=None,
            )
            db.begin_pending(grab, cfg.name, {"title": "Example Series", "tmdbId": 9876, "tvdbId": 54321}, 120)
            db.fail_pending(HASH1, "TorrServer verification failed", 1, 1)
            calls, sent = [], []
            FakeClient = self.fake_client_factory([{"id": 100}], calls)
            with (
                mock.patch.object(importer, "HttpClient", FakeClient),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda *_args: sent.append(_args) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
            post = next(call for call in calls if call["method"] == "POST")
            self.assertEqual(post["payload"], {"tmdbId": 9876, "mediaType": "tv"})
            self.assertNotIn("seasons", post["payload"])
            self.assertNotIn("episodes", post["payload"])
            self.assertEqual(sent, [])
            db.close()

    def test_duplicate_409_is_accepted_only_after_local_watchlist_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.add_failed_pending(db, cfg)
            calls, sent = [], []
            duplicate = importer.HttpStatusError(
                409, "POST", "http://192.168.0.14:5055/api/v1/watchlist",
                '{"message":"Request for this media already exists."}',
            )
            FakeClient = self.fake_client_factory([
                duplicate,
                {"page": 1, "totalPages": 1, "results": [
                    {"tmdbId": 12345, "mediaType": "movie", "requestedBy": {"id": 1}}
                ]},
            ], calls)
            with (
                mock.patch.object(importer, "HttpClient", FakeClient),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda _cfg, title, body, typ, tag: sent.append(
                                      {"title": title, "body": body, "type": typ, "tag": tag}
                                  ) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
            self.assertEqual([x["method"] for x in calls], ["POST", "GET"])
            self.assertIn("/api/v1/user/1/watchlist?page=1", calls[1]["url"])
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["seerr_watchlist_status"], "already_present")
            self.assertEqual(sent, [])
            db.close()

    def test_409_without_local_requester_confirmation_is_a_critical_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.add_failed_pending(db, cfg)
            calls, sent = [], []
            duplicate = importer.HttpStatusError(409, "POST", "http://192.168.0.14:5055/api/v1/watchlist", "Something wrong")
            FakeClient = self.fake_client_factory([
                duplicate,
                {"page": 1, "totalPages": 1, "results": [
                    {"tmdbId": 12345, "mediaType": "movie"}  # Plex fallback, not a local Seerr entry
                ]},
                duplicate,
                {"page": 1, "totalPages": 1, "results": [
                    {"tmdbId": 12345, "mediaType": "movie"}  # still not a local Seerr entry
                ]},
            ], calls)
            with (
                mock.patch.object(importer, "HttpClient", FakeClient),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda _cfg, title, body, typ, tag: sent.append(
                                      {"title": title, "body": body, "type": typ, "tag": tag}
                                  ) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
                importer.process_seerr_watchlist(cfg, db)
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["seerr_watchlist_status"], "error")
            self.assertEqual(sent, [])
            self.assertNotIn("test-seerr-key", repr(sent))
            db.close()

    def test_missing_tmdb_id_skips_api_and_sends_one_critical_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.add_failed_pending(db, cfg, tmdb_id=None, media_title="Unknown Movie")
            sent = []
            with (
                mock.patch.object(importer, "HttpClient", self.fake_client_factory([], [])),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda _cfg, title, body, typ, tag: sent.append(
                                      {"title": title, "body": body, "type": typ, "tag": tag}
                                  ) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
                importer.process_seerr_watchlist(cfg, db)
            self.assertEqual(sent, [])
            self.assertEqual(db.pending_rows(cfg.name)[0]["seerr_watchlist_status"], "missing_tmdb_id")
            db.close()

    def test_permanent_prepare_failure_persists_tmdb_id_and_is_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            db.record_terminal_event(
                event_key=f"{cfg.name}:{HASH1}:prepare",
                source=cfg.name, arr_type="radarr", category="movie",
                arr_media_id=111, media_title="Prepare Failure",
                release_title="Prepare.Failure.Release", title_slug="prepare-failure",
                stage="prepare", reason="HTTP 410 resolving download URL", tmdb_id=4567, tvdb_id=None,
            )
            calls, sent = [], []
            FakeClient = self.fake_client_factory([{"id": 101}], calls)
            with (
                mock.patch.object(importer, "HttpClient", FakeClient),
                mock.patch.object(importer, "apprise_notify",
                                  side_effect=lambda _cfg, title, body, typ, tag: sent.append(
                                      {"title": title, "body": body, "type": typ, "tag": tag}
                                  ) or True),
            ):
                importer.process_seerr_watchlist(cfg, db)
            self.assertEqual(calls[0]["payload"], {"tmdbId": 4567, "mediaType": "movie"})
            row = db.conn.execute(
                "SELECT tmdb_id, seerr_watchlist_status FROM terminal_events WHERE event_key = ?",
                (f"{cfg.name}:{HASH1}:prepare",),
            ).fetchone()
            self.assertEqual(row["tmdb_id"], "4567")
            self.assertEqual(row["seerr_watchlist_status"], "added")
            self.assertEqual(sent, [])
            db.close()

    def test_only_final_failures_for_current_arr_instance_are_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_seerr_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            self.add_failed_pending(db, cfg, torrent_hash=HASH1, tmdb_id=111)
            retry = make_grab(HASH2, 2, "Retry.Release")
            db.begin_pending(retry, cfg.name, {"title": "Retry Movie", "tmdbId": 222}, 120)
            db.fail_pending(HASH2, "temporary", 3, 1)
            # This unrelated terminal item belongs to Sonarr and must not be selected by the Radarr instance.
            db.record_terminal_event(
                event_key="sonarr-1080:unrelated:prepare", source="sonarr-1080",
                arr_type="sonarr", category="tv", arr_media_id=9,
                media_title="Unrelated", release_title="Unrelated.Release", title_slug=None,
                stage="prepare", reason="permanent", tmdb_id=333,
            )
            rows = db.seerr_watchlist_candidates(cfg.name)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["record_key"], HASH1)
            db.close()


class RadarrBlocklistTests(unittest.TestCase):
    def make_failed(self, root, *, arr_type="radarr", name="radarr-1080"):
        cfg = importer.replace(make_config(root), max_add_attempts=1).normalized()
        if arr_type == "sonarr":
            cfg = importer.replace(
                cfg, name=name, arr_type="sonarr", category="tv",
                radarr_blocklist_enabled=True,
                sonarr_blocklist_enabled=True,
            ).normalized()
        db = importer.StateDB(cfg.state_db)
        grab = make_grab(HASH1, 73, "Blocklist.Test.Release.1080p.WEB-DL")
        media = {
            "title": "Blocklist Test Movie",
            "titleSlug": "blocklist-test-movie",
        }
        db.begin_pending(grab, cfg.name, media, cfg.verification_timeout_sec)
        self.assertEqual(
            db.fail_pending(
                HASH1, "TorrServer metadata timeout",
                cfg.max_add_attempts, cfg.retry_backoff_sec,
            ),
            "failed",
        )
        return cfg, db

    def fake_arr(self, responses):
        calls = []

        class FakeArr:
            def request_json(_self, method, url, payload=None, api_key=False,
                             retry_count=0, retry_delay=1.0):
                calls.append({
                    "method": method,
                    "url": url,
                    "payload": payload,
                    "api_key": api_key,
                    "retry_count": retry_count,
                    "retry_delay": retry_delay,
                })
                if not responses:
                    raise AssertionError(f"Unexpected Arr API call: {method} {url}")
                value = responses.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value

        return FakeArr(), calls

    def test_blocklist_is_enabled_by_default(self):
        self.assertTrue(make_config(Path("/tmp")).radarr_blocklist_enabled)

    def test_toml_omission_defaults_radarr_blocklist_to_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "radarr.toml"
            config_path.write_text(
                f"""
name = "radarr-1080"
arr_type = "radarr"
arr_url = "http://127.0.0.1:7878"
arr_api_key = "test-key"
torrserver_url = "http://127.0.0.1:8092"
category = "movie"
target_quality = 1080
state_db = "{Path(tmp) / 'state.db'}"
""",
                encoding="utf-8",
            )
            self.assertTrue(importer.config_from_file(str(config_path)).radarr_blocklist_enabled)

    def test_terminal_failure_uses_native_radarr_failed_history_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            arr, calls = self.fake_arr([None])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(len(calls), 1)
                call = calls[0]
                self.assertEqual(call["method"], "POST")
                self.assertTrue(call["url"].endswith("/api/v3/history/failed/73"))
                self.assertTrue(call["api_key"])
                self.assertEqual(call["retry_count"], 0)
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["radarr_blocklist_status"], "blocked")
                self.assertEqual(row["radarr_blocklist_verify_misses"], 0)
            finally:
                db.close()

    def test_verification_terminal_failure_is_blocklisted_without_three_adds(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 73, "Verification.Failed.Release")
            db.claim_pending(grab, cfg.name, {"title": "Verification Test"}, 10)
            db.start_add_attempt(HASH1, cfg.max_add_attempts, 10)
            with db.conn:
                db.conn.execute(
                    """
                    UPDATE pending_adds
                    SET status='failed', verification_attempt_count=3,
                        terminal_reason='verification_attempts_exhausted',
                        last_error='FileStats unavailable'
                    WHERE hash=?
                    """,
                    (HASH1,),
                )
            arr, calls = self.fake_arr([None])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["method"], "POST")
                self.assertTrue(calls[0]["url"].endswith("/api/v3/history/failed/73"))
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["attempt_count"], 1)
                self.assertEqual(row["verification_attempt_count"], 3)
                self.assertEqual(row["radarr_blocklist_status"], "blocked")
            finally:
                db.close()

    def test_already_ambiguous_request_is_verified_without_resending_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            db.set_radarr_blocklist_state(
                HASH1, "verify_pending", error="connection closed after request", verify_misses=0
            )
            release_title = db.pending_rows(cfg.name)[0]["title"]
            arr, calls = self.fake_arr([[{"sourceTitle": release_title, "id": 444}]])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["method"], "GET")
                self.assertIn("/api/v3/blocklist/movie?movieId=", calls[0]["url"])
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["radarr_blocklist_status"], "already_present")
                self.assertEqual(row["radarr_blocklist_verify_misses"], 0)
            finally:
                db.close()

    def test_ambiguous_post_is_not_repeated_and_fails_after_three_empty_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            db.set_radarr_blocklist_state(
                HASH1, "verify_pending", error="HTTP 502 after request", verify_misses=0
            )
            arr, calls = self.fake_arr([[], [], []])
            try:
                for _ in range(3):
                    importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual([call["method"] for call in calls], ["GET", "GET", "GET"])
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["radarr_blocklist_status"], "failed")
                self.assertEqual(row["radarr_blocklist_verify_misses"], 3)
                self.assertIn("was ambiguous", row["radarr_blocklist_last_error"])
            finally:
                db.close()

    def test_terminal_error_before_configured_attempt_limit_is_not_blocklisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 74, "Transiently.Unavailable.Release")
            db.begin_pending(grab, cfg.name, {"title": "Test Movie"}, cfg.verification_timeout_sec)
            self.assertEqual(
                db.fail_pending(
                    HASH1, "permanent TorrServer HTTP 400", cfg.max_add_attempts,
                    cfg.retry_backoff_sec, permanent=True,
                ),
                "failed",
            )
            arr, calls = self.fake_arr([])
            try:
                self.assertEqual(db.pending_rows(cfg.name)[0]["attempt_count"], 1)
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(calls, [])
                self.assertEqual(
                    db.pending_rows(cfg.name)[0]["radarr_blocklist_status"],
                    "skipped_attempt_limit",
                )
                self.assertIn(
                    "configured attempt limit has not been exhausted",
                    db.pending_rows(cfg.name)[0]["radarr_blocklist_last_error"],
                )
                self.assertIn(
                    "условие исчерпания попыток не выполнено",
                    importer.terminal_notification_block(cfg, db.pending_rows(cfg.name)[0]),
                )
            finally:
                db.close()

    def test_permanent_radarr_api_error_is_logged_as_failed_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            arr, calls = self.fake_arr([
                importer.HttpStatusError(
                    401, "POST", "http://127.0.0.1:7878/api/v3/history/failed/73", "Unauthorized"
                )
            ])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["method"], "POST")
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["radarr_blocklist_status"], "failed")
                self.assertIn("HTTP 401", row["radarr_blocklist_last_error"])
            finally:
                db.close()

    def test_network_error_leaves_a_read_only_verification_state(self):
        from urllib.error import URLError

        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            arr, calls = self.fake_arr([URLError("connection reset")])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                row = db.pending_rows(cfg.name)[0]
                self.assertEqual(row["radarr_blocklist_status"], "verify_pending")
                self.assertEqual(row["radarr_blocklist_verify_misses"], 0)
                arr2, calls2 = self.fake_arr([[]])
                importer.process_radarr_blocklist(cfg, arr2, db)
                self.assertEqual([call["method"] for call in calls2], ["GET"])
                self.assertEqual(db.pending_rows(cfg.name)[0]["radarr_blocklist_status"], "verify_pending")
                self.assertEqual(calls[0]["method"], "POST")
            finally:
                db.close()

    def test_disabled_and_sonarr_profiles_do_not_call_radarr_blocklist(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            arr, calls = self.fake_arr([])
            try:
                disabled = importer.replace(cfg, radarr_blocklist_enabled=False).normalized()
                importer.process_radarr_blocklist(disabled, arr, db)
                self.assertEqual(calls, [])
            finally:
                db.close()

        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp), arr_type="sonarr", name="sonarr-1080")
            arr, calls = self.fake_arr([])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(calls, [])
                self.assertIsNone(db.pending_rows(cfg.name)[0]["radarr_blocklist_status"])
            finally:
                db.close()

    def test_terminal_preparation_events_are_not_blocklist_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            db.record_terminal_event(
                event_key=f"{cfg.name}:{HASH1}:prepare",
                source=cfg.name, arr_type="radarr", category="movie", arr_media_id=124,
                media_title="Preparation Failure", release_title="Preparation.Release",
                title_slug="preparation-failure", stage="prepare",
                reason="HTTP 410 resolving download URL",
            )
            arr, calls = self.fake_arr([])
            try:
                importer.process_radarr_blocklist(cfg, arr, db)
                self.assertEqual(calls, [])
            finally:
                db.close()

    def test_terminal_apprise_block_mentions_confirmed_outcome_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, db = self.make_failed(Path(tmp))
            try:
                cfg = importer.replace(cfg, arr_ui_url="http://127.0.0.1:7878").normalized()
                row = db.pending_rows(cfg.name)[0]
                row["radarr_blocklist_status"] = "blocked"
                message = importer.terminal_notification_block(cfg, row)
                self.assertIn("Блок-лист Radarr: релиз добавлен", message)
                self.assertIn("Карточка в Radarr:", message)
                self.assertTrue(message.rstrip().endswith("Блок-лист Radarr: релиз добавлен; Radarr сможет исключить эту раздачу при дальнейшем поиске."))
                disabled = importer.replace(cfg, radarr_blocklist_enabled=False).normalized()
                self.assertNotIn(
                    "Блок-лист Radarr",
                    importer.terminal_notification_block(disabled, row),
                )
                self.assertNotIn(
                    "Блок-лист Radarr",
                    importer.terminal_notification_block(cfg, row, preparation=True),
                )
            finally:
                db.close()



class SonarrBlocklistTests(unittest.TestCase):
    def make_failed(self, root):
        cfg = importer.replace(
            make_config(root),
            name="sonarr-1080", arr_type="sonarr", category="tv",
            arr_url="http://127.0.0.1:8989", max_add_attempts=1,
            radarr_blocklist_enabled=False, sonarr_blocklist_enabled=True,
        ).normalized()
        db = importer.StateDB(cfg.state_db)
        grab = importer.replace(
            make_grab(HASH1, 73, "Blocklist.Test.Release.S01E01.1080p.WEB-DL"),
            movie_id=None, series_id=196,
        )
        media = {"title": "Blocklist Test Series", "titleSlug": "blocklist-test-series"}
        db.begin_pending(grab, cfg.name, media, cfg.verification_timeout_sec)
        self.assertEqual(
            db.fail_pending(HASH1, "TorrServer metadata timeout",
                            cfg.max_add_attempts, cfg.retry_backoff_sec),
            "failed",
        )
        return cfg, db

    def fake_arr(self, responses):
        calls = []
        class FakeArr:
            def request_json(_self, method, url, payload=None, api_key=False,
                             retry_count=0, retry_delay=1.0):
                calls.append({"method":method,"url":url,"payload":payload,
                              "api_key":api_key,"retry_count":retry_count,
                              "retry_delay":retry_delay})
                if not responses:
                    raise AssertionError(f"Unexpected Arr API call: {method} {url}")
                value=responses.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
        return FakeArr(), calls

    def test_sonarr_blocklist_is_enabled_by_default(self):
        cfg=importer.replace(make_config(Path("/tmp")),name="sonarr-1080",
                             arr_type="sonarr",category="tv").normalized()
        self.assertTrue(cfg.sonarr_blocklist_enabled)

    def test_sonarr_toml_omission_defaults_blocklisting_to_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path=Path(tmp)/"sonarr.toml"
            config_path.write_text(
                f"""
name = "sonarr-1080"
arr_type = "sonarr"
arr_url = "http://127.0.0.1:8989"
arr_api_key = "test-key"
torrserver_url = "http://127.0.0.1:8092"
category = "tv"
target_quality = 1080
state_db = "{Path(tmp) / 'state.db'}"
""",encoding="utf-8")
            self.assertTrue(importer.config_from_file(str(config_path)).sonarr_blocklist_enabled)

    def test_terminal_failure_uses_native_sonarr_failed_history_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg,db=self.make_failed(Path(tmp)); arr,calls=self.fake_arr([None])
            try:
                importer.process_sonarr_blocklist(cfg,arr,db)
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0]["method"],"POST")
                self.assertTrue(calls[0]["url"].endswith("/api/v3/history/failed/73"))
                self.assertTrue(calls[0]["api_key"]); self.assertEqual(calls[0]["retry_count"],0)
                row=db.pending_rows(cfg.name)[0]
                self.assertEqual(row["sonarr_blocklist_status"],"blocked")
                self.assertEqual(row["sonarr_blocklist_verify_misses"],0)
                self.assertIsNone(row["radarr_blocklist_status"])
            finally: db.close()

    def test_ambiguous_sonarr_request_is_verified_without_resending_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg,db=self.make_failed(Path(tmp))
            db.set_sonarr_blocklist_state(HASH1,"verify_pending",
                                          error="connection closed after request",verify_misses=0)
            title=db.pending_rows(cfg.name)[0]["title"]
            arr,calls=self.fake_arr([{"page":1,"pageSize":1000,"totalRecords":1,
                "records":[{"id":444,"seriesId":196,"sourceTitle":title}]}])
            try:
                importer.process_sonarr_blocklist(cfg,arr,db)
                self.assertEqual(len(calls),1); self.assertEqual(calls[0]["method"],"GET")
                self.assertIn("/api/v3/blocklist?",calls[0]["url"])
                self.assertIn("seriesIds=196",calls[0]["url"])
                row=db.pending_rows(cfg.name)[0]
                self.assertEqual(row["sonarr_blocklist_status"],"already_present")
                self.assertEqual(row["sonarr_blocklist_verify_misses"],0)
            finally: db.close()

    def test_ambiguous_sonarr_post_is_not_repeated_and_fails_after_three_empty_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg,db=self.make_failed(Path(tmp))
            db.set_sonarr_blocklist_state(HASH1,"verify_pending",
                                          error="HTTP 502 after request",verify_misses=0)
            arr,calls=self.fake_arr([{"records":[]},{"records":[]},{"records":[]}])
            try:
                for _ in range(3): importer.process_sonarr_blocklist(cfg,arr,db)
                self.assertEqual([call["method"] for call in calls],["GET","GET","GET"])
                row=db.pending_rows(cfg.name)[0]
                self.assertEqual(row["sonarr_blocklist_status"],"failed")
                self.assertEqual(row["sonarr_blocklist_verify_misses"],3)
                self.assertIn("was ambiguous",row["sonarr_blocklist_last_error"])
            finally: db.close()

    def test_disabled_sonarr_blocklist_makes_no_api_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg,db=self.make_failed(Path(tmp))
            disabled=importer.replace(cfg,sonarr_blocklist_enabled=False).normalized()
            arr,calls=self.fake_arr([])
            try:
                importer.process_sonarr_blocklist(disabled,arr,db)
                self.assertEqual(calls,[])
                self.assertIsNone(db.pending_rows(cfg.name)[0]["sonarr_blocklist_status"])
            finally: db.close()

    def test_sonarr_terminal_notification_uses_sonarr_state_and_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg,db=self.make_failed(Path(tmp))
            try:
                row=db.pending_rows(cfg.name)[0]; row["sonarr_blocklist_status"]="blocked"
                message=importer.terminal_notification_block(cfg,row)
                self.assertIn("Блок-лист Sonarr: команда принята",message)
                self.assertNotIn("Блок-лист Radarr",message)
                disabled=importer.replace(cfg,sonarr_blocklist_enabled=False).normalized()
                self.assertNotIn("Блок-лист Sonarr",importer.terminal_notification_block(disabled,row))
                self.assertNotIn("Блок-лист Sonarr",
                    importer.terminal_notification_block(cfg,row,preparation=True))
            finally: db.close()


class NotificationTests(unittest.TestCase):
    def make_notification_config(self, root):
        return importer.replace(
            make_config(root),
            arr_ui_url="http://192.168.0.14:7878",
            notifications_enabled=True,
            apprise_url="http://192.168.0.14:8000",
            apprise_config_key="arr-stack",
            service_name="arr2torr / Radarr 1080p",
            notification_timeout_sec=5,
            notification_tag_critical="critical",
            notification_tag_warning="warnings",
        ).normalized()

    def fake_apprise(self, captured):
        def send(request, timeout):
            captured.append({
                "url": request.full_url,
                "payload": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            })
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            response.getcode.return_value = 200
            response.read.return_value = b'{"status":"OK"}'
            return response
        return send

    def test_retry_wait_items_do_not_send_notifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self.make_notification_config(root)
            db = importer.StateDB(cfg.state_db)
            for grab in (
                make_grab(HASH1, 1, "Private.Release.Name.1080p"),
                make_grab(HASH2, 2, "Another.Private.Release.Name.1080p"),
            ):
                db.begin_pending(grab, cfg.name, {"title": "Secret Film Title"}, 120)
                self.assertEqual(db.fail_pending(grab.hash, "metadata timeout", 3, 1), "retry_wait")

            with mock.patch.object(importer, "urlopen") as send:
                importer.dispatch_notifications(cfg, db)
                importer.dispatch_notifications(cfg, db)
                send.assert_not_called()
            self.assertEqual(len(db.unnotified_terminal_failures(cfg.name)), 0)
            db.close()

    def test_terminal_failure_includes_title_release_and_arr_card_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_notification_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 1, "All.Good.Things.2010.1080p.WEB-DL")
            db.begin_pending(
                grab, cfg.name,
                {"title": "All Good Things", "titleSlug": "all-good-things-2010-603"},
                120,
            )
            db.conn.execute(
                "UPDATE pending_adds SET attempt_count = ? WHERE hash = ?",
                (cfg.max_add_attempts, HASH1),
            )
            db.conn.commit()
            self.assertEqual(
                db.fail_pending(HASH1, "verification deadline expired; metadata timeout", cfg.max_add_attempts, 1),
                "failed",
            )
            second = make_grab(HASH2, 2, "Inside.Out.2.2024.1080p.WEB-DL")
            db.begin_pending(
                second, cfg.name,
                {"title": "Inside Out 2", "titleSlug": "inside-out-2-2024"},
                120,
            )
            db.conn.execute(
                "UPDATE pending_adds SET attempt_count = ? WHERE hash = ?",
                (cfg.max_add_attempts, HASH2),
            )
            db.conn.commit()
            self.assertEqual(
                db.fail_pending(HASH2, "verification deadline expired; metadata timeout", cfg.max_add_attempts, 1),
                "failed",
            )
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(cfg, db)
                self.assertEqual(len(sent), 1)
                importer.dispatch_notifications(cfg, db)
                self.assertEqual(len(sent), 1)

            payload = sent[0]["payload"]
            self.assertEqual(payload["tag"], "critical")
            self.assertEqual(payload["type"], "failure")
            self.assertIn("Окончательные ошибки передачи в TorrServer: 2.", payload["body"])
            self.assertIn("Автоматические попытки закончились (3 из 3).", payload["body"])
            self.assertIn("Советуем выбрать другую раздачу в Radarr", payload["body"])
            self.assertIn("All Good Things", payload["body"])
            self.assertIn("All.Good.Things.2010.1080p.WEB-DL", payload["body"])
            self.assertIn("http://192.168.0.14:7878/movie/all-good-things-2010-603", payload["body"])
            self.assertIn("Inside Out 2", payload["body"])
            self.assertNotIn(HASH1, payload["body"])
            self.assertNotIn(HASH2, payload["body"])
            self.assertEqual(len(db.unnotified_terminal_failures(cfg.name)), 0)
            db.close()

    def test_final_critical_message_includes_seerr_status_and_arr_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = importer.replace(
                self.make_notification_config(root),
                seerr_watchlist_enabled=True,
                seerr_url="http://192.168.0.14:5055",
                seerr_api_key="test-seerr-key",
            ).normalized()
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 1, "Example.Release.1080p.WEB-DL")
            db.begin_pending(
                grab, cfg.name,
                {"title": "Example Film", "titleSlug": "example-film-2026"},
                120,
            )
            db.conn.execute(
                "UPDATE pending_adds SET attempt_count = ? WHERE hash = ?",
                (cfg.max_add_attempts, HASH1),
            )
            db.conn.commit()
            db.fail_pending(HASH1, "verification deadline expired; last observed status=absent-from-list",
                            cfg.max_add_attempts, 1)
            db.conn.execute(
                "UPDATE pending_adds SET seerr_watchlist_status = 'added' WHERE hash = ?",
                (HASH1,),
            )
            db.conn.commit()
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(cfg, db)
            self.assertEqual(len(sent), 1)
            payload = sent[0]["payload"]
            self.assertEqual(payload["tag"], "critical")
            self.assertEqual(payload["type"], "failure")
            self.assertIn("не удалось добавить выбранную раздачу в torrserver", payload["body"].lower())
            self.assertIn("советуем выбрать другую раздачу в radarr", payload["body"].lower())
            self.assertIn("фильм добавлен в watchlist администратора seerr", payload["body"].lower())
            self.assertIn("http://192.168.0.14:7878/movie/example-film-2026", payload["body"])
            self.assertNotIn('"tag": "warnings"', repr(sent))
            db.close()

    def test_terminal_items_without_tmdb_ids_remain_separate_in_critical_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = importer.replace(
                self.make_notification_config(root),
                seerr_watchlist_enabled=True,
                seerr_url="http://192.168.0.14:5055",
                seerr_api_key="test-seerr-key",
            ).normalized()
            db = importer.StateDB(cfg.state_db)
            for h, name in ((HASH1, "Unknown Movie Alpha"), (HASH2, "Unknown Movie Beta")):
                db.record_terminal_event(
                    event_key=f"{cfg.name}:{h}:prepare", source=cfg.name,
                    arr_type="radarr", category="movie", arr_media_id=None,
                    media_title=name, release_title=f"{name}.WEB-DL",
                    title_slug=None, stage="prepare",
                    reason="HTTP 410 resolving download URL", tmdb_id=None,
                )
            db.conn.execute(
                "UPDATE terminal_events SET seerr_watchlist_status = 'missing_tmdb_id' WHERE source = ?",
                (cfg.name,),
            )
            db.conn.commit()
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(cfg, db)
            self.assertEqual(len(sent), 1)
            body = sent[0]["payload"]["body"]
            self.assertIn("Unknown Movie Alpha", body)
            self.assertIn("Unknown Movie Beta", body)
            self.assertEqual(body.count("Не удалось добавить фильм в Watchlist Seerr"), 2)
            db.close()

    def test_permanent_prepare_failure_is_aggregated_without_leaking_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_notification_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            db.record_terminal_event(
                event_key=f"{cfg.name}:{HASH1}:prepare",
                source=cfg.name,
                arr_type="radarr",
                category="movie",
                arr_media_id=123,
                media_title="The Prestige",
                release_title="The.Prestige.1080p.WEB-DL",
                title_slug="the-prestige-2006",
                stage="prepare",
                reason="HTTP 410 resolving download URL https://indexer.invalid/?apikey=do-not-send",
            )
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(cfg, db)

            self.assertEqual(len(sent), 1)
            payload = sent[0]["payload"]
            self.assertEqual(payload["tag"], "critical")
            self.assertIn("The Prestige", payload["body"])
            self.assertIn("ссылка на выбранную раздачу больше недоступна (HTTP 410)", payload["body"])
            self.assertIn("запрос добавления в TorrServer не выполнялся", payload["body"])
            self.assertNotIn("indexer.invalid", payload["body"])
            self.assertNotIn("do-not-send", payload["body"])
            self.assertNotIn(HASH1, payload["body"])
            self.assertEqual(db.unnotified_terminal_events(cfg.name), [])
            db.close()

    def test_apprise_failure_is_retried_after_persistent_backoff(self):
        from urllib.error import URLError

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.make_notification_config(Path(tmp))
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 1, "Example.Release.1080p")
            db.begin_pending(grab, cfg.name, {"title": "Example Film"}, 120)
            db.conn.execute("UPDATE pending_adds SET attempt_count = ? WHERE hash = ?",
                            (cfg.max_add_attempts, HASH1))
            db.conn.commit()
            db.fail_pending(HASH1, "metadata timeout", cfg.max_add_attempts, 1)

            with mock.patch.object(importer, "urlopen", side_effect=URLError("offline")) as send:
                importer.dispatch_notifications(cfg, db)
                self.assertEqual(send.call_count, 1)
            self.assertEqual(len(db.unnotified_terminal_failures(cfg.name)), 0)
            row = db.pending_rows(cfg.name)[0]
            self.assertEqual(row["notification_attempt_count"], 1)
            self.assertIsNotNone(row["notification_next_retry_at"])
            self.assertIsNone(row["notification_attempted_at"])

            # Backoff prevents every timer run from immediately retrying the same delivery.
            with mock.patch.object(importer, "urlopen") as send:
                importer.dispatch_notifications(cfg, db)
                send.assert_not_called()

            db.conn.execute(
                "UPDATE pending_adds SET notification_next_retry_at = ? WHERE hash = ?",
                ("2000-01-01T00:00:00+00:00", HASH1),
            )
            db.conn.commit()
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(cfg, db)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["payload"]["tag"], "critical")
            self.assertEqual(db.unnotified_terminal_failures(cfg.name), [])
            row = db.pending_rows(cfg.name)[0]
            self.assertIsNotNone(row["notification_attempted_at"])
            self.assertIsNone(row["notification_next_retry_at"])
            db.close()

    def test_notification_disabled_makes_no_http_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = importer.replace(make_config(Path(tmp)), notifications_enabled=False)
            db = importer.StateDB(cfg.state_db)
            grab = make_grab(HASH1, 1, "Example.Release.1080p")
            db.begin_pending(grab, cfg.name, {"title": "Example Film"}, 120)
            db.fail_pending(HASH1, "metadata timeout", 1, 1)

            with mock.patch.object(importer, "urlopen") as send:
                importer.dispatch_notifications(cfg, db)
                send.assert_not_called()
            # Disabled means no delivery attempt; the new failure remains queued
            # for a later run after notifications are enabled.
            self.assertEqual(len(db.unnotified_terminal_failures(cfg.name)), 1)

            enabled = self.make_notification_config(Path(tmp))
            sent = []
            with mock.patch.object(importer, "urlopen", side_effect=self.fake_apprise(sent)):
                importer.dispatch_notifications(enabled, db)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["payload"]["tag"], "critical")
            self.assertEqual(db.unnotified_terminal_failures(cfg.name), [])
            db.close()

    def test_url_and_hash_are_redacted_from_notification_causes(self):
        message = importer.safe_notification_text(
            "HTTP 410 from https://indexer.invalid/?apikey=secret "
            "magnet:?xt=urn:btih:" + HASH1 + " " + HASH1
        )
        self.assertNotIn("indexer.invalid", message)
        self.assertNotIn("secret", message)
        self.assertNotIn(HASH1, message)
        self.assertIn("<URL-redacted>", message)
        self.assertIn("<hash-redacted>", message)

if __name__ == "__main__":
    unittest.main()
