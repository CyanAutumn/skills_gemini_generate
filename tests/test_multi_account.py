"""Offline tests for the multi-account isolated userdata system, on-demand login, and quota failover."""

from __future__ import annotations

import copy
import io
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

PROJECT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT / "gemini-browser" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import account_cli
import gemini_browser
import gemini_web
import workflow_runner
from account_store import (
    AccountError,
    AccountStore,
    AllAccountsQuotaExhaustedError,
    QuotaExceededError,
    estimate_cooldown_seconds,
    validate_account_name,
)
from browser_smoke import video_fixture_bytes
from local_state import ProfileLock, RunStore, read_json, verify_image, verify_media, write_json
from workflow_config import WorkflowStore
from workflow_runner import WorkflowRunner


class AccountStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="account-store-test-")
        self.root = Path(self.temporary.name)
        self.data_dir = self.root / "data"
        self.store = AccountStore(self.data_dir)

    def tearDown(self):
        self.temporary.cleanup()

    def test_account_name_validation_and_isolated_userdata_paths(self):
        for bad in ["", "../escape", "a/b", "a b", "acc,1", "-leading", "CON", "nul", "COM1", "a" * 65]:
            with self.subTest(bad=bad):
                with self.assertRaises(AccountError):
                    validate_account_name(bad)
        p1 = self.store.profile_dir("acc1")
        p2 = self.store.profile_dir("acc2")
        self.assertNotEqual(p1, p2)
        self.assertEqual(p1, (self.data_dir / "profiles" / "acc1").resolve())
        self.assertEqual(p2, (self.data_dir / "profiles" / "acc2").resolve())

    def test_legacy_default_profile_is_seeded_when_adding_second_account(self):
        default_dir = self.store.profile_dir("default")
        write_json(default_dir / "session-check.json", {
            "authenticated": True,
            "last_confirmed_at": "2026-11-28T00:00:00.000Z",
        })
        self.store.register_login("acc2")
        accounts = [item["name"] for item in self.store.list_accounts()]
        self.assertEqual(accounts, ["default", "acc2"])
        self.assertEqual(self.store.load()["active_account"], "default")

    def test_per_media_type_quota_cooldown_and_recovery(self):
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        self.store.set_active("acc1")

        self.store.mark_quota_exhausted("acc1", "image", "You've reached your image generation limit",
                                        cooldown_seconds=3600, now=t0)
        # Active account advances to acc2; acc1 is excluded for image but still eligible for video.
        self.assertEqual(self.store.load()["active_account"], "acc2")
        self.assertEqual(self.store.candidate_accounts("image", now=t0 + timedelta(minutes=10)), ["acc2"])
        self.assertEqual(self.store.candidate_accounts("video", now=t0 + timedelta(minutes=10)), ["acc2", "acc1"])

        # After cooldown expires, acc1 becomes eligible for image again.
        self.assertEqual(
            self.store.candidate_accounts("image", now=t0 + timedelta(hours=1, seconds=1)),
            ["acc2", "acc1"],
        )

    def test_all_accounts_in_cooldown_raises_before_opening_browser(self):
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        self.store.mark_quota_exhausted("acc1", "image", "limit reached", cooldown_seconds=3600, now=t0)
        self.store.mark_quota_exhausted("acc2", "image", "limit reached", cooldown_seconds=3600, now=t0)
        with self.assertRaises(AllAccountsQuotaExhaustedError) as raised:
            self.store.candidate_accounts("image", now=t0 + timedelta(minutes=5))
        self.assertEqual(len(raised.exception.cooling_accounts), 2)
        # Explicit pinning still allows force-trying a cooling-down account.
        self.assertEqual(
            self.store.candidate_accounts("image", pinned_account="acc1", allow_switch=False,
                                          now=t0 + timedelta(minutes=5)),
            ["acc1"],
        )

    def test_cooldown_estimation_parses_hours_minutes_and_tomorrow(self):
        self.assertEqual(estimate_cooldown_seconds("Try again in 3 hours"), 3 * 3600)
        self.assertEqual(estimate_cooldown_seconds("请在 45 分钟后重试"), 45 * 60)
        self.assertGreaterEqual(estimate_cooldown_seconds("今日次数已用完，请明天再试"), 12 * 3600)
        self.assertEqual(estimate_cooldown_seconds("limit reached", override_seconds=120), 120.0)

    def test_plan_login_accounts_supports_named_count_add_all_and_skip(self):
        self.store.register_login("default")
        write_json(self.store.profile_dir("default") / "session-check.json", {"authenticated": True})
        self.assertEqual(self.store.plan_login_accounts(accounts=["work", "personal"]), ["work", "personal"])
        self.assertEqual(self.store.plan_login_accounts(count=3), ["default", "account-1", "account-2"])
        self.assertEqual(self.store.plan_login_accounts(count=3, skip_logged_in=True), ["account-1", "account-2"])
        self.assertEqual(self.store.plan_login_accounts(add=True), ["account-1"])
        self.assertEqual(self.store.plan_login_accounts(add=True, count=2), ["account-1", "account-2"])
        self.assertEqual(self.store.plan_login_accounts(login_all=True), ["default"])
        self.assertEqual(self.store.plan_login_accounts(login_all=True, skip_logged_in=True), [])
        with self.assertRaises(AccountError):
            self.store.plan_login_accounts(accounts=["dup", "dup"])

    def test_enable_disable_reset_and_remove_with_lock_safety(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        p1 = self.store.profile_dir("acc1")
        p1.mkdir(parents=True, exist_ok=True)
        (p1 / "marker.txt").write_text("userdata", encoding="utf-8")

        self.store.set_enabled("acc1", False)
        self.assertEqual(self.store.load()["active_account"], "acc2")
        self.assertEqual(self.store.candidate_accounts("image"), ["acc2"])

        self.store.set_enabled("acc1", True)
        self.store.mark_quota_exhausted("acc1", "image", "limit reached", cooldown_seconds=3600)
        self.store.reset_quota("acc1", media_type="image")
        self.assertIn("acc1", self.store.candidate_accounts("image"))

        # Locked userdata directory cannot be deleted while in use.
        with ProfileLock(p1):
            with self.assertRaisesRegex(RuntimeError, "正在使用"):
                self.store.remove_account("acc1", delete_profile=True)
        self.assertTrue(p1.is_dir())
        # Once unlocked, remove --delete-profile removes both registry entry and userdata dir.
        result = self.store.remove_account("acc1", delete_profile=True)
        self.assertTrue(result["profile_deleted"])
        self.assertFalse(p1.exists())
        self.assertEqual([a["name"] for a in self.store.list_accounts()], ["acc2"])


class QuotaDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="quota-detect-test-")
        self.root = Path(self.temporary.name)
        self.store = RunStore(self.root / "outputs")
        self.record = self.store.create("画一只猫", self.root / "profile")
        self.session = MagicMock()
        self.page = self.session.page
        self.page.url = "https://gemini.google.com/app"
        self.session.auth_state.return_value = "authenticated"
        self.session.diagnostics.return_value = {}
        self.driver = gemini_web.GeminiImages(self.session, self.store)

    def tearDown(self):
        self.temporary.cleanup()

    def test_quota_classifier_matches_zh_en_and_excludes_non_quota_limits(self):
        quota_messages = [
            "You've reached your image generation limit until tomorrow.",
            "You have reached your daily limit for video generation.",
            "Out of video generations. Try again in 4 hours.",
            "No more image credits remaining.",
            "您已达到今日图片生成上限，请明天再试。",
            "当前账号视频生成额度已用完，将于 2 小时后重置。",
            "今日生成次數已耗盡，明日再試。",
            "配额不足，无法继续生成。",
        ]
        for message in quota_messages:
            with self.subTest(message=message):
                self.assertTrue(gemini_web.is_quota_exceeded(message))

        non_quota_messages = [
            "File size limit exceeded: max 20 MB.",
            "Maximum 5 images allowed per prompt.",
            "文件大小超出限制，无法上传。",
            "提示词过长，超出字数上限。",
            "Image generation is not available in your country.",
            "暂不支持在此地区生成视频。",
        ]
        for message in non_quota_messages:
            with self.subTest(message=message):
                self.assertFalse(gemini_web.is_quota_exceeded(message))

    def test_quota_message_containing_google_account_still_triggers_quota_error_redacted(self):
        element = MagicMock()
        element.is_visible.return_value = True
        element.inner_text.return_value = "您的 Google 账号 test@example.com 已达到今日图片生成上限"
        self.page.locator.return_value.all.return_value = [element]
        self.record.update(status="submitted", chat_url="https://gemini.google.com/app/chat123",
                           new_chat_verified=True, submitted_prompt="请生成一张图片，而不是文字说明：\n\n画一只猫")
        self.page.url = self.record["chat_url"]
        with patch.object(gemini_web, "emit"):
            with self.assertRaises(QuotaExceededError) as raised:
                self.driver._wait_and_download(self.record, timeout=1, baseline=set())
        self.assertNotIn("test@example.com", str(raised.exception))
        self.assertEqual(self.record["status"], "quota_exceeded")

    def test_multiline_dialog_quota_notice_before_submit_skips_submission_and_marks_not_created(self):
        dialog = MagicMock()
        dialog.is_visible.return_value = True
        dialog.inner_text.return_value = "已达到今日\n图片生成上限\n请明天再试"
        self.page.locator.return_value.all.return_value = [dialog]
        self.page.locator.return_value.count.return_value = 0

        def fake_new_chat(record):
            record.update(new_chat_verified=True, chat_policy="new_then_delete",
                          chat_cleanup={"status": "pending"})

        with patch.object(gemini_web, "emit"), \
             patch.object(self.driver, "_new_chat", side_effect=fake_new_chat), \
             patch.object(self.driver, "_select_image_mode") as select_mode, \
             patch.object(self.driver, "_editor") as editor:
            with self.assertRaises(QuotaExceededError):
                self.driver.generate(self.record, timeout=1)
        select_mode.assert_not_called()
        editor.assert_not_called()
        self.assertEqual(self.record["status"], "quota_exceeded")
        self.assertEqual(self.record["chat_cleanup"]["status"], "not_created")

    def test_non_quota_blocked_response_raises_regular_runtime_error_not_quota_error(self):
        element = MagicMock()
        element.is_visible.return_value = True
        element.inner_text.return_value = "Image generation is not available in your region."
        self.page.locator.return_value.all.return_value = [element]
        self.record.update(status="submitted", chat_url="https://gemini.google.com/app/chat123",
                           new_chat_verified=True, submitted_prompt="请生成一张图片，而不是文字说明：\n\n画一只猫")
        self.page.url = self.record["chat_url"]
        with patch.object(gemini_web, "emit"):
            with self.assertRaises(RuntimeError) as raised:
                self.driver._wait_and_download(self.record, timeout=1, baseline=set())
        self.assertNotIsInstance(raised.exception, QuotaExceededError)
        self.assertEqual(self.record["status"], "blocked")


class MultiAccountCLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="multi-account-cli-test-")
        self.root = Path(self.temporary.name)
        self.data_dir = self.root / "data"
        self.output_dir = self.root / "outputs"
        self.options = ["--data-dir", str(self.data_dir), "--output-dir", str(self.output_dir)]
        self.store = AccountStore(self.data_dir)

    def tearDown(self):
        self.temporary.cleanup()

    def invoke(self, arguments, *, session_factory=None, driver_class=None, stdin_text=None):
        factory = session_factory or MagicMock()
        if session_factory is None:
            session = MagicMock()
            session.auth_state.return_value = "authenticated"
            session.snapshot.return_value = {"auth_state": "authenticated", "controls": []}
            factory.return_value.__enter__.return_value = session
        driver = driver_class or MagicMock()
        module = types.ModuleType("gemini_web")
        module.GeminiImages = driver
        module.ChatCleanupError = gemini_web.ChatCleanupError
        stdin_patch = patch("sys.stdin", new=io.StringIO(stdin_text)) if stdin_text is not None else patch("sys.stdin", new=io.StringIO(""))
        with patch.object(gemini_browser, "BrowserSession", factory), \
             patch.object(gemini_browser, "emit") as events, \
             patch.object(account_cli, "emit") as account_events, \
             patch.dict(sys.modules, {"gemini_web": module}), \
             patch("sys.stdout", new=io.StringIO()), \
             patch("sys.stderr", new=io.StringIO()), \
             stdin_patch:
            result = gemini_browser.main(arguments)
        return result, factory, driver, events, account_events

    def test_login_multiple_named_accounts_uses_separate_userdata_dirs(self):
        result, factory, _, events, _ = self.invoke([*self.options, "login", "--accounts", "acc1,acc2,acc3"])
        self.assertEqual(result, 0)
        opened_profiles = [Path(call.args[0]).resolve() for call in factory.call_args_list]
        self.assertEqual(opened_profiles, [
            self.store.profile_dir("acc1"),
            self.store.profile_dir("acc2"),
            self.store.profile_dir("acc3"),
        ])
        self.assertEqual(len(set(opened_profiles)), 3)
        for name in ("acc1", "acc2", "acc3"):
            self.assertTrue((self.store.profile_dir(name) / "session-check.json").is_file())
        self.assertEqual([a["name"] for a in self.store.list_accounts()], ["acc1", "acc2", "acc3"])
        self.assertEqual(self.store.load()["active_account"], "acc1")
        event_names = [call.args[0] for call in events.call_args_list]
        self.assertEqual(event_names.count("login_saved"), 3)
        self.assertEqual(event_names[-1], "login_completed")

    def test_login_count_add_and_skip_logged_in(self):
        self.store.register_login("default")
        write_json(self.store.profile_dir("default") / "session-check.json", {"authenticated": True})

        result, factory, _, _, _ = self.invoke([*self.options, "login", "--count", "3", "--skip-logged-in"])
        self.assertEqual(result, 0)
        opened = [Path(call.args[0]).name for call in factory.call_args_list]
        self.assertEqual(opened, ["account-1", "account-2"])

        result, factory, _, _, _ = self.invoke([*self.options, "login", "--add"])
        self.assertEqual(result, 0)
        self.assertEqual([Path(call.args[0]).name for call in factory.call_args_list], ["account-3"])
        self.assertEqual([a["name"] for a in self.store.list_accounts()],
                         ["default", "account-1", "account-2", "account-3"])

    def test_login_interactive_adds_accounts_on_demand_until_user_stops(self):
        result, factory, _, events, _ = self.invoke(
            [*self.options, "login", "--interactive"],
            stdin_text="y\nwork\nn\n",
        )
        self.assertEqual(result, 0)
        opened = [Path(call.args[0]).name for call in factory.call_args_list]
        self.assertEqual(opened, ["default", "account-1", "work"])
        self.assertEqual([a["name"] for a in self.store.list_accounts()], ["default", "account-1", "work"])
        completed = [call for call in events.call_args_list if call.args[0] == "login_completed"][-1]
        self.assertEqual(completed.kwargs["logged_in_count"], 3)

    def test_login_partial_failure_preserves_previously_saved_accounts(self):
        calls = 0

        def session_side_effect(profile_dir, proxy=None):
            nonlocal calls
            calls += 1
            session = MagicMock()
            session.__enter__.return_value = session
            if calls == 2:
                session.ensure_login.side_effect = RuntimeError("second account canceled")
            return session

        factory = MagicMock(side_effect=session_side_effect)
        result, _, _, _, _ = self.invoke([*self.options, "login", "--accounts", "acc1,acc2"], session_factory=factory)
        self.assertEqual(result, 1)
        self.assertEqual([a["name"] for a in self.store.list_accounts()], ["acc1"])
        self.assertTrue((self.store.profile_dir("acc1") / "session-check.json").is_file())
        self.assertFalse((self.store.profile_dir("acc2") / "session-check.json").is_file())

    def test_login_and_status_conflicting_flags_are_rejected_without_browser(self):
        for bad_args in [
            ["login", "--accounts", "a,b", "--count", "2"],
            ["login", "--all", "--account", "a"],
            ["login", "--add", "--account", "a"],
            ["login", "--profile", "a", "--account", "b"],
            ["status", "--all", "--account", "a"],
        ]:
            with self.subTest(args=bad_args):
                factory = MagicMock()
                with self.assertRaises(SystemExit) as raised:
                    self.invoke([*self.options, *bad_args], session_factory=factory)
                self.assertEqual(raised.exception.code, 2)
                factory.assert_not_called()

    def test_account_cli_commands_never_open_browser(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        for subcommand, expected_event in [
            (["account", "list"], "account_list"),
            (["account", "use", "acc2"], "account_active_changed"),
            (["account", "disable", "acc1"], "account_updated"),
            (["account", "enable", "acc1"], "account_updated"),
            (["account", "reset", "--all"], "account_quota_reset"),
            (["account", "remove", "acc1"], "account_removed"),
        ]:
            with self.subTest(cmd=subcommand):
                result, factory, _, _, account_events = self.invoke([*self.options, *subcommand])
                self.assertEqual(result, 0)
                factory.assert_not_called()
                self.assertEqual(account_events.call_args.args[0], expected_event)

    def test_status_all_checks_every_registered_account(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        states = {"acc1": "authenticated", "acc2": "login_required"}

        def make_session(profile_dir, proxy=None):
            name = Path(profile_dir).name
            s = MagicMock()
            s.__enter__.return_value = s
            s.auth_state.return_value = states[name]
            s.snapshot.return_value = {"auth_state": states[name], "controls": []}
            return s

        result, factory, _, events, _ = self.invoke(
            [*self.options, "status", "--all"], session_factory=MagicMock(side_effect=make_session),
        )
        self.assertEqual(result, 2)
        self.assertEqual([Path(c.args[0]).name for c in factory.call_args_list], ["acc1", "acc2"])
        summary = [c for c in events.call_args_list if c.args[0] == "status_all"][-1]
        self.assertEqual(summary.kwargs["authenticated_count"], 1)
        self.assertEqual(summary.kwargs["total"], 2)

    def test_image_switches_to_next_account_userdata_on_quota_exhausted(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        self.store.set_active("acc1")
        opened_profiles = []
        image_path = self.root / "gen.png"
        Image.new("RGB", (32, 32), "blue").save(image_path)

        def make_session(profile_dir, proxy=None):
            opened_profiles.append(Path(profile_dir).resolve())
            s = MagicMock()
            s.__enter__.return_value = s
            s.profile_dir = Path(profile_dir).resolve()
            return s

        class SwitchingDriver:
            def __init__(self, session, store):
                self.session = session
                self.store = store

            def generate(self, record, timeout):
                if record["account"] == "acc1":
                    record.update(
                        status="quota_exceeded",
                        chat_url="https://gemini.google.com/app/acc1-chat",
                        chat_cleanup={"status": "deleted"},
                    )
                    self.store.save(record)
                    raise QuotaExceededError("Gemini 页面反馈：已达到今日图片生成上限",
                                             reason="已达到今日图片生成上限", media_type="image")
                record.update(
                    status="succeeded",
                    chat_url="https://gemini.google.com/app/acc2-chat",
                    files=[verify_image(image_path)],
                    chat_cleanup={"status": "deleted"},
                )
                self.store.save(record)

        result, _, _, events, _ = self.invoke(
            [*self.options, "image", "--prompt", "画一只橘猫"],
            session_factory=MagicMock(side_effect=make_session),
            driver_class=SwitchingDriver,
        )
        self.assertEqual(result, 0)
        self.assertEqual(opened_profiles, [self.store.profile_dir("acc1"), self.store.profile_dir("acc2")])
        event_names = [call.args[0] for call in events.call_args_list]
        self.assertIn("account_quota_exhausted", event_names)
        self.assertIn("account_switched", event_names)

        # Active account switched to acc2; acc1 is cooling down for image only.
        self.assertEqual(self.store.load()["active_account"], "acc2")
        self.assertEqual(self.store.candidate_accounts("image"), ["acc2"])
        self.assertEqual(self.store.candidate_accounts("video"), ["acc2", "acc1"])

        # Run record captures final account and prior exhausted attempt.
        run_id = [c.kwargs["run_id"] for c in events.call_args_list if c.args[0] == "run_created"][0]
        saved = RunStore(self.output_dir).load(run_id)
        self.assertEqual(saved["account"], "acc2")
        self.assertEqual(Path(saved["profile"]).resolve(), self.store.profile_dir("acc2"))
        self.assertEqual(len(saved["attempts"]), 1)
        self.assertEqual(saved["attempts"][0]["account"], "acc1")
        self.assertEqual(saved["attempts"][0]["status"], "quota_exceeded")

        # Next image run starts directly on acc2 without opening acc1.
        opened_profiles.clear()
        result2, _, _, _, _ = self.invoke(
            [*self.options, "image", "--prompt", "再画一只猫"],
            session_factory=MagicMock(side_effect=make_session),
            driver_class=SwitchingDriver,
        )
        self.assertEqual(result2, 0)
        self.assertEqual(opened_profiles, [self.store.profile_dir("acc2")])

    def test_all_accounts_exhausted_fails_and_subsequent_run_fails_fast_without_browser(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")

        class AlwaysQuotaDriver:
            def __init__(self, session, store):
                self.store = store

            def generate(self, record, timeout):
                record.update(status="quota_exceeded", chat_cleanup={"status": "not_created"})
                self.store.save(record)
                raise QuotaExceededError("Gemini 页面反馈：limit reached", reason="limit reached", media_type="image")

        result, factory, _, events, _ = self.invoke(
            [*self.options, "image", "--prompt", "画一只猫"], driver_class=AlwaysQuotaDriver,
        )
        self.assertEqual(result, 1)
        self.assertEqual(factory.call_count, 2)
        error_event = [c for c in events.call_args_list if c.args[0] == "error"][-1]
        self.assertEqual(error_event.kwargs["error_type"], "AllAccountsQuotaExhaustedError")

        # Immediate next run fails fast without opening any browser!
        factory2 = MagicMock()
        result2, _, _, events2, _ = self.invoke(
            [*self.options, "image", "--prompt", "画一只猫"],
            session_factory=factory2,
            driver_class=AlwaysQuotaDriver,
        )
        self.assertEqual(result2, 1)
        factory2.assert_not_called()
        error_event2 = [c for c in events2.call_args_list if c.args[0] == "error"][-1]
        self.assertEqual(error_event2.kwargs["error_type"], "AllAccountsQuotaExhaustedError")

    def test_pinned_account_or_no_switch_does_not_failover(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")

        class QuotaOnFirst:
            def __init__(self, session, store):
                self.store = store

            def generate(self, record, timeout):
                record.update(status="quota_exceeded", chat_cleanup={"status": "not_created"})
                self.store.save(record)
                raise QuotaExceededError("Gemini 页面反馈：limit reached", reason="limit reached", media_type="image")

        for extra in [["--account", "acc1"], ["--profile", "acc1"], ["--no-switch"]]:
            with self.subTest(extra=extra):
                self.store.reset_quota(media_type="all")
                self.store.set_active("acc1")
                result, factory, _, _, _ = self.invoke(
                    [*self.options, "image", "--prompt", "猫", *extra], driver_class=QuotaOnFirst,
                )
                self.assertEqual(result, 1)
                self.assertEqual(factory.call_count, 1)
                self.assertEqual(Path(factory.call_args.args[0]).name, "acc1")

    def test_uncleaned_attempt_chat_is_flagged_and_cleaned_by_cleanup_command(self):
        self.store.register_login("acc1")
        self.store.register_login("acc2")
        self.store.set_active("acc1")
        image_path = self.root / "ok.png"
        Image.new("RGB", (24, 24), "green").save(image_path)

        class DirtyFirstThenCleanSecond:
            def __init__(self, session, store):
                self.store = store

            def generate(self, record, timeout):
                if record["account"] == "acc1":
                    record.update(
                        status="quota_exceeded",
                        chat_url="https://gemini.google.com/app/acc1-leftover",
                        new_chat_verified=True,
                        submitted_prompt="请生成一张图片，而不是文字说明：\n\n猫",
                        chat_cleanup={"status": "failed", "error": "network blip"},
                    )
                    self.store.save(record)
                    raise QuotaExceededError("Gemini 页面反馈：额度已用完", reason="额度已用完", media_type="image")
                record.update(
                    status="succeeded",
                    chat_url="https://gemini.google.com/app/acc2-chat",
                    files=[verify_image(image_path)],
                    chat_cleanup={"status": "deleted"},
                )
                self.store.save(record)

        result, _, _, events, _ = self.invoke(
            [*self.options, "image", "--prompt", "猫"], driver_class=DirtyFirstThenCleanSecond,
        )
        # File saved on acc2, but command reports error because acc1's leftover chat still needs cleanup.
        self.assertEqual(result, 1)
        run_id = [c.kwargs["run_id"] for c in events.call_args_list if c.args[0] == "run_created"][0]
        saved = RunStore(self.output_dir).load(run_id)
        self.assertEqual(saved["status"], "succeeded")
        self.assertEqual(len(saved["files"]), 1)
        self.assertEqual(saved["attempts"][0]["chat_cleanup"]["status"], "failed")

        # Now run cleanup RUN_ID without specifying --account -> auto-opens acc1 userdata and cleans it!
        cleaned_profiles = []

        def make_cleanup_session(profile_dir, proxy=None):
            cleaned_profiles.append(Path(profile_dir).resolve())
            s = MagicMock()
            s.__enter__.return_value = s
            return s

        class CleanupDriver:
            def __init__(self, session, store):
                self.store = store

            def cleanup(self, rec):
                rec["chat_cleanup"] = {"status": "deleted", "evidence": "chat_not_found"}
                self.store.save(rec)

        result_cleanup, _, _, _, _ = self.invoke(
            [*self.options, "cleanup", run_id],
            session_factory=MagicMock(side_effect=make_cleanup_session),
            driver_class=CleanupDriver,
        )
        self.assertEqual(result_cleanup, 0)
        self.assertEqual(cleaned_profiles, [self.store.profile_dir("acc1")])
        restored = RunStore(self.output_dir).load(run_id)
        self.assertEqual(restored["attempts"][0]["chat_cleanup"]["status"], "deleted")
        self.assertNotIn("uncleaned_attempts", restored["chat_cleanup"])


class WorkflowMultiAccountTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="workflow-multi-account-test-")
        self.root = Path(self.temporary.name)
        self.data_dir = self.root / "data"
        self.output = self.root / "outputs"
        self.account_store = AccountStore(self.data_dir)
        self.account_store.register_login("acc1")
        self.account_store.register_login("acc2")
        self.account_store.set_active("acc1")

        self.source = self.root / "source.png"
        Image.new("RGB", (32, 24), "orange").save(self.source)
        self.spec = {
            "schema_version": 1, "name": "pipeline", "variables": {"subject": None},
            "steps": [
                {"id": "still", "type": "image", "prompt": "Draw {{subject}}", "references": ["source.png"]},
                {"id": "motion", "type": "video", "prompt": "Animate {{subject}}", "references": [{"step": "still"}]},
            ],
        }
        registry = WorkflowStore(self.root / "workflows")
        registry.create("pipeline", self.spec, self.root)
        self.definition = registry.load("pipeline")
        self.video = video_fixture_bytes()
        self.opened_profiles = []
        self.calls = []
        self.quota_fail_on = set()  # set of (step_id, account_name)

        owner = self

        def make_session(profile_dir, proxy=None):
            resolved = Path(profile_dir).resolve()
            owner.opened_profiles.append(resolved)
            s = MagicMock()
            s.__enter__.return_value = s
            s.profile_dir = resolved
            return s

        class MultiAccountDriver:
            def __init__(self, session, store):
                self.store = store

            def generate(self, task, timeout):
                owner.calls.append((task["workflow_step"], task.get("account"), copy.deepcopy(task)))
                if (task["workflow_step"], task.get("account")) in owner.quota_fail_on:
                    task.update(status="quota_exceeded", chat_cleanup={"status": "deleted"})
                    self.store.save(task)
                    raise QuotaExceededError("Gemini 页面反馈：已达到生成上限",
                                             reason="已达到生成上限", media_type=task["media_type"])
                dest = self.store.path_for(task["id"]).parent / ("out.mp4" if task["media_type"] == "video" else "out.png")
                if task["media_type"] == "video":
                    dest.write_bytes(owner.video)
                else:
                    Image.new("RGB", (40, 30), "blue").save(dest)
                files = [verify_media(dest, task["media_type"])]
                task.update(status="succeeded", files=files, chat_cleanup={"status": "deleted"})
                self.store.save(task)

        self.session_factory = MagicMock(side_effect=make_session)
        self.driver_factory = MagicMock(side_effect=MultiAccountDriver)
        self.events = patch.object(workflow_runner, "emit")
        self.emit = self.events.start()

    def tearDown(self):
        self.events.stop()
        self.temporary.cleanup()

    def _runner(self, *, allow_switch=True, account_name=None):
        return WorkflowRunner(
            self.definition, self.output, self.account_store.profile_dir("acc1"),
            session_factory=self.session_factory, driver_factory=self.driver_factory,
            account_store=self.account_store, account_name=account_name,
            allow_account_switch=allow_switch,
        )

    def test_step1_quota_failover_switches_to_acc2_and_reuses_acc2_for_step2(self):
        self.quota_fail_on = {("still", "acc1")}
        result = self._runner().run({"subject": "cat"})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual([(step, acc) for step, acc, _ in self.calls],
                         [("still", "acc1"), ("still", "acc2"), ("motion", "acc2")])
        self.assertEqual(self.opened_profiles, [
            self.account_store.profile_dir("acc1"),
            self.account_store.profile_dir("acc2"),
        ])
        self.assertEqual(result["steps"][0]["account"], "acc2")
        self.assertEqual(result["steps"][0]["attempts"][0]["account"], "acc1")
        self.assertEqual(result["steps"][1]["account"], "acc2")

    def test_step2_quota_failover_reuses_step1_local_image_without_rerunning_step1(self):
        self.quota_fail_on = {("motion", "acc1")}
        result = self._runner().run({"subject": "cat"})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual([(step, acc) for step, acc, _ in self.calls],
                         [("still", "acc1"), ("motion", "acc1"), ("motion", "acc2")])
        still_hash = result["steps"][0]["files"][0]["sha256"]
        motion_acc2_task = self.calls[2][2]
        self.assertEqual(motion_acc2_task["references"][0]["sha256"], still_hash)
        self.assertEqual(result["steps"][0]["account"], "acc1")
        self.assertEqual(result["steps"][1]["account"], "acc2")
        self.assertEqual(result["steps"][1]["attempts"][0]["account"], "acc1")

    def test_step2_preemptively_switches_when_current_account_video_quota_already_cooling_down(self):
        self.account_store.mark_quota_exhausted("acc1", "video", "video limit reached", cooldown_seconds=3600)
        self.account_store.set_active("acc1")
        result = self._runner().run({"subject": "cat"})
        self.assertEqual(result["status"], "succeeded")
        # Step 1 uses acc1 (image OK), Step 2 switches straight to acc2 without trying video on acc1.
        self.assertEqual([(step, acc) for step, acc, _ in self.calls],
                         [("still", "acc1"), ("motion", "acc2")])

    def test_workflow_preflight_rejects_when_all_accounts_in_cooldown_for_later_step(self):
        self.account_store.mark_quota_exhausted("acc1", "video", "video limit reached", cooldown_seconds=3600)
        self.account_store.mark_quota_exhausted("acc2", "video", "video limit reached", cooldown_seconds=3600)
        runner = self._runner()
        with self.assertRaises(AllAccountsQuotaExhaustedError):
            runner.run({"subject": "cat"})
        self.session_factory.assert_not_called()
        self.driver_factory.assert_not_called()
        self.assertIsNone(runner.last_record)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
