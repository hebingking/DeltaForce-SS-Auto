from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path

import cancel
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_PAUSED

import winutil
from accounts import get_accounts
from cancel import RunCancelled
from planner import compute_schedule


class ScheduleManager:
    def __init__(
        self,
        config: dict,
        launcher,
        logger=print,
        notify=None,
        base_dir: str | Path | None = None,
        state_path: str | Path | None = None,
    ):
        self.config = config
        self.launcher = launcher
        self.log = logger
        self.notify = notify or (lambda title, message, error=False: None)
        self.base_dir = Path(base_dir) if base_dir else Path(__file__).resolve().parent
        self.state_path = (
            Path(state_path) if state_path else self.base_dir / "state.json"
        )
        self.scheduler = BackgroundScheduler()
        self._lock = threading.Lock()
        self._busy = False
        self._lock_retries = 0
        self._pending: list[tuple] = []
        self.mode = "per_account"
        self.points: list[dict] = []
        self.qm_points: list[dict] = []
        self._accounts_dirty = False

    def start(self) -> None:
        self.scheduler.start()
        self._restore()

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass

    def is_busy(self) -> bool:
        with self._lock:
            return self._busy

    def request_cancel(self, quiet: bool = False) -> bool:
        if not self.is_busy():
            if not quiet:
                self.log("[sched] 当前没有运行中的流程，取消请求忽略")
            return False
        cancel.request()
        self.log("[sched] 已请求取消当前流程")
        return True

    def _restore(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.log(f"[sched] 读取 state.json 失败: {exc}")
            return
        self.mode = "per_account"
        now = datetime.now()
        catch_up_hours = float(self.config.get("catch_up_hours", 24) or 0)
        future: list[dict] = []
        overdue: list[dict] = []
        for point in data.get("points", []):
            try:
                at = datetime.fromisoformat(point["at"])
            except Exception:
                continue
            if at > now:
                future.append(point)
            elif catch_up_hours > 0 and now - at <= timedelta(hours=catch_up_hours):
                overdue.append(point)
        self.points = future
        self._apply(future)
        qm_future: list[dict] = []
        qm_due: list[dict] = []
        dropped_qm = 0
        for point in data.get("qm_points", []):
            if not self._qm_point_enabled(point):
                dropped_qm += 1
                continue
            try:
                at = datetime.fromisoformat(point["at"])
            except Exception:
                continue
            if at > now:
                qm_future.append(point)
            elif catch_up_hours > 0 and now - at <= timedelta(
                hours=catch_up_hours
            ):
                qm_due.append(point)
        self.qm_points = qm_future
        if qm_due:
            fire_at = (now + timedelta(seconds=10)).isoformat(
                timespec="seconds"
            )
            for point in qm_due:
                item = dict(point)
                item["at"] = fire_at
                self.qm_points.append(item)
        self._apply_qm()
        if dropped_qm:
            self.log(
                f"[sched] 已忽略 {dropped_qm} 个军需处已关闭/账号未勾选的排程"
            )
            self._save()
        if overdue:
            keys = None
            if self.mode == "per_account":
                keys = sorted(
                    {p.get("account") for p in overdue if p.get("account")}
                ) or None
            self.log(
                f"[sched] 发现 {len(overdue)} 个已错过的时间点"
                f"（补跑窗口 {catch_up_hours:g} 小时），立即补跑"
            )
            self.trigger_now("补跑", self.mode, keys)

    def trigger_now(
        self,
        reason: str = "手动",
        mode: str | None = None,
        account_keys=None,
        phase: str = "normal",
    ) -> None:
        mode = mode or self.mode
        threading.Thread(
            target=self._run_pipeline,
            args=(reason, mode, account_keys, phase),
            daemon=True,
        ).start()

    def _run_pipeline(
        self,
        reason: str = "手动",
        mode: str = "per_account",
        account_keys=None,
        phase: str = "normal",
    ) -> None:
        mode = "per_account"
        with self._lock:
            if self._busy:
                self._pending.append(
                    (mode, account_keys, datetime.now(), phase)
                )
                self.log("[sched] 流程忙，本次已加入排队")
                return
            self._busy = True
        self.log(f"[sched] 执行流程（{reason}，模式 {mode}）")
        cancel.reset()
        completed_any = False
        cancelled = False
        try:
            if phase == "quartermaster":
                completed_any = self._run_quartermaster_phase(
                    reason, account_keys
                )
                return
            if phase == "exchange":
                completed_any = self._run_exchange_only_phase(
                    reason, account_keys
                )
                return
            if phase == "craft":
                completed_any = self._run_craft_only_phase(
                    reason, account_keys
                )
                return
            if winutil.is_desktop_locked():
                self.log("[sched] 当前为锁屏/安全桌面，跳过本次流程")
                self._schedule_lock_retry(reason, mode, account_keys)
                return
            accounts = get_accounts(self.config)
            if account_keys is not None:
                wanted = set(account_keys)
                accounts = [a for a in accounts if a["key"] in wanted]
            if not accounts:
                self.log("[sched] 没有可执行的账号")
                return
            self.log(
                "[sched] 本次账号: "
                + "、".join(a["label"] for a in accounts)
            )
            points: list[dict] = []
            results: dict[str, dict] = {}
            updated_keys: set[str] = set()
            for account in accounts:
                cancel.check()
                try:
                    result = self.launcher.run(account)
                    completed_any = True
                    results[account["key"]] = result
                    captured = datetime.fromisoformat(result["captured_at"])
                    new_points = compute_schedule(
                        captured,
                        result["timers"],
                        self.config["rule"]["group_threshold_minutes"],
                        self.config["rule"]["buffer_seconds"],
                    )
                    for point in new_points:
                        point["account"] = account["key"]
                        point["label"] = account["label"]
                    points.extend(new_points)
                    if new_points:
                        updated_keys.add(account["key"])
                    else:
                        self.log(
                            f"[sched] {account['label']} 未生成新排程，"
                            f"保留原排程"
                        )
                except RunCancelled:
                    raise
                except Exception as exc:
                    self.log(f"[sched] {account['label']} 流程失败: {exc}")
                    self.notify(
                        f"{account['label']} 流程失败", str(exc), error=True
                    )

            self.mode = "per_account"
            if not updated_keys:
                self.log(
                    "[sched] 本次没有账号生成新排程，保留原排程"
                )
                self._save()
            else:
                keys = updated_keys
                kept = [
                    p
                    for p in self.points
                    if p.get("account") not in keys
                    and not (
                        set(p.get("accounts") or []) & keys
                    )
                ]
                self.set_points(kept + points, "per_account")

            exchange_accounts = [
                a for a in accounts if self.launcher.has_exchange(a)
            ]
            for account in exchange_accounts:
                cancel.check()
                try:
                    exchange_result = self.launcher.run_exchange(account)
                    if exchange_result.get("skipped") == "no_work":
                        self.log(
                            f"[sched] {account['label']} 今日无兑换任务，"
                            f"跳过（未启动游戏）"
                        )
                        continue
                    completed_any = True
                    self._handle_qm_restock(
                        account, exchange_result.get("quartermaster")
                    )
                    self.log(f"[sched] {account['label']} 兑换阶段完成")
                except RunCancelled:
                    raise
                except Exception as exc:
                    self.log(
                        f"[sched] {account['label']} 兑换阶段失败: {exc}"
                    )
                    self.notify(
                        f"{account['label']} 兑换阶段失败",
                        str(exc),
                        error=True,
                    )

            parts: list[str] = []
            for account in accounts:
                result = results.get(account["key"])
                if not result:
                    continue
                timers = result.get("timers", {})
                text = "；".join(
                    f"{name} {data.get('text') or data.get('seconds')}"
                    for name, data in timers.items()
                ) or "无倒计时"
                parts.append(f"{account['label']}：{text}")
            self.notify("流程完成", " | ".join(parts) or "无结果")
        except RunCancelled:
            cancelled = True
            self.log("[sched] 用户取消，已停止本次流程")
            self.notify("流程已取消", "用户取消当前流程")
        except Exception as exc:
            self.log(f"[sched] 流程失败: {exc}")
            self.notify("自动流程失败", str(exc), error=True)
        finally:
            if cancelled:
                with self._lock:
                    self._pending.clear()
            if (
                completed_any
                and not cancelled
                and self.config.get("close_wegame_after_run", False)
            ):
                try:
                    delay = float(
                        self.config.get("close_wegame_delay_seconds", 5) or 0
                    )
                    self.launcher.close_wegame_window(delay)
                except RunCancelled:
                    pass
                except Exception as exc:
                    self.log(f"[sched] 关闭 WeGame 失败: {exc}")
            cancel.reset()
            dirty = False
            with self._lock:
                self._busy = False
                if self._accounts_dirty:
                    self._accounts_dirty = False
                    dirty = True
            if dirty:
                self._prune_missing_accounts()
            self._drain_pending()

    def _selected_accounts(self, account_keys):
        accounts = get_accounts(self.config)
        if account_keys is not None:
            wanted = set(account_keys)
            accounts = [a for a in accounts if a["key"] in wanted]
        return accounts

    def _run_exchange_only_phase(self, reason: str, account_keys) -> bool:
        self.log(f"[sched] 执行仅兑换（{reason}）")
        if winutil.is_desktop_locked():
            self.log("[sched] 当前为锁屏/安全桌面，跳过本次仅兑换")
            self.notify("仅兑换未执行", "当前锁屏，未执行", error=True)
            return False
        accounts = [
            account
            for account in self._selected_accounts(account_keys)
            if self.launcher.has_exchange(account)
        ]
        if not accounts:
            self.log("[sched] 仅兑换没有可执行账号")
            self.notify(
                "仅兑换未执行", "没有已启用的子弹/军需处账号", error=True
            )
            return False
        self.log(
            "[sched] 本次仅兑换账号: "
            + "、".join(a["label"] for a in accounts)
        )
        done_labels: list[str] = []
        for account in accounts:
            cancel.check()
            try:
                result = self.launcher.run_exchange(
                    account, supplement_craft=False
                )
                if result.get("skipped") == "no_work":
                    self.log(
                        f"[sched] {account['label']} 今日无兑换任务，"
                        f"跳过（未启动游戏）"
                    )
                    continue
                done_labels.append(account["label"])
                self._handle_qm_restock(
                    account, result.get("quartermaster")
                )
                self.log(f"[sched] {account['label']} 仅兑换完成")
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[sched] {account['label']} 仅兑换失败: {exc}")
                self.notify(
                    f"{account['label']} 仅兑换失败", str(exc), error=True
                )
        if done_labels:
            self.notify("仅兑换完成", "、".join(done_labels))
        else:
            self.notify(
                "仅兑换未执行",
                "今日无待兑换子弹或军需处任务",
            )
        return bool(done_labels)

    def _run_craft_only_phase(self, reason: str, account_keys) -> bool:
        self.log(f"[sched] 执行仅制造领取（{reason}）")
        if winutil.is_desktop_locked():
            self.log("[sched] 当前为锁屏/安全桌面，跳过仅制造领取")
            self.notify("制造领取未执行", "当前锁屏，未执行", error=True)
            return False
        accounts = self._selected_accounts(account_keys)
        if not accounts:
            self.log("[sched] 仅制造领取没有可执行账号")
            self.notify("制造领取未执行", "没有可执行账号", error=True)
            return False
        self.log(
            "[sched] 本次仅制造领取账号: "
            + "、".join(a["label"] for a in accounts)
        )
        points: list[dict] = []
        results: dict[str, dict] = {}
        updated_keys: set[str] = set()
        done_labels: list[str] = []
        for account in accounts:
            cancel.check()
            try:
                result = self.launcher.run_craft(account)
                done_labels.append(account["label"])
                results[account["key"]] = result
                captured = datetime.fromisoformat(result["captured_at"])
                new_points = compute_schedule(
                    captured,
                    result["timers"],
                    self.config["rule"]["group_threshold_minutes"],
                    self.config["rule"]["buffer_seconds"],
                )
                for point in new_points:
                    point["account"] = account["key"]
                    point["label"] = account["label"]
                points.extend(new_points)
                if new_points:
                    updated_keys.add(account["key"])
                else:
                    self.log(
                        f"[sched] {account['label']} 未生成新排程，"
                        f"保留原排程"
                    )
                self.log(f"[sched] {account['label']} 仅制造领取完成")
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(
                    f"[sched] {account['label']} 仅制造领取失败: {exc}"
                )
                self.notify(
                    f"{account['label']} 制造领取失败",
                    str(exc),
                    error=True,
                )
        if not updated_keys:
            self.log(
                "[sched] 本次仅制造领取没有生成新排程，保留原排程"
            )
            self._save()
        else:
            keys = updated_keys
            kept = [
                p
                for p in self.points
                if p.get("account") not in keys
                and not (
                    set(p.get("accounts") or []) & keys
                )
            ]
            self.set_points(kept + points, "per_account")
        if done_labels:
            parts: list[str] = []
            for account in accounts:
                result = results.get(account["key"])
                if not result:
                    continue
                timers = result.get("timers", {})
                text = "；".join(
                    f"{name} {data.get('text') or data.get('seconds')}"
                    for name, data in timers.items()
                ) or "无倒计时"
                parts.append(f"{account['label']}：{text}")
            self.notify(
                "制造领取完成", " | ".join(parts) or "无结果"
            )
        return bool(done_labels)

    def _drain_pending(self) -> None:
        with self._lock:
            if self._busy or not self._pending:
                return
            catch_up = float(self.config.get("catch_up_hours", 24) or 0)
            now = datetime.now()
            while self._pending:
                mode, keys, queued_at, phase = self._pending.pop(0)
                if catch_up and now - queued_at > timedelta(hours=catch_up):
                    continue
                threading.Thread(
                    target=self._run_pipeline,
                    args=("排队补跑", mode, keys, phase),
                    daemon=True,
                ).start()
                return

    def set_points(self, points: list[dict], mode: str | None = None) -> None:
        self.mode = "per_account"
        now = datetime.now()
        self.points = [
            point
            for point in points
            if datetime.fromisoformat(point["at"]) > now
        ]
        self.points.sort(key=lambda point: point["at"])
        self._apply(self.points)
        self._save()

    def reload_accounts(self) -> None:
        if self.is_busy():
            self._accounts_dirty = True
            self.log("[sched] 账号已修改，将在本次流程结束后刷新排程")
            return
        self._prune_missing_accounts()

    def _account_by_key(self, key: str):
        for account in get_accounts(self.config):
            if account["key"] == key:
                return account
        return None

    def _qm_point_enabled(self, point: dict) -> bool:
        key = str(point.get("account") or "")
        if not key:
            return False
        account = self._account_by_key(key)
        checker = getattr(self.launcher, "quartermaster_has_items", None)
        return bool(account and checker and checker(account))

    def _prune_disabled_qm_points(self) -> None:
        kept = [
            point
            for point in self.qm_points
            if self._qm_point_enabled(point)
        ]
        if len(kept) == len(self.qm_points):
            return
        dropped = len(self.qm_points) - len(kept)
        self.qm_points = kept
        self._apply_qm()
        self._save()
        self.log(f"[sched] 已移除 {dropped} 个军需处已关闭的残留排程")

    @staticmethod
    def _point_keys(point: dict) -> list[str]:
        raw = point.get("accounts") or (
            [point.get("account")] if point.get("account") else []
        )
        return sorted({str(key) for key in raw if key})

    def _prune_missing_accounts(self) -> None:
        accounts = {
            account["key"]: account for account in get_accounts(self.config)
        }
        kept_points: list[dict] = []
        for point in self.points:
            keys = self._point_keys(point)
            if keys and not all(key in accounts for key in keys):
                self.log(
                    "[sched] 移除已删除/禁用账号的排程: "
                    + "、".join(key for key in keys if key not in accounts)
                )
                continue
            if keys:
                point["label"] = accounts[keys[0]]["label"]
            kept_points.append(point)
        self.points = kept_points

        kept_qm: list[dict] = []
        for point in self.qm_points:
            key = str(point.get("account") or "")
            if not self._qm_point_enabled(point):
                self.log(
                    f"[sched] 移除已关闭/账号未勾选的军需处排程: "
                    f"{key or '未知'}"
                )
                continue
            account = accounts.get(key)
            if account is not None:
                point["label"] = account["label"]
            kept_qm.append(point)
        self.qm_points = kept_qm

        self._apply(self.points)
        self._apply_qm()
        self._save()

    def _apply(self, points: list[dict]) -> None:
        for job in self.scheduler.get_jobs():
            if job.id.startswith("auto-"):
                self.scheduler.remove_job(job.id)
        catch_up_hours = float(self.config.get("catch_up_hours", 24) or 0)
        grace = int(max(1800, min(catch_up_hours * 3600, 86400)))
        ordered = sorted(points, key=lambda p: p["at"])
        account_labels = {
            account["key"]: account["label"]
            for account in get_accounts(self.config)
        }
        for point in ordered:
            at = datetime.fromisoformat(point["at"])
            if at <= datetime.now():
                continue
            raw_keys = point.get("accounts") or (
                [point["account"]] if point.get("account") else []
            )
            keys = sorted({str(key) for key in raw_keys if key})
            if not keys:
                plans = [(None, point.get("label") or "默认")]
            else:
                plans = [
                    (key, account_labels.get(key, key)) for key in keys
                ]
            for key, label in plans:
                job_id = (
                    "auto-"
                    + at.strftime("%Y%m%d%H%M%S")
                    + "-"
                    + (key or "default")
                )
                self.scheduler.add_job(
                    self._run_pipeline,
                    "date",
                    run_date=at,
                    id=job_id,
                    kwargs={
                        "reason": "定时",
                        "mode": "per_account",
                        "account_keys": [key] if key else None,
                    },
                    misfire_grace_time=grace,
                    coalesce=True,
                    replace_existing=True,
                )
                self.log(
                    f"[sched] 计划 {at:%Y-%m-%d %H:%M:%S} 自动启动"
                    f"（{label} / {point.get('anchor', '')}）"
                )

    def _run_quartermaster_phase(self, reason: str, account_keys) -> bool:
        self.log("[sched] 执行军需处补货重试")
        accounts = get_accounts(self.config)
        if account_keys is not None:
            wanted = set(account_keys)
            accounts = [a for a in accounts if a["key"] in wanted]
        accounts = [
            account
            for account in accounts
            if self.launcher.quartermaster_has_items(account)
        ]
        if not accounts:
            self.log(
                "[sched] 军需处已关闭/账号未勾选/无物品，"
                "跳过并清理残留排程"
            )
            self._prune_disabled_qm_points()
            return False
        if winutil.is_desktop_locked():
            minutes = max(1, int(self.config.get("lock_retry_minutes", 5)))
            fire_at = (
                datetime.now() + timedelta(minutes=minutes)
            ).isoformat(timespec="seconds")
            for account in accounts:
                self._schedule_qm_retry(
                    account["key"], account["label"], fire_at
                )
            self.log(f"[sched] 当前锁屏，军需处重试改到 {minutes} 分钟后")
            self.notify(
                "军需处补货未执行", "当前锁屏，已重新安排", error=True
            )
            return False
        completed = False
        for account in accounts:
            cancel.check()
            try:
                results = self.launcher.run_quartermaster(account)
                completed = True
                self._handle_qm_restock(account, results)
                self.log(f"[sched] {account['label']} 军需处补货完成")
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(
                    f"[sched] {account['label']} 军需处补货失败: {exc}"
                )
                self.notify(
                    f"{account['label']} 军需处补货失败",
                    str(exc),
                    error=True,
                )
        self._prune_qm_points()
        self._prune_disabled_qm_points()
        self.notify(
            "军需处补货完成",
            "、".join(a["label"] for a in accounts) if completed else "无结果",
        )
        return completed

    def _handle_qm_restock(self, account: dict, results) -> None:
        if not isinstance(results, list):
            return
        times = []
        for result in results:
            if not isinstance(result, dict):
                continue
            at = result.get("restock_at")
            if not at:
                continue
            try:
                datetime.fromisoformat(at)
            except Exception:
                continue
            times.append(at)
        if not times:
            return
        earliest = min(times, key=lambda value: datetime.fromisoformat(value))
        self._schedule_qm_retry(
            account["key"], account["label"], earliest
        )

    def _schedule_qm_retry(
        self, account_key: str, label: str, at_iso: str
    ) -> None:
        if not self._qm_point_enabled({"account": account_key}):
            self.log(
                f"[sched] 军需处已关闭/账号未勾选，忽略补货排程（{label}）"
            )
            return
        try:
            at = datetime.fromisoformat(at_iso)
        except Exception:
            return
        now = datetime.now()
        if at <= now:
            at = now + timedelta(minutes=1)
        existing = [
            p
            for p in self.qm_points
            if p.get("account") == account_key
            and datetime.fromisoformat(p["at"]) > now
        ]
        if existing:
            earliest = min(
                datetime.fromisoformat(p["at"]) for p in existing
            )
            if earliest <= at:
                self.log(
                    f"[sched] 军需处补货已有更早安排 {earliest:%H:%M:%S}，保留"
                )
                return
        self.qm_points = [
            p for p in self.qm_points if p.get("account") != account_key
        ]
        self.qm_points.append(
            {
                "at": at.isoformat(timespec="seconds"),
                "account": account_key,
                "label": label,
            }
        )
        self.qm_points.sort(key=lambda p: p["at"])
        self._apply_qm()
        self._save()
        self.log(
            f"[sched] 军需处售罄，安排 {at:%Y-%m-%d %H:%M:%S} 补货重试（{label}）"
        )

    def _apply_qm(self) -> None:
        for job in self.scheduler.get_jobs():
            if job.id.startswith("qm-"):
                self.scheduler.remove_job(job.id)
        catch_up_hours = float(self.config.get("catch_up_hours", 24) or 0)
        grace = int(max(1800, min(catch_up_hours * 3600, 86400)))
        now = datetime.now()
        for point in self.qm_points:
            if not self._qm_point_enabled(point):
                continue
            try:
                at = datetime.fromisoformat(point["at"])
            except Exception:
                continue
            if at <= now:
                continue
            account_key = point.get("account") or ""
            job_id = f"qm-{account_key}-{at:%Y%m%d%H%M%S}"
            self.scheduler.add_job(
                self._run_pipeline,
                "date",
                run_date=at,
                id=job_id,
                kwargs={
                    "reason": "军需处补货",
                    "mode": self.mode,
                    "account_keys": [account_key] if account_key else None,
                    "phase": "quartermaster",
                },
                misfire_grace_time=grace,
                coalesce=True,
                replace_existing=True,
            )
            self.log(
                f"[sched] 计划 {at:%Y-%m-%d %H:%M:%S} 军需处补货重试"
                f"（{point.get('label') or account_key}）"
            )

    def _prune_qm_points(self) -> None:
        now = datetime.now()
        kept = []
        for point in self.qm_points:
            try:
                if datetime.fromisoformat(point["at"]) > now:
                    kept.append(point)
            except Exception:
                continue
        if len(kept) != len(self.qm_points):
            self.qm_points = kept
            self._apply_qm()
            self._save()

    def _save(self) -> None:
        data = {
            "mode": self.mode,
            "points": self.points,
            "qm_points": self.qm_points,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            self.state_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            self.log(f"[sched] 保存状态失败: {exc}")

    def _schedule_lock_retry(
        self, reason: str, mode: str, account_keys
    ) -> None:
        minutes = max(1, int(self.config.get("lock_retry_minutes", 5)))
        max_retries = int(self.config.get("lock_retry_max", 24))
        if self._lock_retries >= max_retries:
            self.log("[sched] 锁屏重试次数已达上限，放弃本轮")
            self.notify("自动流程未执行", "电脑长时间处于锁屏状态", error=True)
            return
        self._lock_retries += 1
        fire_at = datetime.now() + timedelta(minutes=minutes)
        self.scheduler.add_job(
            self._run_pipeline,
            "date",
            run_date=fire_at,
            id="retry-" + fire_at.strftime("%Y%m%d%H%M%S"),
            kwargs={
                "reason": "锁屏重试",
                "mode": mode,
                "account_keys": account_keys,
            },
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )
        self.log(
            f"[sched] 锁屏状态，{minutes} 分钟后重试"
            f"（第 {self._lock_retries}/{max_retries} 次）"
        )

    def next_points_text(self) -> str:
        header = "模式：QQ/微信独立排程"
        if self.scheduler.state == STATE_PAUSED:
            header = "（已暂停）" + header
        lines = [
            f"{point['at'][:19].replace('T', ' ')}  "
            f"{point.get('label') or '默认'}  {point.get('anchor', '')}"
            for point in self.points
        ]
        for point in self.qm_points:
            if not self._qm_point_enabled(point):
                continue
            lines.append(
                f"{point['at'][:19].replace('T', ' ')}  "
                f"{point.get('label') or '默认'}  军需处补货重试"
            )
        if not lines:
            return header + "\n暂无自动启动计划"
        lines.sort()
        return header + "\n" + "\n".join(lines)

    def toggle_pause(self) -> bool:
        if self.scheduler.state == STATE_PAUSED:
            self.scheduler.resume()
            self.log("[sched] 已恢复自动启动")
            return True
        self.scheduler.pause()
        self.log("[sched] 已暂停自动启动")
        return False
