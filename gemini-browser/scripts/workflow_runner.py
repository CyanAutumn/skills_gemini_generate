"""Run portable image/video workflows through the existing Gemini UI driver."""

from __future__ import annotations

import re
import uuid
from contextlib import suppress
from pathlib import Path

from account_store import AllAccountsQuotaExhaustedError, QuotaExceededError
from browser_session import BrowserSession, emit, redact
from local_state import RunStore, read_json, utc_now, verify_image, verify_saved_files, write_json


def workflow_record_path(output_dir, run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("无效的工作流运行 ID")
    return Path(output_dir).expanduser().resolve() / "workflow-runs" / run_id / "record.json"


def load_workflow_result(output_dir, run_id, verify=True):
    path = workflow_record_path(output_dir, run_id)
    record = read_json(path)
    if not isinstance(record, dict) or record.get("id") != run_id:
        raise ValueError("工作流运行记录与 ID 不匹配")
    if verify:
        for step in record.get("steps", []):
            verify_saved_files(step.get("files", []), step["type"])
    return record


class WorkflowRunner:
    def __init__(self, definition, output_dir, profile_dir, proxy=None,
                 session_factory=None, driver_factory=None,
                 account_store=None, account_name=None,
                 allow_account_switch=False, quota_cooldown=None):
        self.definition = definition
        self.output_dir = Path(output_dir).expanduser().resolve()
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.proxy = proxy
        self.session_factory = session_factory or BrowserSession
        self.driver_factory = driver_factory
        self.account_store = account_store
        self.account_name = account_name
        self.allow_account_switch = bool(allow_account_switch)
        self.quota_cooldown = quota_cooldown
        self.last_record = None

    def plan(self, parameters=None):
        return self.definition.plan(parameters)

    def _save(self):
        self.last_record["updated_at"] = utc_now()
        write_json(workflow_record_path(self.output_dir, self.last_record["id"]), self.last_record)

    @staticmethod
    def _references(specifications, completed):
        resolved = []
        for reference in specifications:
            if "step" in reference:
                previous = completed[reference["step"]]
                index = reference.get("file_index", 0)
                if index >= len(previous):
                    raise ValueError(f"前序步骤 {reference['step']} 没有第 {index} 个输出")
                reference = previous[index]
            checked = verify_image(reference["path"])
            if reference.get("sha256") and reference["sha256"] != checked["sha256"]:
                raise ValueError("参考图在工作流预检后发生变化，已停止执行")
            resolved.append(checked)
        return resolved

    @staticmethod
    def _copy_task_state(entry, task):
        entry.update(task_status=task["status"], files=task.get("files", []),
                     chat_cleanup=task.get("chat_cleanup"))

    def _step_candidates(self, media_type: str, preferred_account: str | None) -> list[tuple[str | None, Path]]:
        if self.account_store is None:
            return [(self.account_name, self.profile_dir)]
        names = self.account_store.candidate_accounts(
            media_type,
            pinned_account=self.account_name,
            preferred_account=preferred_account,
            allow_switch=self.allow_account_switch,
        )
        return [(name, self.account_store.profile_dir(name)) for name in names]

    def run(self, parameters=None):
        # Resolve every prompt, parameter and fixed reference before opening a
        # browser. A bad later step must not consume a successful earlier step.
        self.last_record = None
        plan = self.plan(parameters)
        if self.account_store is not None and plan["steps"]:
            # Fail fast before creating workflow output if all accounts are already in cooldown for any step.
            step_initial = None
            seen_types: set[str] = set()
            for step in plan["steps"]:
                media_type = step["type"]
                if media_type in seen_types:
                    continue
                seen_types.add(media_type)
                candidates_for_type = self._step_candidates(media_type, preferred_account=None)
                if step_initial is None:
                    step_initial = candidates_for_type[0]
            initial_account, initial_profile = step_initial
        else:
            initial_account, initial_profile = self.account_name, self.profile_dir
        now = utc_now()
        self.last_record = {
            "id": uuid.uuid4().hex, "workflow_name": self.definition.name,
            "workflow_directory": str(self.definition.directory),
            "workflow": self.definition.manifest, "parameters": plan["parameters"],
            "profile": str(initial_profile), "status": "running", "steps": [], "files": [],
            "created_at": now, "updated_at": now,
        }
        if initial_account is not None:
            self.last_record["account"] = initial_account
        self._save()
        path = workflow_record_path(self.output_dir, self.last_record["id"])
        emit("workflow_started", run_id=self.last_record["id"], name=self.definition.name,
             record=str(path), step_count=len(plan["steps"]))
        completed = {}
        active_entry = active_task = None
        current_session = None
        current_account = None
        current_profile = None

        def close_session(exc_type=None, exc_value=None, tb=None):
            nonlocal current_session, current_account, current_profile
            if current_session is None:
                return
            session_to_close = current_session
            current_session = None
            current_account = None
            current_profile = None
            session_to_close.__exit__(exc_type, exc_value, tb)

        def ensure_session(account_name: str | None, profile_dir: Path):
            nonlocal current_session, current_account, current_profile
            resolved = Path(profile_dir).resolve()
            if current_session is not None and current_profile == resolved:
                return current_session
            if current_session is not None:
                close_session()
            session = self.session_factory(resolved, proxy=self.proxy)
            entered = session.__enter__()
            try:
                if account_name is not None:
                    entered.account_name = account_name
                entered.navigate()
                entered.ensure_login(900)
            except BaseException as exc:
                entered.__exit__(type(exc), exc, exc.__traceback__)
                raise
            current_session = entered
            current_account = account_name
            current_profile = resolved
            return current_session

        if self.driver_factory is None:
            from gemini_web import GeminiImages
            driver_factory = GeminiImages
        else:
            driver_factory = self.driver_factory

        try:
            for step in plan["steps"]:
                active_entry = active_task = None
                references = self._references(step["references"], completed)
                step_directory = path.parent / "steps" / step["id"]
                store = RunStore(step_directory)
                candidates = self._step_candidates(step["type"], preferred_account=current_account)
                tried_accounts: list[str] = []
                attempts: list[dict] = []

                for attempt_index, (account_name, profile_dir) in enumerate(candidates):
                    if (attempt_index == 0 and current_account is not None
                            and account_name is not None and account_name != current_account):
                        emit(
                            "account_switched",
                            run_id=self.last_record["id"],
                            step_id=step["id"],
                            from_account=current_account,
                            to_account=account_name,
                            media_type=step["type"],
                            reason="当前账号该媒体类型处于额度冷却状态，切换至可用账号",
                            message=f"步骤 {step['id']} 自动从账号 {current_account} 切换到账号 {account_name}。",
                        )
                    session = ensure_session(account_name, profile_dir)
                    active_task = store.create(step["prompt"], profile_dir)
                    active_task.update(media_type=step["type"], references=references,
                                       workflow_run_id=self.last_record["id"], workflow_step=step["id"])
                    if account_name is not None:
                        active_task["account"] = account_name
                    store.save(active_task)
                    if active_entry is None:
                        active_entry = {
                            "id": step["id"], "type": step["type"], "status": "running",
                            "task_run_id": active_task["id"],
                            "task_record": str(store.path_for(active_task["id"])),
                            "output_dir": str(step_directory), "files": [],
                        }
                        if account_name is not None:
                            active_entry["account"] = account_name
                        active_entry["profile"] = str(profile_dir)
                        self.last_record["steps"].append(active_entry)
                    else:
                        active_entry.update(
                            status="running",
                            task_run_id=active_task["id"],
                            task_record=str(store.path_for(active_task["id"])),
                            profile=str(profile_dir),
                            files=[],
                        )
                        if account_name is not None:
                            active_entry["account"] = account_name
                        active_entry.pop("error", None)
                        active_entry.pop("chat_cleanup", None)
                    if attempts:
                        active_entry["attempts"] = list(attempts)
                    if account_name is not None:
                        self.last_record["account"] = account_name
                        tried_accounts.append(account_name)
                    self.last_record["profile"] = str(profile_dir)
                    self._save()
                    emit("workflow_step_started", run_id=self.last_record["id"],
                         step_id=step["id"], task_run_id=active_task["id"],
                         **({"account": account_name} if account_name is not None else {}))
                    try:
                        driver_factory(session, store).generate(active_task, step["timeout"])
                    except QuotaExceededError as quota_exc:
                        self._copy_task_state(active_entry, active_task)
                        quota_info = (
                            self.account_store.mark_quota_exhausted(
                                account_name, step["type"], quota_exc.reason,
                                cooldown_seconds=self.quota_cooldown,
                            )
                            if self.account_store is not None and account_name is not None
                            else {"cooldown_seconds": None, "cooldown_until": None}
                        )
                        attempts.append({
                            "account": account_name,
                            "profile": str(profile_dir),
                            "task_run_id": active_task["id"],
                            "task_record": str(store.path_for(active_task["id"])),
                            "status": "quota_exceeded",
                            "error": redact(quota_exc.reason),
                            "chat_cleanup": active_task.get("chat_cleanup"),
                            "finished_at": utc_now(),
                        })
                        active_entry["attempts"] = list(attempts)
                        self._save()
                        remaining = len(candidates) - attempt_index - 1
                        emit(
                            "account_quota_exhausted",
                            run_id=self.last_record["id"],
                            step_id=step["id"],
                            account=account_name,
                            media_type=step["type"],
                            reason=redact(quota_exc.reason),
                            cooldown_seconds=quota_info.get("cooldown_seconds"),
                            cooldown_until=quota_info.get("cooldown_until"),
                            remaining_accounts=remaining,
                        )
                        close_session()
                        if remaining > 0:
                            next_account = candidates[attempt_index + 1][0]
                            emit(
                                "account_switched",
                                run_id=self.last_record["id"],
                                step_id=step["id"],
                                from_account=account_name,
                                to_account=next_account,
                                media_type=step["type"],
                                reason=redact(quota_exc.reason),
                                message=f"步骤 {step['id']} 在账号 {account_name} 额度用完，自动切换到账号 {next_account}。",
                            )
                            continue
                        tried_text = "、".join(tried_accounts) if tried_accounts else str(profile_dir)
                        raise AllAccountsQuotaExhaustedError(
                            f"步骤 {step['id']} 所有可用账号的 {step['type']} 额度均已用完（已尝试：{tried_text}）。"
                            "可使用 login --add 登录新账号，或稍后重试 / 使用 account reset 重置冷却状态。",
                            media_type=step["type"],
                            tried_accounts=tried_accounts,
                        ) from quota_exc

                    self._copy_task_state(active_entry, active_task)
                    if attempts:
                        active_entry["attempts"] = list(attempts)
                    self._save()
                    if active_task["status"] != "succeeded":
                        raise RuntimeError(f"步骤 {step['id']} 没有成功保存结果，已停止后续步骤")
                    if active_task.get("chat_cleanup", {}).get("status") != "deleted":
                        raise RuntimeError(f"步骤 {step['id']} 的聊天尚未确认删除，已停止后续步骤")
                    if not active_task.get("files"):
                        raise RuntimeError(f"步骤 {step['id']} 没有输出文件")
                    files = verify_saved_files(active_task["files"], step["type"])
                    uncleaned_prior = [
                        item for item in attempts
                        if (item.get("chat_cleanup") or {}).get("status") not in {"deleted", "not_created"}
                    ]
                    if self.account_store is not None and account_name is not None:
                        self.account_store.mark_used(
                            account_name, step["type"], set_active=self.allow_account_switch,
                        )
                    if uncleaned_prior:
                        active_entry["files"] = files
                        active_entry["uncleaned_attempts"] = uncleaned_prior
                        self._save()
                        raise RuntimeError(
                            f"步骤 {step['id']} 已在新账号保存结果，但切换前账号的聊天尚未确认删除，已停止后续步骤"
                        )
                    active_entry.update(status="succeeded", files=files)
                    completed[step["id"]] = files
                    self.last_record["files"] = files
                    self._save()
                    emit("workflow_step_succeeded", run_id=self.last_record["id"],
                         step_id=step["id"], files=files,
                         **({"account": account_name} if account_name is not None else {}))
                    active_entry = active_task = None
                    break

            # A successful workflow also requires normal session shutdown.
            close_session()
            self.last_record["status"] = "succeeded"
            self._save()
            emit("workflow_succeeded", run_id=self.last_record["id"], files=self.last_record["files"],
                 record=str(path))
            return self.last_record
        except BaseException as exc:
            with suppress(BaseException):
                close_session(type(exc), exc, exc.__traceback__)
            if active_entry is not None:
                active_entry["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
                if active_task is not None:
                    self._copy_task_state(active_entry, active_task)
                active_entry["error"] = redact(str(exc))
            self.last_record.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed",
                                    error=redact(str(exc)))
            with suppress(Exception):
                self._save()
            emit("workflow_failed", run_id=self.last_record["id"], status=self.last_record["status"],
                 message=redact(str(exc)), record=str(path))
            raise
