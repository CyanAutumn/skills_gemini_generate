"""Multi-account registry backed by isolated per-account CloakBrowser user data directories.

This module stores only local account aliases, user data directory mappings, and
quota cooldown state. It never reads or writes Google credentials, cookies,
emails, or authentication tokens.
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from local_state import ProfileLock, read_json, utc_now, write_json

ACCOUNT_SCHEMA_VERSION = 1
DEFAULT_QUOTA_COOLDOWN_SECONDS = 6 * 3600
MEDIA_TYPES = ("image", "video")

_ACCOUNT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)
}


class AccountError(ValueError):
    """Invalid account name, state, or configuration."""


class QuotaExceededError(RuntimeError):
    """Raised when Gemini web reports that the current account's quota is exhausted."""

    def __init__(self, message: str, *, reason: str = "", media_type: str | None = None):
        super().__init__(message)
        self.reason = reason or message
        self.media_type = media_type


class AllAccountsQuotaExhaustedError(QuotaExceededError):
    """Raised when every enabled account in the pool is out of quota for the requested media type."""

    def __init__(
        self,
        message: str,
        *,
        media_type: str | None = None,
        tried_accounts: list[str] | None = None,
        cooling_accounts: list[dict[str, Any]] | None = None,
    ):
        super().__init__(message, reason=message, media_type=media_type)
        self.tried_accounts = list(tried_accounts or [])
        self.cooling_accounts = list(cooling_accounts or [])


def validate_account_name(name: Any, label: str = "账号名称") -> str:
    if not isinstance(name, str) or not _ACCOUNT_NAME.fullmatch(name):
        raise AccountError(f"{label}只能包含字母、数字、下划线、短横线，且须以字母或数字开头，最多 64 个字符")
    if name.upper() in _RESERVED_NAMES:
        raise AccountError(f"{label}不能使用 Windows 保留名称：{name}")
    return name


def parse_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_quota_cooldown_seconds() -> float:
    raw = os.environ.get("GEMINI_BROWSER_QUOTA_COOLDOWN_SECONDS")
    if raw is None or not raw.strip():
        return float(DEFAULT_QUOTA_COOLDOWN_SECONDS)
    try:
        seconds = float(raw)
    except ValueError:
        return float(DEFAULT_QUOTA_COOLDOWN_SECONDS)
    return seconds if seconds > 0 else float(DEFAULT_QUOTA_COOLDOWN_SECONDS)


def estimate_cooldown_seconds(reason: str, override_seconds: float | None = None) -> float:
    if override_seconds is not None and override_seconds > 0:
        return float(override_seconds)
    base = default_quota_cooldown_seconds()
    text = reason or ""
    hours_match = re.search(
        r"(?:in|after)\s+(\d{1,2})\s*hours?|(\d{1,2})\s*(?:个)?(?:小时|小時)(?:后|後|内|內)?",
        text,
        re.I,
    )
    if hours_match:
        hours = int(hours_match.group(1) or hours_match.group(2))
        hours = max(1, min(hours, 72))
        return float(hours * 3600)
    minutes_match = re.search(
        r"(?:in|after)\s+(\d{1,4})\s*minutes?|(\d{1,4})\s*(?:分钟|分鐘)(?:后|後)?",
        text,
        re.I,
    )
    if minutes_match:
        minutes = int(minutes_match.group(1) or minutes_match.group(2))
        minutes = max(1, min(minutes, 24 * 60))
        return float(minutes * 60)
    if re.search(r"tomorrow|明天|明日|次日", text, re.I):
        return float(max(base, 12 * 3600))
    return float(base)


def _empty_quota_slot() -> dict[str, Any]:
    return {
        "exhausted": False,
        "reason": None,
        "exhausted_at": None,
        "cooldown_until": None,
    }


def _normalize_quota(raw: Any) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    source = raw if isinstance(raw, dict) else {}
    for media_type in MEDIA_TYPES:
        entry = source.get(media_type)
        if not isinstance(entry, dict):
            normalized[media_type] = _empty_quota_slot()
            continue
        normalized[media_type] = {
            "exhausted": bool(entry.get("exhausted", False)),
            "reason": entry.get("reason") if isinstance(entry.get("reason"), str) else None,
            "exhausted_at": entry.get("exhausted_at") if isinstance(entry.get("exhausted_at"), str) else None,
            "cooldown_until": entry.get("cooldown_until") if isinstance(entry.get("cooldown_until"), str) else None,
        }
    return normalized


class AccountStore:
    """Manage multiple Gemini web accounts, each backed by its own user data directory."""

    def __init__(self, data_dir: str | os.PathLike[str]):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.profiles_dir = self.data_dir / "profiles"
        self.registry_path = self.data_dir / "accounts.json"

    def exists(self) -> bool:
        return self.registry_path.is_file()

    def profile_dir(self, name: str) -> Path:
        valid = validate_account_name(name)
        candidate = self.profiles_dir / valid
        if candidate.is_symlink():
            raise AccountError(f"账号用户数据目录不能为符号链接：{valid}")
        profiles_root = self.profiles_dir.resolve()
        resolved = candidate.resolve()
        if resolved.parent != profiles_root:
            raise AccountError(f"账号用户数据目录越界：{valid}")
        return resolved

    def _empty_registry(self) -> dict[str, Any]:
        return {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "active_account": None,
            "accounts": [],
        }

    def load(self) -> dict[str, Any]:
        if not self.exists():
            return self._empty_registry()
        raw = read_json(self.registry_path)
        if not isinstance(raw, dict):
            raise AccountError("accounts.json 必须是 JSON 对象")
        raw_accounts = raw.get("accounts", [])
        if not isinstance(raw_accounts, list):
            raise AccountError("accounts.json 中的 accounts 必须是数组")
        accounts: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in raw_accounts:
            if not isinstance(entry, dict) or "name" not in entry:
                raise AccountError("accounts.json 中存在无效的账号项")
            name = validate_account_name(entry["name"])
            if name in seen:
                continue
            seen.add(name)
            accounts.append({
                "name": name,
                "enabled": bool(entry.get("enabled", True)),
                "created_at": entry.get("created_at") if isinstance(entry.get("created_at"), str) else None,
                "updated_at": entry.get("updated_at") if isinstance(entry.get("updated_at"), str) else None,
                "last_login_at": entry.get("last_login_at") if isinstance(entry.get("last_login_at"), str) else None,
                "last_used_at": entry.get("last_used_at") if isinstance(entry.get("last_used_at"), str) else None,
                "quota": _normalize_quota(entry.get("quota")),
            })
        active = raw.get("active_account")
        if not isinstance(active, str) or active not in seen:
            active = accounts[0]["name"] if accounts else None
        return {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "active_account": active,
            "accounts": accounts,
        }

    def _save(self, data: dict[str, Any]) -> None:
        write_json(self.registry_path, data)

    def _find(self, data: dict[str, Any], name: str) -> dict[str, Any] | None:
        for entry in data["accounts"]:
            if entry["name"] == name:
                return entry
        return None

    def _session_check_info(self, name: str) -> dict[str, Any] | None:
        check_path = self.profile_dir(name) / "session-check.json"
        if not check_path.is_file():
            return None
        try:
            payload = read_json(check_path)
            return payload if isinstance(payload, dict) else None
        except (OSError, ValueError):
            return None

    def is_session_confirmed(self, name: str) -> bool:
        info = self._session_check_info(name)
        return bool(info and info.get("authenticated") is True)

    def _seed_legacy_default(self, data: dict[str, Any]) -> None:
        """Preserve a pre-existing default profile when initializing accounts.json."""
        if self.exists() or data["accounts"]:
            return
        info = self._session_check_info("default")
        if not info or not info.get("authenticated"):
            return
        confirmed_at = info.get("last_confirmed_at") if isinstance(info.get("last_confirmed_at"), str) else utc_now()
        data["accounts"].append({
            "name": "default",
            "enabled": True,
            "created_at": confirmed_at,
            "updated_at": confirmed_at,
            "last_login_at": confirmed_at,
            "last_used_at": None,
            "quota": _normalize_quota(None),
        })
        data["active_account"] = "default"

    def has_account(self, name: str) -> bool:
        if not self.exists():
            return False
        return self._find(self.load(), name) is not None

    def default_account_name(self) -> str:
        data = self.load()
        if data["active_account"]:
            active = self._find(data, data["active_account"])
            if active and active.get("enabled", True):
                return active["name"]
        for entry in data["accounts"]:
            if entry.get("enabled", True):
                return entry["name"]
        return "default"

    def _is_in_cooldown(self, entry: dict[str, Any], media_type: str, now: datetime) -> bool:
        slot = entry.get("quota", {}).get(media_type, {})
        if not slot.get("exhausted"):
            return False
        until = parse_utc(slot.get("cooldown_until"))
        if until is None:
            return True
        return now < until

    def _quota_view(self, entry: dict[str, Any], now: datetime) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for media_type in MEDIA_TYPES:
            slot = entry.get("quota", {}).get(media_type, _empty_quota_slot())
            in_cooldown = self._is_in_cooldown(entry, media_type, now)
            until = parse_utc(slot.get("cooldown_until"))
            remaining = max(0, int((until - now).total_seconds())) if in_cooldown and until else 0
            result[media_type] = {
                "status": "exhausted" if in_cooldown else "available",
                "exhausted": in_cooldown,
                "reason": slot.get("reason") if in_cooldown else None,
                "exhausted_at": slot.get("exhausted_at") if in_cooldown else None,
                "cooldown_until": slot.get("cooldown_until") if in_cooldown else None,
                "cooldown_remaining_seconds": remaining,
            }
        return result

    def unregistered_profiles(self) -> list[dict[str, Any]]:
        if not self.profiles_dir.is_dir():
            return []
        registered = {entry["name"] for entry in self.load()["accounts"]}
        found: list[dict[str, Any]] = []
        for child in sorted(self.profiles_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.is_symlink():
                continue
            try:
                name = validate_account_name(child.name)
            except AccountError:
                continue
            if name in registered:
                continue
            found.append({
                "name": name,
                "user_data_dir": str(child.resolve()),
                "session_confirmed": self.is_session_confirmed(name),
            })
        return found

    def list_accounts(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        data = self.load()
        active = data["active_account"]
        views: list[dict[str, Any]] = []
        for entry in data["accounts"]:
            name = entry["name"]
            pdir = self.profile_dir(name)
            views.append({
                "name": name,
                "enabled": entry["enabled"],
                "is_active": name == active,
                "user_data_dir": str(pdir),
                "profile_dir": str(pdir),
                "has_profile_dir": pdir.is_dir(),
                "session_confirmed": self.is_session_confirmed(name),
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at"),
                "last_login_at": entry.get("last_login_at"),
                "last_used_at": entry.get("last_used_at"),
                "quota": self._quota_view(entry, current),
            })
        return views

    def next_auto_name(self, *, reserved: set[str] | None = None) -> str:
        taken = {entry["name"] for entry in self.load()["accounts"]}
        if reserved:
            taken.update(reserved)
        if self.profiles_dir.is_dir():
            for child in self.profiles_dir.iterdir():
                taken.add(child.name)
        index = 1
        while True:
            candidate = f"account-{index}"
            if candidate not in taken:
                return candidate
            index += 1

    def register_login(self, name: str, *, confirmed_at: str | None = None) -> dict[str, Any]:
        valid = validate_account_name(name)
        now_text = confirmed_at or utc_now()
        data = self.load()
        if valid != "default":
            self._seed_legacy_default(data)
        entry = self._find(data, valid)
        if entry is None:
            entry = {
                "name": valid,
                "enabled": True,
                "created_at": now_text,
                "updated_at": now_text,
                "last_login_at": now_text,
                "last_used_at": None,
                "quota": _normalize_quota(None),
            }
            data["accounts"].append(entry)
        else:
            entry["enabled"] = True
            entry["last_login_at"] = now_text
            entry["updated_at"] = now_text
        if not data["active_account"]:
            data["active_account"] = valid
        self._save(data)
        return {
            **entry,
            "user_data_dir": str(self.profile_dir(valid)),
            "is_active": data["active_account"] == valid,
        }

    def plan_login_accounts(
        self,
        *,
        accounts: list[str] | None = None,
        single_account: str | None = None,
        count: int | None = None,
        add: bool = False,
        login_all: bool = False,
        skip_logged_in: bool = False,
    ) -> list[str]:
        """Resolve the ordered list of account names to log into on demand."""
        if accounts:
            planned: list[str] = []
            seen: set[str] = set()
            for raw in accounts:
                valid = validate_account_name(raw)
                if valid in seen:
                    raise AccountError(f"登录列表中存在重复账号：{valid}")
                seen.add(valid)
                if skip_logged_in and self.is_session_confirmed(valid):
                    continue
                planned.append(valid)
            return planned

        if single_account is not None:
            valid = validate_account_name(single_account)
            if skip_logged_in and self.is_session_confirmed(valid):
                return []
            return [valid]

        data = self.load()
        self._seed_legacy_default(data)
        existing = [entry["name"] for entry in data["accounts"] if entry.get("enabled", True)]

        if login_all:
            if not existing:
                raise AccountError("当前没有已注册的启用账号；请使用 login --count N 或 login --accounts ... 登录。")
            if skip_logged_in:
                return [name for name in existing if not self.is_session_confirmed(name)]
            return existing

        if add:
            to_add = 1 if count is None else count
            if to_add <= 0:
                raise AccountError("--count 必须是正整数")
            planned = []
            reserved = set(existing)
            for _ in range(to_add):
                name = self.next_auto_name(reserved=reserved)
                reserved.add(name)
                planned.append(name)
            return planned

        if count is not None:
            if count <= 0:
                raise AccountError("--count 必须是正整数")
            pool = list(existing)
            reserved = set(pool)
            while len(pool) < count:
                name = self.next_auto_name(reserved=reserved)
                reserved.add(name)
                pool.append(name)
            selected = pool[:count]
            if skip_logged_in:
                return [name for name in selected if not self.is_session_confirmed(name)]
            return selected

        default_target = self.default_account_name()
        if skip_logged_in and self.is_session_confirmed(default_target):
            return []
        return [default_target]

    def candidate_accounts(
        self,
        media_type: str,
        *,
        pinned_account: str | None = None,
        preferred_account: str | None = None,
        allow_switch: bool = True,
        exclude: set[str] | None = None,
        now: datetime | None = None,
    ) -> list[str]:
        """Return ordered candidate account names for a generation task."""
        if media_type not in MEDIA_TYPES:
            raise AccountError(f"不支持的媒体类型：{media_type}")
        current = now or datetime.now(timezone.utc)
        excluded = set(exclude or set())

        if pinned_account is not None:
            valid = validate_account_name(pinned_account)
            if not allow_switch:
                return [] if valid in excluded else [valid]
            candidates = [] if valid in excluded else [valid]
            data = self.load()
            others = self._ordered_eligible(data, media_type, current, start=valid, exclude=excluded | {valid})
            return candidates + others

        data = self.load()
        if not data["accounts"]:
            return [] if "default" in excluded else ["default"]

        enabled = [entry for entry in data["accounts"] if entry.get("enabled", True)]
        if not enabled:
            raise AccountError("没有启用的账号，请使用 account enable 启用账号或使用 login 登录新账号。")

        start = preferred_account or data["active_account"]
        eligible = self._ordered_eligible(data, media_type, current, start=start, exclude=excluded)
        if not eligible:
            cooling = []
            for entry in enabled:
                if entry["name"] in excluded:
                    continue
                if self._is_in_cooldown(entry, media_type, current):
                    slot = entry["quota"][media_type]
                    cooling.append({
                        "account": entry["name"],
                        "reason": slot.get("reason"),
                        "exhausted_at": slot.get("exhausted_at"),
                        "cooldown_until": slot.get("cooldown_until"),
                    })
            details = "、".join(
                f"{item['account']}（冷却至 {item['cooldown_until']}）" if item.get("cooldown_until") else item["account"]
                for item in cooling
            )
            hint = f"：{details}" if details else ""
            raise AllAccountsQuotaExhaustedError(
                f"所有已启用账号的 {media_type} 额度当前均处于已用完冷却状态{hint}。"
                "请等待额度恢复、使用 login --add 登录新账号，或使用 account reset 重置冷却状态后重试。",
                media_type=media_type,
                cooling_accounts=cooling,
            )
        return eligible if allow_switch else [eligible[0]]

    def _ordered_eligible(
        self,
        data: dict[str, Any],
        media_type: str,
        now: datetime,
        *,
        start: str | None,
        exclude: set[str],
    ) -> list[str]:
        enabled = [entry for entry in data["accounts"] if entry.get("enabled", True)]
        if not enabled:
            return []
        names = [entry["name"] for entry in enabled]
        if start in names:
            idx = names.index(start)
            rotated = enabled[idx:] + enabled[:idx]
        else:
            rotated = list(enabled)
        logged_in: list[str] = []
        not_logged_in: list[str] = []
        for entry in rotated:
            name = entry["name"]
            if name in exclude:
                continue
            if self._is_in_cooldown(entry, media_type, now):
                continue
            if entry.get("last_login_at") or self.is_session_confirmed(name):
                logged_in.append(name)
            else:
                not_logged_in.append(name)
        return logged_in + not_logged_in

    def mark_quota_exhausted(
        self,
        name: str,
        media_type: str,
        reason: str,
        *,
        cooldown_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        valid = validate_account_name(name)
        if media_type not in MEDIA_TYPES:
            raise AccountError(f"不支持的媒体类型：{media_type}")
        current = now or datetime.now(timezone.utc)
        seconds = estimate_cooldown_seconds(reason, cooldown_seconds)
        until = current + timedelta(seconds=seconds)
        exhausted_at = format_utc(current)
        cooldown_until = format_utc(until)
        result = {
            "account": valid,
            "media_type": media_type,
            "reason": reason,
            "exhausted_at": exhausted_at,
            "cooldown_seconds": seconds,
            "cooldown_until": cooldown_until,
            "next_active_account": None,
        }
        if not self.exists():
            return result
        data = self.load()
        entry = self._find(data, valid)
        if entry is None:
            return result
        entry["quota"][media_type] = {
            "exhausted": True,
            "reason": reason,
            "exhausted_at": exhausted_at,
            "cooldown_until": cooldown_until,
        }
        entry["updated_at"] = exhausted_at
        next_candidates = self._ordered_eligible(data, media_type, current, start=valid, exclude={valid})
        if next_candidates:
            data["active_account"] = next_candidates[0]
            result["next_active_account"] = next_candidates[0]
        self._save(data)
        return result

    def mark_used(
        self,
        name: str,
        media_type: str,
        *,
        set_active: bool = True,
        now: datetime | None = None,
    ) -> None:
        if not self.exists():
            return
        valid = validate_account_name(name)
        data = self.load()
        entry = self._find(data, valid)
        if entry is None:
            return
        now_text = format_utc(now or datetime.now(timezone.utc))
        entry["last_used_at"] = now_text
        entry["updated_at"] = now_text
        if media_type in MEDIA_TYPES:
            entry["quota"][media_type] = _empty_quota_slot()
        if set_active and entry.get("enabled", True):
            data["active_account"] = valid
        self._save(data)

    def set_active(self, name: str) -> dict[str, Any]:
        valid = validate_account_name(name)
        data = self.load()
        entry = self._find(data, valid)
        if entry is None:
            raise AccountError(f"账号不存在：{valid}")
        if not entry.get("enabled", True):
            raise AccountError(f"账号已禁用，不能设为当前账号：{valid}；请先执行 account enable {valid}")
        data["active_account"] = valid
        entry["updated_at"] = utc_now()
        self._save(data)
        return {
            "active_account": valid,
            "user_data_dir": str(self.profile_dir(valid)),
        }

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        valid = validate_account_name(name)
        data = self.load()
        entry = self._find(data, valid)
        if entry is None:
            raise AccountError(f"账号不存在：{valid}")
        entry["enabled"] = bool(enabled)
        entry["updated_at"] = utc_now()
        if not enabled and data["active_account"] == valid:
            replacement = next((item["name"] for item in data["accounts"] if item.get("enabled", True)), None)
            data["active_account"] = replacement
        elif enabled and not data["active_account"]:
            data["active_account"] = valid
        self._save(data)
        return {
            "account": valid,
            "enabled": entry["enabled"],
            "active_account": data["active_account"],
            "user_data_dir": str(self.profile_dir(valid)),
        }

    def reset_quota(self, name: str | None = None, *, media_type: str = "all") -> list[str]:
        if media_type not in (*MEDIA_TYPES, "all"):
            raise AccountError("media_type 只能是 image、video 或 all")
        data = self.load()
        if not data["accounts"]:
            raise AccountError("当前没有已注册的账号")
        targets = MEDIA_TYPES if media_type == "all" else (media_type,)
        now_text = utc_now()
        updated: list[str] = []
        if name is not None:
            valid = validate_account_name(name)
            entry = self._find(data, valid)
            if entry is None:
                raise AccountError(f"账号不存在：{valid}")
            entries = [entry]
        else:
            entries = data["accounts"]
        for entry in entries:
            for item in targets:
                entry["quota"][item] = _empty_quota_slot()
            entry["updated_at"] = now_text
            updated.append(entry["name"])
        self._save(data)
        return updated

    def remove_account(self, name: str, *, delete_profile: bool = False) -> dict[str, Any]:
        valid = validate_account_name(name)
        data = self.load()
        entry = self._find(data, valid)
        if entry is None:
            raise AccountError(f"账号不存在：{valid}")
        pdir = self.profile_dir(valid)
        deleted_profile = False
        if delete_profile and pdir.exists():
            # Verify no running browser holds the profile lock before deleting its user data directory.
            with ProfileLock(pdir):
                pass
            profiles_root = self.profiles_dir.resolve()
            resolved = pdir.resolve()
            if resolved.parent != profiles_root or pdir.is_symlink():
                raise AccountError(f"拒绝删除异常用户数据目录：{valid}")
            shutil.rmtree(resolved)
            deleted_profile = True
        data["accounts"] = [item for item in data["accounts"] if item["name"] != valid]
        if data["active_account"] == valid:
            replacement = next((item["name"] for item in data["accounts"] if item.get("enabled", True)), None)
            data["active_account"] = replacement or (data["accounts"][0]["name"] if data["accounts"] else None)
        self._save(data)
        return {
            "account": valid,
            "active_account": data["active_account"],
            "user_data_dir": str(pdir),
            "profile_deleted": deleted_profile,
        }
