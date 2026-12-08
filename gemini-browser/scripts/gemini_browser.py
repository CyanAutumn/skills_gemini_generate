"""Gemini web image and video generation through a visible local CloakBrowser."""

from __future__ import annotations

import argparse
import math
import os
import sys
from pathlib import Path

from account_store import (
    AccountError,
    AccountStore,
    AllAccountsQuotaExhaustedError,
    QuotaExceededError,
    validate_account_name,
)
from browser_session import BrowserSession, LoginRequired, emit, redact
from local_state import (
    RunStore,
    default_data_dir,
    save_media_copy,
    utc_now,
    verify_image,
    verify_saved_files,
    write_json,
)
from playwright.sync_api import Error as BrowserError


class _ExplicitProfileAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "profile_explicit", True)


def common(parser, *, root=False):
    defaults = {
        "profile": "default", "data_dir": default_data_dir(),
        "output_dir": Path(__file__).resolve().parents[2] / "outputs",
    }
    if root:
        parser.set_defaults(profile_explicit=False)
    parser.add_argument("--profile", action=_ExplicitProfileAction,
                        default=defaults["profile"] if root else argparse.SUPPRESS,
                        help="专用浏览器配置 / 独立 userdata 名称（默认 default）")
    parser.add_argument("--account", default=None if root else argparse.SUPPRESS,
                        help="指定单个账号别名（对应独立 userdata 目录），与 --profile 等价")
    parser.add_argument("--data-dir", type=Path, default=defaults["data_dir"] if root else argparse.SUPPRESS,
                        help="私有登录态与多账号数据根目录，默认位于 LOCALAPPDATA")
    parser.add_argument("--output-dir", type=Path, default=defaults["output_dir"] if root else argparse.SUPPRESS,
                        help="图片、视频及任务记录输出目录")
    parser.add_argument("--proxy", default=os.environ.get("GEMINI_BROWSER_PROXY") if root else argparse.SUPPRESS,
                        help="仅本浏览器使用的代理地址，也可设置 GEMINI_BROWSER_PROXY")


def add_switch_options(parser):
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument("--auto-switch", action="store_true",
                        help="额度用完时自动切换到其他可用账号（未指定固定账号时默认开启）")
    switch.add_argument("--no-switch", action="store_true",
                        help="禁用额度用完自动切换账号，仅使用当前选定账号")
    parser.add_argument("--quota-cooldown", type=float, default=None,
                        help="账号额度用完后的本地冷却秒数（默认按页面提示估算或 21600 秒）")


def parser_for_cli():
    parser = argparse.ArgumentParser(description="使用 CloakBrowser 操作 Gemini 网页；不调用 Gemini API。")
    common(parser, root=True)
    commands = parser.add_subparsers(dest="command", required=True)

    login = commands.add_parser("login", help="打开浏览器，按需登录一个或多个账号并保存到独立 userdata")
    common(login)
    login.add_argument("--timeout", type=float, default=900, help="单个账号等待人工登录秒数")
    login.add_argument("--accounts", action="append", default=[], metavar="NAME[,NAME...]",
                       help="指定要依次登录的多个账号别名，支持逗号分隔或重复传入")
    login.add_argument("--count", type=int, default=None,
                       help="按需登录的账号数量（可配合 --add 新增指定数量账号）")
    login.add_argument("--add", action="store_true",
                       help="新增独立 userdata 账号并登录（默认 1 个，可配合 --count N）")
    login.add_argument("--all", action="store_true", dest="login_all",
                       help="依次检查并登录所有已注册启用账号")
    login.add_argument("--skip-logged-in", action="store_true",
                       help="跳过本地已有登录确认记录的账号")
    login.add_argument("-i", "--interactive", action="store_true",
                       help="交互式按需多账号登录：每个账号保存后询问是否继续登录下一个")

    status = commands.add_parser("status", help="检查持久化登录态（不提交生成）")
    common(status)
    status.add_argument("--inspect", action="store_true", help="在私有数据目录保存页面控件和截图")
    status.add_argument("--all", action="store_true", dest="status_all",
                        help="依次检查所有已注册账号的浏览器登录状态")

    account = commands.add_parser("account", help="查看与管理多账号独立 userdata 池及额度冷却状态")
    common(account)
    from account_cli import add_account_commands
    add_account_commands(account, common)

    for media_type, help_text, default_timeout, require_reference in [
        ("image", "提交一次文生图或图生图任务并下载校验", 300, False),
        ("video", "使用参考图片提交一次视频任务并下载校验", 600, True),
    ]:
        generation = commands.add_parser(media_type, help=help_text)
        common(generation)
        prompts = generation.add_mutually_exclusive_group(required=True)
        prompts.add_argument("--prompt", help="完整生成提示词")
        prompts.add_argument("--prompt-file", type=Path, help="UTF-8 提示词文件")
        generation.add_argument("--reference", type=Path, action="append", default=[],
                                required=require_reference, help="参考图片路径，可重复指定")
        generation.add_argument("--timeout", type=float, default=default_timeout,
                                help="生成等待秒数；登录等待另计")
        generation.add_argument("--save-as", type=Path, default=None,
                                help="校验通过后另存为指定文件路径（如目标角色文件夹内），仍保留 outputs 任务记录")
        generation.add_argument("--no-tool", action="store_true",
                                help="不切换图片/视频工具入口，在普通对话中直接发送附件与原样提示词")
        add_switch_options(generation)

    result = commands.add_parser("result", help="仅校验已有任务的本地图片或视频，不打开浏览器")
    common(result)
    result.add_argument("run_id")

    cleanup = commands.add_parser("cleanup", help="仅删除指定任务聊天，不生成图片")
    common(cleanup)
    cleanup.add_argument("run_id")

    return parser


def _parse_accounts_arg(values: list[str]) -> list[str]:
    parsed: list[str] = []
    for raw in values:
        parts = [part.strip() for part in raw.split(",")]
        if any(not part for part in parts):
            raise ValueError("--accounts 中包含空账号名")
        for part in parts:
            parsed.append(validate_account_name(part, "--accounts"))
    return parsed


def _pinned_account(args) -> str | None:
    if args.account is not None:
        return args.account
    if getattr(args, "profile_explicit", False):
        return args.profile
    return None


def _allow_switch(args, pinned_account: str | None) -> bool:
    if getattr(args, "no_switch", False):
        return False
    if getattr(args, "auto_switch", False):
        return True
    return pinned_account is None


def _login_one_account(account_store: AccountStore, account_name: str, args,
                       *, index: int | None = None, total: int | None = None) -> dict:
    profile = account_store.profile_dir(account_name)
    started_payload = {
        "account": account_name,
        "profile_dir": str(profile),
        "user_data_dir": str(profile),
        "message": (
            f"正在打开账号 {account_name} 的独立 userdata 浏览器（第 {index}/{total} 个），请在窗口内完成 Google 登录。"
            if index is not None and total is not None
            else f"正在打开账号 {account_name} 的独立 userdata 浏览器，请在窗口内完成 Google 登录。"
        ),
    }
    if index is not None:
        started_payload["index"] = index
    if total is not None:
        started_payload["total"] = total
    emit("account_login_started", **started_payload)
    with BrowserSession(profile, proxy=args.proxy) as session:
        session.account_name = account_name
        try:
            session.navigate()
        except BrowserError:
            emit("waiting_for_connection", account=account_name,
                 message="连接 Gemini 失败。浏览器保持打开，请检查网络或在窗口内刷新页面；连接成功后可继续登录。")
        session.ensure_login(args.timeout)
        confirmed_at = utc_now()
        write_json(profile / "session-check.json",
                   {"authenticated": True, "last_confirmed_at": confirmed_at})
        account_store.register_login(account_name, confirmed_at=confirmed_at)
        emit("login_saved", account=account_name, profile_dir=str(profile), user_data_dir=str(profile),
             message=f"账号 {account_name} 登录验证通过，正在正常关闭浏览器保存会话。")
    return {"account": account_name, "user_data_dir": str(profile), "confirmed_at": confirmed_at}


def _prompt_next_login_account(account_store: AccountStore, last_account: str) -> str | None:
    total = len(account_store.list_accounts())
    while True:
        sys.stderr.write(
            f"已保存账号 {last_account}（当前共 {total} 个已注册账号）。"
            "是否继续登录下一个账号？输入 y 自动新建，输入账号名指定名称，直接回车或输入 n 结束："
        )
        sys.stderr.flush()
        line = sys.stdin.readline()
        if not line:
            return None
        answer = line.strip()
        if not answer or answer.lower() in {"n", "no", "q", "quit"}:
            return None
        if answer.lower() in {"y", "yes"}:
            return account_store.next_auto_name()
        try:
            return validate_account_name(answer)
        except AccountError as exc:
            sys.stderr.write(f"无效账号名：{exc}\n")
            sys.stderr.flush()


def _execute_login(args, account_store: AccountStore) -> int:
    pinned = _pinned_account(args)
    accounts_list = _parse_accounts_arg(args.accounts) if args.accounts else []
    multi_requested = bool(accounts_list or args.count is not None or args.add or args.login_all or args.interactive)

    if args.interactive and not (accounts_list or pinned or args.count is not None or args.add or args.login_all):
        data = account_store.load()
        if not data["accounts"]:
            if account_store.is_session_confirmed("default"):
                targets = [account_store.next_auto_name()]
            else:
                targets = ["default"]
        else:
            unconfirmed = next(
                (entry["name"] for entry in data["accounts"]
                 if entry.get("enabled", True) and not account_store.is_session_confirmed(entry["name"])),
                None,
            )
            targets = [unconfirmed] if unconfirmed else [account_store.next_auto_name()]
    else:
        targets = account_store.plan_login_accounts(
            accounts=accounts_list or None,
            single_account=pinned,
            count=args.count,
            add=args.add,
            login_all=args.login_all,
            skip_logged_in=args.skip_logged_in,
        )

    logged_in: list[dict] = []
    if targets:
        total = len(targets) if not args.interactive else None
        for idx, account_name in enumerate(targets, 1):
            logged_in.append(_login_one_account(account_store, account_name, args,
                                                index=idx if multi_requested else None, total=total))
    if args.interactive:
        last_name = logged_in[-1]["account"] if logged_in else account_store.default_account_name()
        while True:
            next_name = _prompt_next_login_account(account_store, last_name)
            if not next_name:
                break
            idx = len(logged_in) + 1
            logged_in.append(_login_one_account(account_store, next_name, args, index=idx))
            last_name = next_name

    if multi_requested:
        emit(
            "login_completed",
            accounts=logged_in,
            logged_in_count=len(logged_in),
            total_registered=len(account_store.list_accounts()),
            active_account=account_store.load()["active_account"],
            skipped_all=not logged_in,
        )
    return 0


def _check_single_status(account_store: AccountStore, account_name: str, args,
                         *, multi: bool = False) -> dict:
    profile = account_store.profile_dir(account_name)
    with BrowserSession(profile, proxy=args.proxy) as session:
        session.account_name = account_name
        session.navigate()
        # Allow the app shell and account controls to finish rendering.
        for _ in range(12):
            if session.auth_state() != "loading":
                break
            session.page.wait_for_timeout(1000)
        info = session.snapshot()
        diag_dir = args.data_dir / "diagnostics" / account_name if multi else args.data_dir / "diagnostics"
        diagnostics = session.diagnostics(diag_dir) if args.inspect else {}
        authenticated = info["auth_state"] == "authenticated"
        if authenticated:
            confirmed_at = utc_now()
            write_json(profile / "session-check.json",
                       {"authenticated": True, "last_confirmed_at": confirmed_at})
            if account_store.has_account(account_name):
                account_store.register_login(account_name, confirmed_at=confirmed_at)
        emit("status", account=account_name, user_data_dir=str(profile),
             authenticated=authenticated, auth_state=info["auth_state"], **diagnostics)
        if args.inspect:
            emit("controls", account=account_name, controls=info["controls"])
        return {
            "account": account_name,
            "user_data_dir": str(profile),
            "authenticated": authenticated,
            "auth_state": info["auth_state"],
        }


def _execute_status(args, account_store: AccountStore) -> int:
    pinned = _pinned_account(args)
    if args.status_all:
        registered = [entry["name"] for entry in account_store.load()["accounts"]]
        targets = registered if registered else ["default"]
        results = [_check_single_status(account_store, name, args, multi=len(targets) > 1) for name in targets]
        authenticated_count = sum(1 for item in results if item["authenticated"])
        emit("status_all", total=len(results), authenticated_count=authenticated_count, accounts=results)
        return 0 if results and authenticated_count == len(results) else 2
    account_name = pinned or account_store.default_account_name()
    result = _check_single_status(account_store, account_name, args, multi=False)
    return 0 if result["authenticated"] else 2


def _reset_record_for_retry(record: dict, account_name: str, profile: Path) -> None:
    record["account"] = account_name
    record["profile"] = str(profile)
    record["status"] = "prepared"
    record["chat_url"] = None
    record["new_chat_verified"] = False
    record["submission_attempted"] = False
    record["submitted_prompt"] = None
    record["references_uploaded"] = False
    record["chat_cleanup"] = {"status": "pending"}
    for key in ("error", "image_mode", "video_mode", "diagnostics", "response_text"):
        record.pop(key, None)


def _archive_quota_attempt(record: dict, account_name: str, profile: Path, reason: str) -> dict:
    attempt = {
        "account": account_name,
        "profile": str(profile),
        "status": "quota_exceeded",
        "error": redact(reason),
        "chat_url": record.get("chat_url"),
        "chat_cleanup": dict(record.get("chat_cleanup") or {"status": "pending"}),
        "submitted_prompt": record.get("submitted_prompt"),
        "new_chat_verified": bool(record.get("new_chat_verified", False)),
        "finished_at": utc_now(),
    }
    record.setdefault("attempts", []).append(attempt)
    return attempt


def _uncleaned_attempts(record: dict) -> list[dict]:
    return [
        attempt for attempt in record.get("attempts", [])
        if isinstance(attempt, dict)
        and attempt.get("chat_cleanup", {}).get("status") not in {"deleted", "not_created"}
    ]


def _resolve_cleanup_profile(target: dict, *, pinned: str | None, args, account_store: AccountStore) -> Path:
    recorded_profile = Path(target["profile"]).resolve()
    if pinned is not None:
        selected = account_store.profile_dir(pinned)
        if recorded_profile != selected:
            raise ValueError("当前 profile 与原任务不一致，请使用原来的 --profile 和 --data-dir。")
        return selected
    account_name = target.get("account")
    if isinstance(account_name, str) and account_store.has_account(account_name):
        expected = account_store.profile_dir(account_name)
        if recorded_profile == expected:
            return expected
    default_profile = account_store.profile_dir(args.profile)
    if recorded_profile != default_profile:
        raise ValueError("当前 profile 与原任务不一致，请使用原来的 --profile 和 --data-dir。")
    return default_profile


def _execute_cleanup(args, store: RunStore, record: dict, account_store: AccountStore) -> int:
    pinned = _pinned_account(args)
    uncleaned_attempts = _uncleaned_attempts(record)
    main_cleaned = record.get("chat_cleanup", {}).get("status") in {"deleted", "not_created"}
    if main_cleaned and not uncleaned_attempts:
        emit("chat_cleanup", run_id=record["id"],
             status=record.get("chat_cleanup", {}).get("status"), already_cleaned=True)
        return 0

    targets: list[tuple[str, dict, Path]] = []
    for attempt in uncleaned_attempts:
        target_profile = _resolve_cleanup_profile(attempt, pinned=pinned, args=args, account_store=account_store)
        if not attempt.get("chat_url"):
            raise ValueError("该任务切换账号前的尝试没有可定位的聊天链接，不能安全清理；不会重新提交生成。")
        targets.append(("attempt", attempt, target_profile))
    if not main_cleaned:
        target_profile = _resolve_cleanup_profile(record, pinned=pinned, args=args, account_store=account_store)
        if not record.get("chat_url"):
            raise ValueError("该任务没有可定位的聊天链接，不能安全清理；不会重新提交生成。")
        targets.append(("main", record, target_profile))

    from gemini_web import GeminiImages

    class _AttemptStoreProxy:
        def __init__(self, parent_store: RunStore, parent_record: dict, attempt_entry: dict):
            self.parent_store = parent_store
            self.parent_record = parent_record
            self.attempt_entry = attempt_entry

        def save(self, temp_record: dict):
            self.attempt_entry["chat_cleanup"] = temp_record.get("chat_cleanup")
            self.parent_store.save(self.parent_record)
            return temp_record

    for kind, target, target_profile in targets:
        with BrowserSession(target_profile, proxy=args.proxy) as session:
            if isinstance(target.get("account"), str):
                session.account_name = target["account"]
            session.navigate()
            session.ensure_login(900)
            if kind == "main":
                driver = GeminiImages(session, store)
                driver.cleanup(record)
                if record.get("chat_cleanup", {}).get("status") not in {"deleted", "not_created"}:
                    raise RuntimeError("尚未确认任务聊天已删除；请检查记录或重新运行 cleanup。")
            else:
                proxy_store = _AttemptStoreProxy(store, record, target)
                temp_record = {
                    "id": record["id"],
                    "prompt": record["prompt"],
                    "submitted_prompt": target.get("submitted_prompt") or record.get("submitted_prompt"),
                    "new_chat_verified": bool(target.get("new_chat_verified", False)),
                    "chat_url": target.get("chat_url"),
                    "chat_cleanup": dict(target.get("chat_cleanup") or {"status": "pending"}),
                    "profile": target["profile"],
                    "status": target.get("status", "quota_exceeded"),
                }
                driver = GeminiImages(session, proxy_store)
                driver.cleanup(temp_record)
                target["chat_cleanup"] = temp_record.get("chat_cleanup")
                store.save(record)
                if target.get("chat_cleanup", {}).get("status") not in {"deleted", "not_created"}:
                    raise RuntimeError("尚未确认切换账号前的任务聊天已删除；请检查记录或重新运行 cleanup。")

    if not _uncleaned_attempts(record) and isinstance(record.get("chat_cleanup"), dict):
        record["chat_cleanup"].pop("uncleaned_attempts", None)
        store.save(record)
    return 0


def _persist_save_as(args, store: RunStore, record: dict) -> dict | None:
    save_as = getattr(args, "save_as", None)
    if save_as is None or record.get("status") != "succeeded" or not record.get("files"):
        return None
    source = record["files"][0]["path"]
    saved_info = save_media_copy(source, save_as, args.command)
    record["saved_as"] = saved_info
    store.save(record)
    emit("saved_as", run_id=record["id"], source=source, **saved_info)
    return saved_info


def _execute_generation(args, store: RunStore, record: dict, candidates: list[str],
                        account_store: AccountStore, *, allow_switch: bool) -> int:
    import gemini_web
    GeminiImages = gemini_web.GeminiImages
    chat_cleanup_error = getattr(gemini_web, "ChatCleanupError", RuntimeError)

    tried: list[str] = []
    for index, account_name in enumerate(candidates):
        profile = account_store.profile_dir(account_name)
        tried.append(account_name)
        if index > 0:
            _reset_record_for_retry(record, account_name, profile)
            store.save(record)
        try:
            with BrowserSession(profile, proxy=args.proxy) as session:
                session.account_name = account_name
                session.navigate()
                if record["status"] == "prepared":
                    record["status"] = "waiting_for_login"
                    store.save(record)
                session.ensure_login(900)
                driver = GeminiImages(session, store)
                driver.generate(record, args.timeout)
        except QuotaExceededError as quota_exc:
            quota_info = account_store.mark_quota_exhausted(
                account_name, args.command, quota_exc.reason, cooldown_seconds=args.quota_cooldown,
            )
            _archive_quota_attempt(record, account_name, profile, quota_exc.reason)
            store.save(record)
            remaining = len(candidates) - index - 1
            emit(
                "account_quota_exhausted",
                run_id=record["id"],
                account=account_name,
                media_type=args.command,
                reason=redact(quota_exc.reason),
                cooldown_seconds=quota_info["cooldown_seconds"],
                cooldown_until=quota_info["cooldown_until"],
                remaining_accounts=remaining,
            )
            if remaining > 0:
                next_account = candidates[index + 1]
                emit(
                    "account_switched",
                    run_id=record["id"],
                    from_account=account_name,
                    to_account=next_account,
                    media_type=args.command,
                    reason=redact(quota_exc.reason),
                    message=f"账号 {account_name} 的 {args.command} 额度已用完，自动切换到账号 {next_account}。",
                )
                continue
            tried_text = "、".join(tried)
            raise AllAccountsQuotaExhaustedError(
                f"所有可用账号的 {args.command} 额度均已用完（已尝试：{tried_text}）。"
                "可使用 login --add 登录新账号，或稍后重试 / 使用 account reset 重置冷却状态。",
                media_type=args.command,
                tried_accounts=tried,
            ) from quota_exc
        except Exception:
            if getattr(args, "save_as", None) is not None and record.get("status") == "succeeded" and record.get("files"):
                try:
                    _persist_save_as(args, store, record)
                except Exception as save_exc:
                    record["save_as_error"] = redact(str(save_exc))[:1000]
                    store.save(record)
            raise

        _persist_save_as(args, store, record)
        account_store.mark_used(account_name, args.command, set_active=allow_switch)
        leftover = _uncleaned_attempts(record)
        if leftover:
            cleanup_info = record.setdefault("chat_cleanup", {})
            cleanup_info["uncleaned_attempts"] = [
                {"account": item.get("account"), "chat_url": item.get("chat_url"),
                 "status": item.get("chat_cleanup", {}).get("status")}
                for item in leftover
            ]
            store.save(record)
            raise chat_cleanup_error(
                "当前账号已成功生成并清理聊天，但先前因额度切换的账号存在未确认删除的聊天，请运行 cleanup 补删。"
            )
        return 0
    raise AllAccountsQuotaExhaustedError(f"没有可用于 {args.command} 的账号。", media_type=args.command)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = parser_for_cli()
    args = parser.parse_args(argv)
    try:
        validate_account_name(args.profile, "--profile")
        if args.account is not None:
            validate_account_name(args.account, "--account")
    except AccountError as exc:
        parser.error(str(exc))
    if getattr(args, "profile_explicit", False) and args.account is not None and args.profile != args.account:
        parser.error("--profile 与 --account 不能同时指定不同的名称")
    if hasattr(args, "timeout") and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout 必须是有限正数")
    if getattr(args, "quota_cooldown", None) is not None and (
        not math.isfinite(args.quota_cooldown) or args.quota_cooldown <= 0
    ):
        parser.error("--quota-cooldown 必须是有限正数")

    if args.command == "login":
        pinned = _pinned_account(args)
        if args.count is not None and args.count <= 0:
            parser.error("--count 必须是正整数")
        if args.accounts:
            try:
                _parse_accounts_arg(args.accounts)
            except (AccountError, ValueError) as exc:
                parser.error(str(exc))
            if pinned or args.count is not None or args.add or args.login_all:
                parser.error("--accounts 不能与 --account/--profile/--count/--add/--all 同时使用")
        if args.login_all and (pinned or args.count is not None or args.add):
            parser.error("--all 不能与 --account/--profile/--count/--add 同时使用")
        if args.add and pinned:
            parser.error("--add 不能与指定的 --account/--profile 同时使用")
        if args.count is not None and not args.add and pinned:
            parser.error("--count 不能与指定的 --account/--profile 同时使用")
    elif args.command == "status":
        if args.status_all and _pinned_account(args) is not None:
            parser.error("status --all 不能与 --account 或 --profile 同时使用")

    args.data_dir = args.data_dir.expanduser().resolve()
    args.output_dir = args.output_dir.expanduser().resolve()

    if args.command == "account":
        from account_cli import execute_account_command
        return execute_account_command(args)

    account_store = AccountStore(args.data_dir)
    record = None
    store = RunStore(args.output_dir)
    try:
        if args.command == "login":
            return _execute_login(args, account_store)
        if args.command == "status":
            return _execute_status(args, account_store)
        if args.command == "result":
            record = store.load(args.run_id)
            if not record.get("files"):
                raise ValueError("该任务没有已保存的本地图片或视频；result 不会打开网页或重新生成。")
            media_type = record.get("media_type", "image")
            files = verify_saved_files(record["files"], media_type)
            extra = {}
            if record.get("account"):
                extra["account"] = record["account"]
            if record.get("attempts"):
                extra["attempts"] = record["attempts"]
            if record.get("saved_as"):
                extra["saved_as"] = record["saved_as"]
            emit("result", run_id=record["id"], files=files,
                 media_type=media_type, status=record["status"],
                 chat_cleanup=record.get("chat_cleanup"), local_only=True, **extra)
            return 0
        if args.command == "cleanup":
            record = store.load(args.run_id)
            return _execute_cleanup(args, store, record, account_store)

        # image / video generation
        if args.save_as is not None:
            args.save_as = args.save_as.expanduser().resolve()
            if args.save_as.exists() and args.save_as.is_dir():
                parser.error(f"--save-as 不能指向已存在的目录：{args.save_as}")
        if args.prompt is not None:
            prompt = args.prompt
        else:
            with args.prompt_file.open("r", encoding="utf-8-sig", newline="") as stream:
                prompt = stream.read()
        if not prompt.strip():
            parser.error("提示词不能为空")
        references = [verify_image(path.expanduser().resolve()) for path in args.reference]
        pinned = _pinned_account(args)
        allow_switch = _allow_switch(args, pinned)
        candidates = account_store.candidate_accounts(
            args.command, pinned_account=pinned, allow_switch=allow_switch,
        )
        initial_account = candidates[0]
        initial_profile = account_store.profile_dir(initial_account)
        record = store.create(prompt, initial_profile)
        record["references"] = references
        record["media_type"] = args.command
        record["account"] = initial_account
        if args.no_tool:
            record["no_tool"] = True
        if args.save_as is not None:
            record["requested_save_as"] = str(args.save_as)
        store.save(record)
        emit("run_created", run_id=record["id"], record=str(store.path_for(record["id"])),
             account=initial_account, auto_switch=allow_switch)
        return _execute_generation(args, store, record, candidates, account_store, allow_switch=allow_switch)
    except KeyboardInterrupt:
        if args.command == "login":
            emit("interrupted", message="登录流程已中断；此前已保存的账号登录态仍保留在各自的独立 userdata 目录中。",
                 run_id=None)
        else:
            emit("interrupted", message="已停止；请用 result 检查本地图片或视频，必要时用 cleanup 清理原任务聊天。不要重新提交不明状态的任务。",
                 run_id=record["id"] if record else None)
        if record and args.command == "cleanup":
            cleanup = record.setdefault("chat_cleanup", {})
            if cleanup.get("status") not in {"deleted", "not_created"}:
                cleanup.update(status="failed", error="清理被中断", updated_at=utc_now())
                store.save(record)
        return 130
    except Exception as exc:
        emit("error", error_type=type(exc).__name__, message=redact(str(exc))[:2000],
             run_id=record["id"] if record else None)
        if record and args.command == "cleanup":
            cleanup = record.setdefault("chat_cleanup", {})
            if cleanup.get("status") not in {"deleted", "not_created"}:
                cleanup.update(status="failed", error=redact(str(exc))[:1000], updated_at=utc_now())
                store.save(record)
        elif record and args.command in {"image", "video"} and record["status"] not in {
            "succeeded", "submitted", "submitting", "generating", "downloading",
            "download_failed", "timed_out", "blocked", "quota_exceeded",
            "refused", "text_only",
        }:
            record["status"] = "waiting_for_login" if isinstance(exc, LoginRequired) else "failed_before_submit"
            record["error"] = redact(str(exc))[:1000]
            store.save(record)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
