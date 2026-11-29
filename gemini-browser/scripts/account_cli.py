"""CLI subcommands for managing multi-account user data directories and quota state."""

from __future__ import annotations

from account_store import AccountStore
from browser_session import emit, redact


def add_account_commands(parser, common):
    commands = parser.add_subparsers(dest="account_command", required=True)

    listing = commands.add_parser("list", help="列出已注册账号、独立 userdata 目录及额度冷却状态（不打开浏览器）")
    common(listing)

    use = commands.add_parser("use", help="切换当前默认优先使用的账号")
    common(use)
    use.add_argument("name", help="账号别名")

    enable = commands.add_parser("enable", help="启用已禁用账号，重新参与自动切换")
    common(enable)
    enable.add_argument("name", help="账号别名")

    disable = commands.add_parser("disable", help="暂停使用指定账号，不删除其 userdata 目录")
    common(disable)
    disable.add_argument("name", help="账号别名")

    reset = commands.add_parser("reset", help="清除本地记录的额度用完冷却状态")
    common(reset)
    reset.add_argument("name", nargs="?", help="账号别名；不传时需配合 --all")
    reset.add_argument("--all", action="store_true", dest="reset_all", help="重置全部账号的额度冷却状态")
    reset.add_argument("--media-type", choices=["image", "video", "all"], default="all",
                       help="仅重置图片、视频或全部额度状态（默认 all）")

    remove = commands.add_parser("remove", help="从多账号列表移除账号（默认保留浏览器 userdata 目录）")
    common(remove)
    remove.add_argument("name", help="账号别名")
    remove.add_argument("--delete-profile", action="store_true",
                        help="同时删除该账号对应的本地浏览器 userdata 目录")


def execute_account_command(args):
    try:
        store = AccountStore(args.data_dir)
        action = args.account_command
        if action == "list":
            data = store.load()
            emit(
                "account_list",
                data_dir=str(store.data_dir),
                registry_path=str(store.registry_path),
                active_account=data["active_account"],
                accounts=store.list_accounts(),
                unregistered_profiles=store.unregistered_profiles(),
                local_only=True,
            )
        elif action == "use":
            result = store.set_active(args.name)
            emit("account_active_changed", **result, local_only=True)
        elif action == "enable":
            result = store.set_enabled(args.name, True)
            emit("account_updated", **result, local_only=True)
        elif action == "disable":
            result = store.set_enabled(args.name, False)
            emit("account_updated", **result, local_only=True)
        elif action == "reset":
            if bool(args.name) == bool(args.reset_all):
                raise ValueError("请指定一个账号名称，或使用 --all 重置全部账号")
            updated = store.reset_quota(None if args.reset_all else args.name, media_type=args.media_type)
            emit("account_quota_reset", accounts=updated, media_type=args.media_type, local_only=True)
        elif action == "remove":
            result = store.remove_account(args.name, delete_profile=args.delete_profile)
            emit("account_removed", **result, local_only=True)
        return 0
    except Exception as exc:
        emit("error", error_type=type(exc).__name__, message=redact(str(exc))[:2000])
        return 1
