"""Offline image-task lifecycle checks; no browser, account or network access."""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "gemini-browser" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import gemini_web
from local_state import RunStore


class GeminiWebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = RunStore(self.root / "outputs")
        self.record = self.store.create("画一只猫", self.root / "profile")
        self.session = MagicMock()
        self.session.page.url = "https://gemini.google.com/app"
        self.session.auth_state.return_value = "authenticated"
        self.session.diagnostics.return_value = {"diagnostics": "mock only"}
        self.driver = gemini_web.GeminiImages(self.session, self.store)
        self.page = self.session.page
        self.events = patch.object(gemini_web, "emit")
        self.emit = self.events.start()

    def tearDown(self):
        self.events.stop()
        self.temporary.cleanup()

    def owned_record(self, *, status="submitted"):
        self.record.update(status=status, chat_url="https://gemini.google.com/app/chat123",
                           new_chat_verified=True, chat_policy="new_then_delete",
                           submitted_prompt="画一只猫",
                           chat_cleanup={"status": "pending"})
        self.page.url = self.record["chat_url"]
        self.store.save(self.record)

    def generation_stubs(self, *, wait=None, cleanup=None):
        stack = ExitStack()
        self.page.locator.return_value.count.return_value = 0

        def new_chat(record):
            record.update(new_chat_verified=True, chat_policy="new_then_delete",
                          chat_cleanup={"status": "pending"})
            self.page.url = "https://gemini.google.com/app"

        def clean(record):
            record["chat_cleanup"] = {"status": "deleted"}
            self.store.save(record)

        stubs = {
            "new_chat": stack.enter_context(patch.object(self.driver, "_new_chat", side_effect=new_chat)),
            "editor": stack.enter_context(patch.object(self.driver, "_editor", return_value=MagicMock())),
            "mode": stack.enter_context(patch.object(self.driver, "_select_image_mode", return_value="image_button")),
            "baseline": stack.enter_context(patch.object(self.driver, "_image_sources", return_value=set())),
            "prompt_matches": stack.enter_context(patch.object(self.driver, "_prompt_matches", return_value=True)),
            "send": MagicMock(),
            "wait": stack.enter_context(patch.object(self.driver, "_wait_and_download", side_effect=wait)),
            "cleanup": stack.enter_context(patch.object(self.driver, "cleanup", side_effect=cleanup or clean)),
        }
        stack.enter_context(patch.object(self.driver, "_control", return_value=stubs["send"]))
        return stack, stubs

    def test_success_downloads_before_cleanup_and_reports_success_only_after_delete(self):
        operations = []

        def downloaded(record, *_):
            operations.append("download")
            record.update(status="succeeded", files=[{"path": "local-image.png"}])
            self.store.save(record)

        def deleted(record):
            operations.append("delete")
            record["chat_cleanup"] = {"status": "deleted"}
            self.store.save(record)

        stack, stubs = self.generation_stubs(wait=downloaded, cleanup=deleted)
        with stack:
            self.driver.generate(self.record, timeout=1)
        self.assertEqual(operations, ["download", "delete"])
        stubs["new_chat"].assert_called_once_with(self.record)
        stubs["send"].click.assert_called_once()
        success = [call for call in self.emit.call_args_list if call.args[0] == "succeeded"]
        self.assertEqual(len(success), 1)
        self.assertEqual(self.emit.call_args_list[-1].args[0], "succeeded")
        self.assertEqual(self.store.load(self.record["id"])["chat_cleanup"]["status"], "deleted")

    def test_ambiguous_click_is_not_retried_and_chat_cleanup_still_runs(self):
        stack, stubs = self.generation_stubs()

        def ambiguous_click(**kwargs):
            self.page.url = "https://gemini.google.com/app/chat123"
            raise RuntimeError("mock click timeout after dispatch")

        stubs["send"].click.side_effect = ambiguous_click
        with stack, self.assertRaisesRegex(RuntimeError, "mock click timeout"):
            self.driver.generate(self.record, timeout=1)
        stubs["send"].click.assert_called_once()
        stubs["editor"].return_value.press.assert_not_called()
        stubs["wait"].assert_not_called()
        stubs["cleanup"].assert_called_once_with(self.record)
        self.assertEqual(self.store.load(self.record["id"])["chat_url"], "https://gemini.google.com/app/chat123")
        self.assertFalse(any(call.args[0] == "succeeded" for call in self.emit.call_args_list))

    def test_generation_failure_still_cleans_its_chat(self):
        stack, stubs = self.generation_stubs(wait=RuntimeError("mock generation error"))
        with stack, self.assertRaisesRegex(RuntimeError, "mock generation error"):
            self.driver.generate(self.record, timeout=1)
        stubs["cleanup"].assert_called_once_with(self.record)
        stubs["send"].click.assert_called_once()
        self.assertFalse(any(call.args[0] == "succeeded" for call in self.emit.call_args_list))

    def test_keyboard_interrupt_still_attempts_chat_cleanup(self):
        stack, stubs = self.generation_stubs(wait=KeyboardInterrupt())
        with stack, self.assertRaises(KeyboardInterrupt):
            self.driver.generate(self.record, timeout=1)
        stubs["cleanup"].assert_called_once_with(self.record)
        stubs["send"].click.assert_called_once()

    def test_cleanup_failure_does_not_remove_downloaded_files_or_emit_success(self):
        image = self.store.path_for(self.record["id"]).parent / "saved-image.png"
        image.write_bytes(b"an already saved file is retained")

        def downloaded(record, *_):
            record.update(status="succeeded", files=[{"path": str(image)}])
            self.store.save(record)

        stack, stubs = self.generation_stubs(wait=downloaded, cleanup=gemini_web.ChatCleanupError("mock delete failed"))
        with stack, self.assertRaisesRegex(gemini_web.ChatCleanupError, "mock delete failed"):
            self.driver.generate(self.record, timeout=1)
        self.assertTrue(image.is_file())
        self.assertEqual(self.record["status"], "succeeded")
        self.assertEqual(self.record["files"], [{"path": str(image)}])
        self.assertFalse(any(call.args[0] == "succeeded" for call in self.emit.call_args_list))

    def test_unverified_new_chat_never_reaches_composer_or_submission(self):
        with patch.object(self.driver, "_new_chat", side_effect=RuntimeError("existing chat is not blank")), \
             patch.object(self.driver, "_editor") as editor, \
             patch.object(self.driver, "_control") as control, \
             patch.object(self.driver, "cleanup") as cleanup:
            with self.assertRaisesRegex(RuntimeError, "not blank"):
                self.driver.generate(self.record, timeout=1)
        editor.assert_not_called()
        control.assert_not_called()
        cleanup.assert_called_once_with(self.record)

    def test_already_deleted_cleanup_never_touches_the_browser(self):
        self.owned_record(status="succeeded")
        self.record["chat_cleanup"] = {"status": "deleted"}
        with patch.object(self.driver, "_delete_task_chat") as delete:
            self.driver.cleanup(self.record)
        delete.assert_not_called()
        self.session.navigate.assert_not_called()
        self.page.get_by_role.assert_not_called()

    def test_pre_submission_without_chat_requires_no_deletion(self):
        with patch.object(self.driver, "_delete_task_chat") as delete:
            self.driver.cleanup(self.record)
        self.assertEqual(self.record["chat_cleanup"]["status"], "not_created")
        delete.assert_not_called()

    def test_submitted_without_chat_url_is_not_falsely_marked_deleted(self):
        self.record.update(status="submitted", new_chat_verified=True)
        with patch.object(self.driver, "_delete_task_chat") as delete:
            with self.assertRaises(gemini_web.ChatCleanupError):
                self.driver.cleanup(self.record)
        self.assertEqual(self.record["chat_cleanup"]["status"], "failed")
        delete.assert_not_called()

    def test_login_loss_after_submission_without_url_still_requires_cleanup(self):
        self.record.update(status="submitted", new_chat_verified=True,
                           submitted_prompt="画一只猫")
        self.page.url = "https://gemini.google.com/app"
        self.driver._record_error(self.record, gemini_web.LoginRequired("mock session expired"))
        with patch.object(self.driver, "_delete_task_chat") as delete:
            with self.assertRaises(gemini_web.ChatCleanupError):
                self.driver.cleanup(self.record)
        self.assertEqual(self.record["chat_cleanup"]["status"], "failed")
        delete.assert_not_called()

    def test_cleanup_failure_is_saved_separately_from_download_result(self):
        self.owned_record(status="succeeded")
        self.record["files"] = [{"path": "local-image.png"}]
        with patch.object(self.driver, "_delete_task_chat", side_effect=RuntimeError("not allowed")):
            with self.assertRaises(gemini_web.ChatCleanupError):
                self.driver.cleanup(self.record)
        saved = self.store.load(self.record["id"])
        self.assertEqual(saved["status"], "succeeded")
        self.assertEqual(saved["files"], [{"path": "local-image.png"}])
        self.assertEqual(saved["chat_cleanup"]["status"], "failed")

    def test_cleanup_rejects_offsite_or_generic_chat_urls_before_deleting(self):
        for url in ["https://gemini.google.com/app", "http://gemini.google.com/app/chat123",
                    "https://gemini.google.com.attacker.example/app/chat123"]:
            with self.subTest(url=url):
                self.owned_record()
                self.record["chat_url"] = url
                with patch.object(self.driver, "_delete_task_chat") as delete:
                    with self.assertRaises(gemini_web.ChatCleanupError):
                        self.driver.cleanup(self.record)
                delete.assert_not_called()

    def test_validate_task_chat_refuses_a_different_current_chat(self):
        self.owned_record()
        self.page.url = "https://gemini.google.com/app/another-chat"
        with self.assertRaises((RuntimeError, ValueError)):
            self.driver._validate_task_chat(self.record)
        self.page.get_by_role.assert_not_called()

    def sidebar_menu_fixture(self, *, own_button=None):
        self.owned_record()
        self.page.get_by_role.return_value.all.return_value = []
        link, own_row, shared_list, unrelated_button = [MagicMock() for _ in range(4)]
        self.page.locator.return_value = link
        link.count.return_value = 1
        link.evaluate.return_value = ["/app/chat123"]
        link.get_by_role.return_value.all.return_value = []
        link.locator.return_value = own_row
        own_row.evaluate.return_value = [self.record["chat_url"]]
        own_row.get_by_role.return_value.all.return_value = [own_button] if own_button else []
        own_row.locator.return_value = shared_list
        shared_list.evaluate.return_value = ["/app/chat123", "/app/unrelated-chat"]
        shared_list.get_by_role.return_value.all.return_value = [unrelated_button]
        unrelated_button.is_visible.return_value = True
        if own_button is not None:
            own_button.is_visible.return_value = True
        return link, own_row, shared_list, unrelated_button

    def test_chat_without_own_menu_never_clicks_neighbor_menu_in_shared_list(self):
        link, _, shared_list, unrelated_button = self.sidebar_menu_fixture()
        with self.assertRaisesRegex(gemini_web.ChatCleanupError, "没有找到本任务聊天的菜单按钮"):
            self.driver._open_chat_menu(self.record)
        link.hover.assert_called_once()
        shared_list.evaluate.assert_called_once()
        shared_list.get_by_role.assert_not_called()
        unrelated_button.click.assert_not_called()

    def test_sidebar_menu_with_unique_target_row_still_opens_its_own_menu(self):
        own_button = MagicMock()
        _, _, shared_list, unrelated_button = self.sidebar_menu_fixture(own_button=own_button)
        self.driver._open_chat_menu(self.record)
        own_button.click.assert_called_once()
        shared_list.evaluate.assert_not_called()
        unrelated_button.click.assert_not_called()

    def test_unique_chat_header_menu_does_not_require_sidebar_lookup(self):
        header = MagicMock()
        header.is_visible.return_value = True
        menu_locator, header_locator = MagicMock(), MagicMock()
        menu_locator.all.return_value = []
        header_locator.all.return_value = [header]
        self.page.get_by_role.side_effect = lambda role, **kwargs: (
            menu_locator if role == "menu" else header_locator
        )
        self.driver._open_chat_menu(self.record)
        header.click.assert_called_once()
        self.page.locator.assert_not_called()

    def test_deleted_chat_requires_explicit_missing_notice_without_user_query(self):
        self.owned_record(status="succeeded")
        self.page.url = "https://gemini.google.com/app"
        self.page.locator.return_value.count.return_value = 0
        with patch.object(self.driver, "_missing_chat_notice", return_value=True), \
             patch.object(self.driver, "_prompt_matches", return_value=False):
            evidence = self.driver._verify_chat_deleted(self.record)
        self.assertEqual(evidence, {"evidence": "chat_not_found"})
        self.session.navigate.assert_called_once_with(self.record["chat_url"])
        self.session.ensure_login.assert_called_once_with(60)

    def test_disappeared_sidebar_without_missing_notice_is_not_deletion_proof(self):
        self.owned_record(status="succeeded")
        self.page.url = "https://gemini.google.com/app"
        self.page.locator.return_value.count.return_value = 0
        with patch.object(gemini_web.time, "monotonic", side_effect=[0, 0, 0, 0, 31]), \
             patch.object(self.driver, "_missing_chat_notice", return_value=False), \
             patch.object(self.driver, "_prompt_matches", return_value=False):
            with self.assertRaisesRegex(gemini_web.ChatCleanupError, "明确的聊天不存在提示"):
                self.driver._verify_chat_deleted(self.record)

    def test_unverified_page_url_is_never_adopted_as_task_chat(self):
        self.record["status"] = "submitting"
        self.page.url = "https://gemini.google.com/app/some-old-chat"
        self.driver._remember_url(self.record)
        self.assertIsNone(self.record["chat_url"])

    def test_timeout_preserves_task_chat_url_in_durable_record(self):
        self.owned_record()
        with patch.object(gemini_web.time, "monotonic", side_effect=[0, 0, 0, 0, 2]), \
             patch.object(self.driver, "_blocked_reason", return_value=None), \
             patch.object(self.driver, "_generated_images", return_value=[]), \
             patch.object(self.driver, "_control", return_value=None):
            with self.assertRaises(gemini_web.GenerationTimeout):
                self.driver._wait_and_download(self.record, timeout=1, baseline=set())
        restored = self.store.load(self.record["id"])
        self.assertEqual(restored["status"], "timed_out")
        self.assertEqual(restored["chat_url"], "https://gemini.google.com/app/chat123")

    def test_corrupt_native_download_is_not_reported_as_success(self):
        self.owned_record()
        image = MagicMock()
        button = MagicMock()
        button.is_visible.return_value = True
        card = image.locator.return_value
        card.evaluate.return_value = "div"
        card.locator.return_value.evaluate_all.return_value = 1
        card.get_by_role.return_value.all.return_value = [button]
        download = MagicMock()
        download.save_as.side_effect = lambda path: Path(path).write_bytes(b"broken image payload")
        pending = MagicMock()
        pending.value = download
        self.page.expect_download.return_value.__enter__.return_value = pending
        with self.assertRaisesRegex(ValueError, "图片校验失败"):
            self.driver._download(self.record, image)
        button.click.assert_called_once()
        self.assertEqual(self.store.load(self.record["id"])["status"], "download_failed")
        self.assertEqual(self.record["files"], [])
        self.assertFalse(any(call.args[0] == "succeeded" for call in self.emit.call_args_list))

    def test_ambiguous_download_buttons_fail_without_global_fallback(self):
        image = MagicMock()
        card = image.locator.return_value
        card.evaluate.return_value = "div"
        card.locator.return_value.evaluate_all.return_value = 1
        buttons = [MagicMock(), MagicMock()]
        for button in buttons:
            button.is_visible.return_value = True
        card.get_by_role.return_value.all.return_value = buttons
        with self.assertRaisesRegex(RuntimeError, "没有找到对应媒体的原生下载按钮"):
            self.driver._download(self.record, image)
        self.page.get_by_role.assert_not_called()
        self.page.expect_download.assert_not_called()
        for button in buttons:
            button.click.assert_not_called()

    def test_multiple_assistant_responses_are_not_silently_reused(self):
        class TwoResponses:
            def count(self):
                return 2

            @property
            def last(self):
                raise AssertionError("多条回复时不得选择最后一条")

        self.page.locator.return_value = TwoResponses()
        with self.assertRaisesRegex(RuntimeError, "多条回复"):
            self.driver._generated_images(set())
        self.page.expect_download.assert_not_called()

    def test_refusal_classifier_matches_zh_en_and_excludes_quota_or_generating_status(self):
        refusals = [
            "我只是一个语言模型，无法为你提供这方面的帮助。",
            "我只是一個語言模型，無法為你提供這方面的幫助。",
            "作为一个大语言模型，我无法处理这项请求。",
            "抱歉，我无法为你生成这类内容，它违反了安全政策。",
            "I'm just a language model and can't help with that.",
            "I'm a text-based AI, and that is outside of my capabilities.",
            "Sorry, I cannot fulfill this request because it violates safety guidelines.",
        ]
        for text in refusals:
            with self.subTest(refusal=text):
                self.assertTrue(gemini_web.is_refusal_response(text))

        non_refusals = [
            "您已达到今日图片生成上限，请明天再试。",
            "正在为你生成视频，这可能需要 2 分钟，请稍候...",
            "好的，我来为你生成一张像素图。",
            "文件大小超出限制，无法上传。",
        ]
        for text in non_refusals:
            with self.subTest(non_refusal=text):
                self.assertFalse(gemini_web.is_refusal_response(text))

    def test_language_model_refusal_fails_fast_with_mode_and_preserves_refused_status(self):
        self.owned_record()
        self.record["media_type"] = "video"
        self.record["video_mode"] = "prompt_request"
        element = MagicMock()
        element.is_visible.return_value = True
        element.inner_text.return_value = "我只是一个语言模型，无法为你提供这方面的帮助。"
        self.page.locator.return_value.all.return_value = [element]
        self.page.locator.return_value.count.return_value = 0
        with patch.object(self.driver, "_control", return_value=None):
            with self.assertRaises(gemini_web.MediaRefusedError) as raised:
                self.driver._wait_and_download(self.record, timeout=600, baseline=set())
        self.assertIn("我只是一个语言模型", str(raised.exception))
        self.assertIn("prompt_request", str(raised.exception))
        restored = self.store.load(self.record["id"])
        self.assertEqual(restored["status"], "refused")
        self.assertEqual(restored["response_text"], "我只是一个语言模型，无法为你提供这方面的帮助。")
        self.assertTrue(any(call.args[0] == "media_refused" for call in self.emit.call_args_list))

    def test_streaming_refusal_waits_for_stop_to_clear_to_capture_full_message(self):
        self.owned_record()
        self.record["image_mode"] = "tools_image_mode"
        element = MagicMock()
        element.is_visible.return_value = True
        texts = iter([
            "我只是一个语言模型",
            "我只是一个语言模型，无法为你提供这方面的帮助。",
        ])
        element.inner_text.side_effect = lambda: next(texts)
        self.page.locator.return_value.all.return_value = [element]
        self.page.locator.return_value.count.return_value = 0
        stop_button = MagicMock()
        with patch.object(self.driver, "_control", side_effect=[stop_button, None]), \
             patch.object(gemini_web.time, "monotonic", side_effect=[0, 0, 1, 2]):
            with self.assertRaises(gemini_web.MediaRefusedError) as raised:
                self.driver._wait_and_download(self.record, timeout=300, baseline=set())
        self.assertIn("无法为你提供这方面的帮助", str(raised.exception))
        self.assertEqual(self.store.load(self.record["id"])["status"], "refused")

    def _mock_text_only_scope(
        self, text: str, *, has_action=True, has_spinner=False, video_count=0,
        images=None, holders=None,
    ):
        scope = MagicMock()
        scope.is_visible.return_value = True
        scope.inner_text.return_value = text

        spinner_loc = MagicMock()
        if has_spinner:
            spinner = MagicMock()
            spinner.is_visible.return_value = True
            spinner_loc.all.return_value = [spinner]
        else:
            spinner_loc.all.return_value = []

        video_loc = MagicMock()
        video_loc.count.return_value = video_count

        holder_loc = MagicMock()
        holder_loc.all.return_value = holders or []

        img_loc = MagicMock()
        img_loc.all.return_value = images or []

        def scope_locator(selector):
            if "progressbar" in selector:
                return spinner_loc
            if selector == "video":
                return video_loc
            if "generated-image" in selector:
                return holder_loc
            if selector == "img":
                return img_loc
            return MagicMock()

        scope.locator.side_effect = scope_locator

        responses = MagicMock()
        responses.count.return_value = 1
        responses.last = scope
        self.page.locator.return_value = responses
        action_button = MagicMock() if has_action else None
        return scope, action_button

    def test_completed_text_only_response_fails_fast_after_settle_window(self):
        self.owned_record()
        self.record["image_mode"] = "tools_image_mode"
        _, action_button = self._mock_text_only_scope("请问您希望这个角色穿什么颜色的衣服？\n复制")

        def control(pattern, scope=None):
            if pattern is gemini_web.RESPONSE_ACTION:
                return action_button
            return None

        # Calls to monotonic: deadline(0), loop1(0), text1(1), report1(1), next_report(1),
        # loop2(5), text2(5), report2(5), loop3(10), text3(10) -> triggers fail-fast at t=10 (>= 8s, 3 polls).
        times = [0, 0, 1, 1, 1, 5, 5, 5, 10, 10]
        with patch.object(self.driver, "_blocked_reason", return_value=None), \
             patch.object(self.driver, "_generated_images", return_value=[]), \
             patch.object(self.driver, "_control", side_effect=control), \
             patch.object(gemini_web.time, "monotonic", side_effect=times):
            with self.assertRaises(gemini_web.TextOnlyResponseError) as raised:
                self.driver._wait_and_download(self.record, timeout=300, baseline=set())
        self.assertIn("请问您希望这个角色穿什么颜色的衣服", str(raised.exception))
        restored = self.store.load(self.record["id"])
        self.assertEqual(restored["status"], "text_only")
        self.assertEqual(restored["response_text"], "请问您希望这个角色穿什么颜色的衣服？")
        self.assertTrue(any(call.args[0] == "text_only_response" for call in self.emit.call_args_list))

    def test_generating_status_or_pending_media_never_false_triggers_text_only(self):
        pending_img = MagicMock()
        pending_img.is_visible.return_value = True
        pending_img.evaluate.return_value = {"src": "blob:new", "complete": False, "w": 0, "h": 0}

        cases = [
            ("generating_text", {"text": "正在为你生成视频，这可能需要 2 分钟，请稍候..."}),
            ("intro_text", {"text": "好的，我来为你生成一张角色像素图。"}),
            ("loading_spinner", {"text": "请等待处理", "has_spinner": True}),
            ("pending_video", {"text": "视频准备中", "video_count": 1}),
            ("pending_image", {"text": "图片卡片", "images": [pending_img]}),
            ("no_action_bar", {"text": "请问您想画什么？", "has_action": False}),
            ("only_toolbar_label", {"text": "复制\n好回答"}),
        ]
        for name, kwargs in cases:
            with self.subTest(case=name):
                _, action_button = self._mock_text_only_scope(**kwargs)
                with patch.object(
                    self.driver, "_control",
                    side_effect=lambda pattern, scope=None: action_button if pattern is gemini_web.RESPONSE_ACTION else None,
                ):
                    self.assertIsNone(self.driver._completed_text_only_response(set(), is_video=True))

    def test_refused_and_text_only_statuses_can_capture_chat_url_for_cleanup(self):
        for status in ("refused", "text_only"):
            with self.subTest(status=status):
                record = self.store.create("画一只猫", self.root / "profile")
                record.update(
                    status=status,
                    new_chat_verified=True,
                    submitted_prompt="画一只猫",
                )
                self.page.url = "https://gemini.google.com/app/refusedchat123"
                with patch.object(self.driver, "_prompt_matches", return_value=True):
                    self.driver._remember_url(record)
                self.assertEqual(record["chat_url"], "https://gemini.google.com/app/refusedchat123")

    def test_prompt_is_submitted_verbatim_without_prefix(self):
        raw_prompt = "第一行  \r\n\r\n第二行\r\n"
        for media_type, has_ref in [("image", False), ("image", True), ("video", True)]:
            with self.subTest(media_type=media_type, has_ref=has_ref):
                self.page.keyboard.insert_text.reset_mock()
                record = self.store.create(raw_prompt, self.root / "profile")
                record["media_type"] = media_type
                record["references"] = [{"path": "ref.png"}] if has_ref else []

                def downloaded(rec, *_):
                    rec.update(status="succeeded", files=[{"path": "out.bin"}])
                    self.store.save(rec)

                stack, stubs = self.generation_stubs(wait=downloaded)
                with stack, \
                     patch.object(self.driver, "_upload_references"), \
                     patch.object(self.driver, "_select_video_mode", return_value="tools_video_mode"), \
                     patch.object(self.driver, "_ready_send", return_value=stubs["send"]):
                    self.driver.generate(record, timeout=1)
                self.assertEqual(record["submitted_prompt"], raw_prompt)
                self.page.keyboard.insert_text.assert_called_once_with(raw_prompt)
                stubs["editor"].return_value.fill.assert_not_called()

    def test_no_tool_mode_skips_media_tool_selection(self):
        record = self.store.create("原样视频提示词", self.root / "profile")
        record.update(media_type="video", references=[{"path": "ref.png"}], no_tool=True)

        def downloaded(rec, *_):
            rec.update(status="succeeded", files=[{"path": "video.mp4"}])
            self.store.save(rec)

        stack, stubs = self.generation_stubs(wait=downloaded)
        with stack, \
             patch.object(self.driver, "_upload_references"), \
             patch.object(self.driver, "_select_video_mode") as select_video, \
             patch.object(self.driver, "_ensure_normal_chat_mode", return_value="normal_chat") as normal_mode, \
             patch.object(self.driver, "_ready_send", return_value=stubs["send"]):
            self.driver.generate(record, timeout=1)
        select_video.assert_not_called()
        normal_mode.assert_called_once_with()
        self.assertEqual(record["video_mode"], "normal_chat")
        self.assertEqual(record["submitted_prompt"], "原样视频提示词")

    def test_verify_chat_deleted_accepts_transient_observed_missing_notice(self):
        self.owned_record(status="succeeded")
        self.page.url = "https://gemini.google.com/app"
        self.page.locator.return_value.all.return_value = []
        self.page.locator.return_value.count.return_value = 0
        self.session.context = MagicMock()
        events = []

        def record_init_script(script):
            events.append("init_script")
            self.assertIn("__geminiMissingNotices", script)

        def record_navigate(url):
            events.append(("navigate", url))

        self.session.context.add_init_script.side_effect = record_init_script
        self.session.navigate.side_effect = record_navigate
        self.page.evaluate.side_effect = lambda script: (
            None if "= []" in script else ["无法加载此对话。对话不存在或已被删除。"]
        )
        with patch.object(self.driver, "_prompt_matches", return_value=False):
            evidence = self.driver._verify_chat_deleted(self.record)
        self.assertEqual(evidence, {"evidence": "chat_not_found"})
        self.assertEqual(events, ["init_script", ("navigate", self.record["chat_url"])])

    def test_delete_task_chat_detects_already_absent_from_observed_notice_before_editor(self):
        self.owned_record(status="succeeded")
        self.page.url = "https://gemini.google.com/app"
        self.page.locator.return_value.all.return_value = []
        self.page.locator.return_value.count.return_value = 0
        self.page.evaluate.side_effect = lambda script: (
            None if "= []" in script else ["Conversation doesn't exist or has been deleted."]
        )
        with patch.object(self.driver, "_editor") as editor:
            evidence = self.driver._delete_task_chat(self.record)
        self.assertEqual(evidence, {"evidence": "chat_not_found", "already_absent": True})
        editor.assert_not_called()

    def test_unrelated_observed_notices_do_not_satisfy_missing_chat_check(self):
        self.page.locator.return_value.all.return_value = []
        self.page.evaluate.return_value = ["已复制链接", "对话已更新"]
        self.assertFalse(self.driver._missing_chat_notice())

    def test_verify_chat_deleted_uses_fresh_tab_with_real_browser_session(self):
        import browser_session

        session = browser_session.BrowserSession(self.root / "profile")
        original_page = MagicMock()
        original_page.url = "https://gemini.google.com/app"
        fresh_tab = MagicMock()
        fresh_tab.url = "https://gemini.google.com/app"
        fresh_tab.is_closed.return_value = False
        fresh_tab.locator.return_value.all.return_value = []
        fresh_tab.locator.return_value.count.return_value = 0
        fresh_tab.evaluate.side_effect = lambda script: (
            None if "= []" in script else ["无法加载此对话。对话不存在或已被删除。"]
        )
        session.page = original_page
        session.context = MagicMock()
        session.context.new_page.return_value = fresh_tab
        driver = gemini_web.GeminiImages(session, self.store)
        self.owned_record(status="succeeded")
        with patch.object(session, "navigate") as navigate, \
             patch.object(session, "ensure_login", return_value=True) as ensure_login, \
             patch.object(driver, "_prompt_matches", return_value=False):
            evidence = driver._verify_chat_deleted(self.record)
        self.assertEqual(evidence, {"evidence": "chat_not_found"})
        session.context.new_page.assert_called_once()
        session.context.add_init_script.assert_called_once()
        navigate.assert_called_once_with(self.record["chat_url"])
        ensure_login.assert_called_once_with(60)
        fresh_tab.close.assert_called_once()
        self.assertIs(session.page, original_page)
        self.assertIs(driver.page, original_page)

    def test_missing_chat_notice_ignores_detaching_snackbar_timeout(self):
        vanishing = MagicMock()
        vanishing.is_visible.return_value = True
        vanishing.inner_text.side_effect = gemini_web.BrowserTimeoutError("Timeout 1000ms exceeded")
        matching = MagicMock()
        matching.is_visible.return_value = True
        matching.inner_text.return_value = "无法加载此对话。对话不存在或已被删除。"
        self.page.evaluate.return_value = []
        self.page.locator.return_value.all.return_value = [vanishing, matching]
        self.assertTrue(self.driver._missing_chat_notice())
        vanishing.inner_text.assert_called_once_with(timeout=1000)

    def test_missing_chat_notice_prefers_observed_notices_over_live_dom_timeout(self):
        vanishing = MagicMock()
        vanishing.is_visible.return_value = True
        vanishing.inner_text.side_effect = gemini_web.BrowserTimeoutError("Timeout 1000ms exceeded")
        self.page.evaluate.return_value = ["无法加载此对话。对话不存在或已被删除。"]
        self.page.locator.return_value.all.return_value = [vanishing]
        self.assertTrue(self.driver._missing_chat_notice())
        vanishing.inner_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
