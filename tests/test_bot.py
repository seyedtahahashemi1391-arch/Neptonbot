import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="neptonbot-tests-")
os.environ.update({
    "BOT_TOKEN": "test-token",
    "CLOUDFLARE_ACCOUNT_ID": "test-account",
    "CLOUDFLARE_API_TOKEN": "test-api-token",
    "DATABASE_URL": "",
    "NEPTON_DB_PATH": str(Path(_TEST_DIR.name) / "test.sqlite3"),
    "NEPTON_DISABLE_AUTOSTART": "1",
    "SENTRY_DSN": "",
    "NEPTON_LOG_LEVEL": "CRITICAL",
})

import bot

_CONFIG_SPEC = importlib.util.spec_from_file_location(
    "nepton_gunicorn_config",
    Path(__file__).resolve().parents[1] / "gunicorn.conf.py",
)
GUNICORN_CONFIG = importlib.util.module_from_spec(_CONFIG_SPEC)
_CONFIG_SPEC.loader.exec_module(GUNICORN_CONFIG)


class DatabaseInitializationTests(unittest.TestCase):
    def test_initialize_database_creates_and_backfills_all_platform_shadow_state(self):
        with tempfile.TemporaryDirectory(prefix="nepton-platform-init-") as directory:
            database_path = str(Path(directory) / "runtime.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                with bot.db_connect() as db:
                    table_names = {
                        row["name"]
                        for row in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    expected = {
                        "platform_polling_state",
                        "platform_processed_updates",
                        "platform_runtime_leases",
                        "platform_conversation_history",
                        "platform_feedback_pending",
                        "platform_message_queue",
                        "platform_delivery_outbox",
                        "platform_dead_letters",
                    }
                    self.assertTrue(expected.issubset(table_names))
                    db.execute(
                        "INSERT INTO bot_state(key, value) VALUES('polling_offset', 'opaque-cursor')"
                    )
                    db.execute(
                        "INSERT INTO processed_updates(update_id, processed_at) VALUES(7, 12.5)"
                    )
                    db.execute(
                        "INSERT INTO conversation_history(chat_id, role, content, created_at) "
                        "VALUES('test-chat', 'user', 'hello', 13.5)"
                    )
                    db.execute(
                        "INSERT INTO feedback_pending(chat_id) VALUES('test-chat')"
                    )

                # Startup is idempotent and imports legacy state into scoped tables.
                bot.init_database()
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT cursor FROM platform_polling_state WHERE platform_id='soroush'"
                        ).fetchone()["cursor"],
                        "opaque-cursor",
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT update_id FROM platform_processed_updates "
                            "WHERE platform_id='soroush' AND update_id='7'"
                        ).fetchone()["update_id"],
                        "7",
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT count(*) AS n FROM platform_conversation_history "
                            "WHERE platform_id='soroush' AND entry_id='legacy:1'"
                        ).fetchone()["n"],
                        1,
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT count(*) AS n FROM platform_feedback_pending "
                            "WHERE platform_id='soroush' AND platform_chat_id='test-chat'"
                        ).fetchone()["n"],
                        1,
                    )

                # While legacy tables remain authoritative, startup must
                # reconcile a stale platform cursor from the legacy offset.
                with bot.db_connect() as db:
                    db.execute(
                        "UPDATE bot_state SET value='opaque-cursor-updated' "
                        "WHERE key='polling_offset'"
                    )
                    db.execute(
                        "UPDATE platform_polling_state SET cursor='stale-shadow' "
                        "WHERE platform_id='soroush'"
                    )
                bot.init_database()
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT cursor FROM platform_polling_state "
                            "WHERE platform_id='soroush'"
                        ).fetchone()["cursor"],
                        "opaque-cursor-updated",
                    )


class ParsingTests(unittest.TestCase):
    def test_system_prompt_enforces_clean_school_essay_format(self):
        self.assertIn("تعداد خط یا کلمه", bot.SYSTEM_PROMPT)
        self.assertIn("ترتیب رویدادها", bot.SYSTEM_PROMPT)
        self.assertIn("متن تکراری", bot.SYSTEM_PROMPT)
        self.assertEqual(bot.MAX_COMPLETION_TOKENS, 512)

    def test_chamran_40_line_essay_uses_reviewed_historical_facts(self):
        request = "یه انشا ۴۰ خطی درباره شهید چمران بنویس"
        self.assertTrue(bot._is_chamran_40_line_essay_request(request))
        result = bot.call_ai("test-chat", request)
        lines = result.splitlines()
        self.assertEqual(len(lines), 40)
        self.assertIn("مصطفی چمران", result)
        self.assertIn("دهم مهر سال ۱۳۱۱ در تهران", result)
        self.assertIn("دانشگاه کالیفرنیا، برکلی", result)
        self.assertIn("وزیر دفاع", result)
        self.assertIn("سی‌ویکم خرداد سال ۱۳۶۰ در دهلاویه", result)
        self.assertIn("چهل‌وهشت سال داشت", result)
        for false_claim in ("محمدعلی جعفری", "دانشگاه لیدز", "لشکر ۱۱ امام حسین", "کربلای ۴", "بیت‌المقدس"):
            self.assertNotIn(false_claim, result)

    def test_chamran_request_without_40_line_requirement_uses_normal_model_path(self):
        self.assertFalse(bot._is_chamran_40_line_essay_request("درباره شهید چمران توضیح بده"))

    def test_private_message_extraction(self):
        update = {
            "update_id": 12,
            "message": {
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "username": "regular_user"},
                "text": "سلام",
            },
        }
        self.assertEqual(bot.extract_message(update), ("123", "سلام"))
        self.assertEqual(bot.get_update_id(update), 12)

    def test_non_private_and_unclassified_messages_are_rejected(self):
        updates = [
            {"message": {"chat": {"id": "g1", "type": "group"}, "text": "group"}},
            {"message": {"chat": {"id": "s1", "type": "supergroup"}, "text": "supergroup"}},
            {"message": {"chat": {"id": "c1", "type": "channel"}, "text": "channel"}},
            {"message": {"chat": {"id": "u1"}, "text": "unknown"}},
            {"message": {"chat_id": "u2", "text": "missing chat type"}},
            {"channel_post": {"chat": {"id": "c2", "type": "channel"}, "text": "post"}},
        ]
        for update in updates:
            with self.subTest(update=update):
                self.assertIsNone(bot.extract_message(update))

    def test_private_chat_type_fallback_is_supported(self):
        update = {"message": {"chat_id": "private-2", "chat_type": "private", "text": "سلام"}}
        self.assertEqual(bot.extract_message(update), ("private-2", "سلام"))

    def test_admin_environment_id_takes_precedence_over_persisted_id(self):
        with patch.object(bot, "ADMIN_CHAT_ID", "env-admin"), patch.object(
            bot, "db_get_admin_chat_id", return_value="stored-admin"
        ):
            bot.load_persistent_runtime_state()
        self.assertEqual(bot.get_admin_chat_id(), "env-admin")

    def test_persisted_admin_id_is_preserved_without_environment_override(self):
        with patch.object(bot, "ADMIN_CHAT_ID", ""), patch.object(
            bot, "db_get_admin_chat_id", return_value="stored-admin"
        ):
            bot.load_persistent_runtime_state()
        self.assertEqual(bot.get_admin_chat_id(), "stored-admin")

    def test_missing_admin_identity_fails_closed(self):
        with patch.object(bot, "get_admin_chat_id", return_value=None):
            plan = bot.build_response_plan("any-chat", "/admin")
        self.assertIn("فقط برای مدیر", plan["responses"][0][1])

    def test_public_username_cannot_claim_admin_privileges(self):
        update = {
            "message": {
                "chat": {"id": 987654, "type": "private"},
                "from": {"id": 987654, "username": "t91m62"},
                "text": "/admin",
            }
        }
        with patch.object(bot, "set_admin_chat_id") as register_admin:
            self.assertEqual(bot.extract_message(update), ("987654", "/admin"))
        register_admin.assert_not_called()

    def test_admin_commands_deny_unregistered_chat(self):
        with patch.object(bot, "get_admin_chat_id", return_value="trusted-chat"):
            for command in ("/admin", "/deadletters", "/deadletter_retry 12"):
                with self.subTest(command=command):
                    plan = bot.build_response_plan("untrusted-chat", command)
                    self.assertIn("فقط برای مدیر", plan["responses"][0][1])

    def test_ai_offline_fallback_keeps_fixed_replies_available(self):
        self.assertEqual(bot._offline_fallback_answer("سلام"), bot.get_fixed_conversation_answer("سلام"))
        self.assertEqual(bot._offline_fallback_answer("سازنده‌ات کیه؟"), bot.CREATOR_ANSWER)
        self.assertIn("اتصال سرویس هوش مصنوعی", bot._offline_fallback_answer("یک سؤال پیچیده و ناشناخته"))

    def test_cloudflare_circuit_breaker_opens_and_recovers(self):
        original_threshold = bot.AI_CIRCUIT_FAILURE_THRESHOLD
        original_cooldown = bot.AI_CIRCUIT_COOLDOWN
        try:
            bot.AI_CIRCUIT_FAILURE_THRESHOLD = 2
            bot.AI_CIRCUIT_COOLDOWN = 15
            with bot._ai_circuit_lock:
                bot._ai_circuit_failures = 0
                bot._ai_circuit_open_until = 0.0
                bot._ai_circuit_probe_in_progress = False
            self.assertTrue(bot._cloudflare_circuit_allows_request())
            bot._cloudflare_circuit_record_failure()
            self.assertTrue(bot._cloudflare_circuit_allows_request())
            bot._cloudflare_circuit_record_failure()
            self.assertFalse(bot._cloudflare_circuit_allows_request())
            with bot._ai_circuit_lock:
                bot._ai_circuit_open_until = 0.0
            self.assertTrue(bot._cloudflare_circuit_allows_request())
            self.assertFalse(bot._cloudflare_circuit_allows_request())
            bot._cloudflare_circuit_record_success()
            self.assertTrue(bot._cloudflare_circuit_allows_request())
        finally:
            bot.AI_CIRCUIT_FAILURE_THRESHOLD = original_threshold
            bot.AI_CIRCUIT_COOLDOWN = original_cooldown
            with bot._ai_circuit_lock:
                bot._ai_circuit_failures = 0
                bot._ai_circuit_open_until = 0.0
                bot._ai_circuit_probe_in_progress = False

    def test_call_ai_falls_back_when_cloudflare_network_fails(self):
        with patch.object(bot, "get_history", return_value=[]), patch.object(
            bot, "get_live_context", return_value=""
        ), patch.object(
            bot, "cloudflare_post_with_retry", side_effect=bot.TransientAPIError("offline")
        ):
            answer = bot.call_ai("offline-chat", "یک سؤال ناشناخته")
        self.assertIn("اتصال سرویس هوش مصنوعی", answer)

    def test_call_ai_uses_rules_when_cloudflare_credentials_are_missing(self):
        with patch.object(bot, "CLOUDFLARE_ACCOUNT_ID", ""), patch.object(
            bot, "CLOUDFLARE_API_TOKEN", ""
        ), patch.object(bot, "get_history", side_effect=AssertionError("history should not be read")):
            self.assertIn("اتصال سرویس هوش مصنوعی", bot.call_ai("offline-chat", "یک سؤال ناشناخته"))

    def test_database_error_detection_and_backoff(self):
        self.assertTrue(bot._is_database_error(bot.sqlite3.OperationalError("database is locked")))
        self.assertFalse(bot._is_database_error(bot.TransientAPIError("network down")))
        delays = [bot._database_retry_delay(n) for n in (1, 2, 3, 10)]
        self.assertTrue(all(0 < delay <= bot.DB_RETRY_BACKOFF_MAX for delay in delays))
        self.assertEqual(delays, sorted(delays))

    def test_worker_retries_database_claim_without_busy_loop(self):
        event = bot._polling_stop
        event.clear()
        wait_calls = {"count": 0}

        def stop_after_idle(delay):
            wait_calls["count"] += 1
            if wait_calls["count"] >= 2:
                event.set()
                return True
            return False

        try:
            with patch.object(bot, "_worker_id", return_value="test-worker"), patch.object(
                bot, "db_claim_next_message",
                side_effect=[bot.sqlite3.OperationalError("db offline"), None],
            ) as claim, patch.object(
                bot._queue_wakeup, "wait", side_effect=stop_after_idle
            ):
                bot.chat_worker()
            self.assertEqual(claim.call_count, 2)
            self.assertGreaterEqual(wait_calls["count"], 2)
        finally:
            event.clear()

    def test_message_processing_stops_remaining_sends_after_runtime_lease_loss(self):
        lease_lost = bot._runtime_lease_lost
        lease_lost.clear()
        item = {
            "id": 987653,
            "queued_at": time.time(),
            "response_plan": '[{"chat_id":"lease-chat","text":"first"},'
                             '{"chat_id":"lease-chat","text":"second"}]',
            "response_index": 0,
        }

        def lose_lease_during_send(*_args, **_kwargs):
            lease_lost.set()

        try:
            with patch.object(bot, "db_renew_lease", return_value=True), patch.object(
                bot, "db_get_delivery_state", return_value={"status": "pending"}
            ), patch.object(
                bot, "db_mark_delivery_sending", return_value=True
            ), patch.object(
                bot, "send_one_message", side_effect=lose_lease_during_send
            ) as send, patch.object(
                bot, "db_mark_delivery_sent", return_value=True
            ) as mark_sent, patch.object(
                bot, "db_advance_response", return_value=True
            ) as advance, patch.object(
                bot, "db_finish_message"
            ) as finish:
                bot._process_claimed_item_impl(item, "lease-loss-worker")

            send.assert_called_once_with("lease-chat", "first", reply_markup=None)
            mark_sent.assert_called_once_with(item["id"], 0)
            advance.assert_called_once_with(item["id"], "lease-loss-worker", 0)
            finish.assert_not_called()
        finally:
            lease_lost.clear()

    def test_message_processing_does_not_start_after_runtime_lease_loss(self):
        lease_lost = bot._runtime_lease_lost
        lease_lost.set()
        try:
            item = {"id": 987652, "response_plan": "[]", "response_index": 0}
            with patch.object(bot, "db_renew_lease") as renew, patch.object(
                bot, "send_one_message"
            ) as send:
                bot._process_claimed_item_impl(item, "stale-worker")
            renew.assert_not_called()
            send.assert_not_called()
        finally:
            lease_lost.clear()

    def test_worker_stops_claiming_after_runtime_lease_loss(self):
        polling_stop = bot._polling_stop
        lease_lost = bot._runtime_lease_lost
        polling_stop.clear()
        lease_lost.clear()
        item = {"id": 987654, "attempts": 0}
        try:
            def lose_runtime_lease(_item, _worker_id):
                lease_lost.set()

            with patch.object(bot, "_worker_id", return_value="lease-loss-worker"), patch.object(
                bot, "db_claim_next_message", return_value=item
            ) as claim, patch.object(
                bot, "_process_claimed_item", side_effect=lose_runtime_lease
            ) as process:
                bot.chat_worker()

            self.assertEqual(claim.call_count, 1)
            self.assertEqual(process.call_count, 1)
            self.assertTrue(lease_lost.is_set())
        finally:
            polling_stop.clear()
            lease_lost.clear()

    def test_worker_releases_claim_after_database_loss_without_spending_retry(self):
        polling_stop = bot._polling_stop
        polling_stop.clear()
        item = {"id": 987655, "attempts": 2}
        wait_calls = {"count": 0}

        def stop_after_database_recovery(_delay):
            wait_calls["count"] += 1
            polling_stop.set()
            return True

        try:
            with patch.object(bot, "_worker_id", return_value="db-loss-worker"), patch.object(
                bot, "db_claim_next_message", return_value=item
            ) as claim, patch.object(
                bot, "_process_claimed_item",
                side_effect=bot.sqlite3.OperationalError("database connection lost")
            ) as process, patch.object(
                bot, "_database_retry_delay", return_value=0.01
            ), patch.object(
                bot._queue_wakeup, "wait", side_effect=stop_after_database_recovery
            ), patch.object(
                bot, "db_retry_message", return_value=True
            ) as release:
                bot.chat_worker()

            self.assertEqual(claim.call_count, 1)
            self.assertEqual(process.call_count, 1)
            release.assert_called_once_with(
                item["id"], "db-loss-worker", item["attempts"],
                "database temporarily unavailable", retry_after=0.01
            )
            self.assertEqual(wait_calls["count"], 1)
        finally:
            polling_stop.clear()

    def test_polling_retries_loading_offset_after_database_failure(self):
        event = bot._polling_stop
        event.clear()
        wait_calls = {"count": 0}

        def stop_after_empty_poll(delay):
            wait_calls["count"] += 1
            if wait_calls["count"] >= 2:
                event.set()
                return True
            return False

        try:
            with patch.object(
                bot, "db_get_offset",
                side_effect=[bot.sqlite3.OperationalError("db offline"), 42],
            ) as get_offset, patch.object(
                bot.SoroushPlusAdapter, "fetch_raw_updates",
                return_value={"ok": True, "result":[]}
            ), patch.object(bot, "has_update_container", return_value=True), patch.object(
                bot, "extract_updates", return_value=[]
            ), patch.object(event, "wait", side_effect=stop_after_empty_poll):
                bot.polling_loop()
            self.assertEqual(get_offset.call_count, 2)
        finally:
            event.clear()

    def test_health_endpoint_stays_live_when_database_is_unavailable(self):
        with patch.object(bot, "db_queue_stats", side_effect=bot.sqlite3.OperationalError("db offline")) as diagnostics:
            response = bot.app.test_client().get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "online"})
        diagnostics.assert_not_called()

    def test_audio_messages_are_ignored(self):
        update = {
            "message": {
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123},
                "voice": {"file_id": "audio-file-id"},
            }
        }
        self.assertIsNone(bot.extract_message(update))

    def test_reply_context_is_preserved_for_ai(self):
        update = {
            "message": {
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "username": "regular_user"},
                "text": "منظورت چیه؟",
                "reply_to_message": {"text": "این پیام اصلی ربات است"},
            }
        }
        chat_id, encoded = bot.extract_message(update)
        self.assertEqual(chat_id, "123")
        with patch.object(bot, "call_ai", return_value="پاسخ آزمایشی") as ai:
            result = bot.build_response_plan(chat_id, encoded)
        ai.assert_called_once_with(
            "123", "منظورت چیه؟", reply_context="این پیام اصلی ربات است"
        )
        self.assertEqual(result["history_user"], "منظورت چیه؟")
        self.assertEqual(result["responses"][0][0], "123")

    def test_weather_location_parsing(self):
        self.assertEqual(bot._weather_location("هواشناسی کاشمر"), "کاشمر")
        self.assertEqual(bot._weather_location("هوا در مشهد چطوره؟"), "مشهد")

    def test_weather_province_prefix_is_removed_before_geocoding(self):
        geocoding = {
            "results": [{
                "name": "Mashhad",
                "country": "Iran",
                "country_code": "IR",
                "latitude": 36.2972,
                "longitude": 59.6067,
            }]
        }
        forecast = {
            "current": {
                "temperature_2m": 12,
                "apparent_temperature": 11,
                "relative_humidity_2m": 40,
                "wind_speed_10m": 8,
                "time": "2026-11-28T14:00",
            },
            "daily": {
                "temperature_2m_min": [7],
                "temperature_2m_max": [15],
                "precipitation_probability_max": [10],
            },
        }
        with patch.object(bot, "_get_json", side_effect=[geocoding, forecast]) as provider:
            result = bot.get_live_weather("هواشناسی استان خراسان رضوی")

        self.assertIn("Mashhad", result)
        self.assertEqual(
            provider.call_args_list[0].kwargs["params"]["name"],
            "مشهد",
        )

    def test_weather_geocoding_retries_without_strict_country_filter(self):
        geo_fallback = {
            "results": [{
                "name": "Bushehr",
                "country": "Iran",
                "country_code": "IR",
                "latitude": 28.9684,
                "longitude": 50.8385,
            }]
        }
        forecast = {
            "current": {
                "temperature_2m": 25,
                "apparent_temperature": 26,
                "relative_humidity_2m": 60,
                "wind_speed_10m": 12,
                "time": "2026-11-26T09:00",
            },
            "daily": {
                "temperature_2m_min": [20],
                "temperature_2m_max": [28],
                "precipitation_probability_max": [0],
            },
        }
        with patch.object(bot, "_get_json", side_effect=[{"results": []}, geo_fallback, forecast]) as provider:
            result = bot.get_live_weather("هواشناسی بوشهر")

        self.assertIn("Bushehr", result)
        self.assertIn("25°C", result)
        self.assertEqual(provider.call_count, 3)
        self.assertNotIn("countryCode", provider.call_args_list[1].kwargs.get("params", {}))
        self.assertEqual(provider.call_args_list[1].kwargs["params"]["name"], "Bushehr")

    def test_split_message_preserves_content_and_limit(self):
        source = "آزمون پیام " * 500
        chunks = bot.split_message(source, limit=120)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 120 for chunk in chunks))
        self.assertEqual("".join(chunks), source)

    def test_update_container_validation(self):
        self.assertTrue(bot.has_update_container({"ok": True, "result": []}))
        self.assertFalse(bot.has_update_container({"ok": False, "result": []}))
        self.assertFalse(bot.has_update_container({"unexpected": "shape"}))



    def test_polling_discards_response_if_runtime_lease_is_lost_during_request(self):
        polling_stop = bot._polling_stop
        lease_lost = bot._runtime_lease_lost
        polling_stop.clear()
        lease_lost.clear()

        def lose_lease_during_request(*_args, **_kwargs):
            lease_lost.set()
            return {"ok": True, "result": [{"update_id": 123, "message": {}}]}

        try:
            with patch.object(bot, "db_get_offset", return_value=None), patch.object(
                bot.SoroushPlusAdapter, "fetch_raw_updates",
                side_effect=lose_lease_during_request
            ) as request, patch.object(
                bot, "db_enqueue_updates"
            ) as enqueue:
                bot.polling_loop()

            request.assert_called_once()
            enqueue.assert_not_called()
            self.assertTrue(lease_lost.is_set())
        finally:
            polling_stop.clear()
            lease_lost.clear()


    def test_runtime_heartbeat_stops_after_three_consecutive_renewal_failures(self):
        polling_stop = bot._polling_stop
        lease_lost = bot._runtime_lease_lost
        polling_stop.clear()
        lease_lost.clear()
        bot._queue_wakeup.clear()
        wait_results = [False, False, False, False, False, True]
        renew_results = [
            RuntimeError("temporary database outage"),
            True,
            RuntimeError("temporary database outage"),
            RuntimeError("temporary database outage"),
            RuntimeError("temporary database outage"),
        ]
        try:
            with patch.object(
                polling_stop, "wait", side_effect=wait_results
            ), patch.object(
                bot, "_renew_runtime_lock", side_effect=renew_results
            ) as renew, patch.object(
                bot._queue_wakeup, "set"
            ) as wake:
                bot.runtime_lease_heartbeat()

            self.assertEqual(renew.call_count, 5)
            self.assertTrue(lease_lost.is_set())
            self.assertTrue(polling_stop.is_set())
            wake.assert_called_once_with()
        finally:
            polling_stop.clear()
            lease_lost.clear()
            bot._queue_wakeup.clear()


class RuntimeShutdownRecoveryTests(unittest.TestCase):
    def test_shutdown_keeps_runtime_lease_when_a_worker_is_still_alive(self):
        stuck_worker = SimpleNamespace(
            name="stuck-worker",
            is_alive=lambda: True,
            join=lambda timeout: None,
        )
        with patch.object(bot, "_polling_thread", None), patch.object(
            bot, "_supervisor_thread", None
        ), patch.object(bot, "_runtime_heartbeat_thread", None), patch.object(
            bot, "_worker_threads", [stuck_worker]
        ), patch.object(bot, "_release_runtime_lock") as release:
            bot.shutdown_runtime()

        release.assert_not_called()
        self.assertTrue(bot._polling_stop.is_set())
        self.assertTrue(bot._queue_wakeup.is_set())
        bot._polling_stop.clear()
        bot._queue_wakeup.clear()

    def test_shutdown_releases_runtime_lease_after_all_threads_stop(self):
        stopped_worker = SimpleNamespace(
            name="stopped-worker",
            is_alive=lambda: False,
            join=lambda timeout: None,
        )
        with patch.object(bot, "_polling_thread", None), patch.object(
            bot, "_supervisor_thread", None
        ), patch.object(bot, "_runtime_heartbeat_thread", None), patch.object(
            bot, "_worker_threads", [stopped_worker]
        ), patch.object(bot, "_release_runtime_lock") as release:
            bot.shutdown_runtime()

        release.assert_called_once_with()
        bot._polling_stop.clear()
        bot._queue_wakeup.clear()


class GunicornLifecycleTests(unittest.TestCase):
    def test_runtime_starts_only_after_worker_initialization(self):
        worker = SimpleNamespace(pid=123)
        with patch.object(bot, "start_runtime_services", return_value=False) as start, patch.object(
            bot, "_start_runtime_acquirer"
        ) as retry:
            GUNICORN_CONFIG.post_worker_init(worker)
        start.assert_called_once_with()
        retry.assert_called_once_with()

    def test_worker_exit_releases_lease_for_that_worker_pid(self):
        worker = SimpleNamespace(pid=321)
        GUNICORN_CONFIG.worker_exit(SimpleNamespace(log=SimpleNamespace(exception=lambda *a, **k: None)), worker)
        # SQLite test mode intentionally has no PostgreSQL lease to release.
        self.assertFalse(bot.USE_POSTGRES)
        self.assertFalse(bot.release_runtime_lease_for_process(worker.pid))

    def test_gunicorn_does_not_preload_application(self):
        self.assertFalse(GUNICORN_CONFIG.preload_app)
        self.assertEqual(GUNICORN_CONFIG.graceful_timeout, 35)


class SoroushTransportContractTests(unittest.TestCase):
    class Response:
        def __init__(self, status_code=200, payload=None, headers=None, json_error=None):
            self.status_code = status_code
            self.payload = payload
            self.headers = headers or {}
            self.json_error = json_error

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def json(self):
            if self.json_error:
                raise self.json_error
            return self.payload

    def _request(self, response=None, side_effect=None):
        from types import SimpleNamespace
        from unittest.mock import Mock

        session = SimpleNamespace(
            post=Mock(return_value=response, side_effect=side_effect)
        )
        return session

    def test_http_429_preserves_retry_after(self):
        response = self.Response(
            status_code=429,
            payload={"ok": True},
            headers={"Retry-After": "7"},
        )
        session = self._request(response)
        with patch.object(bot, "get_http_session", return_value=session):
            with self.assertRaises(bot.TransientAPIError) as raised:
                bot.soroush_request("getUpdates", {"offset": 12})
        self.assertEqual(raised.exception.retry_after, 7.0)
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs["allow_redirects"], False)

    def test_http_429_send_message_is_a_safe_retry_rejection(self):
        response = self.Response(
            status_code=429,
            payload={"ok": False},
            headers={"Retry-After": "6"},
        )
        with patch.object(bot, "get_http_session", return_value=self._request(response)):
            with self.assertRaises(bot.TransientAPIError) as raised:
                bot.soroush_request("sendMessage", {"chat_id": "test", "text": "hello"})
        self.assertIsInstance(raised.exception, bot.RetryableDeliveryError)
        self.assertEqual(raised.exception.retry_after, 6.0)

    def test_http_5xx_is_transient(self):
        response = self.Response(status_code=503, payload={"error": "maintenance"})
        with patch.object(bot, "get_http_session", return_value=self._request(response)):
            with self.assertRaises(bot.TransientAPIError):
                bot.soroush_request("getUpdates")

    def test_http_4xx_client_rejection_is_permanent(self):
        response = self.Response(status_code=400, payload={"error": "bad request"})
        with patch.object(bot, "get_http_session", return_value=self._request(response)):
            with self.assertRaises(bot.PermanentAPIError):
                bot.soroush_request("sendMessage", {"chat_id": "test", "text": "hello"})

    def test_transport_timeout_is_transient(self):
        import requests

        session = self._request(
            side_effect=requests.exceptions.Timeout("simulated timeout")
        )
        with patch.object(bot, "get_http_session", return_value=session):
            with self.assertRaises(bot.TransientAPIError):
                bot.soroush_request("getUpdates")

    def test_invalid_json_is_transient(self):
        response = self.Response(
            status_code=200,
            json_error=ValueError("invalid json"),
        )
        with patch.object(bot, "get_http_session", return_value=self._request(response)):
            with self.assertRaises(bot.TransientAPIError):
                bot.soroush_request("getUpdates")

    def test_api_level_rate_limit_is_transient_and_keeps_retry_after(self):
        response = self.Response(
            status_code=200,
            payload={
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests",
                "parameters": {"retry_after": 4},
            },
        )
        with patch.object(bot, "get_http_session", return_value=self._request(response)):
            with self.assertRaises(bot.TransientAPIError) as raised:
                bot.soroush_request("sendMessage", {"chat_id": "test", "text": "hello"})
        self.assertIsInstance(raised.exception, bot.RetryableDeliveryError)
        self.assertEqual(raised.exception.retry_after, 4.0)


class DatabaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bot.init_database()

    def setUp(self):
        with bot.db_connect() as db:
            for table in (
                "message_queue",
                "delivery_outbox",
                "processed_updates",
                "dead_letters",
                "conversation_history",
                "feedback_pending",
                "bot_state",
                "platform_message_queue",
                "platform_delivery_outbox",
                "platform_processed_updates",
                "platform_dead_letters",
                "platform_conversation_history",
                "platform_feedback_pending",
                "platform_polling_state",
                "platform_cancel_requests",
            ):
                db.execute(f"DELETE FROM {table}")

    def test_chaos_polling_recovers_after_transient_api_outage(self):
        event = bot._polling_stop
        event.clear()
        bot._runtime_lease_lost.clear()
        waits = {"count": 0}

        def stop_after_recovery(delay):
            waits["count"] += 1
            if waits["count"] >= 2:
                event.set()
                return True
            return False

        try:
            with patch.object(bot, "db_get_offset", return_value=77), patch.object(
                bot.SoroushPlusAdapter, "fetch_raw_updates",
                side_effect=[
                    bot.TransientAPIError("simulated network partition"),
                    {"ok": True, "result": []},
                ],
            ) as request, patch.object(
                bot, "has_update_container", return_value=True
            ), patch.object(bot, "extract_updates", return_value=[]), patch.object(
                event, "wait", side_effect=stop_after_recovery
            ):
                bot.polling_loop()
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args[0], 77)
            self.assertEqual(request.call_args_list[1].args[0], 77)
        finally:
            event.clear()
            bot._runtime_lease_lost.clear()

    def test_chaos_polling_does_not_advance_offset_when_inbox_persist_fails(self):
        event = bot._polling_stop
        event.clear()
        bot._runtime_lease_lost.clear()
        waits = {"count": 0}

        def stop_after_second_poll(delay):
            waits["count"] += 1
            if waits["count"] >= 2:
                event.set()
                return True
            return False

        try:
            with patch.object(bot, "db_get_offset", return_value=10), patch.object(
                bot, "soroush_request",
                return_value={"ok": True, "result": [{"update_id": 11}]},
            ) as request, patch.object(
                bot, "has_update_container", return_value=True
            ), patch.object(
                bot, "extract_updates",
                side_effect=[[{"update_id": 11}], []],
            ), patch.object(
                bot, "prepare_update_batch", return_value=([(11, "chat-chaos", "hello")], 11)
            ), patch.object(
                bot, "db_enqueue_updates", return_value=False
            ) as enqueue, patch.object(
                event, "wait", side_effect=stop_after_second_poll
            ):
                bot.polling_loop()
            self.assertEqual(enqueue.call_count, 1)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args[1], {"offset": 10})
            self.assertEqual(request.call_args_list[1].args[1], {"offset": 10})
        finally:
            event.clear()
            bot._runtime_lease_lost.clear()

    def test_chaos_outbox_timeout_is_quarantined_without_second_send(self):
        self.assertTrue(bot.db_enqueue_updates([(3201, "chat-chaos", "hello")], 3202))
        item = bot.db_claim_next_message("chaos-worker")
        plan = [{"chat_id": "chat-chaos", "text": "response"}]
        with patch.object(bot, "build_response_plan", return_value={
            "responses": [("chat-chaos", "response")],
            "reply_markup": None,
        }), patch.object(
            bot, "send_one_message",
            side_effect=bot.TransientAPIError("simulated send timeout"),
        ) as send:
            with self.assertRaises(bot.UncertainDeliveryError):
                bot._process_claimed_item_impl(item, "chaos-worker")
            item["response_plan"] = bot.json.dumps(plan)
            item["response_index"] = 0
            with self.assertRaises(bot.UncertainDeliveryError):
                bot._process_claimed_item_impl(item, "chaos-worker")
            self.assertEqual(send.call_count, 1)
        receipt = bot.db_get_delivery_state(item["id"], 0)
        self.assertEqual(receipt["status"], "uncertain")

    def test_worker_rate_limit_does_not_consume_processing_retry_budget(self):
        event = bot._polling_stop
        event.clear()
        item = {
            "id": 987654,
            "attempts": 3,
            "chat_id": "chat-rate-limit-worker",
            "message_text": "hello",
        }

        def stop_after_retry(delay):
            event.set()
            return True

        try:
            with patch.object(bot, "_worker_id", return_value="rate-limit-worker"), patch.object(
                bot, "db_claim_next_message", return_value=item
            ), patch.object(
                bot, "_process_claimed_item",
                side_effect=bot.RetryableDeliveryError("rate limited", retry_after=9),
            ), patch.object(
                bot, "db_retry_message", return_value=True
            ) as retry, patch.object(
                event, "wait", side_effect=stop_after_retry
            ):
                bot.chat_worker()

            self.assertEqual(retry.call_count, 1)
            self.assertEqual(retry.call_args.args[2], 3)
            self.assertEqual(retry.call_args.kwargs["retry_after"], 9)
        finally:
            event.clear()

    def test_chaos_rate_limited_send_returns_outbox_to_pending_for_retry(self):
        self.assertTrue(bot.db_enqueue_updates([(3202, "chat-rate-limit", "hello")], 3203))
        item = bot.db_claim_next_message("rate-limit-worker")
        self.assertIsNotNone(item)
        with patch.object(bot, "build_response_plan", return_value={
            "responses": [("chat-rate-limit", "response")],
            "reply_markup": None,
        }), patch.object(
            bot, "send_one_message",
            side_effect=bot.RetryableDeliveryError("rate limited", retry_after=5),
        ) as send:
            with self.assertRaises(bot.RetryableDeliveryError):
                bot._process_claimed_item_impl(item, "rate-limit-worker")

        self.assertEqual(bot.db_get_delivery_state(item["id"], 0)["status"], "pending")
        self.assertEqual(send.call_count, 1)
        retry_started = time.time()
        self.assertTrue(bot.db_retry_message(
            item["id"], "rate-limit-worker", 1, "rate limited", retry_after=5
        ))
        with bot.db_connect() as db:
            row = db.execute(
                "SELECT status, attempts, retry_at FROM message_queue WHERE id = ?",
                (item["id"],),
            ).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertGreaterEqual(row["retry_at"], retry_started + 4.5)

    def test_chaos_sent_receipt_survives_cursor_write_failure(self):
        self.assertTrue(bot.db_enqueue_updates([(3203, "chat-chaos", "hello")], 3204))
        item = bot.db_claim_next_message("chaos-worker")
        plan = [{"chat_id": "chat-chaos", "text": "response"}]
        with patch.object(bot, "build_response_plan", return_value={
            "responses": [("chat-chaos", "response")],
            "reply_markup": None,
        }), patch.object(bot, "send_one_message") as send:
            with patch.object(bot, "db_advance_response", return_value=False):
                with self.assertRaises(RuntimeError):
                    bot._process_claimed_item_impl(item, "chaos-worker")
            item["response_plan"] = bot.json.dumps(plan)
            item["response_index"] = 0
            bot._process_claimed_item_impl(item, "chaos-worker")
            self.assertEqual(send.call_count, 1)
        self.assertEqual(bot.db_get_delivery_state(item["id"], 0)["status"], "sent")
        self.assertEqual(bot.db_queue_stats()["queued_messages"], 0)

    def test_dead_letter_can_be_listed_and_safely_requeued(self):
        self.assertTrue(bot.db_enqueue_updates([(3101, "chat-dead", "retry me")], 3102))
        item = bot.db_claim_next_message("dead-worker")
        bot.db_dead_letter(item["id"], "dead-worker", "temporary processing failure")
        listed = bot.db_list_dead_letters()
        self.assertEqual(len(listed), 1)
        dead_id = listed[0]["id"]
        result = bot.db_requeue_dead_letter(dead_id)
        self.assertTrue(result["ok"])
        self.assertEqual(bot.db_list_dead_letters(), [])
        with bot.db_connect() as db:
            queued = db.execute(
                "SELECT chat_id, message_text, status, update_id FROM message_queue WHERE id = ?",
                (result["queue_id"],),
            ).fetchone()
        self.assertEqual(queued["chat_id"], "chat-dead")
        self.assertEqual(queued["message_text"], "retry me")
        self.assertEqual(queued["status"], "pending")
        self.assertIsNone(queued["update_id"])
        with bot.db_connect() as db:
            shadow_queue = db.execute("""
                SELECT platform_queue_id, status, update_id
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(result["queue_id"]),)).fetchone()
            shadow_dead = db.execute("""
                SELECT status, requeued_platform_queue_id
                FROM platform_dead_letters
                WHERE platform_id='soroush' AND platform_dead_letter_id=?
            """, (str(dead_id),)).fetchone()
            self.assertEqual(
                (shadow_queue["platform_queue_id"], shadow_queue["status"], shadow_queue["update_id"]),
                (str(result["queue_id"]), "pending", None),
            )
            self.assertEqual(
                (shadow_dead["status"], shadow_dead["requeued_platform_queue_id"]),
                ("requeued", str(result["queue_id"])),
            )
        self.assertEqual(bot.db_requeue_dead_letter(dead_id)["reason"], "not_found")

    def test_dead_letter_requeue_refuses_partial_or_uncertain_delivery(self):
        self.assertTrue(bot.db_enqueue_updates([(3103, "chat-dead", "retry me")], 3104))
        item = bot.db_claim_next_message("dead-worker")
        bot.db_prepare_response_plan(
            item["id"], "dead-worker", [{"chat_id": "chat-dead", "text": "maybe sent"}]
        )
        bot.db_mark_delivery_sending(item["id"], 0)
        bot.db_mark_delivery_uncertain(item["id"], 0, "connection reset")
        bot.db_dead_letter(item["id"], "dead-worker", "uncertain delivery")
        result = bot.db_requeue_dead_letter(bot.db_list_dead_letters()[0]["id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "delivery_ambiguous")

    def test_load_queue_capacity_rejects_overflow_atomically(self):
        batch = [
            (50000 + index, f"load-chat-{index}", f"message-{index}")
            for index in range(600)
        ]
        started = time.monotonic()
        self.assertTrue(bot.db_enqueue_updates(batch, 50600))
        elapsed = time.monotonic() - started
        self.assertEqual(bot.db_queue_stats()["queued_messages"], 600)
        self.assertLess(elapsed, 20.0)

        overflow = [
            (60000 + index, f"overflow-chat-{index}", f"message-{index}")
            for index in range(401)
        ]
        self.assertFalse(bot.db_enqueue_updates(overflow, 60401))
        self.assertEqual(bot.db_queue_stats()["queued_messages"], 600)
        self.assertNotEqual(bot.db_get_offset(), 60401)

    def test_load_concurrent_workers_claim_each_message_once(self):
        total_messages = 64
        worker_count = 8
        batch = [
            (70000 + index, f"parallel-chat-{index}", f"payload-{index}")
            for index in range(total_messages)
        ]
        self.assertTrue(bot.db_enqueue_updates(batch, 70064))

        barrier = threading.Barrier(worker_count)
        claimed_ids = []
        claimed_lock = threading.Lock()
        previous_sweep = bot._last_lease_sweep
        bot._last_lease_sweep = time.monotonic()

        def claim_until_empty(worker_number):
            worker_id = f"load-worker-{worker_number}"
            local_ids = []
            barrier.wait(timeout=10)
            while True:
                item = bot.db_claim_next_message(worker_id)
                if item is None:
                    break
                local_ids.append(item["id"])
            with claimed_lock:
                claimed_ids.extend(local_ids)
            return len(local_ids)

        started = time.monotonic()
        try:
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                results = list(executor.map(claim_until_empty, range(worker_count)))
        finally:
            bot._last_lease_sweep = previous_sweep

        elapsed = time.monotonic() - started
        self.assertEqual(sum(results), total_messages)
        self.assertEqual(len(claimed_ids), total_messages)
        self.assertEqual(len(set(claimed_ids)), total_messages)
        self.assertEqual(bot.db_queue_stats()["processing_messages"], total_messages)
        self.assertLess(elapsed, 30.0)

    def test_database_diagnostics_are_aggregated_and_history_index_is_used(self):
        self.assertTrue(bot.db_enqueue_updates([
            (81001, "stats-chat-a", "first"),
            (81002, "stats-chat-b", "second"),
        ], 81003))
        claimed = bot.db_claim_next_message("stats-worker")
        self.assertIsNotNone(claimed)
        self.assertTrue(bot.db_prepare_response_plan(
            claimed["id"],
            "stats-worker",
            [
                {"chat_id": "stats-chat-a", "text": "pending"},
                {"chat_id": "stats-chat-a", "text": "sent"},
                {"chat_id": "stats-chat-a", "text": "uncertain"},
                {"chat_id": "stats-chat-a", "text": "sending"},
            ],
        ))
        with bot.db_connect() as db:
            db.execute("""
                UPDATE delivery_outbox
                SET status = CASE response_index
                    WHEN 1 THEN 'sent'
                    WHEN 2 THEN 'uncertain'
                    WHEN 3 THEN 'sending'
                    ELSE 'pending'
                END
                WHERE queue_id = ?
            """, (claimed["id"],))
            db.execute("""
                INSERT INTO dead_letters(
                    original_queue_id, update_id, chat_id, message_text,
                    attempts, last_error, failed_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (claimed["id"], 81001, "stats-chat-a", "failed", 1, "test", time.time(), "open"))

            plan = db.execute("""
                EXPLAIN QUERY PLAN
                SELECT role, content FROM conversation_history
                WHERE chat_id = ? ORDER BY id DESC LIMIT ?
            """, ("stats-chat-a", bot.MAX_HISTORY_MESSAGES)).fetchall()

        stats = bot.db_queue_stats()
        self.assertEqual(stats["queued_messages"], 2)
        self.assertEqual(stats["pending_messages"], 1)
        self.assertEqual(stats["processing_messages"], 1)
        self.assertEqual(stats["dead_letters"], 1)
        self.assertEqual(stats["outbox_pending"], 1)
        self.assertEqual(stats["outbox_sent"], 1)
        self.assertEqual(stats["outbox_uncertain"], 1)
        self.assertEqual(stats["outbox_sending"], 1)
        self.assertTrue(any("idx_history_chat_id" in row["detail"] for row in plan))

    def test_queue_deduplication_and_durable_completion(self):
        update = (1001, "chat-1", "سلام")
        self.assertTrue(bot.db_enqueue_updates([update], 1002))
        self.assertTrue(bot.db_enqueue_updates([update], 1002))
        self.assertEqual(bot.db_queue_stats()["queued_messages"], 1)

        item = bot.db_claim_next_message("unit-test-worker")
        self.assertIsNotNone(item)
        plan = [{"chat_id": "chat-1", "text": "سلام!"}]
        self.assertTrue(bot.db_prepare_response_plan(
            item["id"],
            "unit-test-worker",
            plan,
            history_user="سلام",
            history_assistant="سلام!",
        ))
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        self.assertTrue(bot.db_mark_delivery_sent(item["id"], 0))
        self.assertTrue(bot.db_advance_response(item["id"], "unit-test-worker", 0))
        self.assertTrue(bot.db_finish_message(item["id"], "unit-test-worker"))

        self.assertEqual(bot.db_queue_stats()["queued_messages"], 0)
        history = bot.get_history("chat-1")
        self.assertEqual([entry["role"] for entry in history], ["user", "assistant"])

    def test_response_plan_is_atomically_written_to_outbox(self):
        self.assertTrue(bot.db_enqueue_updates([(2001, "chat-outbox", "hello")], 2002))
        item = bot.db_claim_next_message("outbox-worker")
        plan = [
            {"chat_id": "chat-outbox", "text": "first"},
            {"chat_id": "chat-outbox", "text": "second", "reply_markup": {"inline_keyboard": []}},
        ]
        self.assertTrue(bot.db_prepare_response_plan(item["id"], "outbox-worker", plan))
        first = bot.db_get_delivery_state(item["id"], 0)
        second = bot.db_get_delivery_state(item["id"], 1)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["message_text"], "first")
        self.assertEqual(second["status"], "pending")
        self.assertEqual(bot.json.loads(second["reply_markup"]), {"inline_keyboard": []})

    def test_legacy_response_plan_migration_quarantines_ambiguous_cursor(self):
        self.assertTrue(bot.db_enqueue_updates([(2002, "chat-legacy", "hello")], 2003))
        item = bot.db_claim_next_message("legacy-worker")
        legacy_plan = [
            {"chat_id": "chat-legacy", "text": "already sent"},
            {"chat_id": "chat-legacy", "text": "possibly sent"},
            {"chat_id": "chat-legacy", "text": "not yet sent"},
        ]
        with bot.db_connect() as db:
            db.execute(
                "UPDATE message_queue SET response_plan = ?, response_index = 1 WHERE id = ?",
                (bot.json.dumps(legacy_plan), item["id"]),
            )
            db.execute("DELETE FROM delivery_outbox WHERE queue_id = ?", (item["id"],))
        bot.init_database()
        self.assertEqual(bot.db_get_delivery_state(item["id"], 0)["status"], "sent")
        self.assertEqual(bot.db_get_delivery_state(item["id"], 1)["status"], "uncertain")
        self.assertEqual(bot.db_get_delivery_state(item["id"], 2)["status"], "pending")

    def test_outbox_sent_receipt_prevents_duplicate_send_after_cursor_gap(self):
        self.assertTrue(bot.db_enqueue_updates([(2003, "chat-outbox", "hello")], 2004))
        item = bot.db_claim_next_message("outbox-worker")
        self.assertTrue(bot.db_prepare_response_plan(
            item["id"], "outbox-worker", [{"chat_id": "chat-outbox", "text": "once"}]
        ))
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        self.assertTrue(bot.db_mark_delivery_sent(item["id"], 0))
        receipt = bot.db_get_delivery_state(item["id"], 0)
        self.assertEqual(receipt["status"], "sent")
        self.assertFalse(bot.db_mark_delivery_sending(item["id"], 0))

    def test_uncertain_delivery_error_is_non_retryable(self):
        error = bot.UncertainDeliveryError("ambiguous send result")
        self.assertIsInstance(error, bot.PermanentAPIError)
        self.assertNotIsInstance(error, bot.TransientAPIError)

    def test_outbox_interrupted_delivery_is_quarantined_not_resent(self):
        self.assertTrue(bot.db_enqueue_updates([(2005, "chat-outbox", "hello")], 2006))
        item = bot.db_claim_next_message("outbox-worker")
        self.assertTrue(bot.db_prepare_response_plan(
            item["id"], "outbox-worker", [{"chat_id": "chat-outbox", "text": "maybe delivered"}]
        ))
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        bot.db_recover_interrupted_jobs()
        receipt = bot.db_get_delivery_state(item["id"], 0)
        self.assertEqual(receipt["status"], "uncertain")
        self.assertIn("interrupted", receipt["last_error"])
        with bot.db_connect() as db:
            shadow_receipt = db.execute("""
                SELECT status, last_error FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=0
            """, (str(item["id"]),)).fetchone()
            shadow_queue = db.execute("""
                SELECT status, locked_by, lease_until FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(item["id"]),)).fetchone()
        self.assertEqual(shadow_receipt["status"], "uncertain")
        self.assertIn("interrupted", shadow_receipt["last_error"])
        self.assertEqual(shadow_queue["status"], "pending")
        self.assertIsNone(shadow_queue["locked_by"])
        self.assertEqual(shadow_queue["lease_until"], 0)

    def test_interrupted_recovery_fails_closed_on_missing_shadow_receipt(self):
        self.assertTrue(bot.db_enqueue_updates([(2007, "chat-recovery", "hello")], 2008))
        item = bot.db_claim_next_message("recovery-worker")
        self.assertTrue(bot.db_prepare_response_plan(
            item["id"], "recovery-worker",
            [{"chat_id": "chat-recovery", "text": "possibly sent"}],
        ))
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        with bot.db_connect() as db:
            db.execute("""
                DELETE FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=0
            """, (str(item["id"]),))
        with self.assertRaisesRegex(RuntimeError, "outbox mirror mismatch"):
            bot.db_recover_interrupted_jobs()
        with bot.db_connect() as db:
            legacy_receipt = db.execute(
                "SELECT status FROM delivery_outbox WHERE queue_id=? AND response_index=0",
                (item["id"],),
            ).fetchone()
            legacy_queue = db.execute(
                "SELECT status, locked_by FROM message_queue WHERE id=?",
                (item["id"],),
            ).fetchone()
        self.assertEqual(legacy_receipt["status"], "sending")
        self.assertEqual(legacy_queue["status"], "processing")
        self.assertEqual(legacy_queue["locked_by"], "recovery-worker")

    def test_weather_cancel_does_not_break_feedback_cancel(self):
        bot.db_set_state("weather_pending_123", str(int(time.time()) + 300))
        weather_result = bot.build_response_plan("123", "/cancel")
        self.assertIn("هواشناسی لغو شد", weather_result["responses"][0][1])

        with bot.db_connect() as db:
            db.execute(
                "INSERT INTO feedback_pending(chat_id) VALUES(?)",
                ("456",),
            )
        feedback_result = bot.build_response_plan("456", "/cancel")
        self.assertIn("ارسال نظر لغو شد", feedback_result["responses"][0][1])
        self.assertEqual(feedback_result["feedback_action"], "clear")

    def test_expired_weather_state_does_not_capture_normal_chat(self):
        bot.db_set_state("weather_pending_789", str(int(time.time()) - 1))
        result = bot.build_response_plan("789", "سلام")
        self.assertIn("سلام", result["responses"][0][1])
        self.assertIsNone(bot.db_get_state("weather_pending_789"))

    def test_market_command_uses_structured_market_provider(self):
        with patch.object(bot, "get_live_market_prices", return_value="market snapshot") as provider:
            result = bot.build_response_plan("123", "/market")
        self.assertEqual(result["responses"][0][0], "123")
        self.assertIn("market snapshot", result["responses"][0][1])
        provider.assert_called_once_with()

    def test_malformed_search_results_are_filtered(self):
        response = {
            "web": {
                "results": [
                    None,
                    "invalid row",
                    {"title": "Valid", "url": "https://example.com", "description": "Snippet"},
                    {"title": "Unsafe URL", "url": "javascript:alert(1)", "description": "Ignore"},
                ]
            }
        }
        with patch.object(bot, "BRAVE_SEARCH_API_KEY", "test-key"), patch.object(
            bot, "_get_json", return_value=response
        ):
            result = bot.get_live_web_results("test query")
        self.assertIn("Valid", result)
        self.assertIn("https://example.com", result)
        self.assertNotIn("javascript:", result)

    def test_malformed_market_payload_returns_no_prices(self):
        with patch.object(bot, "_get_json", return_value={"data": "invalid", "meta": []}):
            result = bot.get_live_market_prices()
        self.assertIn("دادهٔ قابل‌استفاده نداد", result)

    def test_postgres_cleanup_query_has_no_unescaped_placeholder_marker(self):
        query = (
            "SELECT key, value FROM bot_state "
            "WHERE substr(key, 1, 16) = 'weather_pending_'"
        )
        self.assertNotIn("%", bot.PostgresConnection._sql(query))
    def test_cleanup_removes_expired_weather_states(self):
        bot.db_set_state("weather_pending_expired", "0")
        bot.db_set_state("weather_pending_active", str(int(time.time()) + 300))
        bot.db_cleanup_old_records()
        self.assertIsNone(bot.db_get_state("weather_pending_expired"))
        self.assertIsNotNone(bot.db_get_state("weather_pending_active"))

    def test_weather_pending_does_not_capture_other_commands_or_buttons(self):
        bot.db_set_state("weather_pending_123", str(int(time.time()) + 300))
        with patch.object(bot, "get_live_market_prices", return_value="market snapshot"):
            market_result = bot.build_response_plan("123", "💰 قیمت بازار")
        self.assertEqual(market_result["responses"][0][0], "123")
        self.assertIn("market snapshot", market_result["responses"][0][1])
        self.assertIsNone(bot.db_get_state("weather_pending_123"))

        bot.db_set_state("weather_pending_123", str(int(time.time()) + 300))
        help_result = bot.build_response_plan("123", "/help")
        self.assertIn("راهنمای NeptonBot", help_result["responses"][0][1])
        self.assertIsNone(bot.db_get_state("weather_pending_123"))


    def test_start_and_help_remain_available_while_feedback_is_pending(self):
        with bot.db_connect() as db:
            db.execute(
                "INSERT INTO feedback_pending(chat_id) VALUES(?)",
                ("feedback-user",),
            )

        start_result = bot.build_response_plan("feedback-user", "/start")
        self.assertIn("NEPTON", start_result["responses"][0][1])
        self.assertIsNotNone(start_result.get("reply_markup"))
        self.assertTrue(bot.db_feedback_is_pending("feedback-user"))
        keyboard = start_result["reply_markup"]["keyboard"]
        self.assertEqual(len(keyboard), 2)
        self.assertEqual(keyboard[1], [{"text": "💡 ارسال نظر"}, {"text": "❔ راهنما"}])

        help_result = bot.build_response_plan("feedback-user", "/help")
        self.assertIn("راهنمای NeptonBot", help_result["responses"][0][1])
        self.assertTrue(bot.db_feedback_is_pending("feedback-user"))

        help_button = bot.build_response_plan("feedback-user", "❔ راهنما")
        self.assertIn("راهنمای NeptonBot", help_button["responses"][0][1])
        feedback_button = bot.build_response_plan("feedback-user", "💡 ارسال نظر")
        self.assertEqual(feedback_button["feedback_action"], "set")

    def test_queue_preserves_fifo_order_within_each_chat(self):
        updates = [
            (2001, "ordered-chat", "first"),
            (2002, "ordered-chat", "second"),
            (2003, "other-chat", "parallel"),
        ]
        self.assertTrue(bot.db_enqueue_updates(updates, 2004))

        first = bot.db_claim_next_message("worker-one")
        self.assertIsNotNone(first)
        self.assertEqual(first["message_text"], "first")

        # A later message from the same chat must not overtake the first.
        second_worker_claim = bot.db_claim_next_message("worker-two")
        self.assertIsNotNone(second_worker_claim)
        self.assertEqual(second_worker_claim["chat_id"], "other-chat")
        self.assertEqual(second_worker_claim["message_text"], "parallel")

        self.assertTrue(bot.db_prepare_response_plan(
            first["id"], "worker-one", []
        ))
        self.assertTrue(bot.db_finish_message(first["id"], "worker-one"))

        next_same_chat = bot.db_claim_next_message("worker-three")
        self.assertIsNotNone(next_same_chat)
        self.assertEqual(next_same_chat["message_text"], "second")

    def test_root_endpoint_does_not_disclose_runtime_fingerprints(self):
        response = bot.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "online", "service": "Nepton"})
        self.assertNotIn("version", response.get_json())
        self.assertNotIn("model", response.get_json())
        self.assertNotIn("provider", response.get_json())

    def test_health_endpoint_is_minimal_public_liveness_only(self):
        response = bot.app.test_client().get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "online"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        for sensitive_field in (
            "database_connected", "runtime_owner", "workers_alive",
            "last_poll_error_type", "ai_circuit", "queue_capacity",
            "dead_letters", "outbox_uncertain", "model",
        ):
            self.assertNotIn(sensitive_field, response.get_json())

    def test_health_endpoint_does_not_query_internal_diagnostics(self):
        with patch.object(bot, "db_queue_stats", side_effect=AssertionError("must not query")):
            response = bot.app.test_client().get("/health")
        self.assertEqual(response.status_code, 200)

    def test_poll_health_records_sentry_metrics_without_affecting_polling(self):
        with patch.object(bot, "SENTRY_ENABLED", True), patch.object(
            bot.sentry_metrics, "count"
        ) as metric:
            bot._record_poll_success()
            bot._record_poll_error(RuntimeError("simulated poll failure"))
        self.assertEqual(metric.call_count, 2)
        self.assertEqual(metric.call_args_list[0].args, ("neptonbot.poll.success", 1))
        self.assertEqual(metric.call_args_list[1].args, ("neptonbot.poll.error", 1))



class PlatformAdapterRuntimeIntegrationTests(unittest.TestCase):
    def test_send_one_message_delegates_to_soroush_adapter(self):
        calls = []
        adapter = SimpleNamespace(
            send_message=lambda chat_id, text, markup: calls.append(
                (chat_id, text, markup)
            ) or True
        )
        with patch.object(bot, "get_soroush_adapter", return_value=adapter):
            self.assertTrue(bot.send_one_message("chat-1", "hello", {"keyboard": []}))
        self.assertEqual(calls, [("chat-1", "hello", {"keyboard": []})])

    def test_send_one_message_preserves_retryable_rejection(self):
        adapter = SimpleNamespace(send_message=lambda *_args: False)
        with patch.object(bot, "get_soroush_adapter", return_value=adapter):
            with self.assertRaises(bot.RetryableDeliveryError):
                bot.send_one_message("chat-1", "hello")

    def test_command_registration_delegates_and_returns_adapter_result(self):
        calls = []
        adapter = SimpleNamespace(
            register_commands=lambda commands: calls.append(commands) or True
        )
        with patch.object(bot, "get_soroush_adapter", return_value=adapter):
            self.assertTrue(bot.register_bot_commands())
        self.assertEqual(calls, [[
            {"command": "start", "description": "شروع"},
            {"command": "help", "description": "راهنمای ربات"},
            {"command": "feedback", "description": bot.FEEDBACK_COMMAND_DESCRIPTION},
            {"command": "cancel", "description": "لغو ارسال نظر"},
            {"command": "search", "description": "جست‌وجوی وب"},
            {"command": "weather", "description": "هواشناسی"},
            {"command": "market", "description": "قیمت‌های بازار ایران"},
            {"command": "admin", "description": "وضعیت مدیریتی ربات"},
            {"command": "reset", "description": "پاک کردن حافظه گفتگو"},
        ]])

    def test_command_registration_reports_adapter_rejection(self):
        adapter = SimpleNamespace(register_commands=lambda _commands: False)
        with patch.object(bot, "get_soroush_adapter", return_value=adapter):
            self.assertFalse(bot.register_bot_commands())



class LiveInboxDualWriteTests(unittest.TestCase):
    def test_cancel_update_marks_active_soroush_queue(self):
        with tempfile.TemporaryDirectory(prefix="nepton-cancel-inbox-") as directory:
            database_path = str(Path(directory) / "cancel-inbox.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                self.assertTrue(bot.db_enqueue_updates(
                    [(82001, "cancel-chat", "question in progress")], None
                ))
                claimed = bot.db_claim_next_message("cancel-worker")
                self.assertIsNotNone(claimed)
                self.assertTrue(bot.db_enqueue_updates(
                    [(82002, "cancel-chat", "/cancel")], None
                ))
                with bot.db_connect() as db:
                    marker = db.execute("""
                        SELECT platform_id, platform_queue_id
                        FROM platform_cancel_requests
                    """).fetchone()
                    self.assertEqual(
                        (marker["platform_id"], marker["platform_queue_id"]),
                        ("soroush", str(claimed["id"])),
                    )

    def test_cancel_at_soroush_send_boundary_blocks_provider_call(self):
        with tempfile.TemporaryDirectory(prefix="nepton-cancel-send-") as directory:
            database_path = str(Path(directory) / "cancel-send.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                bot._runtime_lease_lost.clear()
                self.assertTrue(bot.db_enqueue_updates(
                    [(82111, "cancel-chat", "question in progress")], None
                ))
                item = bot.db_claim_next_message("cancel-send-worker")
                original_get_delivery = bot.db_get_delivery_state

                def get_delivery_then_cancel(message_id, response_index):
                    receipt = original_get_delivery(message_id, response_index)
                    self.assertTrue(bot.db_enqueue_updates(
                        [(82112, "cancel-chat", "/cancel")], None
                    ))
                    return receipt

                def planner(chat_id, message_text):
                    return {
                        "responses": [(chat_id, "must not be delivered")],
                        "history_user": message_text,
                        "history_assistant": "must not be delivered",
                        "clear_history": False,
                        "feedback_action": None,
                    }

                with patch.object(bot, "_platform_rate_limit_decision", return_value="allowed"), patch.object(
                    bot, "build_response_plan", side_effect=planner
                ), patch.object(
                    bot, "db_get_delivery_state", side_effect=get_delivery_then_cancel
                ), patch.object(bot, "send_one_message") as send:
                    bot._process_claimed_item_impl(item, "cancel-send-worker")
                send.assert_not_called()
                with bot.db_connect() as db:
                    receipt = db.execute("""
                        SELECT status FROM delivery_outbox
                        WHERE queue_id=? AND response_index=0
                    """, (item["id"],)).fetchone()
                    self.assertEqual(receipt["status"], "cancelled")
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM message_queue WHERE chat_id='cancel-chat'").fetchone()["n"],
                        1,
                    )

    def test_cancel_during_ai_planning_suppresses_soroush_response(self):
        with tempfile.TemporaryDirectory(prefix="nepton-cancel-ai-") as directory:
            database_path = str(Path(directory) / "cancel-ai.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                bot._runtime_lease_lost.clear()
                self.assertTrue(bot.db_enqueue_updates(
                    [(82101, "cancel-chat", "question in progress")], None
                ))
                item = bot.db_claim_next_message("cancel-ai-worker")

                def planner_with_cancel(chat_id, message_text):
                    self.assertTrue(bot.db_enqueue_updates(
                        [(82102, chat_id, "/cancel")], None
                    ))
                    return {
                        "responses": [(chat_id, "this AI response must not be sent")],
                        "history_user": message_text,
                        "history_assistant": "this AI response must not be sent",
                        "clear_history": False,
                        "feedback_action": None,
                    }

                with patch.object(bot, "_platform_rate_limit_decision", return_value="allowed"), patch.object(
                    bot, "build_response_plan", side_effect=planner_with_cancel
                ), patch.object(bot, "send_one_message") as send:
                    bot._process_claimed_item_impl(item, "cancel-ai-worker")
                send.assert_not_called()
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM message_queue WHERE id=?",
                                   (item["id"],)).fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM message_queue WHERE chat_id='cancel-chat'").fetchone()["n"],
                        1,
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM platform_cancel_requests WHERE platform_id='soroush'").fetchone()["n"],
                        0,
                    )

    def test_db_enqueue_updates_atomically_mirrors_legacy_inbox(self):
        with tempfile.TemporaryDirectory(prefix="nepton-dual-write-") as directory:
            database_path = str(Path(directory) / "dual-write.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                self.assertTrue(bot.db_enqueue_updates(
                    [(81001, "dual-chat", "hello from live inbox")], 81002
                ))
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT id, update_id, chat_id, message_text FROM message_queue"
                    ).fetchone()
                    shadow = db.execute("""
                        SELECT platform_queue_id, update_id, platform_chat_id, message_text
                        FROM platform_message_queue
                        WHERE platform_id='soroush'
                    """).fetchone()
                    self.assertEqual(
                        (shadow["platform_queue_id"], shadow["update_id"],
                         shadow["platform_chat_id"], shadow["message_text"]),
                        (str(legacy["id"]), "81001", "dual-chat", "hello from live inbox"),
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT value FROM bot_state WHERE key='polling_offset'"
                        ).fetchone()["value"], "81002"
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT cursor FROM platform_polling_state WHERE platform_id='soroush'"
                        ).fetchone()["cursor"], "81002"
                    )

    def test_mirror_failure_rolls_back_legacy_queue_and_cursor(self):
        with tempfile.TemporaryDirectory(prefix="nepton-dual-write-rollback-") as directory:
            database_path = str(Path(directory) / "dual-write.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                with patch.object(
                    bot, "mirror_soroush_inbox_batch_in_transaction",
                    side_effect=RuntimeError("simulated shadow write failure"),
                ):
                    with self.assertRaises(RuntimeError):
                        bot.db_enqueue_updates(
                            [(81004, "dual-chat", "must roll back")], 81005
                        )
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM message_queue").fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM processed_updates").fetchone()["n"], 0
                    )
                    self.assertIsNone(
                        db.execute(
                            "SELECT value FROM bot_state WHERE key='polling_offset'"
                        ).fetchone()
                    )
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) AS n FROM platform_message_queue WHERE platform_id='soroush'"
                        ).fetchone()["n"], 0
                    )


    def test_db_enqueue_without_next_offset_does_not_clear_platform_cursor(self):
        with tempfile.TemporaryDirectory(prefix="nepton-dual-write-cursor-") as directory:
            database_path = str(Path(directory) / "dual-write.sqlite3")
            with patch.object(bot, "DB_PATH", database_path), patch.object(
                bot, "USE_POSTGRES", False
            ):
                bot.init_database()
                with bot.db_connect() as db:
                    db.execute("""
                        INSERT INTO platform_polling_state(platform_id, cursor, updated_at)
                        VALUES('soroush', 'existing-cursor', 1)
                        ON CONFLICT(platform_id) DO UPDATE SET
                            cursor=excluded.cursor, updated_at=excluded.updated_at
                    """)
                self.assertTrue(bot.db_enqueue_updates(
                    [(81003, "dual-chat", "message without cursor")], None
                ))
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT cursor FROM platform_polling_state WHERE platform_id='soroush'"
                        ).fetchone()["cursor"], "existing-cursor"
                    )



class LiveQueueClaimDualWriteTests(unittest.TestCase):
    def _database(self, directory):
        path = str(Path(directory) / "claim-dual-write.sqlite3")
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            bot.init_database()
            return path

    def test_claim_and_lease_renewal_are_mirrored_atomically(self):
        with tempfile.TemporaryDirectory(prefix="nepton-claim-dual-") as directory:
            path = self._database(directory)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_enqueue_updates(
                    [(82001, "claim-chat", "claim me")], 82002
                ))
                claimed = bot.db_claim_next_message("worker-claim-1")
                self.assertIsNotNone(claimed)
                queue_id = str(claimed["id"])
                with bot.db_connect() as db:
                    shadow = db.execute("""
                        SELECT status, locked_by, lease_until
                        FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (queue_id,)).fetchone()
                    self.assertEqual(shadow["status"], "processing")
                    self.assertEqual(shadow["locked_by"], "worker-claim-1")
                self.assertTrue(bot.db_renew_lease(claimed["id"], "worker-claim-1"))
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT lease_until FROM message_queue WHERE id=?",
                        (claimed["id"],),
                    ).fetchone()
                    shadow = db.execute("""
                        SELECT lease_until FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (queue_id,)).fetchone()
                    self.assertEqual(legacy["lease_until"], shadow["lease_until"])

    def test_claim_fails_closed_when_platform_queue_mirror_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="nepton-claim-missing-") as directory:
            path = self._database(directory)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_enqueue_updates(
                    [(82003, "claim-chat", "must remain pending")], 82004
                ))
                with bot.db_connect() as db:
                    queue_id = db.execute(
                        "SELECT id FROM message_queue"
                    ).fetchone()["id"]
                    db.execute("""
                        DELETE FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (str(queue_id),))
                self.assertIsNone(bot.db_claim_next_message("worker-claim-2"))
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT status FROM message_queue WHERE id=?",
                            (queue_id,),
                        ).fetchone()["status"], "pending"
                    )



class LiveResponsePlanDualWriteTests(unittest.TestCase):
    def _setup_queue(self, directory):
        path = str(Path(directory) / "response-plan-dual-write.sqlite3")
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            bot.init_database()
        return path

    def test_response_plan_and_outbox_are_mirrored_atomically(self):
        with tempfile.TemporaryDirectory(prefix="nepton-response-dual-") as directory:
            path = self._setup_queue(directory)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_enqueue_updates(
                    [(83001, "response-chat", "question")], 83002
                ))
                claimed = bot.db_claim_next_message("worker-response-1")
                self.assertIsNotNone(claimed)
                plan = [
                    {"chat_id": "response-chat", "text": "first part"},
                    {"chat_id": "response-chat", "text": "second part"},
                ]
                self.assertTrue(bot.db_prepare_response_plan(
                    claimed["id"], "worker-response-1", plan,
                    history_user="question", history_assistant="answer",
                ))
                with bot.db_connect() as db:
                    shadow = db.execute("""
                        SELECT response_plan, response_index, history_user, history_assistant
                        FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (str(claimed["id"]),)).fetchone()
                    self.assertEqual(json.loads(shadow["response_plan"]), plan)
                    self.assertEqual(shadow["response_index"], 0)
                    self.assertEqual(shadow["history_user"], "question")
                    self.assertEqual(shadow["history_assistant"], "answer")
                    receipts = db.execute("""
                        SELECT response_index, platform_chat_id, message_text, status
                        FROM platform_delivery_outbox
                        WHERE platform_id='soroush' AND platform_queue_id=?
                        ORDER BY response_index
                    """, (str(claimed["id"]),)).fetchall()
                    self.assertEqual(
                        [(x["response_index"], x["platform_chat_id"], x["message_text"], x["status"])
                         for x in receipts],
                        [(0, "response-chat", "first part", "pending"),
                         (1, "response-chat", "second part", "pending")],
                    )

    def test_platform_outbox_failure_rolls_back_legacy_response_plan(self):
        with tempfile.TemporaryDirectory(prefix="nepton-response-rollback-") as directory:
            path = self._setup_queue(directory)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_enqueue_updates(
                    [(83003, "response-chat", "question")], 83004
                ))
                claimed = bot.db_claim_next_message("worker-response-2")
                with bot.db_connect() as db:
                    db.execute("""
                        CREATE TRIGGER fail_platform_outbox
                        BEFORE INSERT ON platform_delivery_outbox
                        BEGIN SELECT RAISE(ABORT, 'simulated platform outbox failure'); END
                    """)
                with self.assertRaises(bot.sqlite3.IntegrityError):
                    bot.db_prepare_response_plan(
                        claimed["id"], "worker-response-2",
                        [{"chat_id": "response-chat", "text": "answer"}],
                        history_user="question", history_assistant="answer",
                    )
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT response_plan FROM message_queue WHERE id=?",
                        (claimed["id"],),
                    ).fetchone()
                    self.assertIsNone(legacy["response_plan"])
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) AS n FROM delivery_outbox WHERE queue_id=?",
                            (claimed["id"],),
                        ).fetchone()["n"], 0
                    )
                    shadow = db.execute("""
                        SELECT response_plan FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (str(claimed["id"]),)).fetchone()
                    self.assertIsNone(shadow["response_plan"])



class LiveDeliveryTransitionDualWriteTests(unittest.TestCase):
    def _setup(self, directory, update_id):
        path = str(Path(directory) / "delivery-dual-write.sqlite3")
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            bot.init_database()
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            self.assertTrue(bot.db_enqueue_updates(
                [(update_id, "delivery-chat", "question")], update_id + 1
            ))
            claimed = bot.db_claim_next_message(f"worker-{update_id}")
            self.assertIsNotNone(claimed)
            self.assertTrue(bot.db_prepare_response_plan(
                claimed["id"], f"worker-{update_id}",
                [{"chat_id": "delivery-chat", "text": "answer"}],
                history_user="question", history_assistant="answer",
            ))
        return path, claimed, f"worker-{update_id}"

    def test_delivery_state_transitions_and_response_advance_are_mirrored(self):
        with tempfile.TemporaryDirectory(prefix="nepton-delivery-dual-") as directory:
            path, claimed, worker_id = self._setup(directory, 84001)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                queue_id = claimed["id"]
                self.assertTrue(bot.db_mark_delivery_sending(queue_id, 0))
                self.assertTrue(bot.db_mark_delivery_sent(queue_id, 0))
                self.assertTrue(bot.db_advance_response(queue_id, worker_id, 0))
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT status, attempts FROM delivery_outbox WHERE queue_id=? AND response_index=0",
                        (queue_id,),
                    ).fetchone()
                    shadow = db.execute("""
                        SELECT status, attempts FROM platform_delivery_outbox
                        WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=0
                    """, (str(queue_id),)).fetchone()
                    self.assertEqual((legacy["status"], legacy["attempts"]), ("sent", 1))
                    self.assertEqual((shadow["status"], shadow["attempts"]), ("sent", 1))
                    self.assertEqual(
                        db.execute(
                            "SELECT response_index FROM platform_message_queue "
                            "WHERE platform_id='soroush' AND platform_queue_id=?",
                            (str(queue_id),),
                        ).fetchone()["response_index"], 1
                    )

    def test_delivery_transition_fails_closed_if_platform_receipt_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="nepton-delivery-missing-") as directory:
            path, claimed, _worker_id = self._setup(directory, 84003)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                queue_id = claimed["id"]
                self.assertTrue(bot.db_mark_delivery_sending(queue_id, 0))
                with bot.db_connect() as db:
                    db.execute("""
                        DELETE FROM platform_delivery_outbox
                        WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=0
                    """, (str(queue_id),))
                self.assertFalse(bot.db_mark_delivery_sent(queue_id, 0))
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT status FROM delivery_outbox WHERE queue_id=? AND response_index=0",
                            (queue_id,),
                        ).fetchone()["status"], "sending"
                    )



class LiveItemLifecycleDualWriteTests(unittest.TestCase):
    def _setup_queue(self, directory, update_id):
        path = str(Path(directory) / "lifecycle-dual-write.sqlite3")
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            bot.init_database()
        with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
            self.assertTrue(bot.db_enqueue_updates(
                [(update_id, "lifecycle-chat", "question")], update_id + 1
            ))
            claimed = bot.db_claim_next_message(f"worker-{update_id}")
        return path, claimed, f"worker-{update_id}"

    def test_retry_state_is_mirrored_atomically(self):
        with tempfile.TemporaryDirectory(prefix="nepton-retry-dual-") as directory:
            path, claimed, worker_id = self._setup_queue(directory, 85001)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_retry_message(
                    claimed["id"], worker_id, 2, "temporary failure", retry_after=1
                ))
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT status, attempts, last_error, locked_by FROM message_queue WHERE id=?",
                        (claimed["id"],),
                    ).fetchone()
                    shadow = db.execute("""
                        SELECT status, attempts, last_error, locked_by
                        FROM platform_message_queue
                        WHERE platform_id='soroush' AND platform_queue_id=?
                    """, (str(claimed["id"]),)).fetchone()
                    self.assertEqual(
                        (legacy["status"], legacy["attempts"], legacy["last_error"], legacy["locked_by"]),
                        (shadow["status"], shadow["attempts"], shadow["last_error"], shadow["locked_by"]),
                    )
                    self.assertEqual(legacy["status"], "pending")

    def test_dead_letter_move_is_mirrored_with_same_id(self):
        with tempfile.TemporaryDirectory(prefix="nepton-dead-dual-") as directory:
            path, claimed, worker_id = self._setup_queue(directory, 85003)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertIsNotNone(bot.db_dead_letter(
                    claimed["id"], worker_id, "retry limit reached"
                ))
                with bot.db_connect() as db:
                    legacy = db.execute(
                        "SELECT id, original_queue_id, status FROM dead_letters"
                    ).fetchone()
                    shadow = db.execute("""
                        SELECT platform_dead_letter_id, original_platform_queue_id, status
                        FROM platform_dead_letters WHERE platform_id='soroush'
                    """).fetchone()
                    self.assertEqual(
                        (str(legacy["id"]), str(legacy["original_queue_id"]), legacy["status"]),
                        (shadow["platform_dead_letter_id"], shadow["original_platform_queue_id"], shadow["status"]),
                    )
                    self.assertEqual(shadow["status"], "open")
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM platform_message_queue WHERE platform_id='soroush'").fetchone()["n"],
                        0
                    )

    def test_completion_mirrors_history_feedback_and_queue_deletion(self):
        with tempfile.TemporaryDirectory(prefix="nepton-complete-dual-") as directory:
            path, claimed, worker_id = self._setup_queue(directory, 85005)
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                self.assertTrue(bot.db_prepare_response_plan(
                    claimed["id"], worker_id,
                    [{"chat_id": "lifecycle-chat", "text": "answer"}],
                    history_user="question", history_assistant="answer",
                    feedback_action="set",
                ))
                self.assertTrue(bot.db_mark_delivery_sending(claimed["id"], 0))
                self.assertTrue(bot.db_mark_delivery_sent(claimed["id"], 0))
                self.assertTrue(bot.db_advance_response(claimed["id"], worker_id, 0))
                self.assertTrue(bot.db_finish_message(claimed["id"], worker_id))
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) AS n FROM platform_message_queue WHERE platform_id='soroush'"
                        ).fetchone()["n"], 0
                    )
                    history = db.execute("""
                        SELECT role, content FROM platform_conversation_history
                        WHERE platform_id='soroush' AND platform_chat_id='lifecycle-chat'
                        ORDER BY created_at, entry_id
                    """).fetchall()
                    self.assertEqual(
                        [(x["role"], x["content"]) for x in history],
                        [("user", "question"), ("assistant", "answer")],
                    )
                    self.assertEqual(
                        db.execute("""
                            SELECT COUNT(*) AS n FROM platform_feedback_pending
                            WHERE platform_id='soroush' AND platform_chat_id='lifecycle-chat'
                        """).fetchone()["n"], 1
                    )



class LiveRetentionAndHistoryDualWriteTests(unittest.TestCase):
    def test_retention_cleanup_removes_processed_and_dead_letter_rows_on_both_sides(self):
        with tempfile.TemporaryDirectory(prefix="nepton-retention-dual-") as directory:
            path = str(Path(directory) / "retention-dual-write.sqlite3")
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                bot.init_database()
                self.assertTrue(bot.db_enqueue_updates(
                    [(86001, "retention-chat", "expire me")], 86002
                ))
                item = bot.db_claim_next_message("retention-worker")
                self.assertIsNotNone(bot.db_dead_letter(
                    item["id"], "retention-worker", "retention test"
                ))
                with bot.db_connect() as db:
                    db.execute("UPDATE processed_updates SET processed_at=0")
                    db.execute("""
                        UPDATE platform_processed_updates SET processed_at=0
                        WHERE platform_id='soroush'
                    """)
                    db.execute("UPDATE dead_letters SET failed_at=0")
                    db.execute("""
                        UPDATE platform_dead_letters SET failed_at=0
                        WHERE platform_id='soroush'
                    """)
                bot.db_cleanup_old_records()
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM processed_updates").fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("""
                            SELECT COUNT(*) AS n FROM platform_processed_updates
                            WHERE platform_id='soroush'
                        """).fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) AS n FROM dead_letters").fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("""
                            SELECT COUNT(*) AS n FROM platform_dead_letters
                            WHERE platform_id='soroush'
                        """).fetchone()["n"], 0
                    )

    def test_reset_history_clears_legacy_and_platform_history(self):
        with tempfile.TemporaryDirectory(prefix="nepton-history-reset-") as directory:
            path = str(Path(directory) / "history-reset.sqlite3")
            with patch.object(bot, "DB_PATH", path), patch.object(bot, "USE_POSTGRES", False):
                bot.init_database()
                with bot.db_connect() as db:
                    db.execute("""
                        INSERT INTO conversation_history(chat_id, role, content, created_at)
                        VALUES('reset-chat','user','hello',1)
                    """)
                    db.execute("""
                        INSERT INTO platform_conversation_history(
                            platform_id, platform_chat_id, entry_id, role, content, created_at
                        ) VALUES('soroush','reset-chat','test:1','user','hello',1)
                    """)
                bot.reset_history("reset-chat")
                with bot.db_connect() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) AS n FROM conversation_history WHERE chat_id='reset-chat'"
                        ).fetchone()["n"], 0
                    )
                    self.assertEqual(
                        db.execute("""
                            SELECT COUNT(*) AS n FROM platform_conversation_history
                            WHERE platform_id='soroush' AND platform_chat_id='reset-chat'
                        """).fetchone()["n"], 0
                    )


if __name__ == "__main__":
    unittest.main()
