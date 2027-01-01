import http.client
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

import sub2api_tg_bot as bot


class RuntimeConfigTests(unittest.TestCase):
    def valid_runtime(self):
        return mock.patch.multiple(
            bot,
            TOKEN="123456:valid-token",
            PSQL_BIN="/usr/bin/true",
            PGHOST="127.0.0.1",
            PGPORT="5432",
            PGDATABASE="sub2api",
            PGUSER="sub2api_tg_bot",
            PGPASSWORD="a-valid-restricted-password",
            PGSSLMODE="prefer",
            PG_ALLOW_INSECURE_PRIVATE_NETWORK="0",
            SUB2API_BASE_URL="",
            SUB2API_ADMIN_API_KEY="",
            SUB2API_ADMIN_TIMEOUT=10,
            UPDATE_WORKERS=4,
            UPDATE_MAX_PENDING=16,
            CHECK_COOLDOWN=10,
            ADMIN_CHECK_COOLDOWN=2,
            AUTO_RESET_CHECK_INTERVAL=60,
            POLL_TIMEOUT=10,
        )

    def test_valid_runtime_configuration(self):
        with self.valid_runtime():
            bot.validate_runtime_config()

    def test_poll_timeout_is_bounded(self):
        with self.valid_runtime(), mock.patch.object(bot, "POLL_TIMEOUT", 0):
            with self.assertRaisesRegex(RuntimeError, "POLL_TIMEOUT"):
                bot.validate_runtime_config()

    def test_auto_reset_check_interval_is_bounded(self):
        with self.valid_runtime(), mock.patch.object(bot, "AUTO_RESET_CHECK_INTERVAL", 59):
            with self.assertRaisesRegex(RuntimeError, "AUTO_RESET_CHECK_INTERVAL"):
                bot.validate_runtime_config()

    def test_remote_database_requires_tls(self):
        with self.valid_runtime(), mock.patch.multiple(bot, PGHOST="db.example", PGSSLMODE="prefer"):
            with self.assertRaisesRegex(RuntimeError, "Remote PostgreSQL must use TLS"):
                bot.validate_runtime_config()

    def test_compose_service_can_use_explicit_private_network(self):
        with self.valid_runtime(), mock.patch.multiple(
            bot,
            PGHOST="sub2api-postgres",
            PGSSLMODE="disable",
            PG_ALLOW_INSECURE_PRIVATE_NETWORK="1",
        ):
            bot.validate_runtime_config()

    def test_private_network_exception_rejects_public_hostname(self):
        with self.valid_runtime(), mock.patch.multiple(
            bot,
            PGHOST="db.example.com",
            PGSSLMODE="disable",
            PG_ALLOW_INSECURE_PRIVATE_NETWORK="1",
        ):
            with self.assertRaisesRegex(RuntimeError, "trusted private network"):
                bot.validate_runtime_config()

    def test_reset_api_config_must_be_configured_as_a_pair(self):
        with self.valid_runtime(), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="",
        ):
            with self.assertRaisesRegex(RuntimeError, "configured together"):
                bot.validate_runtime_config()

    def test_reset_api_rejects_plain_http_public_host(self):
        with self.valid_runtime(), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api.example.com",
            SUB2API_ADMIN_API_KEY="valid-admin-secret",
        ):
            with self.assertRaisesRegex(RuntimeError, "private Compose network"):
                bot.validate_runtime_config()

    def test_reset_api_accepts_private_compose_service(self):
        with self.valid_runtime(), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="valid-admin-secret",
        ):
            bot.validate_runtime_config()

    def test_secret_can_be_read_from_absolute_file(self):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as secret_file:
            secret_file.write("secret-value\n")
            secret_file.flush()
            with mock.patch.dict(os.environ, {"EXAMPLE_SECRET_FILE": secret_file.name}, clear=False):
                self.assertEqual(bot.read_secret("EXAMPLE_SECRET"), "secret-value")

    def test_secret_rejects_environment_and_file_together(self):
        with mock.patch.dict(
            os.environ,
            {"EXAMPLE_SECRET": "value", "EXAMPLE_SECRET_FILE": "/run/secrets/example"},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "Set only one"):
                bot.read_secret("EXAMPLE_SECRET")


class MessageAuthorizationTests(unittest.TestCase):
    def setUp(self):
        bot._LAST_CHECK_BY_USER.clear()
        bot._BATCH_RESET_SESSIONS.clear()

    def test_upstream_reset_classification_distinguishes_sudden_and_natural(self):
        previous = "2026-09-12T04:45:13Z"
        current = "2026-09-15T20:18:30Z"
        self.assertEqual(
            bot.classify_upstream_reset(previous, current, "2026-09-08T12:18:30Z"),
            "sudden",
        )
        self.assertEqual(
            bot.classify_upstream_reset(previous, current, previous),
            "natural",
        )
        self.assertEqual(
            bot.classify_upstream_reset(
                "2026-09-26T08:21:40Z",
                "2026-10-03T08:12:36Z",
                "2026-09-26T08:13:00Z",
            ),
            "natural",
        )
        self.assertEqual(
            bot.classify_upstream_reset(
                "2026-09-26T08:21:40Z",
                "2026-10-03T07:20:40Z",
                "2026-09-26T07:21:00Z",
            ),
            "sudden",
        )

    def test_upstream_reset_classification_ignores_drift_and_stale_snapshots(self):
        previous = "2026-09-12T04:45:13Z"
        self.assertEqual(
            bot.classify_upstream_reset(
                previous, "2026-09-12T05:15:12Z", "2026-09-08T12:18:30Z"
            ),
            "drift",
        )
        self.assertIsNone(bot.classify_upstream_reset(previous, previous))
        self.assertIsNone(
            bot.classify_upstream_reset(previous, "2026-09-11T04:45:13Z")
        )

    def test_weekly_reset_observation_recognizes_unanchored_full_window(self):
        observation = bot.weekly_reset_observation({
            "reset_7d_at": "2026-09-15T00:00:00Z",
            "snapshot_updated_at": "2026-09-08T00:00:00Z",
            "reset_7d_after_seconds": "604800",
            "used_7d_percent": "0",
            "window_7d_minutes": "10080",
        })
        self.assertTrue(bot.weekly_reset_observation_needs_anchor(observation))

        observation["used_percent"] = 1.0
        self.assertFalse(bot.weekly_reset_observation_needs_anchor(observation))

    def test_weekly_reset_observation_distinguishes_rolling_and_stable_endpoint(self):
        state = {
            "snapshot_reset_at": "2026-09-15T00:00:00Z",
            "snapshot_updated_at": "2026-09-08T00:00:00Z",
        }
        rolling = bot.weekly_reset_observation({
            "reset_7d_at": "2026-09-15T02:00:00Z",
            "snapshot_updated_at": "2026-09-08T02:00:00Z",
            "reset_7d_after_seconds": "604800",
            "used_7d_percent": "0",
            "window_7d_minutes": "10080",
        })
        stable = bot.weekly_reset_observation({
            "reset_7d_at": "2026-09-15T00:00:00Z",
            "snapshot_updated_at": "2026-09-08T02:00:00Z",
            "reset_7d_after_seconds": "597600",
            "used_7d_percent": "0",
            "window_7d_minutes": "10080",
        })
        self.assertTrue(bot.weekly_reset_observation_is_rolling(state, rolling))
        self.assertFalse(bot.weekly_reset_observation_is_anchored(state, rolling))
        self.assertFalse(bot.weekly_reset_observation_is_rolling(state, stable))
        self.assertTrue(bot.weekly_reset_observation_is_anchored(state, stable))

    def test_upstream_alignment_uses_new_reset_time_minus_seven_days(self):
        self.assertEqual(
            bot.upstream_alignment_time("2026-09-15T20:18:30Z"),
            bot.datetime.fromisoformat("2026-09-08T20:18:30+00:00"),
        )

    def test_sudden_reset_prompt_and_result_use_notification_prefix(self):
        approval = {
            "trigger_account_id": 12,
            "account_name": "OpenAI 主号",
            "previous_reset_at": "2026-09-12T04:45:13Z",
            "reset_at": "2026-09-15T20:18:30Z",
            "align_at": "2026-09-08T20:18:30Z",
            "keys": ["Key A", "Key B"],
        }
        prompt = bot.format_sudden_reset_approval(approval)
        self.assertTrue(prompt.startswith("通知："))
        self.assertIn("上游账号名称：OpenAI 主号", prompt)
        self.assertIn("原计划重置时间：2026-09-12 12:45:13", prompt)
        self.assertIn("新计划重置时间：2026-09-16 04:18:30", prompt)
        self.assertIn("原周期开始时间：2026-09-05 12:45:13", prompt)
        self.assertIn("新周期开始时间：2026-09-09 04:18:30", prompt)
        self.assertNotIn("提前重置时间：", prompt)
        self.assertIn("3 分钟内未操作将自动执行", prompt)
        result = bot.format_sudden_reset_result(approval, [
            {"key_name": "Key A", "status": "success"},
            {"key_name": "Key B", "status": "failed", "detail": "备份失败"},
        ])
        self.assertTrue(result.startswith("通知："))
        self.assertIn("成功：1 个 Key", result)
        self.assertIn("失败：1 个 Key", result)

    @mock.patch.object(bot, "tg")
    def test_reset_report_deduplicates_and_counts_only_successes(self, tg):
        item = {"key_name": "A", "status": "success",
                "backup": {"snapshot": {"usage_7d": 480, "rate_limit_7d": 600}}}
        bot.notify_reset_report({"123"}, "auto", [
            item, item, dict(item, key_name="B", status="failed"),
            dict(item, key_name="C", status="warning"),
        ])
        tg.assert_called_once()
        self.assertEqual(tg.call_args.args[1]["chat_id"], "123")
        text = tg.call_args.args[1]["text"]
        self.assertEqual(text.count("🔑"), 1)
        for line in ("重置数量：1 个 Key", "总额度：600", "已使用：480", "剩余额度：120", "使用率：80%"):
            self.assertIn(line, text)

    @mock.patch.object(bot, "tg")
    def test_report_pagination_retry_and_unlimited_quota(self, tg):
        bot.notify_reset_report({"123"}, "natural", [])
        tg.assert_not_called()
        tg.side_effect = [RuntimeError("offline")] + [True] * 20
        bot.notify_reset_report({"123"}, "natural", [
            {"key_name": str(i), "status": "success", "backup": {"snapshot": {"usage_7d": i}}}
            for i in range(120)
        ])
        pages = [call.args[1]["text"] for call in tg.call_args_list]
        self.assertEqual(pages[0], pages[1])
        self.assertGreater(len(pages), 2)
        self.assertTrue(all(len(page) <= 4096 for page in pages))
        self.assertIn("使用率：不适用", pages[-1])

    def test_batch_reset_keyboard_tracks_selection_and_deduplicates_key_names(self):
        bindings = {
            "123": {"key_name": "Key A", "account_id": 1},
            "456": {"key_name": "Key B", "account_id": 2},
            "789": {"key_name": "Key A", "account_id": 3},
        }
        keyboard = bot.json.loads(bot.batch_reset_keyboard(bindings, {"456"}))["inline_keyboard"]
        buttons = [button for row in keyboard for button in row]
        toggle_buttons = [button for button in buttons if button["callback_data"].startswith("batch_toggle:")]
        self.assertEqual(
            [(button["text"], button["callback_data"]) for button in toggle_buttons],
            [("⬜ Key A", "batch_toggle:123"), ("✅ Key B", "batch_toggle:456")],
        )
        self.assertIn("🔴 重置所选（1）", {button["text"] for button in buttons})
        self.assertIn("batch_all:0", {button["callback_data"] for button in buttons})
        self.assertIn("batch_clear:0", {button["callback_data"] for button in buttons})

    def test_batch_reset_review_lists_selected_keys_and_requires_final_confirmation(self):
        bindings = {
            "456": {"key_name": "Key A", "account_id": 1},
            "789": {"key_name": "Key B", "account_id": 2},
        }
        text = bot.batch_reset_review_text(bindings, {"456", "789"})
        self.assertIn("即将重置以下 2 个 Key", text)
        self.assertIn("• Key A", text)
        self.assertIn("• Key B", text)
        self.assertIn("不会清零总额度 quota_used", text)
        buttons = [
            button
            for row in bot.json.loads(bot.batch_reset_confirmation_keyboard(2))["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(
            {button["callback_data"] for button in buttons},
            {"batch_confirm:0", "batch_back:0", "batch_cancel:0"},
        )

    def test_batch_reset_session_is_scoped_to_admin_message_and_expires(self):
        bot.start_batch_reset_session("123", 123, 10, now=100)
        selected = bot.change_batch_reset_selection(
            "123", 123, 10, {"456", "789"}, "toggle", "456", now=101,
        )
        self.assertEqual(selected, {"456"})
        self.assertIsNone(bot.change_batch_reset_selection(
            "123", 123, 11, {"456", "789"}, "keep", now=102,
        ))

        bot.start_batch_reset_session("123", 123, 10, now=100)
        self.assertIsNone(bot.change_batch_reset_selection(
            "123", 123, 10, {"456"}, "keep", now=100 + bot.BATCH_RESET_SESSION_TTL + 1,
        ))

    def test_batch_reset_session_supports_all_clear_and_atomic_finish(self):
        bot.start_batch_reset_session("123", 123, 10, now=100)
        self.assertEqual(
            bot.change_batch_reset_selection("123", 123, 10, {"456", "789"}, "all", now=101),
            {"456", "789"},
        )
        self.assertEqual(
            bot.change_batch_reset_selection("123", 123, 10, {"456", "789"}, "clear", now=102),
            set(),
        )
        bot.change_batch_reset_selection("123", 123, 10, {"456", "789"}, "toggle", "789", now=103)
        self.assertEqual(
            bot.finish_batch_reset_session("123", 123, 10, {"456", "789"}, now=104),
            {"789"},
        )
        self.assertIsNone(bot.finish_batch_reset_session("123", 123, 10, {"456", "789"}, now=105))

    @mock.patch.object(bot, "reset_key_rate_limit_usage", side_effect=[{"success": True}, RuntimeError("unauthorized")])
    @mock.patch.object(bot, "set_rate_limit_window_starts", return_value={"key_id": 41})
    @mock.patch.object(bot, "create_rate_limit_backup", side_effect=[
        {"key_id": 41, "backup_id": 1},
        {"key_id": 42, "backup_id": 2},
    ])
    @mock.patch.object(bot, "query_key_usage", side_effect=[
        {"key": {"id": 41, "usage_5h": 0, "usage_1d": 0, "usage_7d": 0}},
    ])
    def test_batch_reset_continues_after_an_individual_failure(self, query, backup, align, reset):
        bindings = {
            "456": {"key_name": "Key A", "account_id": 1},
            "789": {"key_name": "Key B", "account_id": 2},
            "999": {"key_name": "Key C", "account_id": 3},
        }
        results = bot.reset_selected_keys(bindings, {"456", "789"})
        self.assertEqual(results, [
            {
                "key_name": "Key A",
                "status": "success",
                "backup": {"key_id": 41, "backup_id": 1},
                "detail": "5h 0 / 日 0 / 周 0 / 备份 #1",
            },
            {"key_name": "Key B", "status": "failed", "detail": "已备份，但重置失败"},
        ])
        self.assertEqual(reset.call_args_list, [mock.call(41), mock.call(42)])
        align.assert_called_once()
        self.assertEqual(backup.call_count, 2)
        batch_ids = {call.args[3] for call in backup.call_args_list}
        self.assertEqual(len(batch_ids), 1)
        self.assertEqual(query.call_count, 1)

    @mock.patch.object(bot, "reset_key_rate_limit_usage", return_value={"success": True})
    @mock.patch.object(bot, "set_rate_limit_window_starts", return_value={"key_id": 41})
    @mock.patch.object(bot, "create_rate_limit_backup", return_value={"key_id": 41, "backup_id": 1})
    @mock.patch.object(bot, "query_key_usage", side_effect=RuntimeError("database unavailable"))
    def test_batch_reset_marks_post_check_failure_as_warning(self, query, backup, align, reset):
        bindings = {"456": {"key_name": "Key A", "account_id": 1}}
        self.assertEqual(bot.reset_selected_keys(bindings, {"456"}), [{
            "key_name": "Key A",
            "status": "warning",
            "backup": {"key_id": 41, "backup_id": 1},
            "detail": "重置成功且已有备份，但复查失败",
        }])
        reset.assert_called_once_with(41)
        align.assert_called_once()
        self.assertEqual(backup.call_args.args[:3], ("Key A", 1, "manual"))
        self.assertRegex(backup.call_args.args[3], r"^[0-9a-f]{16}$")

    @mock.patch.object(bot, "reset_key_rate_limit_usage")
    @mock.patch.object(bot, "set_rate_limit_window_starts")
    @mock.patch.object(bot, "create_rate_limit_backup", return_value={"error": "not_found"})
    def test_batch_reset_does_not_reset_when_backup_fails(self, backup, align, reset):
        bindings = {"456": {"key_name": "Key A", "account_id": 1}}
        self.assertEqual(bot.reset_selected_keys(bindings, {"456"}), [{
            "key_name": "Key A",
            "status": "failed",
            "detail": "备份失败，未执行重置",
        }])
        self.assertEqual(backup.call_args.args[:3], ("Key A", 1, "manual"))
        self.assertRegex(backup.call_args.args[3], r"^[0-9a-f]{16}$")
        reset.assert_not_called()
        align.assert_not_called()

    @mock.patch.object(bot, "query_key_usage", return_value={
        "key": {"usage_5h": 0, "usage_1d": 0, "usage_7d": 0},
    })
    @mock.patch.object(bot, "backup_and_reset_key", side_effect=[
        {"key_id": 41, "backup_id": 1},
        {"key_id": 42, "backup_id": 2},
    ])
    def test_batch_reset_uses_one_shared_reset_time(self, reset, _query):
        bindings = {
            "456": {"key_name": "Key A", "account_id": 1},
            "789": {"key_name": "Key B", "account_id": 2},
        }
        reset_at = bot.datetime.fromisoformat("2026-09-06T04:00:00+00:00")
        bot.reset_selected_keys(bindings, {"456", "789"}, reset_at=reset_at)
        self.assertEqual(reset.call_count, 2)
        self.assertEqual({call.args[4] for call in reset.call_args_list}, {reset_at})

    @mock.patch.object(bot, "query_key_usage", return_value={
        "key": {"usage_5h": 0, "usage_1d": 0, "usage_7d": 0},
    })
    @mock.patch.object(bot, "backup_and_reset_key", return_value={
        "key_id": 41, "backup_id": 1,
    })
    def test_automatic_batch_uses_auto_backup_source(self, reset, _query):
        bindings = {"456": {"key_name": "Key A", "account_id": 1}}
        reset_at = bot.datetime.fromisoformat("2026-09-08T20:18:30+00:00")
        results = bot.reset_selected_keys(
            bindings, {"456"}, reset_at=reset_at, reset_source="auto"
        )
        self.assertEqual(results[0]["status"], "success")
        self.assertEqual(reset.call_args.args[2], "auto")
        self.assertEqual(reset.call_args.args[4], reset_at)

    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "set_rate_limit_window_starts", side_effect=RuntimeError("database unavailable"))
    @mock.patch.object(bot, "reset_key_rate_limit_usage", return_value={"success": True})
    @mock.patch.object(bot, "create_rate_limit_backup", return_value={"key_id": 41, "backup_id": 1})
    def test_batch_reset_warns_when_reset_succeeds_but_alignment_fails(
        self, _backup, _reset, _align, query,
    ):
        bindings = {"456": {"key_name": "Key A", "account_id": 1}}
        self.assertEqual(bot.reset_selected_keys(bindings, {"456"}), [{
            "key_name": "Key A",
            "status": "warning",
            "backup": {"key_id": 41, "backup_id": 1},
            "detail": "重置成功且已有备份，但统一窗口时间失败",
        }])
        query.assert_not_called()

    @mock.patch.object(bot, "format_refresh_timestamp", return_value="2026-08-30 12:00:00")
    def test_batch_reset_result_summarizes_each_status(self, _refresh):
        text = bot.format_batch_reset_results([
            {"key_name": "Key A", "status": "success", "detail": "5h 0 / 日 0 / 周 0"},
            {"key_name": "Key B", "status": "warning", "detail": "重置成功，但复查失败"},
            {"key_name": "Key C", "status": "failed", "detail": "重置失败"},
        ], {})
        self.assertIn("总计：3", text)
        self.assertIn("成功：1", text)
        self.assertIn("需复查：1", text)
        self.assertIn("失败：1", text)
        self.assertIn("✅ Key A：5h 0 / 日 0 / 周 0", text)
        self.assertIn("⚠️ Key B：重置成功，但复查失败", text)
        self.assertIn("❌ Key C：重置失败", text)
        self.assertIn("复查时间：2026-08-30 12:00:00", text)

    @mock.patch.object(bot, "query_key_usage", return_value={
        "key": {"usage_5h": 5, "usage_1d": 6, "usage_7d": 7},
    })
    @mock.patch.object(bot, "restore_rate_limit_backup", return_value={"backup_id": 9})
    @mock.patch.object(bot, "reset_key_rate_limit_usage")
    @mock.patch.object(bot, "find_rate_limit_backup", return_value=(41, {"backup_id": 9}))
    def test_rollback_invalidates_cache_then_restores_and_rechecks(
        self, find_backup, reset, restore, query,
    ):
        result = bot.rollback_key_rate_limits("Key A", 1, 9)
        find_backup.assert_called_once_with("Key A", 9)
        reset.assert_called_once_with(41)
        restore.assert_called_once_with(9, "Key A")
        query.assert_called_once_with("Key A", 1)
        self.assertEqual(result["key"]["usage_7d"], 7)

    def test_rollback_format_contains_all_six_fields(self):
        text = bot.format_rollback_backup("Key A", {
            "backup_id": 9,
            "reset_source": "auto",
            "created_at": "2026-09-03T10:00:00Z",
            "snapshot": {
                "usage_5h": "1.1",
                "usage_1d": "2.2",
                "usage_7d": "3.3",
                "window_5h_start": "2026-09-03T05:00:00Z",
                "window_1d_start": "2026-09-03T00:00:00Z",
                "window_7d_start": "2026-08-28T00:00:00Z",
            },
        })
        self.assertIn("5 小时用量：1.1", text)
        self.assertIn("每日用量：2.2", text)
        self.assertIn("每周用量：3.3", text)
        self.assertIn("5 小时窗口：", text)
        self.assertIn("每日窗口：", text)
        self.assertIn("每周窗口：", text)

    @mock.patch.object(bot, "tg")
    def test_reset_backup_notice_matches_key_overview_format(self, tg):
        bot.notify_reset_report({"123"}, "manual", [
            {
                "key_name": "Administrator",
                "status": "success",
                "backup": {"snapshot": {
                    "last_used_at": "2026-09-03T10:56:43Z",
                    "rate_limit_7d": "600",
                    "usage_7d": "90.02",
                }},
            },
            {
                "key_name": "funstark1",
                "status": "success",
                "backup": {"snapshot": {
                    "last_used_at": "2026-09-01T08:56:23Z",
                    "rate_limit_7d": "600",
                    "usage_7d": "0",
                }},
            },
        ])
        text = tg.call_args.args[1]["text"]
        self.assertIn(
            "🔑 Administrator\n"
            "• 最后使用：2026-09-03 18:56:43\n"
            "• 每周额度：已用 90.02 / 限额 600 / 剩余 509.98\n"
            "  [██░░░░░░░░░░] 15%",
            text,
        )
        self.assertIn(
            "🔑 funstark1\n"
            "• 最后使用：2026-09-01 16:56:23\n"
            "• 每周额度：已用 0 / 限额 600 / 剩余 600\n"
            "  [░░░░░░░░░░░░] 0%",
            text,
        )

    @mock.patch.object(bot, "query_key_overview", side_effect=[
        {"key": {
            "last_used_at": "2026-08-30T07:26:18Z",
            "rate_limit_7d": 600,
            "usage_7d": 320,
            "window_7d_end": "2026-09-03T07:26:18Z",
        }, "ip_counts": {"today": 3, "yesterday": 2}},
        RuntimeError("database unavailable"),
    ])
    def test_key_overview_deduplicates_names_and_keeps_query_failures(self, query):
        bindings = {
            "123": {"key_name": "Key A", "account_id": 1},
            "456": {"key_name": "Key B", "account_id": 2},
            "789": {"key_name": "Key A", "account_id": 3},
        }
        self.assertEqual(bot.collect_key_overview(bindings), [
            {
                "key_name": "Key A",
                "last_used_at": "2026-08-30T07:26:18Z",
                "rate_limit_7d": 600,
                "usage_7d": 320,
                "window_7d_end": "2026-09-03T07:26:18Z",
                "today_ip_count": 3,
                "yesterday_ip_count": 2,
            },
            {"key_name": "Key B", "error": True},
        ])
        self.assertEqual(query.call_args_list, [mock.call("Key A"), mock.call("Key B")])

    @mock.patch.object(bot, "query_key_overview", side_effect=[
        {"key": {"status": "active", "expires_at": "2026-10-01T00:00:00Z"}},
        {"key": {"status": "disabled", "expires_at": None}},
        {"key": {"status": "expired", "expires_at": None}},
        {"key": {"status": "active", "expires_at": "2026-09-25T00:00:00Z"}},
        {"key": {"status": "quota_exhausted", "expires_at": None}},
    ])
    def test_key_overview_excludes_expired_and_disabled_keys(self, query):
        bindings = {
            str(index): {"key_name": f"Key {name}", "account_id": index}
            for index, name in enumerate("ABCDE", start=1)
        }
        overview = bot.collect_key_overview(
            bindings, now=bot.datetime.fromisoformat("2026-09-26T00:00:00+00:00")
        )
        self.assertEqual([item["key_name"] for item in overview], ["Key A", "Key E"])
        self.assertEqual(query.call_count, 5)

    @mock.patch.object(bot, "query_active_accounts", return_value={"accounts": [
        {"id": 12, "name": "account-cOdEx-a@example.com"},
        {"id": 15, "name": "Other"},
        {"id": 16, "name": None},
        {"id": 13, "name": "CODEX Account B"},
        {"id": 14, "name": "Unbound account codex"},
    ]})
    @mock.patch.object(bot, "query_account_estimate", side_effect=[
        {
            "name": "account-cOdEx-a@example.com",
            "used_7d_percent": "40",
            "consumed_amount": "8.2",
            "snapshot_updated_at": "2026-08-31T03:56:00Z",
            "window_end": "2026-09-07T09:03:10Z",
        },
        RuntimeError("database unavailable"),
        {"name": "Unbound account codex", "used_7d_percent": None,
         "consumed_amount": None, "window_end": None},
    ])
    def test_account_overview_only_includes_codex_names_even_when_unbound(self, query, active):
        bindings = {
            "123": {"key_name": "Key A", "account_id": 12},
            "456": {"key_name": "Key B", "account_id": 13},
            "789": {"key_name": "Key C", "account_id": 12},
            "999": {"key_name": "Legacy", "account_id": None},
        }
        overview = bot.collect_account_overview(bindings)
        self.assertEqual(overview, [
            {
                "account_id": 12,
                "account_name": "account-cOdEx-a@example.com",
                "key_names": ["Key A", "Key C"],
                "used_7d_percent": "40",
                "consumed_amount": "8.2",
                "snapshot_updated_at": "2026-08-31T03:56:00Z",
                "reset_7d_at": "2026-09-07T09:03:10Z",
            },
            {"account_id": 13, "account_name": "CODEX Account B", "key_names": ["Key B"], "error": True},
            {
                "account_id": 14,
                "account_name": "Unbound account codex",
                "key_names": [],
                "used_7d_percent": None,
                "consumed_amount": None,
                "snapshot_updated_at": None,
                "reset_7d_at": None,
            },
        ])
        active.assert_called_once_with()
        self.assertEqual(query.call_args_list, [mock.call(12), mock.call(13), mock.call(14)])
        lines = []
        bot.append_account_overview(lines, overview)
        self.assertIn("• 绑定 Key：-", lines)

    def test_key_overview_only_formats_last_use_and_weekly_limit_with_progress(self):
        text, page, total_pages = bot.format_key_overview([
            {
                "key_name": "Key A",
                "last_used_at": "2026-08-30T07:26:18Z",
                "rate_limit_7d": 600,
                "usage_7d": 320,
                "window_7d_end": "2026-09-06T07:26:18Z",
                "today_ip_count": 3,
                "yesterday_ip_count": 2,
            },
            {
                "key_name": "Key B",
                "last_used_at": None,
                "rate_limit_7d": 0,
                "usage_7d": 45,
            },
            {"key_name": "Key C", "error": True},
        ], now=bot.datetime.fromisoformat("2026-08-31T07:26:18+00:00"))
        self.assertEqual((page, total_pages), (0, 1))
        self.assertIn("🔑 Key A", text)
        self.assertIn("最后使用：2026-08-30 15:26:18", text)
        self.assertIn("每周额度：已用 320 / 限额 600 / 剩余 280", text)
        self.assertIn("[██████░░░░░░] 53.33%", text)
        self.assertIn("重置时间：2026-09-06 15:26:18｜剩余：6d", text)
        self.assertIn("去重 IP：今日 3｜昨日 2", text)
        self.assertIn("最后使用：暂无使用记录", text)
        self.assertIn("每周额度：不限（已用 45）", text)
        self.assertIn(
            "🔑 Key C\n• 最后使用：数据不可用\n"
            "• 每周额度：数据不可用\n• 去重 IP：数据不可用",
            text,
        )
        for unwanted in ("请求：", "Tokens", "费用：", "5 小时", "每日：", "模型"):
            self.assertNotIn(unwanted, text)

    def test_key_overview_formats_bound_account_estimates_and_totals(self):
        text, _page, _total_pages = bot.format_key_overview(
            [{"key_name": "Key A", "last_used_at": None, "rate_limit_7d": 600, "usage_7d": 300}],
            accounts=[
                {
                    "account_id": 12,
                    "account_name": "account-a@example.com",
                    "key_names": ["Key A", "Key C"],
                    "used_7d_percent": "40",
                    "consumed_amount": "8.2",
                    "reset_7d_at": "2026-09-07T09:03:10Z",
                },
                {
                    "account_id": 13,
                    "account_name": "Second account",
                    "key_names": ["Key B"],
                    "used_7d_percent": "75",
                    "consumed_amount": "15.6",
                },
            ],
            now=bot.datetime.fromisoformat("2026-09-01T15:03:10+00:00"),
        )
        self.assertIn("🌐 上游账号信息", text)
        self.assertIn("👤 acc***@example.com", text)
        self.assertIn("绑定 Key：Key A、Key C", text)
        self.assertIn("账号使用：40%\n  [█████░░░░░░░] 40%", text)
        self.assertIn("上游 7 日重置时间：2026-09-07 17:03:10｜剩余：5d 18h", text)
        self.assertIn("已消耗金额：$8.2", text)
        self.assertIn("预估总金额：约 $20.5", text)
        self.assertIn("👤 Second account", text)
        self.assertIn("📦 全部账号汇总", text)
        self.assertIn("已消耗金额：$23.8", text)
        self.assertIn("预估总金额：约 $41.3", text)

    def test_account_estimate_handles_zero_percent_and_incomplete_data(self):
        self.assertIsNone(bot.account_estimated_total("8.2", "0"))
        self.assertIsNone(bot.account_estimated_total(None, "40"))
        text, _page, _total_pages = bot.format_key_overview([], accounts=[
            {
                "account_id": 12,
                "account_name": "account-a@example.com",
                "key_names": ["Key A"],
                "used_7d_percent": "0",
                "consumed_amount": "0",
            },
        ])
        self.assertIn("账号使用：0%\n  [░░░░░░░░░░░░] 0%", text)
        self.assertIn("预估总金额：暂无数据", text)
        self.assertIn("📦 全部账号汇总\n• 已消耗金额：$0\n• 预估总金额：数据不完整", text)

    def test_key_overview_clamps_pages_and_limits_items_per_page(self):
        overview = [
            {"key_name": f"Key {index}", "last_used_at": None, "rate_limit_7d": 600, "usage_7d": index}
            for index in range(10)
        ]
        text, page, total_pages = bot.format_key_overview(overview, page=99)
        self.assertEqual((page, total_pages), (1, 2))
        self.assertNotIn("🔑 Key 7\n", text)
        self.assertIn("🔑 Key 8\n", text)
        self.assertIn("🔑 Key 9\n", text)

    def test_only_matching_private_chat_is_authorized(self):
        self.assertTrue(bot.is_private_user_chat({"id": 123, "type": "private"}, {"id": 123}))
        self.assertFalse(bot.is_private_user_chat({"id": -10, "type": "group"}, {"id": 123}))
        self.assertFalse(bot.is_private_user_chat({"id": 999, "type": "private"}, {"id": 123}))

    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_group_check_never_queries_database(self, tg, query):
        bot.handle_message({
            "chat": {"id": -100, "type": "group"},
            "from": {"id": 123},
            "text": "/check",
        })
        query.assert_not_called()
        tg.assert_called_once()
        self.assertIn("私聊", tg.call_args.args[1]["text"])

    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_forged_private_chat_id_never_queries_database(self, tg, query):
        bot.handle_message({
            "chat": {"id": 999, "type": "private"},
            "from": {"id": 123},
            "text": "/check",
        })
        query.assert_not_called()
        tg.assert_called_once()

    def test_per_user_check_cooldown(self):
        with mock.patch.object(bot, "CHECK_COOLDOWN", 10):
            self.assertEqual(bot.allow_check("123", now=100), (True, 0))
            allowed, retry_after = bot.allow_check("123", now=101)
            self.assertFalse(allowed)
            self.assertEqual(retry_after, 9)
            self.assertEqual(bot.allow_check("123", now=111), (True, 0))

    def test_admin_check_can_use_a_shorter_cooldown(self):
        self.assertEqual(bot.allow_check("123", now=100, cooldown=2), (True, 0))
        self.assertEqual(bot.allow_check("123", now=101, cooldown=2), (False, 1))
        self.assertEqual(bot.allow_check("123", now=102, cooldown=2), (True, 0))

    def test_bindings_accept_account_id_objects_and_legacy_strings(self):
        bindings = bot.config_bindings({
            "bindings": {
                "123": {"key_name": "Administrator", "account_id": 12},
                "456": "legacy-key",
            },
        })
        self.assertEqual(bindings["123"], {"key_name": "Administrator", "account_id": 12})
        self.assertEqual(bindings["456"], {"key_name": "legacy-key", "account_id": None})

    def test_binding_rejects_invalid_account_id(self):
        with self.assertRaisesRegex(ValueError, "positive integer"):
            bot.config_bindings({
                "bindings": {"123": {"key_name": "Administrator", "account_id": "12"}},
            })

    def test_binding_rejects_same_key_across_different_accounts(self):
        with self.assertRaisesRegex(ValueError, "different account_id"):
            bot.config_bindings({
                "bindings": {
                    "123": {"key_name": "Shared Key", "account_id": 12},
                    "456": {"key_name": "Shared Key", "account_id": 13},
                },
            })

    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_admin_check_shows_two_column_key_menu_without_querying(self, tg, query):
        config = {
            "admins": [123],
            "bindings": {
                "123": "Administrator",
                "456": "User A",
                "789": "User B",
            },
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_message({
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123},
                "text": "/check",
            })
        query.assert_not_called()
        params = tg.call_args.args[1]
        self.assertEqual(params["text"], "请选择要查看的 Key：")
        keyboard = bot.json.loads(params["reply_markup"])["inline_keyboard"]
        self.assertEqual([len(row) for row in keyboard], [2, 1, 1, 1])
        buttons = [button for row in keyboard for button in row]
        self.assertEqual(
            {button["text"] for button in buttons},
            {"Administrator", "User A", "User B", "📊 Key 总览", "🌐 IP 使用记录"},
        )
        self.assertEqual(
            {button["callback_data"] for button in buttons},
            {"usage:123", "usage:456", "usage:789", "overview:0", "ip_menu:0"},
        )

    @mock.patch.object(bot, "query_key_usage", return_value={"error": "not_found"})
    @mock.patch.object(bot, "tg")
    def test_regular_user_check_queries_only_own_binding(self, tg, query):
        config = {
            "admins": [123],
            "bindings": {"123": "Administrator", "456": "User A"},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_message({
                "chat": {"id": 456, "type": "private"},
                "from": {"id": 456},
                "text": "/check",
            })
        query.assert_called_once_with("User A", None)
        self.assertEqual(tg.call_args.args[0], "sendMessage")

    @mock.patch.object(bot, "query_key_usage", return_value={
        "key": {"name": "User A", "status": "active"},
        "upstream_account": {
            "id": 12,
            "reset_5h_at": "2026-09-05T15:32:15Z",
            "reset_7d_at": "2026-09-12T04:45:13Z",
        },
    })
    @mock.patch.object(bot, "tg")
    def test_regular_user_check_hides_upstream_account_information(self, tg, _query):
        config = {
            "admins": [123],
            "bindings": {"456": {"key_name": "User A", "account_id": 12}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_message({
                "chat": {"id": 456, "type": "private"},
                "from": {"id": 456},
                "text": "/check",
            })
        text = tg.call_args.args[1]["text"]
        self.assertNotIn("🌐 上游账号信息", text)
        self.assertNotIn("上游 5 小时重置时间", text)
        self.assertNotIn("上游 7 日重置时间", text)

    @mock.patch.object(bot, "allow_check", return_value=(True, 0))
    @mock.patch.object(bot, "query_key_usage", return_value={
        "key": {"name": "User A", "status": "active"},
        "upstream_account": {
            "id": 12,
            "reset_5h_at": "2026-09-05T15:32:15Z",
            "reset_7d_at": "2026-09-12T04:45:13Z",
        },
    })
    @mock.patch.object(bot, "tg")
    def test_admin_key_view_hides_upstream_account_information(self, tg, _query, _allow):
        config = {
            "admins": [123],
            "bindings": {"456": {"key_name": "User A", "account_id": 12}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-admin-usage",
                "from": {"id": 123},
                "data": "usage:456",
                "message": {"message_id": 8, "chat": {"id": 123, "type": "private"}},
            })
        edits = [
            call.args[1]["text"] for call in tg.call_args_list
            if call.args[0] == "editMessageText"
        ]
        self.assertEqual(len(edits), 1)
        self.assertNotIn("🌐 上游账号信息", edits[0])
        self.assertNotIn("上游 5 小时重置时间", edits[0])
        self.assertNotIn("上游 7 日重置时间", edits[0])

    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_non_admin_cannot_use_admin_callback(self, tg, query):
        config = {
            "admins": [123],
            "bindings": {"123": "Administrator", "456": "User A"},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-1",
                "from": {"id": 456},
                "data": "usage:123",
                "message": {"message_id": 8, "chat": {"id": 456, "type": "private"}},
            })
        query.assert_not_called()
        self.assertEqual(tg.call_args.args[0], "answerCallbackQuery")
        self.assertIn("没有管理员权限", tg.call_args.args[1]["text"])

    @mock.patch.object(bot, "reset_key_rate_limit_usage")
    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_non_admin_cannot_forge_batch_reset_callback(self, tg, query, reset):
        config = {
            "admins": [123],
            "bindings": {"123": "Administrator", "456": "User A"},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-reset-forged",
                "from": {"id": 456},
                "data": "batch_confirm:0",
                "message": {"message_id": 8, "chat": {"id": 456, "type": "private"}},
            })
        query.assert_not_called()
        reset.assert_not_called()
        self.assertIn("没有管理员权限", tg.call_args.args[1]["text"])

    @mock.patch.object(bot, "collect_account_overview")
    @mock.patch.object(bot, "collect_key_overview")
    @mock.patch.object(bot, "tg")
    def test_non_admin_cannot_forge_overview_callback(self, tg, collect_keys, collect_accounts):
        config = {"admins": [123], "bindings": {"456": "Key A"}}
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-overview-forged",
                "from": {"id": 456},
                "data": "overview:0",
                "message": {"message_id": 8, "chat": {"id": 456, "type": "private"}},
            })
        collect_keys.assert_not_called()
        collect_accounts.assert_not_called()
        self.assertIn("没有管理员权限", tg.call_args.args[1]["text"])

    @mock.patch.object(bot, "format_refresh_timestamp", return_value="2026-08-31 11:56:00")
    @mock.patch.object(bot, "allow_check", return_value=(True, 0))
    @mock.patch.object(bot, "collect_account_overview", return_value=[
        {
            "account_id": 12,
            "account_name": "account@example.com",
            "key_names": ["Key A"],
            "used_7d_percent": "50",
            "consumed_amount": "10",
        },
    ])
    @mock.patch.object(bot, "collect_key_overview", return_value=[
        {"key_name": "Key A", "last_used_at": None, "rate_limit_7d": 600, "usage_7d": 300},
    ])
    @mock.patch.object(bot, "tg")
    def test_admin_can_open_refresh_and_return_from_key_overview(
        self, tg, collect_keys, collect_accounts, allow, _refresh
    ):
        config = {"admins": [123], "bindings": {"456": "Key A", "789": "Key B"}}
        callback = {
            "from": {"id": 123},
            "message": {"message_id": 9, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({**callback, "id": "overview-open", "data": "overview:0"})
            bot.handle_callback_query({**callback, "id": "overview-back", "data": "overview_back:0"})
        collect_keys.assert_called_once_with({
            "456": {"key_name": "Key A", "account_id": None},
            "789": {"key_name": "Key B", "account_id": None},
        })
        collect_accounts.assert_called_once_with({"456": {"key_name": "Key A", "account_id": None}})
        allow.assert_called_once_with("123", cooldown=bot.ADMIN_CHECK_COOLDOWN)
        edits = [call.args[1] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertIn("📊 Key 总览", edits[0]["text"])
        self.assertIn("[██████░░░░░░] 50%", edits[0]["text"])
        self.assertIn("🌐 上游账号信息", edits[0]["text"])
        self.assertIn("预估总金额：约 $20", edits[0]["text"])
        self.assertIn("🔄 刷新时间：2026-08-31 11:56:00", edits[0]["text"])
        overview_buttons = [
            button
            for row in bot.json.loads(edits[0]["reply_markup"])["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(
            {button["callback_data"] for button in overview_buttons},
            {"usage:456", "overview:0", "overview_back:0"},
        )
        self.assertEqual(edits[1]["text"], "请选择要查看的 Key：")
        collect_keys.assert_called_once()
        collect_accounts.assert_called_once()

    def test_overview_keyboard_supports_pagination_refresh_and_back(self):
        bindings = {
            str(index): {"key_name": f"Key {index}", "account_id": index}
            for index in range(24)
        }
        keyboard = bot.json.loads(bot.overview_keyboard(bindings, 1, 3))["inline_keyboard"]
        self.assertEqual(keyboard[0], [
            {"text": "🔄 刷新总览", "callback_data": "overview:1"},
        ])
        buttons = [
            button
            for row in keyboard
            for button in row
        ]
        callback_data = {button["callback_data"] for button in buttons}
        self.assertTrue({"overview:0", "overview:1", "overview:2", "overview_back:0"} <= callback_data)
        self.assertEqual(len([value for value in callback_data if value.startswith("usage:")]), 8)
        self.assertFalse(any(value.startswith("ip_detail:") for value in callback_data))
        self.assertIn("2/3", {button["text"] for button in buttons})

    def test_ip_history_formats_unique_addresses_and_pagination(self):
        text, page, total_pages = bot.format_key_ip_history("Key A", {
            "window_start": "2026-09-02T00:00:00+08:00",
            "window_end": "2026-09-04T12:00:00+08:00",
            "total": 11,
            "ips": [{
                "ip_address": "203.0.113.25",
                "first_seen": "2026-09-02T01:13:27Z",
                "last_seen": "2026-09-04T06:32:18Z",
                "requests": 126,
            }],
        })
        self.assertEqual((page, total_pages), (0, 2))
        self.assertIn("🌐 Key A｜近 3 日去重 IP", text)
        self.assertIn("203.0.113.25", text)
        self.assertIn("请求：126 次", text)

    def test_ip_menu_lists_unique_keys_and_returns_to_home(self):
        bindings = {
            "100": {"key_name": "Key A", "account_id": 12},
            "101": {"key_name": "Key B", "account_id": 12},
            "102": {"key_name": "Key A", "account_id": 12},
        }
        keyboard = bot.json.loads(bot.ip_menu_keyboard(bindings))["inline_keyboard"]
        buttons = [button for row in keyboard for button in row]
        self.assertEqual(
            {button["callback_data"] for button in buttons},
            {"ip_detail:100:0:0", "ip_detail:101:0:0", "overview_back:0"},
        )

    @mock.patch.object(bot, "query_key_ip_history")
    @mock.patch.object(bot, "tg")
    def test_non_admin_cannot_forge_ip_history_callback(self, tg, query):
        config = {"admins": [123], "bindings": {"456": "Key A"}}
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-ip-forged",
                "from": {"id": 456},
                "data": "ip_detail:456:0:0",
                "message": {"message_id": 8, "chat": {"id": 456, "type": "private"}},
            })
        query.assert_not_called()
        self.assertIn("没有管理员权限", tg.call_args.args[1]["text"])

    @mock.patch.object(bot, "format_refresh_timestamp", return_value="2026-09-04 14:40:00")
    @mock.patch.object(bot, "allow_check", return_value=(True, 0))
    @mock.patch.object(bot, "query_key_ip_history", return_value={
        "window_start": "2026-09-02T00:00:00+08:00",
        "window_end": "2026-09-04T14:40:00+08:00",
        "total": 1,
        "ips": [{
            "ip_address": "203.0.113.25",
            "first_seen": "2026-09-02T01:00:00Z",
            "last_seen": "2026-09-04T06:00:00Z",
            "requests": 5,
        }],
    })
    @mock.patch.object(bot, "tg")
    def test_admin_can_open_ip_history(self, tg, query, allow, _refresh):
        config = {"admins": [123], "bindings": {"456": "Key A"}}
        callback = {
            "from": {"id": 123},
            "message": {"message_id": 8, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({**callback, "id": "callback-ip-menu", "data": "ip_menu:0"})
            bot.handle_callback_query({
                **callback, "id": "callback-ip", "data": "ip_detail:456:0:0",
            })
        query.assert_called_once_with("Key A", 0)
        allow.assert_called_once_with("123", cooldown=bot.ADMIN_CHECK_COOLDOWN)
        edits = [call.args[1] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertIn("请选择要查看的 Key", edits[0]["text"])
        menu_callbacks = {
            button["callback_data"]
            for row in bot.json.loads(edits[0]["reply_markup"])["inline_keyboard"]
            for button in row
        }
        self.assertEqual(menu_callbacks, {"ip_detail:456:0:0", "overview_back:0"})
        edit = edits[1]
        self.assertIn("203.0.113.25", edit["text"])
        callbacks = {
            button["callback_data"]
            for row in bot.json.loads(edit["reply_markup"])["inline_keyboard"]
            for button in row
        }
        self.assertEqual(callbacks, {"ip_detail:456:0:0", "ip_menu:0"})

    @mock.patch.object(bot, "query_key_usage", return_value={"error": "not_found"})
    @mock.patch.object(bot, "tg")
    def test_admin_callback_queries_selected_binding_and_keeps_menu(self, tg, query):
        config = {
            "admins": [123],
            "bindings": {"123": "Administrator", "456": "User A"},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "callback-2",
                "from": {"id": 123},
                "data": "usage:456",
                "message": {"message_id": 9, "chat": {"id": 123, "type": "private"}},
            })
        query.assert_called_once_with("User A", None)
        self.assertEqual([call.args[0] for call in tg.call_args_list], ["answerCallbackQuery", "editMessageText"])
        edit = tg.call_args_list[1].args[1]
        self.assertEqual(edit["message_id"], 9)
        self.assertIn("未找到绑定的 key：User A", edit["text"])
        self.assertIn("🔄 刷新时间：", edit["text"])
        self.assertIn("inline_keyboard", bot.json.loads(edit["reply_markup"]))

    @mock.patch.object(bot, "format_refresh_timestamp", side_effect=[
        "2026-08-27 10:00:00",
        "2026-08-27 10:00:10",
    ])
    @mock.patch.object(bot, "allow_check", return_value=(True, 0))
    @mock.patch.object(bot, "query_key_usage", return_value={"error": "not_found"})
    @mock.patch.object(bot, "tg")
    def test_admin_can_refresh_the_same_binding(self, tg, query, _allow, _refresh_time):
        config = {
            "admins": [123],
            "bindings": {"123": "Administrator", "456": "User A"},
            "timezone": "Asia/Shanghai",
        }
        callback = {
            "id": "callback-refresh",
            "from": {"id": 123},
            "data": "usage:456",
            "message": {"message_id": 10, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query(callback)
            bot.handle_callback_query(callback)
        self.assertEqual(query.call_count, 2)
        self.assertEqual(
            _allow.call_args_list,
            [
                mock.call("123", cooldown=bot.ADMIN_CHECK_COOLDOWN),
                mock.call("123", cooldown=bot.ADMIN_CHECK_COOLDOWN),
            ],
        )
        edits = [call.args[1]["text"] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertEqual(len(edits), 2)
        self.assertNotEqual(edits[0], edits[1])
        self.assertIn("刷新时间：2026-08-27 10:00:10", edits[1])

    @mock.patch.object(bot, "reset_key_rate_limit_usage")
    @mock.patch.object(bot, "query_key_usage")
    @mock.patch.object(bot, "tg")
    def test_admin_can_toggle_select_all_clear_and_review_batch_reset(self, tg, query, reset):
        config = {"admins": [123], "bindings": {"456": "Key A", "789": "Key B"}}
        callback = {
            "id": "callback-batch",
            "from": {"id": 123},
            "message": {"message_id": 11, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
        ):
            menu_buttons = [
                button
                for row in bot.json.loads(bot.admin_keyboard(bot.config_bindings(config)))["inline_keyboard"]
                for button in row
            ]
            self.assertIn("batch_start:0", {button["callback_data"] for button in menu_buttons})

            for action in ("batch_start:0", "batch_toggle:456", "batch_all:0", "batch_clear:0",
                           "batch_toggle:789", "batch_review:0"):
                bot.handle_callback_query({**callback, "data": action})

        query.assert_not_called()
        reset.assert_not_called()
        edits = [call.args[1] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertIn("已选择：0 / 2", edits[0]["text"])
        self.assertIn("已选择：1 / 2", edits[1]["text"])
        self.assertIn("已选择：2 / 2", edits[2]["text"])
        self.assertIn("已选择：0 / 2", edits[3]["text"])
        self.assertIn("即将重置以下 1 个 Key", edits[-1]["text"])
        self.assertIn("• Key B", edits[-1]["text"])
        confirm_buttons = [
            button
            for row in bot.json.loads(edits[-1]["reply_markup"])["inline_keyboard"]
            for button in row
        ]
        self.assertIn("batch_confirm:0", {button["callback_data"] for button in confirm_buttons})

    @mock.patch.object(bot, "format_refresh_timestamp", return_value="2026-08-30 12:00:00")
    @mock.patch.object(bot, "reset_selected_keys", return_value=[
        {
            "key_name": "Key A",
            "status": "success",
            "detail": "5h 0 / 日 0 / 周 0",
            "backup": {"snapshot": {
                "last_used_at": "2026-09-03T10:56:43Z",
                "rate_limit_7d": 600,
                "usage_7d": 90,
            }},
        },
        {"key_name": "Key B", "status": "failed", "detail": "重置失败"},
    ])
    @mock.patch.object(bot, "tg")
    def test_admin_batch_reset_executes_once_after_final_confirmation(self, tg, reset_selected, _refresh):
        config = {"admins": [123], "bindings": {"456": "Key A", "789": "Key B"}}
        callback = {
            "from": {"id": 123},
            "message": {"message_id": 12, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
        ):
            for index, action in enumerate(("batch_start:0", "batch_all:0", "batch_review:0", "batch_confirm:0")):
                bot.handle_callback_query({**callback, "id": f"callback-{index}", "data": action})
            bot.handle_callback_query({**callback, "id": "callback-duplicate", "data": "batch_confirm:0"})

        reset_selected.assert_called_once_with(
            {
                "456": {"key_name": "Key A", "account_id": None},
                "789": {"key_name": "Key B", "account_id": None},
            },
            {"456", "789"},
        )
        edits = [call.args[1] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertIn("正在重置并复查 2 个 Key", edits[-2]["text"])
        self.assertIn("批量重置完成", edits[-1]["text"])
        self.assertIn("成功：1", edits[-1]["text"])
        self.assertIn("失败：1", edits[-1]["text"])
        backup_notices = [
            call.args[1]["text"] for call in tg.call_args_list
            if call.args[0] == "sendMessage" and "🔑 Key A" in call.args[1]["text"]
        ]
        self.assertEqual(len(backup_notices), 1)
        self.assertIn("最后使用：2026-09-03 18:56:43", backup_notices[0])
        self.assertIn("每周额度：已用 90 / 限额 600 / 剩余 510", backup_notices[0])
        announcements = [
            call.args[1] for call in tg.call_args_list
            if call.args[0] == "sendMessage" and call.args[1]["text"].startswith("公告：")
        ]
        self.assertEqual(announcements, [])
        self.assertTrue(backup_notices[0].startswith("通知：手动重置前使用情况"))
        self.assertIn("batch_start:0", {
            button["callback_data"]
            for row in bot.json.loads(edits[-1]["reply_markup"])["inline_keyboard"]
            for button in row
        })
        duplicate_answer = tg.call_args_list[-1].args[1]
        self.assertIn("选择已过期", duplicate_answer["text"])

    @mock.patch.object(bot, "rollback_key_rate_limits", return_value={
        "key": {"usage_5h": "1.1", "usage_1d": "2.2", "usage_7d": "3.3"},
    })
    @mock.patch.object(bot, "find_rate_limit_backup", return_value=(41, {
        "backup_id": 9,
        "reset_source": "manual",
        "created_at": "2026-09-03T10:00:00Z",
        "snapshot": {"usage_5h": 1, "usage_1d": 2, "usage_7d": 3},
    }))
    @mock.patch.object(bot, "query_rate_limit_backups", return_value={
        "key_id": 41,
        "backups": [{
            "backup_id": 9,
            "reset_source": "manual",
            "created_at": "2026-09-03T10:00:00Z",
            "snapshot": {"usage_5h": 1, "usage_1d": 2, "usage_7d": 3},
        }],
    })
    @mock.patch.object(bot, "tg")
    def test_admin_can_select_confirm_and_execute_rollback(
        self, tg, query_backups, find_backup, rollback,
    ):
        config = {
            "admins": [123],
            "bindings": {"456": {"key_name": "Key A", "account_id": 12}},
        }
        callback = {
            "from": {"id": 123},
            "message": {"message_id": 12, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
        ):
            for index, action in enumerate((
                "rollback_start:0",
                "rollback_key:456",
                "rollback_prompt:456:9",
                "rollback_confirm:456:9",
            )):
                bot.handle_callback_query({**callback, "id": f"rollback-{index}", "data": action})

        query_backups.assert_called_once_with("Key A")
        find_backup.assert_called_once_with("Key A", 9)
        rollback.assert_called_once_with("Key A", 12, 9)
        edits = [call.args[1]["text"] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertTrue(any("最近的回滚备份" in text for text in edits))
        self.assertTrue(any("确认完整回滚" in text for text in edits))
        self.assertIn("Key 使用量已完整回滚", edits[-1])

    @mock.patch.object(bot, "rollback_all_key_rate_limits")
    @mock.patch.object(bot, "find_backup_batch")
    @mock.patch.object(bot, "query_rate_limit_backup_batches")
    @mock.patch.object(bot, "tg")
    def test_admin_can_choose_and_execute_all_key_rollback(
        self, tg, query_batches, find_batch, rollback_all,
    ):
        batch = {
            "batch_id": "0123456789abcdef",
            "created_at": "2026-09-04T02:31:26Z",
            "reset_source": "manual",
            "key_count": 2,
            "backups": [
                {"backup_id": 9, "key_name": "Key A", "snapshot": {}},
                {"backup_id": 10, "key_name": "Key B", "snapshot": {}},
            ],
        }
        query_batches.return_value = {"batches": [batch]}
        find_batch.return_value = batch
        rollback_all.return_value = (batch, [
            {"key_name": "Key A", "status": "success"},
            {"key_name": "Key B", "status": "success"},
        ])
        config = {"admins": [123], "bindings": {"456": "Key A", "789": "Key B"}}
        callback = {
            "from": {"id": 123},
            "message": {"message_id": 12, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=config), mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
        ):
            for index, action in enumerate((
                "rollback_start:0",
                "rollback_all:0",
                "rollback_all_prompt:0123456789abcdef",
                "rollback_all_confirm:0123456789abcdef",
            )):
                bot.handle_callback_query({**callback, "id": f"rollback-all-{index}", "data": action})
        rollback_all.assert_called_once()
        edits = [call.args[1]["text"] for call in tg.call_args_list if call.args[0] == "editMessageText"]
        self.assertIn("请选择回滚方式", edits[0])
        self.assertIn("选择备份批次", edits[1])
        self.assertIn("确认回滚本批次的 Key", edits[2])
        self.assertIn("批次回滚完成", edits[-1])

    @mock.patch.object(bot, "_rollback_key_rate_limits_unlocked")
    @mock.patch.object(bot, "find_rate_limit_backup", side_effect=[
        (41, {"backup_id": 9, "key_name": "Key A"}),
        (42, {"backup_id": 10, "key_name": "Key B"}),
    ])
    @mock.patch.object(bot, "find_backup_batch")
    def test_batch_rollback_preflights_and_restores_only_backed_up_keys(
        self, find_batch, find_backup, rollback_one,
    ):
        batch = {
            "batch_id": "0123456789abcdef",
            "created_at": "2026-09-04T02:31:26Z",
            "backups": [
                {"backup_id": 9, "key_name": "Key A"},
                {"backup_id": 10, "key_name": "Key B"},
            ],
        }
        find_batch.return_value = batch
        bindings = {
            "456": {"key_name": "Key A", "account_id": 1},
            "789": {"key_name": "Key B", "account_id": 2},
            "999": {"key_name": "Key C", "account_id": 3},
        }
        returned_batch, results = bot.rollback_all_key_rate_limits(
            bindings, "0123456789abcdef"
        )
        self.assertIs(returned_batch, batch)
        self.assertEqual(results, [
            {"key_name": "Key A", "status": "success"},
            {"key_name": "Key B", "status": "success"},
        ])
        self.assertEqual(rollback_one.call_count, 2)
        self.assertEqual(find_backup.call_count, 2)

    @mock.patch.object(bot, "_rollback_key_rate_limits_unlocked")
    @mock.patch.object(bot, "find_rate_limit_backup", side_effect=[
        (41, {"backup_id": 9, "key_name": "Key A"}),
        RuntimeError("backup missing"),
    ])
    @mock.patch.object(bot, "find_backup_batch", return_value={
        "backups": [
            {"backup_id": 9, "key_name": "Key A"},
            {"backup_id": 10, "key_name": "Key B"},
        ],
    })
    def test_all_key_rollback_changes_nothing_when_preflight_fails(
        self, _find_batch, _find_backup, rollback_one,
    ):
        bindings = {
            "456": {"key_name": "Key A", "account_id": 1},
            "789": {"key_name": "Key B", "account_id": 2},
        }
        with self.assertRaises(RuntimeError):
            bot.rollback_all_key_rate_limits(bindings, "0123456789abcdef")
        rollback_one.assert_not_called()

    @mock.patch.object(bot, "query_rate_limit_backups")
    @mock.patch.object(bot, "tg")
    def test_non_admin_cannot_forge_rollback_callback(self, tg, query_backups):
        config = {
            "admins": [123],
            "bindings": {"456": {"key_name": "Key A", "account_id": 12}},
        }
        with mock.patch.object(bot, "load_config", return_value=config):
            bot.handle_callback_query({
                "id": "forged-rollback",
                "from": {"id": 456},
                "data": "rollback_key:456",
                "message": {"message_id": 12, "chat": {"id": 456, "type": "private"}},
            })
        query_backups.assert_not_called()
        self.assertIn("没有管理员权限", tg.call_args.args[1]["text"])


class DataSafetyTests(unittest.TestCase):
    def test_reset_api_uses_admin_header_and_refuses_redirects(self):
        response = mock.MagicMock()
        response.read.return_value = b'{"success":true}'
        context = mock.MagicMock()
        context.__enter__.return_value = response
        opener = mock.MagicMock()
        opener.open.return_value = context
        with mock.patch.multiple(
            bot,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
            SUB2API_ADMIN_TIMEOUT=7,
        ), mock.patch.object(bot.urllib.request, "build_opener", return_value=opener) as build_opener:
            result = bot.reset_key_rate_limit_usage(42)
        self.assertEqual(result, {"success": True})
        self.assertIsInstance(build_opener.call_args.args[0], bot.NoRedirectHandler)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://sub2api:8080/api/v1/admin/api-keys/42")
        self.assertEqual(request.method, "PUT")
        self.assertEqual(request.get_header("X-api-key"), "admin-secret")
        self.assertEqual(bot.json.loads(request.data), {"reset_rate_limit_usage": True})
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 7)

    def test_reset_api_rejects_invalid_key_id_before_network(self):
        with mock.patch.object(bot.urllib.request, "build_opener") as build_opener:
            for value in (True, 0, -1, "42"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    bot.reset_key_rate_limit_usage(value)
            build_opener.assert_not_called()

    def test_invalid_key_name_is_rejected_before_subprocess(self):
        with mock.patch.object(bot, "run_psql_json") as run:
            with self.assertRaises(ValueError):
                bot.query_key_usage("bad'; DROP TABLE api_keys; --")
            run.assert_not_called()

    def test_valid_key_uses_psql_variable(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_key_usage("example-key")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.usage(:'key_name')::text;",
            {"key_name": "example-key"},
        )

    def test_ip_history_uses_fixed_read_only_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_key_ip_history("example-key", page=2)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.key_ip_history("
            ":'key_name', :'offset'::integer, :'limit'::integer)::text;",
            {"key_name": "example-key", "offset": "20", "limit": "10"},
        )

    def test_key_overview_uses_admin_only_fixed_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_key_overview("example-key")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.key_overview(:'key_name')::text;",
            {"key_name": "example-key"},
        )

    def test_backup_uses_fixed_write_function(self):
        with mock.patch.object(bot, "run_psql_write_json", return_value={}) as run:
            bot.create_rate_limit_backup("example-key", 12, "manual", "0123456789abcdef")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.backup_rate_limits("
            ":'key_name', NULLIF(:'account_id', '')::bigint, "
            ":'reset_source', :'batch_id')::text;",
            {
                "key_name": "example-key",
                "account_id": "12",
                "reset_source": "manual",
                "batch_id": "0123456789abcdef",
            },
        )

    def test_window_alignment_uses_fixed_write_function(self):
        reset_at = bot.datetime.fromisoformat("2026-09-06T04:00:00+00:00")
        with mock.patch.object(bot, "run_psql_write_json", return_value={}) as run:
            bot.set_rate_limit_window_starts(41, reset_at)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.set_rate_limit_window_starts("
            ":'key_id'::bigint, :'reset_at'::timestamptz)::text;",
            {"key_id": "41", "reset_at": "2026-09-06T04:00:00+00:00"},
        )

    def test_natural_weekly_reset_uses_fixed_write_function(self):
        with mock.patch.object(bot, "run_psql_write_json", return_value={}) as run:
            bot.reset_expired_weekly_window("example-key", 12, "abcdef12")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.reset_expired_weekly_window("
            ":'key_name', NULLIF(:'account_id', '')::bigint, :'batch_id')::text;",
            {"key_name": "example-key", "account_id": "12", "batch_id": "abcdef12"},
        )

    def test_backup_batch_list_uses_fixed_read_only_function(self):
        bindings = {
            "123": {"key_name": "Key A", "account_id": 1},
            "456": {"key_name": "Key B", "account_id": 2},
        }
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_rate_limit_backup_batches(bindings)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.rate_limit_backup_batches("
            ":'key_names'::jsonb)::text;",
            {"key_names": '["Key A", "Key B"]'},
        )

    def test_restore_uses_fixed_write_function(self):
        with mock.patch.object(bot, "run_psql_write_json", return_value={}) as run:
            bot.restore_rate_limit_backup(9, "example-key")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.restore_rate_limit_backup("
            ":'backup_id'::bigint, :'key_name')::text;",
            {"backup_id": "9", "key_name": "example-key"},
        )

    def test_backup_list_uses_fixed_read_only_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_rate_limit_backups("example-key")
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.rate_limit_backups(:'key_name')::text;",
            {"key_name": "example-key"},
        )

    def test_account_binding_uses_fixed_account_snapshot_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_key_usage("example-key", 12)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.usage_with_account(:'key_name', :'account_id'::bigint)::text;",
            {"key_name": "example-key", "account_id": "12"},
        )

    def test_account_estimate_uses_fixed_read_only_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_account_estimate(12)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.account_estimate(:'account_id'::bigint)::text;",
            {"account_id": "12"},
        )

    def test_active_accounts_uses_fixed_read_only_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_active_accounts()
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.active_accounts()::text;"
        )

    def test_account_weekly_reset_uses_fixed_read_only_function(self):
        with mock.patch.object(bot, "run_psql_json", return_value={}) as run:
            bot.query_account_weekly_reset(12)
        run.assert_called_once_with(
            "SELECT sub2api_tg_bot_api.account_weekly_reset(:'account_id'::bigint)::text;",
            {"account_id": "12"},
        )

    def test_invalid_account_id_is_rejected_before_subprocess(self):
        for value in (True, 0, -1, "12"):
            with self.subTest(value=value), mock.patch.object(bot, "run_psql_json") as run:
                with self.assertRaises(ValueError):
                    bot.query_key_usage("example-key", value)
                run.assert_not_called()

    def test_invalid_account_estimate_id_is_rejected_before_subprocess(self):
        for value in (True, 0, -1, "12"):
            with self.subTest(value=value), mock.patch.object(bot, "run_psql_json") as run:
                with self.assertRaises(ValueError):
                    bot.query_account_estimate(value)
                run.assert_not_called()

    def test_psql_subprocess_gets_only_database_environment(self):
        with mock.patch.multiple(
            bot,
            PSQL_BIN="/usr/bin/psql",
            PGHOST="127.0.0.1",
            PGPORT="5432",
            PGDATABASE="sub2api",
            PGUSER="sub2api_tg_bot",
            PGPASSWORD="database-secret",
            PGSSLMODE="prefer",
            TOKEN="telegram-secret",
            SUB2API_ADMIN_API_KEY="sub2api-admin-secret",
        ), mock.patch.object(bot.subprocess, "check_output", return_value='{"ok": true}\n') as check:
            result = bot.run_psql_json("SELECT :'key_name';", {"key_name": "example-key"})
        self.assertEqual(result, {"ok": True})
        command = check.call_args.args[0]
        stdin_sql = check.call_args.kwargs["input"]
        environment = check.call_args.kwargs["env"]
        self.assertNotIn("docker", command)
        self.assertIn("--set=key_name=example-key", command)
        self.assertIn("--file", command)
        self.assertIn("-", command)
        self.assertNotIn("--command", command)
        self.assertEqual(stdin_sql, "SELECT :'key_name';")
        self.assertEqual(environment["PGUSER"], "sub2api_tg_bot")
        self.assertIn("default_transaction_read_only=on", environment["PGOPTIONS"])
        self.assertNotIn("TELEGRAM_BOT_TOKEN", environment)
        self.assertNotIn("SUB2API_ADMIN_API_KEY", environment)

    def test_write_function_connection_explicitly_enables_writes_without_table_credentials(self):
        with mock.patch.multiple(
            bot,
            PSQL_BIN="/usr/bin/psql",
            PGHOST="127.0.0.1",
            PGPORT="5432",
            PGDATABASE="sub2api",
            PGUSER="sub2api_tg_bot",
            PGPASSWORD="database-secret",
            PGSSLMODE="prefer",
        ), mock.patch.object(bot.subprocess, "check_output", return_value='{"ok": true}\n') as check:
            result = bot.run_psql_write_json("SELECT fixed_function();")
        self.assertEqual(result, {"ok": True})
        self.assertIn("--quiet", check.call_args.args[0])
        self.assertEqual(
            check.call_args.kwargs["input"],
            "SET default_transaction_read_only=off;\nSELECT fixed_function();",
        )
        self.assertNotIn("default_transaction_read_only=on", check.call_args.kwargs["env"]["PGOPTIONS"])

    def test_database_setup_exposes_only_fixed_function(self):
        with open("deploy/create_readonly_role.sql", "r", encoding="utf-8") as file:
            sql = file.read()
        self.assertIn("SECURITY DEFINER", sql)
        self.assertIn("SET search_path = pg_catalog", sql)
        self.assertIn("REVOKE ALL PRIVILEGES ON TABLE public.api_keys, public.usage_logs, public.accounts", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.usage(text)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.key_overview(text)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.key_ip_history(text, integer, integer)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.usage_with_account(text, bigint)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.account_estimate(bigint)", sql)
        self.assertIn("CREATE OR REPLACE FUNCTION sub2api_tg_bot_api.active_accounts()", sql)
        self.assertIn("account.status = 'active'", sql)
        self.assertIn("account.expires_at IS NULL OR account.expires_at > now()", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.active_accounts()", sql)
        self.assertIn("CREATE OR REPLACE FUNCTION sub2api_tg_bot_api.account_weekly_reset", sql)
        self.assertIn("'reset_7d_after_seconds', account.extra->>'codex_7d_reset_after_seconds'", sql)
        self.assertIn("'used_7d_percent', account.extra->>'codex_7d_used_percent'", sql)
        self.assertIn("'window_7d_minutes', account.extra->>'codex_7d_window_minutes'", sql)
        self.assertIn(
            "GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.account_weekly_reset(bigint)",
            sql,
        )
        self.assertIn("CREATE TABLE IF NOT EXISTS sub2api_tg_bot_api.rate_limit_backups", sql)
        self.assertIn("LIMIT 3", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.backup_rate_limits(text, bigint, text, text)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.set_rate_limit_window_starts(bigint, timestamptz)", sql)
        self.assertIn("window_7d_start = CASE WHEN rate_limit_7d > 0 THEN p_reset_at ELSE NULL END", sql)
        self.assertIn(
            "GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.reset_expired_weekly_window(text, bigint, text)",
            sql,
        )
        self.assertIn("v_key.window_7d_start + interval '7 days' > v_reset_at", sql)
        self.assertIn("SET usage_7d = 0", sql)
        self.assertIn("window_7d_start = v_reset_at", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.rate_limit_backup_batches(jsonb)", sql)
        self.assertNotIn(
            "HAVING count(DISTINCT backup.api_key_id) = (SELECT total FROM requested_count)",
            sql,
        )
        natural = sql.split("CREATE OR REPLACE FUNCTION sub2api_tg_bot_api.reset_expired_weekly_window(")[1]
        backup = natural.index("sub2api_tg_bot_api.backup_rate_limits(")
        self.assertLess(natural.index("'reset', false"), backup)
        self.assertLess(backup, natural.index("UPDATE public.api_keys"))
        self.assertIn("p_key_name, p_account_id, 'natural', p_batch_id", natural)
        self.assertIn("HAVING count(DISTINCT backup.reset_source) = 1", sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS batch_id text", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.rate_limit_backups(text)", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION sub2api_tg_bot_api.restore_rate_limit_backup(bigint, text)", sql)
        self.assertIn("SET usage_5h = (v_backup.snapshot->>'usage_5h')::numeric", sql)
        self.assertIn("window_7d_start = (v_backup.snapshot->>'window_7d_start')::timestamptz", sql)
        self.assertIn("'last_used_at', (SELECT max(created_at) FROM public.usage_logs WHERE api_key_id = v_key.id)", sql)
        self.assertIn("'rate_limit_7d', v_key.rate_limit_7d", sql)
        self.assertIn("FROM public.accounts", sql)
        self.assertIn("extra->>'codex_usage_updated_at'", sql)
        self.assertIn("extra->>'codex_5h_reset_at'", sql)
        self.assertIn("extra->>'codex_7d_reset_at'", sql)
        self.assertIn("extra->>'codex_7d_used_percent'", sql)
        self.assertIn("usage_row.account_id", sql)
        self.assertIn("to_jsonb(usage_row)->>'account_stats_cost'", sql)
        self.assertIn("'consumed_amount'", sql)
        self.assertIn("'models_today'", sql)
        self.assertIn("'ip_counts'", sql)
        self.assertIn("api_key_row.status, api_key_row.expires_at", sql)
        self.assertIn("count(DISTINCT ip_address)", sql)
        self.assertIn("(SELECT max(usage_row.created_at)", sql)
        self.assertIn("WHERE usage_row.api_key_id = api_key_row.id) AS last_used_at", sql)
        self.assertIn("'models_7d'", sql)
        self.assertIn("interval '6 days'", sql)
        self.assertIn("AS window_start", sql)
        self.assertIn("AS window_end", sql)
        self.assertIn("sum(cache_creation_tokens)", sql)
        self.assertIn("sum(cache_read_tokens)", sql)
        self.assertIn("match_count AS", sql)
        self.assertIn("'duplicate_key_name'", sql)
        self.assertNotIn("ORDER BY id ASC", sql)
        self.assertNotIn("GRANT SELECT", sql)

    def test_duplicate_key_name_returns_a_safe_error(self):
        output = bot.format_usage("same-name", {"error": "duplicate_key_name"})
        self.assertIn("检测到多个同名 Key：same-name", output)
        self.assertIn("名称修改为唯一名称", output)

    def test_usage_output_has_progress_time_and_model_cache_details(self):
        data = {
            "key": {
                "name": "example-key",
                "status": "active",
                "quota": 100,
                "quota_used": 25,
                "rate_limit_5h": 100,
                "usage_5h": 25,
                "window_5h_end": "2026-08-24T11:00:00Z",
                "rate_limit_7d": 600,
                "usage_7d": 25,
                "window_7d_start": "2026-08-24T00:00:00+00:00",
                "window_7d_end": "2026-08-30T00:00:00+00:00",
                "last_used_at": "2026-08-21T15:31:41.722896+08:00",
                "expires_at": "2026-08-31T08:30:00Z",
            },
            "today": {
                "requests": 1,
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_creation_tokens": 3,
                "cache_read_tokens": 4,
                "actual_cost": "0.01",
            },
            "seven_days": {
                "requests": 2,
                "input_tokens": 20,
                "output_tokens": 4,
                "cache_creation_tokens": 6,
                "cache_read_tokens": 8,
                "actual_cost": "0.02",
                "window_start": "2026-08-19T16:00:00+00:00",
                "window_end": "2026-08-25T16:00:00+00:00",
            },
            "models_today": [{
                "model": "gpt-today",
                "requests": 1,
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_creation_tokens": 3,
                "cache_read_tokens": 4,
                "actual_cost": "0.01",
            }],
            "models_7d": [{
                "model": "gpt-all",
                "requests": 2,
                "input_tokens": 20,
                "output_tokens": 4,
                "cache_creation_tokens": 6,
                "cache_read_tokens": 8,
                "actual_cost": "0.02",
            }],
            "ip_counts": {"today": 3, "yesterday": 2},
            "upstream_account": {
                "id": 12,
                "platform": "openai",
                "type": "codex",
                "snapshot_updated_at": "2026-08-24T06:59:30Z",
                "reset_5h_at": "2026-08-24T12:30:00Z",
                "reset_7d_at": "2026-08-31T00:00:00Z",
            },
        }
        output = bot.format_usage(
            "example-key",
            data,
            now=bot.datetime.fromisoformat("2026-08-24T07:00:00+00:00"),
        )
        self.assertIn("• 5 小时：已用 25 / 限额 100 / 剩余 75", output)
        self.assertIn("重置时间：2026-08-24 19:00:00｜剩余：4h", output)
        self.assertIn("重置时间：2026-08-30 08:00:00｜剩余：5d 17h", output)
        self.assertNotIn("🌐 上游账号信息", output)
        self.assertNotIn("上游 5 小时重置时间", output)
        self.assertNotIn("上游 7 日重置时间", output)
        self.assertNotIn("快照更新：", output)
        self.assertNotIn("重置周期：", output)
        self.assertIn("  [███░░░░░░░░░] 25%", output)
        self.assertEqual(output.count("["), 2)
        self.assertNotIn("💰 额度", output)
        self.assertNotIn("总额", output)
        self.assertIn("📅 到期时间：2026-08-31 16:30:00｜剩余：7d 1h", output)
        self.assertIn("状态：正常", output)
        self.assertIn("2026-08-21 15:31:41", output)
        self.assertIn("今日模型 Top 5", output)
        self.assertIn("7天模型 Top 5", output)
        self.assertIn("gpt-today", output)
        self.assertIn("gpt-all", output)
        self.assertIn("📊 7天用量", output)
        self.assertIn("统计范围：2026-08-20 ～ 2026-08-26", output)
        self.assertIn("━━━━━━━━━━━━━━━━", output)
        self.assertIn("Tokens：输入 0.02k / 输出 0.004k", output)
        self.assertIn("缓存占比：读取 23.53%｜写入 17.65%", output)
        self.assertNotIn("去重 IP", output)
        self.assertLess(len(output), 4096)

    def test_key_expiry_supports_permanent_expired_and_invalid_values(self):
        now = bot.datetime.fromisoformat("2026-08-31T04:00:00+00:00")
        permanent = bot.format_usage("permanent", {
            "key": {"name": "permanent", "status": "active", "expires_at": None},
        }, now=now)
        expired = bot.format_usage("expired", {
            "key": {"name": "expired", "status": "expired", "expires_at": "2026-08-30T04:00:00Z"},
        }, now=now)
        invalid = bot.format_usage("invalid", {
            "key": {"name": "invalid", "status": "active", "expires_at": "not-a-timestamp"},
        }, now=now)
        self.assertIn("📅 到期时间：永不过期", permanent)
        self.assertIn("📅 到期时间：2026-08-30 12:00:00｜已过期", expired)
        self.assertIn("状态：已过期", expired)
        self.assertIn("📅 到期时间：数据不可用", invalid)

    def test_missing_configured_account_is_hidden_from_key_view(self):
        data = {
            "key": {"name": "example-key", "status": "active"},
            "upstream_account": {"error": "not_found", "id": 99},
        }
        output = bot.format_usage("example-key", data)
        self.assertNotIn("上游账号", output)
        self.assertNotIn("未找到配置的上游账号 ID：99", output)
        self.assertNotIn("重置时间：", output)

    def test_key_view_does_not_show_upstream_reset(self):
        data = {
            "key": {
                "name": "example-key",
                "status": "active",
                "rate_limit_5h": 0,
                "rate_limit_7d": 600,
            },
            "upstream_account": {
                "id": 2,
                "reset_5h_at": "2026-08-24T12:30:00Z",
                "reset_7d_at": "2026-08-31T00:00:00Z",
            },
        }
        output = bot.format_usage(
            "example-key",
            data,
            now=bot.datetime.fromisoformat("2026-08-24T07:00:00+00:00"),
        )
        self.assertIn("• 5 小时：不限", output)
        self.assertNotIn("🌐 上游账号信息", output)
        self.assertNotIn("上游 5 小时重置时间", output)
        self.assertNotIn("上游 7 日重置时间", output)

    def test_upstream_reset_supports_unix_seconds_and_expired_snapshots(self):
        reset_at = bot.datetime.fromisoformat("2026-08-24T07:00:00+00:00").timestamp()
        now = bot.datetime.fromisoformat("2026-08-24T07:00:01+00:00")
        self.assertEqual(bot.reset_remaining_text(int(reset_at), now), "等待快照更新")
        lines = []
        bot.append_reset_time(lines, int(reset_at), now)
        self.assertEqual(lines, ["  重置时间：2026-08-24 15:00:00｜剩余：等待快照更新"])

    def test_numbers_use_at_most_two_decimal_places(self):
        self.assertEqual(bot.money("0.000468"), "0")
        self.assertEqual(bot.money("0.05398224"), "0.05")
        self.assertEqual(bot.money("0.125653"), "0.13")
        self.assertEqual(bot.money("12.50"), "12.5")
        self.assertEqual(bot.money("100.00"), "100")

    def test_cache_percentages_hide_raw_token_counts(self):
        values = {
            "input_tokens": 248597,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 304128,
        }
        self.assertEqual(bot.cache_percentage_text(values), "读取 55.02%｜写入 0%")
        self.assertEqual(bot.cache_percentage_text({}), "暂无数据")

    def test_token_counts_use_compact_units(self):
        self.assertEqual(bot.format_tokens(4), "0.004k")
        self.assertEqual(bot.format_tokens(531), "0.53k")
        self.assertEqual(bot.format_tokens(618561), "618.6k")
        self.assertEqual(bot.format_tokens(1250000), "1.25M")
        self.assertEqual(bot.format_tokens(1200000000), "1.2B")

    def test_alert_state_is_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "alert_state.json")
            with mock.patch.object(bot, "ALERT_STATE_PATH", path):
                bot.save_alert_state({"example": {"alerted_at": 1}})
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)


class NaturalKeyResetTests(unittest.TestCase):
    def test_natural_backup_single_and_batch_rollback(self):
        backup = {"backup_id": 1, "reset_source": "natural", "key_name": "Key A"}
        batch = {"batch_id": "abcd1234", "reset_source": "natural", "backups": [backup]}
        self.assertIn("自然", bot.rollback_backup_keyboard("100", [backup]))
        self.assertIn("自然", bot.rollback_batch_keyboard([batch]))
        for text in (bot.format_rollback_backup("Key A", backup), bot.format_all_rollback_confirmation(batch)):
            self.assertIn("自然重置", text)
            self.assertIn("再次自然重置", text)

    def config(self):
        return {
            "admins": [123],
            "bindings": {
                "100": {"key_name": "Key A", "account_id": 12},
                "101": {"key_name": "Key B", "account_id": 13},
                "102": {"key_name": "Key A", "account_id": 12},
            },
        }

    @mock.patch.object(bot, "tg")
    def test_expired_weekly_window_resets_each_key_once_and_notifies_only_admin(self, tg):
        def reset(key_name, account_id, batch_id):
            return {
                "key_id": 41,
                "key_name": key_name,
                "reset": key_name == "Key A",
                "backup": {"snapshot": {"usage_7d": 50}},
            }

        with mock.patch.object(bot, "load_config", return_value=self.config()), \
                mock.patch.object(bot, "reset_expired_weekly_window", side_effect=reset) as run:
            results = bot.check_expired_key_weekly_windows()

        self.assertEqual([call.args[:2] for call in run.call_args_list], [("Key A", 12), ("Key B", 13)])
        self.assertEqual(run.call_args_list[0].args[2], run.call_args_list[1].args[2])
        self.assertEqual([result["key_name"] for result in results], ["Key A"])
        messages = [call.args[1] for call in tg.call_args_list]
        self.assertEqual([message["chat_id"] for message in messages], ["123"])
        self.assertIn("通知：自然重置前使用情况", messages[0]["text"])
        self.assertIn("🔑 Key A", messages[0]["text"])

    @mock.patch.object(bot, "tg")
    def test_failed_weekly_window_reset_does_not_notify_and_other_keys_continue(self, tg):
        def reset(key_name, account_id, batch_id):
            if key_name == "Key A":
                raise RuntimeError("database unavailable")
            return {"key_id": 42, "key_name": key_name, "reset": True, "backup": {"snapshot": {}}}

        with mock.patch.object(bot, "load_config", return_value=self.config()), \
                mock.patch.object(bot, "reset_expired_weekly_window", side_effect=reset):
            results = bot.check_expired_key_weekly_windows()

        self.assertEqual([result["key_name"] for result in results], ["Key B"])
        self.assertEqual([call.args[1]["chat_id"] for call in tg.call_args_list], ["123"])

    def test_automatic_loop_checks_key_windows_without_reset_api_dependency(self):
        with mock.patch.object(bot, "check_expired_key_weekly_windows") as natural, \
                mock.patch.object(bot, "check_account_weekly_resets") as upstream, \
                mock.patch.object(bot.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                bot.auto_reset_loop()
        natural.assert_called_once_with()
        upstream.assert_called_once_with()


class SuddenUpstreamResetTests(unittest.TestCase):
    def config(self):
        return {
            "admins": [123],
            "bindings": {
                "100": {"key_name": "Key A", "account_id": 12},
                "101": {"key_name": "Key B", "account_id": 12},
                "102": {"key_name": "Key A", "account_id": 12},
                "103": {"key_name": "Key C", "account_id": 13},
            },
        }

    def runtime(self, state_path):
        return mock.patch.multiple(
            bot,
            AUTO_RESET_STATE_PATH=state_path,
            SUB2API_BASE_URL="http://sub2api:8080",
            SUB2API_ADMIN_API_KEY="admin-secret",
        )

    def test_first_snapshot_only_establishes_account_baselines(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path), \
                    mock.patch.object(bot, "load_config", return_value=self.config()), \
                    mock.patch.object(bot, "query_account_weekly_reset", side_effect=lambda account_id: {
                        "id": account_id,
                        "reset_7d_at": f"2026-09-{account_id:02d}T04:45:13Z",
                    }), \
                    mock.patch.object(bot, "reset_selected_keys") as reset, \
                    mock.patch.object(bot, "tg") as tg:
                bot.check_account_weekly_resets(
                    now=bot.datetime.fromisoformat("2026-09-08T20:18:30+00:00")
                )
                state = bot.load_auto_reset_state()
            reset.assert_not_called()
            tg.assert_not_called()
            self.assertEqual(set(state["accounts"]), {"12", "13"})
            self.assertNotIn("approval", state)
            self.assertEqual(stat.S_IMODE(os.stat(state_path).st_mode), 0o600)

    def test_natural_reset_updates_baseline_without_notification_or_key_reset(self):
        previous = "2026-09-12T04:45:13Z"
        current = "2026-09-19T04:45:13Z"
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            config = self.config()
            config["bindings"] = {"100": config["bindings"]["100"]}
            with self.runtime(state_path):
                bot.save_auto_reset_state({
                    "accounts": {"12": {
                        "observed_reset_at": previous,
                        "snapshot_reset_at": previous,
                        "snapshot_updated_at": "2026-09-12T04:40:00Z",
                        "reset_7d_after_seconds": 313.0,
                        "used_7d_percent": 42.0,
                        "window_7d_minutes": 10080.0,
                    }},
                })
                with mock.patch.object(bot, "load_config", return_value=config), \
                        mock.patch.object(bot, "query_account_weekly_reset", return_value={
                            "id": 12,
                            "reset_7d_at": current,
                            "snapshot_updated_at": previous,
                            "reset_7d_after_seconds": "604800",
                            "used_7d_percent": "0",
                            "window_7d_minutes": "10080",
                        }), \
                        mock.patch.object(bot, "reset_selected_keys") as reset, \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(
                        now=bot.datetime.fromisoformat("2026-09-12T04:45:13+00:00")
                    )
                state = bot.load_auto_reset_state()
            reset.assert_not_called()
            tg.assert_not_called()
            self.assertEqual(state["accounts"]["12"]["observed_reset_at"], current)
            self.assertTrue(state["accounts"]["12"]["awaiting_anchor"])
            self.assertNotIn("approval", state)

    def test_rolling_unanchored_reset_time_does_not_prompt(self):
        now = bot.datetime.fromisoformat("2026-09-08T02:01:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            config = self.config()
            config["bindings"] = {"100": config["bindings"]["100"]}
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {"12": {
                    "observed_reset_at": "2026-09-15T00:00:00Z",
                    "snapshot_reset_at": "2026-09-15T00:00:00Z",
                    "snapshot_updated_at": "2026-09-08T00:00:00Z",
                    "reset_7d_after_seconds": 604800.0,
                    "used_7d_percent": 0.0,
                    "window_7d_minutes": 10080.0,
                }}})
                with mock.patch.object(bot, "load_config", return_value=config), \
                        mock.patch.object(bot, "query_account_weekly_reset", return_value={
                            "id": 12,
                            "reset_7d_at": "2026-09-15T02:00:00Z",
                            "snapshot_updated_at": "2026-09-08T02:00:00Z",
                            "reset_7d_after_seconds": "604800",
                            "used_7d_percent": "0",
                            "window_7d_minutes": "10080",
                        }), \
                        mock.patch.object(bot, "reset_selected_keys") as reset, \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=now)
                state = bot.load_auto_reset_state()
            reset.assert_not_called()
            tg.assert_not_called()
            self.assertTrue(state["accounts"]["12"]["awaiting_anchor"])
            self.assertNotIn("approval", state)

    def test_stable_endpoint_ends_anchor_wait_without_prompt(self):
        now = bot.datetime.fromisoformat("2026-09-08T02:11:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            config = self.config()
            config["bindings"] = {"100": config["bindings"]["100"]}
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {"12": {
                    "observed_reset_at": "2026-09-15T02:00:00Z",
                    "snapshot_reset_at": "2026-09-15T02:00:00Z",
                    "snapshot_updated_at": "2026-09-08T02:00:00Z",
                    "reset_7d_after_seconds": 604800.0,
                    "used_7d_percent": 0.0,
                    "window_7d_minutes": 10080.0,
                    "awaiting_anchor": True,
                }}})
                with mock.patch.object(bot, "load_config", return_value=config), \
                        mock.patch.object(bot, "query_account_weekly_reset", return_value={
                            "id": 12,
                            "reset_7d_at": "2026-09-15T02:00:00Z",
                            "snapshot_updated_at": "2026-09-08T02:10:00Z",
                            "reset_7d_after_seconds": "604200",
                            "used_7d_percent": "0",
                            "window_7d_minutes": "10080",
                        }), \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=now)
                state = bot.load_auto_reset_state()
            tg.assert_not_called()
            self.assertNotIn("awaiting_anchor", state["accounts"]["12"])
            self.assertEqual(
                state["accounts"]["12"]["observed_reset_at"],
                "2026-09-15T02:00:00Z",
            )

    def test_sudden_reset_with_fresh_signals_prompts_then_waits_for_anchor(self):
        now = bot.datetime.fromisoformat("2026-09-08T20:19:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            config = self.config()
            config["bindings"] = {"100": config["bindings"]["100"]}
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {"12": {
                    "observed_reset_at": "2026-09-12T04:45:13Z",
                    "snapshot_reset_at": "2026-09-12T04:45:13Z",
                    "snapshot_updated_at": "2026-09-08T20:00:00Z",
                    "reset_7d_after_seconds": 288313.0,
                    "used_7d_percent": 42.0,
                    "window_7d_minutes": 10080.0,
                }}})
                with mock.patch.object(bot, "load_config", return_value=config), \
                        mock.patch.object(bot, "query_account_weekly_reset", return_value={
                            "id": 12,
                            "reset_7d_at": "2026-09-15T20:18:30Z",
                            "snapshot_updated_at": "2026-09-08T20:18:30Z",
                            "reset_7d_after_seconds": "604800",
                            "used_7d_percent": "0",
                            "window_7d_minutes": "10080",
                        }), \
                        mock.patch.object(bot.secrets, "token_hex", return_value="a1b2c3d4"), \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=now)
                state = bot.load_auto_reset_state()
            self.assertEqual(tg.call_count, 1)
            self.assertEqual(state["approval"]["trigger_account_id"], 12)
            self.assertTrue(state["accounts"]["12"]["awaiting_anchor"])

    def test_sudden_reset_prompts_once_and_targets_trigger_account_keys(self):
        previous = "2026-09-12T04:45:13Z"
        current = "2026-09-15T20:18:30Z"
        now = bot.datetime.fromisoformat("2026-09-08T20:19:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {
                    "12": {"observed_reset_at": previous},
                    "13": {"observed_reset_at": "2026-09-13T04:45:13Z"},
                }})
                with mock.patch.object(bot, "load_config", return_value=self.config()), \
                        mock.patch.object(bot, "query_account_weekly_reset", side_effect=lambda account_id: {
                            "id": account_id,
                            "reset_7d_at": current if account_id == 12 else "2026-09-13T04:45:13Z",
                        }), \
                        mock.patch.object(bot.secrets, "token_hex", return_value="a1b2c3d4"), \
                        mock.patch.object(bot, "reset_selected_keys") as reset, \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=now)
                    bot.check_account_weekly_resets(now=now.timestamp() + 60)
                state = bot.load_auto_reset_state()
            reset.assert_not_called()
            self.assertEqual(tg.call_count, 1)
            self.assertEqual(tg.call_args.args[1]["chat_id"], "123")
            self.assertTrue(tg.call_args.args[1]["text"].startswith("通知："))
            self.assertEqual(state["approval"]["trigger_account_id"], 12)
            self.assertEqual(state["approval"]["keys"], ["Key A", "Key B"])
            self.assertEqual(state["approval"]["align_at"], "2026-09-08T20:18:30Z")
            self.assertEqual(state["approval"]["deadline_at"], now.timestamp() + 180)

    def test_failed_admin_notification_does_not_trigger_immediate_timeout_reset(self):
        previous = "2026-09-12T04:45:13Z"
        current = "2026-09-15T20:18:30Z"
        now = bot.datetime.fromisoformat("2026-09-08T20:19:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path):
                bot.save_auto_reset_state({
                    "accounts": {"12": {"observed_reset_at": previous}},
                })
                config = self.config()
                config["bindings"] = {
                    user_id: binding
                    for user_id, binding in config["bindings"].items()
                    if binding["account_id"] == 12
                }
                with mock.patch.object(bot, "load_config", return_value=config), \
                        mock.patch.object(bot, "query_account_weekly_reset", return_value={
                            "id": 12,
                            "reset_7d_at": current,
                        }), \
                        mock.patch.object(bot, "reset_selected_keys") as reset, \
                        mock.patch.object(bot, "tg", side_effect=RuntimeError("telegram unavailable")):
                    bot.check_account_weekly_resets(now=now)
                state = bot.load_auto_reset_state()

            reset.assert_not_called()
            self.assertEqual(state["approval"]["status"], "pending")
            self.assertIsNone(state["approval"]["deadline_at"])

    def test_timeout_resets_only_trigger_account_keys_and_announces_successes(self):
        approval = {
            "token": "a1b2c3d4",
            "trigger_account_id": 12,
            "previous_reset_at": "2026-09-12T04:45:13Z",
            "reset_at": "2026-09-15T20:18:30Z",
            "align_at": "2026-09-08T20:18:30Z",
            "deadline_at": 1180,
            "status": "pending",
            "keys": ["Key A", "Key B", "Key C"],
        }
        results = [
            {"key_name": "Key A", "status": "success", "detail": "完成", "backup": {"snapshot": {}}},
            {"key_name": "Key B", "status": "failed", "detail": "重置失败"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path):
                bot.save_auto_reset_state({
                    "accounts": {
                        "12": {"observed_reset_at": approval["reset_at"]},
                        "13": {"observed_reset_at": "2026-09-13T04:45:13Z"},
                    },
                    "approval": approval,
                })
                with mock.patch.object(bot, "load_config", return_value=self.config()), \
                        mock.patch.object(bot, "query_account_weekly_reset", side_effect=lambda account_id: {
                            "id": account_id,
                            "reset_7d_at": (
                                approval["reset_at"] if account_id == 12
                                else "2026-09-13T04:45:13Z"
                            ),
                        }), \
                        mock.patch.object(bot, "reset_selected_keys", return_value=results) as reset, \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=1180)
                state = bot.load_auto_reset_state()
            reset.assert_called_once_with(
                {
                    "100": {"key_name": "Key A", "account_id": 12},
                    "101": {"key_name": "Key B", "account_id": 12},
                    "102": {"key_name": "Key A", "account_id": 12},
                },
                {"100", "101"},
                reset_at=bot.datetime.fromisoformat("2026-09-08T20:18:30+00:00"),
                reset_source="auto",
            )
            self.assertNotIn("approval", state)
            messages = [call.args[1] for call in tg.call_args_list]
            self.assertEqual([message["chat_id"] for message in messages], ["123", "123"])
            self.assertIn("通知：突然重置前使用情况", messages[0]["text"])
            self.assertNotIn("🔑 Key B", messages[0]["text"])

    def test_sudden_resets_for_multiple_accounts_are_queued_without_losing_alignment(self):
        previous_by_account = {
            12: "2026-09-12T04:45:13Z",
            13: "2026-09-13T04:45:13Z",
        }
        current_by_account = {
            12: "2026-09-15T20:18:30Z",
            13: "2026-09-16T08:30:00Z",
        }
        now = bot.datetime.fromisoformat("2026-09-08T20:19:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {
                    str(account_id): {"observed_reset_at": reset_at}
                    for account_id, reset_at in previous_by_account.items()
                }})
                with mock.patch.object(bot, "load_config", return_value=self.config()), \
                        mock.patch.object(bot, "query_account_weekly_reset", side_effect=lambda account_id: {
                            "id": account_id,
                            "name": f"Account {account_id}",
                            "reset_7d_at": current_by_account[account_id],
                        }), \
                        mock.patch.object(
                            bot.secrets, "token_hex", side_effect=["a1b2c3d4", "b2c3d4e5"]
                        ), \
                        mock.patch.object(bot, "reset_selected_keys") as reset, \
                        mock.patch.object(bot, "tg") as tg:
                    bot.check_account_weekly_resets(now=now)
                    first_state = bot.load_auto_reset_state()
                    rejected = bot.decide_sudden_reset_approval("a1b2c3d4", False)
                    bot.check_account_weekly_resets(now=now.timestamp() + 60)
                    second_state = bot.load_auto_reset_state()

            reset.assert_not_called()
            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual(first_state["approval"]["trigger_account_id"], 12)
            self.assertEqual(first_state["approval"]["keys"], ["Key A", "Key B"])
            self.assertEqual(len(first_state["approval_queue"]), 1)
            self.assertEqual(first_state["approval_queue"][0]["trigger_account_id"], 13)
            self.assertEqual(first_state["approval_queue"][0]["keys"], ["Key C"])
            self.assertEqual(second_state["approval"]["trigger_account_id"], 13)
            self.assertEqual(second_state["approval"]["keys"], ["Key C"])
            self.assertEqual(second_state["approval"]["align_at"], "2026-09-09T08:30:00Z")
            self.assertNotIn("approval_queue", second_state)
            prompts = [
                call.args[1] for call in tg.call_args_list
                if call.args[0] == "sendMessage"
            ]
            self.assertEqual([message["chat_id"] for message in prompts], ["123", "123"])
            self.assertIn("上游账号名称：Account 12", prompts[0]["text"])
            self.assertIn("上游账号名称：Account 13", prompts[1]["text"])

    def test_rejection_prevents_timeout_reset(self):
        approval = {
            "token": "a1b2c3d4",
            "trigger_account_id": 12,
            "reset_at": "2026-09-15T20:18:30Z",
            "align_at": "2026-09-08T20:18:30Z",
            "deadline_at": 1180,
            "status": "pending",
            "keys": ["Key A"],
        }
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "auto_reset_state.json")
            with self.runtime(state_path):
                bot.save_auto_reset_state({"accounts": {}, "approval": approval})
                with mock.patch.object(bot, "load_config", return_value=self.config()), \
                        mock.patch.object(bot, "reset_selected_keys") as reset:
                    first = bot.decide_sudden_reset_approval("a1b2c3d4", False)
                    second = bot.decide_sudden_reset_approval("a1b2c3d4", True)
                state = bot.load_auto_reset_state()
            self.assertEqual(first["status"], "rejected")
            self.assertEqual(second["status"], "expired")
            self.assertNotIn("approval", state)
            self.assertTrue(state["accounts"]["12"]["awaiting_anchor"])
            self.assertEqual(
                state["accounts"]["12"]["handled_reset_at"],
                "2026-09-15T20:18:30Z",
            )
            reset.assert_not_called()

    @mock.patch.object(bot, "decide_sudden_reset_approval", return_value={
        "status": "approved",
        "approval": {"align_at": "2026-09-08T20:18:30Z"},
        "results": [{"key_name": "Key A", "status": "success"}],
        "bindings": {"100": {"key_name": "Key A", "account_id": 12}},
    })
    @mock.patch.object(bot, "tg")
    def test_admin_approval_button_executes_and_replaces_prompt(
        self, tg, decide,
    ):
        callback = {
            "id": "callback-auto-approve",
            "from": {"id": 123},
            "data": "auto_approve:a1b2c3d4",
            "message": {"message_id": 8, "chat": {"id": 123, "type": "private"}},
        }
        with mock.patch.object(bot, "load_config", return_value=self.config()):
            bot.handle_callback_query(callback)
        decide.assert_called_once_with("a1b2c3d4", True)
        self.assertFalse(any(call.args[0] == "sendMessage" for call in tg.call_args_list))
        edits = [
            call.args[1]["text"] for call in tg.call_args_list
            if call.args[0] == "editMessageText"
        ]
        self.assertEqual(len(edits), 1)
        self.assertTrue(edits[0].startswith("通知："))

    def test_approval_keyboard_has_align_and_reject_actions(self):
        buttons = bot.json.loads(
            bot.sudden_reset_approval_keyboard("a1b2c3d4")
        )["inline_keyboard"][0]
        self.assertEqual(
            [button["callback_data"] for button in buttons],
            ["auto_approve:a1b2c3d4", "auto_reject:a1b2c3d4"],
        )
        self.assertEqual(buttons[0]["text"], "✅ 对齐并重置此账号 Key")


class ContainerPackagingTests(unittest.TestCase):
    def test_example_config_binds_key_names_to_account_ids(self):
        with open("config.example.json", "r", encoding="utf-8") as file:
            config = bot.json.load(file)
        bindings = bot.config_bindings(config)
        self.assertEqual(bindings["123456789"], {"key_name": "Administrator", "account_id": 12})

    def test_image_runs_as_unprivileged_user_and_has_healthcheck(self):
        with open("Dockerfile", "r", encoding="utf-8") as file:
            dockerfile = file.read()
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("postgresql-client", dockerfile)
        self.assertNotIn("docker.sock", dockerfile)

    def test_compose_does_not_publish_ports_or_mount_docker_socket(self):
        with open("compose.example.yaml", "r", encoding="utf-8") as file:
            compose = file.read()
        self.assertIn("read_only: true", compose)
        self.assertIn("cap_drop:", compose)
        self.assertIn("internal: true", compose)
        self.assertIn("PG_ALLOW_INSECURE_PRIVATE_NETWORK: \"1\"", compose)
        self.assertIn("SUB2API_ADMIN_API_KEY_FILE: /run/secrets/sub2api_admin_api_key", compose)
        self.assertIn("SUB2API_BASE_URL:", compose)
        self.assertIn(
            "AUTO_RESET_STATE_PATH: /var/lib/sub2api-tg-bot/auto_reset_state.json",
            compose,
        )
        self.assertIn("AUTO_RESET_CHECK_INTERVAL:", compose)
        self.assertIn("file: ./secrets/sub2api_admin_api_key", compose)
        self.assertNotIn("docker.sock", compose)
        self.assertNotIn("ports:", compose)
        self.assertNotIn("env_file:", compose)
        self.assertNotIn("WEBHOOK", compose)
        self.assertNotIn("PUBLIC_WEBHOOK", compose)


class DispatcherTests(unittest.TestCase):
    def test_duplicate_and_busy_updates_are_bounded(self):
        started = threading.Event()
        release = threading.Event()

        def blocked_handler(_update):
            started.set()
            release.wait(timeout=2)

        with mock.patch.object(bot, "handle_update", blocked_handler):
            dispatcher = bot.UpdateDispatcher(workers=1, max_pending=1)
            try:
                self.assertEqual(dispatcher.submit(1, {}), "accepted")
                self.assertTrue(started.wait(timeout=1))
                self.assertEqual(dispatcher.submit(1, {}), "duplicate")
                self.assertEqual(dispatcher.submit(2, {}), "busy")
            finally:
                release.set()
                dispatcher.shutdown()

    def test_poll_batch_advances_offset_after_accepted_update(self):
        dispatcher = mock.Mock()
        dispatcher.submit.return_value = "accepted"
        offset, busy = bot.dispatch_update_batch(
            [{"update_id": 10, "message": {"text": "/start"}}],
            dispatcher,
        )
        self.assertEqual(offset, 11)
        self.assertFalse(busy)
        dispatcher.submit.assert_called_once_with(10, {"update_id": 10, "message": {"text": "/start"}})

    def test_busy_poll_update_is_not_acknowledged(self):
        dispatcher = mock.Mock()
        dispatcher.submit.side_effect = ["accepted", "busy"]
        offset, busy = bot.dispatch_update_batch(
            [
                {"update_id": 10, "message": {"text": "/start"}},
                {"update_id": 11, "message": {"text": "/check"}},
            ],
            dispatcher,
        )
        self.assertEqual(offset, 11)
        self.assertTrue(busy)

    def test_callback_update_is_submitted(self):
        dispatcher = mock.Mock()
        dispatcher.submit.return_value = "accepted"
        offset, busy = bot.dispatch_update_batch([{"update_id": 20, "callback_query": {}}], dispatcher)
        self.assertEqual(offset, 21)
        self.assertFalse(busy)
        dispatcher.submit.assert_called_once_with(20, {"update_id": 20, "callback_query": {}})

    def test_poll_loop_uses_get_updates_and_stops_cleanly(self):
        dispatcher = mock.Mock()
        stop_event = threading.Event()

        def fake_tg(method, params, timeout):
            stop_event.set()
            self.assertEqual(method, "getUpdates")
            self.assertEqual(params["timeout"], "7")
            self.assertEqual(bot.json.loads(params["allowed_updates"]), ["message", "callback_query"])
            self.assertEqual(timeout, 12)
            return []

        with mock.patch.object(bot, "POLL_TIMEOUT", 7), mock.patch.object(bot, "tg", fake_tg):
            bot.poll_updates(dispatcher, stop_event)
        dispatcher.submit.assert_not_called()


@unittest.skipUnless(os.environ.get("RUN_NETWORK_TESTS") == "1", "set RUN_NETWORK_TESTS=1 to bind a loopback test server")
class HealthHandlerTests(unittest.TestCase):
    def setUp(self):
        self.server = bot.ThreadingHTTPServer(("127.0.0.1", 0), bot.Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def request(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        connection.request("GET", path)
        response = connection.getresponse()
        status = response.status
        body = response.read()
        connection.close()
        return status, body

    def test_health_endpoint(self):
        self.assertEqual(self.request("/health"), (200, b"ok"))

    def test_other_endpoint_is_not_found(self):
        self.assertEqual(self.request("/anything-else"), (404, b""))


if __name__ == "__main__":
    unittest.main()
