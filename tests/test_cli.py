"""Offline CLI tests: local results, isolated generation, and chat cleanup."""

from __future__ import annotations

import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "gemini-browser" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import gemini_browser
from browser_smoke import video_fixture_bytes
from local_state import RunStore, verify_image, verify_video


class CLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data_dir = self.root / "data"
        self.output_dir = self.root / "outputs"
        self.profile = self.data_dir / "profiles" / "default"
        self.options = ["--data-dir", str(self.data_dir), "--output-dir", str(self.output_dir)]

    def tearDown(self):
        self.temporary.cleanup()

    def invoke(self, arguments, session_factory=None, driver_class=None):
        factory = session_factory or MagicMock()
        driver = driver_class or MagicMock()
        module = types.ModuleType("gemini_web")
        module.GeminiImages = driver
        with patch.object(gemini_browser, "BrowserSession", factory), \
             patch.object(gemini_browser, "emit") as events, \
             patch.dict(sys.modules, {"gemini_web": module}), \
             patch("sys.stdout", new=io.StringIO()):
            result = gemini_browser.main(arguments)
        return result, factory, driver, events

    def test_common_options_work_before_or_after_command(self):
        for command in ["login", "status", "image", "video", "result", "cleanup"]:
            extra = {"login": [], "status": [], "image": ["--prompt", "一只猫"],
                     "video": ["--prompt", "一只猫动起来", "--reference", "cat.png"],
                     "result": ["run123"], "cleanup": ["run123"]}[command]
            supplied = ["--profile", "my-profile", "--proxy", "http://127.0.0.1:7897", *self.options]
            with self.subTest(command=command, position="before"):
                args = gemini_browser.parser_for_cli().parse_args([*supplied, command, *extra])
                self.assertEqual(args.profile, "my-profile")
                self.assertEqual(args.data_dir, self.data_dir)
                self.assertEqual(args.output_dir, self.output_dir)
                self.assertEqual(args.proxy, "http://127.0.0.1:7897")
            with self.subTest(command=command, position="after"):
                args = gemini_browser.parser_for_cli().parse_args([command, *extra, *supplied])
                self.assertEqual(args.profile, "my-profile")
                self.assertEqual(args.data_dir, self.data_dir)
                self.assertEqual(args.output_dir, self.output_dir)
                self.assertEqual(args.proxy, "http://127.0.0.1:7897")

    def saved_image_record(self, *, status="succeeded", profile=None):
        image = self.root / "cat.png"
        Image.new("RGB", (12, 16)).save(image)
        store = RunStore(self.output_dir)
        record = store.create("a cat", profile or self.profile)
        record.update(status=status, files=[verify_image(image)],
                      chat_url="https://gemini.google.com/app/abc123")
        store.save(record)
        return record

    def test_resume_command_has_been_removed(self):
        with patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                gemini_browser.parser_for_cli().parse_args(["resume", "old-run"])
        self.assertEqual(raised.exception.code, 2)

    def test_workflow_command_and_workflows_dir_have_been_removed(self):
        for argv in [
            ["workflow", "list"],
            ["--workflows-dir", "workflows", "status"],
        ]:
            with self.subTest(argv=argv):
                with patch("sys.stderr", new=io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        gemini_browser.parser_for_cli().parse_args(argv)
                self.assertEqual(raised.exception.code, 2)

    def test_result_validates_local_files_without_profile_or_browser(self):
        record = self.saved_image_record(status="failed", profile=self.root / "other-profile")
        result, factory, driver, events = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 0)
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertEqual(events.call_args.args, ("result",))
        self.assertTrue(events.call_args.kwargs["local_only"])
        self.assertEqual(RunStore(self.output_dir).load(record["id"]), record)

    def test_result_without_files_fails_without_browser_or_record_mutation(self):
        record = RunStore(self.output_dir).create("a cat", self.profile)
        result, factory, driver, events = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 1)
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertIn("没有已保存的本地图片", events.call_args.kwargs["message"])
        self.assertEqual(RunStore(self.output_dir).load(record["id"]), record)

    def test_result_rejects_corrupt_file_without_opening_browser(self):
        record = self.saved_image_record()
        Path(record["files"][0]["path"]).write_bytes(b"corrupt")
        result, factory, driver, _ = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 1)
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertEqual(RunStore(self.output_dir).load(record["id"]), record)

    def test_result_rejects_replaced_valid_image_without_mutating_record(self):
        record = self.saved_image_record()
        Image.new("RGB", (12, 16), "blue").save(record["files"][0]["path"])
        result, factory, driver, events = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 1)
        self.assertIn("本地文件已改变", events.call_args.kwargs["message"])
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertEqual(RunStore(self.output_dir).load(record["id"]), record)

    def test_result_accepts_legacy_file_record_without_hash(self):
        record = self.saved_image_record()
        record["files"][0].pop("sha256")
        RunStore(self.output_dir).save(record)
        result, factory, driver, events = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 0)
        self.assertEqual(events.call_args.kwargs["files"][0]["sha256"],
                         verify_image(record["files"][0]["path"])["sha256"])
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertEqual(RunStore(self.output_dir).load(record["id"]), record)

    def test_invalid_timeouts_fail_before_browser_or_task_creation(self):
        for command, extra in [("login", []), ("image", ["--prompt", "a cat"]),
                               ("video", ["--prompt", "a cat", "--reference", "cat.png"])]:
            for timeout in ["nan", "inf", "-inf", "0", "-1"]:
                with self.subTest(command=command, timeout=timeout):
                    factory = MagicMock()
                    with patch("sys.stderr", new=io.StringIO()):
                        with self.assertRaises(SystemExit) as raised:
                            self.invoke([*self.options, command, *extra, f"--timeout={timeout}"],
                                        session_factory=factory)
                    self.assertEqual(raised.exception.code, 2)
                    factory.assert_not_called()
                    self.assertFalse(self.output_dir.exists())

    def test_cleanup_only_calls_cleanup_without_generating(self):
        record = self.saved_image_record()
        driver = MagicMock()

        def clean(record):
            record["chat_cleanup"] = {"status": "deleted"}
            RunStore(self.output_dir).save(record)

        driver.return_value.cleanup.side_effect = clean
        result, factory, driver, events = self.invoke(
            [*self.options, "cleanup", record["id"]], driver_class=driver,
        )
        self.assertEqual(result, 0)
        driver.return_value.cleanup.assert_called_once()
        driver.return_value.generate.assert_not_called()
        driver.return_value.resume.assert_not_called()
        factory.return_value.__exit__.assert_called_once()

    def test_image_reference_argument_is_optional_and_repeatable(self):
        parser = gemini_browser.parser_for_cli()
        plain = parser.parse_args(["image", "--prompt", "a cat"])
        self.assertEqual(plain.reference, [])
        self.assertEqual(plain.timeout, 300)
        referenced = parser.parse_args([
            "image", "--prompt", "a cat", "--reference", "one.png", "--reference", "two.jpg",
        ])
        self.assertEqual(referenced.reference, [Path("one.png"), Path("two.jpg")])

    def test_video_requires_reference_and_uses_600_second_default(self):
        parser = gemini_browser.parser_for_cli()
        with patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["video", "--prompt", "a cat moving"])
        self.assertEqual(raised.exception.code, 2)
        args = parser.parse_args([
            "video", "--prompt-file", "motion.txt", "--reference", "cat.png",
            "--reference", "background.png",
        ])
        self.assertEqual(args.timeout, 600)
        self.assertEqual(args.prompt_file, Path("motion.txt"))
        self.assertEqual(args.reference, [Path("cat.png"), Path("background.png")])

    def test_invalid_references_never_open_browser_or_create_task(self):
        corrupt = self.root / "broken.png"
        corrupt.write_bytes(b"not a reference image")
        for command in ["image", "video"]:
            for path in [self.root / "missing.png", corrupt]:
                with self.subTest(command=command, path=path.name):
                    result, factory, driver, _ = self.invoke([
                        *self.options, command, "--prompt", "a cat", "--reference", str(path),
                    ])
                    self.assertEqual(result, 1)
                    factory.assert_not_called()
                    driver.assert_not_called()
                    self.assertFalse(self.output_dir.exists())

    def test_valid_references_and_media_type_are_persisted_before_generation(self):
        reference = self.root / "reference.png"
        Image.new("RGB", (32, 48), "green").save(reference)
        for command, timeout in [("image", 300), ("video", 600)]:
            with self.subTest(command=command):
                result, _, driver, _ = self.invoke([
                    *self.options, command, "--prompt", "a cat", "--reference", str(reference),
                ])
                self.assertEqual(result, 0)
                record, passed_timeout = driver.return_value.generate.call_args.args
                self.assertEqual(passed_timeout, timeout)
                self.assertEqual(record["media_type"], command)
                self.assertEqual(record["references"], [verify_image(reference)])
                self.assertTrue(Path(record["references"][0]["path"]).is_absolute())
                persisted = RunStore(self.output_dir).load(record["id"])
                self.assertEqual(persisted["media_type"], command)
                self.assertEqual(persisted["references"], record["references"])

    def test_text_to_image_keeps_empty_references_and_image_type(self):
        result, _, driver, _ = self.invoke([*self.options, "image", "--prompt", "a cat"])
        self.assertEqual(result, 0)
        record, _ = driver.return_value.generate.call_args.args
        self.assertEqual(record["media_type"], "image")
        self.assertEqual(record["references"], [])

    def test_result_dispatches_video_validation_locally(self):
        path = self.root / "clip.mp4"
        path.write_bytes(b"mock only; validation dispatch tested separately")
        store = RunStore(self.output_dir)
        record = store.create("a moving cat", self.profile)
        record.update(status="succeeded", media_type="video", files=[{"path": str(path)}],
                      chat_cleanup={"status": "deleted"})
        store.save(record)
        metadata = {"path": str(path), "media_type": "video", "format": "MP4"}
        with patch("local_state.verify_media", return_value=metadata, create=True) as verify:
            result, factory, driver, events = self.invoke([*self.options, "result", record["id"]])
        self.assertEqual(result, 0)
        verify.assert_called_once_with(str(path), "video")
        factory.assert_not_called()
        driver.assert_not_called()
        self.assertEqual(events.call_args.kwargs["files"], [metadata])
        self.assertEqual(events.call_args.kwargs["media_type"], "video")

    def test_video_cleanup_failure_preserves_generated_video_metadata(self):
        driver = MagicMock()
        reference = self.root / "reference.png"
        Image.new("RGB", (24, 32)).save(reference)

        def fail_during_cleanup(record, timeout):
            path = self.root / "saved-video.mp4"
            path.write_bytes(b"mock generated video")
            record.update(status="succeeded", files=[{"path": str(path), "media_type": "video"}],
                          chat_cleanup={"status": "failed"})
            RunStore(self.output_dir).save(record)
            raise RuntimeError("mock video saved but deletion failed")

        driver.return_value.generate.side_effect = fail_during_cleanup
        result, _, _, events = self.invoke([
            *self.options, "video", "--prompt", "a moving cat", "--reference", str(reference),
        ], driver_class=driver)
        self.assertEqual(result, 1)
        run_id = events.call_args.kwargs["run_id"]
        restored = RunStore(self.output_dir).load(run_id)
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["media_type"], "video")
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")
        self.assertEqual(Path(restored["files"][0]["path"]).read_bytes(), b"mock generated video")
        self.assertFalse(any(call.args[0] == "succeeded" for call in events.call_args_list))

    def test_cleanup_completed_states_return_locally_without_redeleting(self):
        for state in ["deleted", "not_created"]:
            with self.subTest(state=state):
                record = self.saved_image_record(profile=self.root / "different-profile")
                record.update(chat_url=None, chat_cleanup={"status": state})
                RunStore(self.output_dir).save(record)
                result, factory, driver, events = self.invoke([*self.options, "cleanup", record["id"]])
                self.assertEqual(result, 0)
                factory.assert_not_called()
                driver.assert_not_called()
                self.assertTrue(events.call_args.kwargs["already_cleaned"])

    def test_cleanup_missing_chat_url_does_not_open_browser(self):
        record = self.saved_image_record()
        record["chat_url"] = None
        RunStore(self.output_dir).save(record)
        result, factory, driver, _ = self.invoke([*self.options, "cleanup", record["id"]])
        self.assertEqual(result, 1)
        factory.assert_not_called()
        driver.assert_not_called()
        restored = RunStore(self.output_dir).load(record["id"])
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["files"], record["files"])
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")

    def test_cleanup_mismatched_profile_does_not_open_browser(self):
        record = self.saved_image_record(profile=self.root / "other-profile")
        result, factory, _, _ = self.invoke([*self.options, "cleanup", record["id"]])
        self.assertEqual(result, 1)
        factory.assert_not_called()

    def test_cleanup_failure_preserves_saved_image_and_generation_status(self):
        record = self.saved_image_record()
        driver = MagicMock()
        driver.return_value.cleanup.side_effect = RuntimeError("mock delete failed")
        result, factory, _, _ = self.invoke(
            [*self.options, "cleanup", record["id"]], driver_class=driver,
        )
        self.assertEqual(result, 1)
        factory.return_value.__exit__.assert_called_once()
        restored = RunStore(self.output_dir).load(record["id"])
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["files"], record["files"])
        self.assertEqual(verify_image(restored["files"][0]["path"])["sha256"], record["files"][0]["sha256"])
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")

    def test_cleanup_without_deleted_confirmation_is_failure(self):
        record = self.saved_image_record()
        result, _, _, _ = self.invoke([*self.options, "cleanup", record["id"]])
        self.assertEqual(result, 1)
        restored = RunStore(self.output_dir).load(record["id"])
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")

    def test_cleanup_interruption_is_nonzero_and_does_not_suggest_resume(self):
        record = self.saved_image_record()
        driver = MagicMock()
        driver.return_value.cleanup.side_effect = KeyboardInterrupt()
        result, _, _, events = self.invoke(
            [*self.options, "cleanup", record["id"]], driver_class=driver,
        )
        self.assertEqual(result, 130)
        self.assertNotIn("resume", events.call_args.kwargs["message"])
        restored = RunStore(self.output_dir).load(record["id"])
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["files"], record["files"])
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")

    def test_image_does_not_duplicate_driver_success_or_cleanup(self):
        result, _, driver, events = self.invoke([*self.options, "image", "--prompt", "一只猫"])
        self.assertEqual(result, 0)
        driver.return_value.generate.assert_called_once()
        driver.return_value.cleanup.assert_not_called()
        self.assertFalse(any(call.args[0] == "succeeded" for call in events.call_args_list))

    def test_generation_cleanup_failure_preserves_local_success(self):
        driver = MagicMock()

        def fail_during_cleanup(record, timeout):
            image = self.root / "generated.png"
            Image.new("RGB", (24, 32)).save(image)
            record.update(status="succeeded", files=[verify_image(image)], chat_cleanup={"status": "failed"})
            RunStore(self.output_dir).save(record)
            raise RuntimeError("mock image saved but deletion failed")

        driver.return_value.generate.side_effect = fail_during_cleanup
        result, _, _, events = self.invoke(
            [*self.options, "image", "--prompt", "一只猫"], driver_class=driver,
        )
        self.assertEqual(result, 1)
        run_id = events.call_args.kwargs["run_id"]
        restored = RunStore(self.output_dir).load(run_id)
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual(restored["chat_cleanup"]["status"], "failed")
        self.assertEqual(len(restored["files"]), 1)

    def test_generation_failure_after_submit_preserves_uncertain_status(self):
        driver = MagicMock()

        def fail_after_submit(record, timeout):
            record.update(status="submitted", chat_url="https://gemini.google.com/app/abc123")
            RunStore(self.output_dir).save(record)
            raise RuntimeError("mock interrupted after submission")

        driver.return_value.generate.side_effect = fail_after_submit
        result, factory, _, events = self.invoke(
            [*self.options, "image", "--prompt", "一只猫"], driver_class=driver,
        )
        self.assertEqual(result, 1)
        run_id = events.call_args.kwargs["run_id"]
        self.assertEqual(RunStore(self.output_dir).load(run_id)["status"], "submitted")
        driver.return_value.generate.assert_called_once()
        factory.return_value.__exit__.assert_called_once()

    def test_save_as_rejects_existing_directory_before_browser_or_task_creation(self):
        existing_dir = self.root / "target-folder"
        existing_dir.mkdir()
        reference = self.root / "ref.png"
        Image.new("RGB", (24, 24), "green").save(reference)
        for command, extra in [
            ("image", ["--prompt", "画一只猫"]),
            ("video", ["--prompt", "猫动起来", "--reference", str(reference)]),
        ]:
            with self.subTest(command=command):
                factory = MagicMock()
                with patch("sys.stderr", new=io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        self.invoke(
                            [*self.options, command, *extra, "--save-as", str(existing_dir)],
                            session_factory=factory,
                        )
                self.assertEqual(raised.exception.code, 2)
                factory.assert_not_called()
                self.assertFalse(self.output_dir.exists())

    def test_image_save_as_copies_png_and_converts_jpeg_to_png_atomically(self):
        for src_ext, src_fmt, dst_name, expected_fmt, expect_same_hash in [
            (".png", "PNG", "立绘-正.png", "PNG", True),
            (".jpg", "JPEG", "三视图-像素.png", "PNG", False),
        ]:
            with self.subTest(src_fmt=src_fmt, dst_name=dst_name):
                driver = MagicMock()

                def fake_generate(record, timeout):
                    run_dir = RunStore(self.output_dir).path_for(record["id"]).parent
                    generated = run_dir / f"image{src_ext}"
                    Image.new("RGB", (40, 30), "lime").save(generated, format=src_fmt)
                    record.update(
                        status="succeeded",
                        files=[verify_image(generated)],
                        chat_cleanup={"status": "deleted"},
                    )
                    RunStore(self.output_dir).save(record)

                driver.return_value.generate.side_effect = fake_generate
                target_file = self.root / "僵尸-喷吐" / dst_name
                result, _, _, events = self.invoke(
                    [*self.options, "image", "--prompt", "像素角色", "--save-as", str(target_file)],
                    driver_class=driver,
                )
                self.assertEqual(result, 0)
                self.assertTrue(target_file.is_file())
                verified = verify_image(target_file)
                self.assertEqual(verified["format"], expected_fmt)
                self.assertEqual((verified["width"], verified["height"]), (40, 30))

                run_id = [c.kwargs["run_id"] for c in events.call_args_list if c.args[0] == "run_created"][0]
                saved_record = RunStore(self.output_dir).load(run_id)
                self.assertEqual(Path(saved_record["saved_as"]["path"]).resolve(), target_file.resolve())
                self.assertEqual(saved_record["saved_as"]["format"], expected_fmt)
                if expect_same_hash:
                    self.assertEqual(saved_record["saved_as"]["sha256"], saved_record["files"][0]["sha256"])
                    self.assertNotIn("converted_from", saved_record["saved_as"])
                else:
                    self.assertEqual(saved_record["saved_as"]["converted_from"], "JPEG")
                    self.assertEqual(saved_record["files"][0]["format"], "JPEG")

                saved_events = [c for c in events.call_args_list if c.args[0] == "saved_as"]
                self.assertEqual(len(saved_events), 1)
                self.assertEqual(Path(saved_events[0].kwargs["path"]).resolve(), target_file.resolve())

                # Local result query reports saved_as metadata while validating canonical output.
                res_code, res_factory, _, res_events = self.invoke([*self.options, "result", run_id])
                self.assertEqual(res_code, 0)
                res_factory.assert_not_called()
                self.assertEqual(res_events.call_args.kwargs["saved_as"], saved_record["saved_as"])

    def test_video_save_as_copies_verified_video_and_handles_cleanup_failure(self):
        reference = self.root / "三视图-像素.png"
        Image.new("RGB", (32, 32), "lime").save(reference)
        mp4_bytes = video_fixture_bytes()
        driver = MagicMock()

        def fake_video_with_cleanup_failure(record, timeout):
            run_dir = RunStore(self.output_dir).path_for(record["id"]).parent
            generated = run_dir / "video.mp4"
            generated.write_bytes(mp4_bytes)
            record.update(
                status="succeeded",
                files=[verify_video(generated)],
                chat_cleanup={"status": "failed"},
            )
            RunStore(self.output_dir).save(record)
            raise RuntimeError("video saved but chat cleanup failed")

        driver.return_value.generate.side_effect = fake_video_with_cleanup_failure
        target_video = self.root / "僵尸-喷吐" / "行走视频.mp4"
        result, _, _, events = self.invoke(
            [
                *self.options, "video",
                "--reference", str(reference),
                "--prompt", "原地行走循环",
                "--save-as", str(target_video),
            ],
            driver_class=driver,
        )
        # Exit code remains 1 because cleanup failed, while the verified target video is already saved.
        self.assertEqual(result, 1)
        self.assertTrue(target_video.is_file())
        verified = verify_video(target_video)
        run_id = [c.kwargs["run_id"] for c in events.call_args_list if c.args[0] == "run_created"][0]
        restored = RunStore(self.output_dir).load(run_id)
        self.assertEqual(verified["sha256"], restored["files"][0]["sha256"])
        self.assertEqual(Path(restored["saved_as"]["path"]).resolve(), target_video.resolve())

    def test_prompt_file_preserves_verbatim_crlf_and_whitespace(self):
        raw_text = "  首行前导空格\r\n\r\n第二行正文  \r\n"
        prompt_file = self.root / "raw_prompt.txt"
        prompt_file.write_bytes(raw_text.encode("utf-8"))
        result, _, driver, _ = self.invoke([
            *self.options, "image", "--prompt-file", str(prompt_file),
        ])
        self.assertEqual(result, 0)
        record, _ = driver.return_value.generate.call_args.args
        self.assertEqual(record["prompt"], raw_text)
        persisted = RunStore(self.output_dir).load(record["id"])
        self.assertEqual(persisted["prompt"], raw_text)

    def test_whitespace_only_prompt_file_is_rejected(self):
        empty_file = self.root / "blank.txt"
        empty_file.write_bytes(b"  \r\n\t \r\n")
        with patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                self.invoke([*self.options, "image", "--prompt-file", str(empty_file)])
        self.assertEqual(raised.exception.code, 2)

    def test_no_tool_flag_is_persisted_on_record(self):
        reference = self.root / "ref.png"
        Image.new("RGB", (32, 32), "lime").save(reference)
        result, _, driver, _ = self.invoke([
            *self.options, "video", "--reference", str(reference),
            "--prompt", "原样提示词 ", "--no-tool",
        ])
        self.assertEqual(result, 0)
        record, _ = driver.return_value.generate.call_args.args
        self.assertTrue(record.get("no_tool"))
        self.assertEqual(record["prompt"], "原样提示词 ")


if __name__ == "__main__":
    unittest.main()
