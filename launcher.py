from __future__ import annotations

import ctypes
import json
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

import cancel
import winutil
from accounts import (
    AccountStore,
    SecretStore,
    SecretStoreError,
    get_accounts,
    parse_uid,
)
from arrange import ArrangeRunner, TPL_DIR
from arrange_flow import ArrangeFlowRunner
from cancel import RunCancelled
from exchange import ExchangeRunner
from ocr_backend import normalize
from quartermaster import QuartermasterRunner
from reader import BASE_DIR, LOGIN_KEYWORDS, Reader, find_line, match_score
from ticket_run import (
    TicketRunRunner,
    activity_continue_hint,
    is_16_10,
)
from weekly import WeeklyClaimRunner
from workshop import Workshop


class LaunchError(RuntimeError):
    pass


class AccountSelectorError(LaunchError):
    pass


# 仓库「整理仓库」是纯图标按钮（右侧仓库面板左下角的层叠图形，没有文字）：
# 模板匹配（多尺度，适配不同分辨率）优先 → 比例坐标兜底 → 悬停确认浮窗文字「整理仓库」才点击。
WAREHOUSE_SORT_ICON_TEMPLATE = "sort_warehouse_icon.png"
WAREHOUSE_SORT_ICON_ROI = (0.60, 0.66, 0.72, 0.93)  # x0, x1, y0, y1
WAREHOUSE_SORT_ICON_SCALES = tuple(round(0.70 + 0.05 * i, 2) for i in range(15))
WAREHOUSE_SORT_ICON_THRESHOLD = 0.60
# 悬停浮窗文字（实测浮窗：「整理仓库 / 单击进入整理模式 / 双击整理当前分页」）
WAREHOUSE_SORT_TOOLTIP_KEYWORDS = ("整理仓库", "进入整理模式", "整理当前分页")
# 图标位置比例（实测：16:10 2560×1600 图标中心 ≈(1608,1367)≈(0.628W,0.854H)；
# 16:9 2560×1440 图标中心 ≈(1608,1207)≈(0.628W,0.838H)，x 比例一致、y 随高度上移）
WAREHOUSE_SORT_RATIO_16_10 = (0.628, 0.854)
WAREHOUSE_SORT_RATIO_16_9 = (0.628, 0.838)


class Launcher:
    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self.workshop = Workshop(config, logger, self.reader)
        self.exchange = ExchangeRunner(
            config,
            logger,
            self.reader,
            recover_page=self._recover_exchange_page,
        )
        self.quartermaster = QuartermasterRunner(config, logger, self.reader)
        self.weekly_claim = WeeklyClaimRunner(config, logger, self.reader)
        self.ticket_run = TicketRunRunner(config, logger, self.reader)
        self.arrange = ArrangeRunner(config, logger, self.reader)
        self.secrets = SecretStore()
        self._teqin_snapshot = None
        self.session_path = BASE_DIR / "wegame_session.json"
        self.arrange_state_path = BASE_DIR / "arrange_flow_state.json"

    def run(self, account: dict | None = None, on_read=None) -> dict:
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 流程开始 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account)
        # 顺序：先领取/制造（每天必做、耗时短），再读取工位倒计时。
        # 交易行子弹和军需处兑换已拆到独立的兑换阶段。
        if self.config.get("craft", {}).get("enabled", True):
            try:
                craft_results = self.workshop.run(
                    game, wait_seconds=self._inline_wait_seconds()
                )
                self.note_armor_station_crafted(account, craft_results)
                self._maybe_sort_warehouse(game, craft_results, account)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[launcher] 领取/制作流程失败: {exc}")
        cancel.check()
        self._ensure_teqin_page(game, "读取倒计时")
        result = self.reader.read(game, snapshot=self._teqin_snapshot)
        cancel.check()
        self.log(
            "[launcher] 读取结果: "
            + json.dumps(result["timers"], ensure_ascii=False)
        )
        if account:
            result["account"] = account["key"]
            result["account_label"] = account["label"]
        if on_read is not None:
            try:
                on_read(result)
            except Exception as exc:
                self.log(f"[launcher] 更新排程失败: {exc}")
        ticket_result = self._maybe_ticket_run(game, account, result)
        if ticket_result is not None:
            result["ticket"] = ticket_result
        if self.config.get("exit_game_after_read", True):
            self._quit_game(game)
        return result

    def run_full(self, account: dict | None = None, on_read=None) -> dict:
        """制造/领取 + 子弹兑换 + 军需处兑换 + 读取倒计时，同一游戏会话完成。"""
        label = account["label"] if account else "默认"
        account_key = account["key"] if account else ""
        self.log(
            "=" * 24
            + f" 完整流程 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account)
        craft_results: list[dict] = []
        craft_error = ""
        if self.config.get("craft", {}).get("enabled", True):
            try:
                craft_results = self.workshop.run(
                    game, wait_seconds=self._inline_wait_seconds()
                )
                self.note_armor_station_crafted(account, craft_results)
                self._maybe_sort_warehouse(game, craft_results, account)
            except RunCancelled:
                raise
            except Exception as exc:
                craft_error = str(exc)
                self.log(f"[launcher] 领取/制作流程失败: {exc}")

        exchange_result = "skipped"
        pending: list[str] = []
        if self.exchange_stage_enabled(account):
            pending = self.exchange.pending_items(account_key)
        if pending:
            self.log(
                "[launcher] 今日仍待兑换："
                + "、".join(pending)
                + "，进入交易行"
            )
            try:
                exchange_result = self.exchange.run(game, account_key)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[launcher] 交易行兑换失败: {exc}")
                exchange_result = str(exc)

        quartermaster_result = "skipped"
        qm_has_items = self.quartermaster_has_items(account)
        if qm_has_items:
            qm_waiting, qm_next = self.quartermaster.waiting_for_restock(
                account_key
            )
            if qm_waiting:
                self.log(
                    f"[launcher] 军需处等待补货 {qm_next}，跳过本轮"
                )
            elif not self._ensure_teqin_page(game, "军需处"):
                self.log("[launcher] 未能回到特勤处，跳过军需处")
                quartermaster_result = "未能回到特勤处，跳过军需处"
            else:
                try:
                    quartermaster_result = self.quartermaster.run(
                        game, account_key
                    )
                except RunCancelled:
                    raise
                except Exception as exc:
                    self.log(f"[launcher] 军需处兑换失败: {exc}")
                    quartermaster_result = str(exc)

        cancel.check()
        self._ensure_teqin_page(game, "读取倒计时")
        result = self.reader.read(game, snapshot=self._teqin_snapshot)
        cancel.check()
        self.log(
            "[launcher] 读取结果: "
            + json.dumps(result["timers"], ensure_ascii=False)
        )
        result["craft"] = craft_results
        if craft_error:
            result["craft_error"] = craft_error
        result["exchange"] = exchange_result
        result["quartermaster"] = quartermaster_result
        if account:
            result["account"] = account["key"]
            result["account_label"] = account["label"]
        if on_read is not None:
            try:
                on_read(result)
            except Exception as exc:
                self.log(f"[launcher] 更新排程失败: {exc}")
        ticket_result = self._maybe_ticket_run(game, account, result)
        if ticket_result is not None:
            result["ticket"] = ticket_result
        if self.config.get("exit_game_after_read", True):
            self._quit_game(game)
        return result

    def _inline_wait_seconds(self) -> float:
        return float(
            self.config.get("rule", {}).get("inline_wait_seconds", 180) or 0
        )

    def _prepare_game(self, account: dict | None, stop_at_lobby: bool = False):
        label = account["label"] if account else "默认"
        cancel.check()
        if winutil.is_desktop_locked():
            raise LaunchError("当前为锁屏/安全桌面，无法操作游戏")
        game = self._find_game()
        if game:
            uid = self._read_uid(game)
            expected = self._expected_uid(account) if account else ""
            if account and (uid is None or (expected and uid != expected)):
                self.log(
                    f"[account] 当前游戏账号 {uid or '未知'} 与目标 {label} 不符，"
                    f"退出后重新启动"
                )
                self._quit_game(game)
                game = None
            else:
                self.log(
                    f"[launcher] 游戏已在运行（UID {uid or '未读到'}），直接接管"
                )
                winutil.activate(game.hwnd)
        if game is None:
            self._open_delta_and_launch(account)
            game = self._wait_game_window()
        self._verify_account(game, account)
        self._drive_to_teqin(
            game, account=account, stop_at_lobby=stop_at_lobby
        )
        time.sleep(2.0)
        return game

    def exchange_stage_enabled(self, account: dict | None) -> bool:
        section = self.config.get("exchange", {})
        if not section.get("enabled", True):
            return False
        key = account["key"] if account else ""
        return bool((section.get("accounts") or {}).get(key, True))

    def quartermaster_stage_enabled(self, account: dict | None) -> bool:
        section = self.config.get("quartermaster", {})
        if not section.get("enabled", False):
            return False
        key = account["key"] if account else ""
        return bool((section.get("accounts") or {}).get(key, True))

    def quartermaster_has_items(self, account: dict | None) -> bool:
        if not self.quartermaster_stage_enabled(account):
            return False
        items = self.config.get("quartermaster", {}).get("items", [])
        return any(
            isinstance(item, dict)
            and item.get("enabled", True)
            and str(item.get("name") or "").strip()
            for item in items
        )

    def has_exchange(self, account: dict | None) -> bool:
        return self.exchange_stage_enabled(account) or self.quartermaster_stage_enabled(account)

    def run_craft(self, account: dict | None = None, on_read=None) -> dict:
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 制造领取阶段 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account)
        craft_results: list[dict] = []
        try:
            if self.config.get("craft", {}).get("enabled", True):
                try:
                    craft_results = self.workshop.run(
                        game, wait_seconds=self._inline_wait_seconds()
                    )
                    self.log(
                        f"[launcher] 制造领取结果: {craft_results}"
                    )
                    self.note_armor_station_crafted(account, craft_results)
                    self._maybe_sort_warehouse(game, craft_results, account)
                except RunCancelled:
                    raise
                except Exception as exc:
                    self.log(f"[launcher] 制造领取失败: {exc}")
            else:
                self.log("[launcher] 制造功能未启用，仅读取倒计时")
            cancel.check()
            self._ensure_teqin_page(game, "读取倒计时")
            result = self.reader.read(game, snapshot=self._teqin_snapshot)
            cancel.check()
            self.log(
                "[launcher] 读取结果: "
                + json.dumps(result["timers"], ensure_ascii=False)
            )
            result["craft"] = craft_results
            if account:
                result["account"] = account["key"]
                result["account_label"] = account["label"]
            if on_read is not None:
                try:
                    on_read(result)
                except Exception as exc:
                    self.log(f"[launcher] 更新排程失败: {exc}")
            return result
        finally:
            try:
                self._quit_game(game, "制造领取完成")
            except RunCancelled:
                pass
            except Exception as exc:
                self.log(f"[launcher] 制造领取退出游戏失败: {exc}")

    def run_exchange(
        self, account: dict | None = None, supplement_craft: bool = True
    ) -> dict:
        label = account["label"] if account else "默认"
        account_key = account["key"] if account else ""
        self.log(
            "=" * 24
            + f" 兑换阶段 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        pending: list[str] = []
        if self.exchange_stage_enabled(account):
            pending = self.exchange.pending_items(account_key)
        qm_has_items = self.quartermaster_has_items(account)
        qm_waiting = False
        qm_next = None
        if qm_has_items:
            qm_waiting, qm_next = self.quartermaster.waiting_for_restock(
                account_key
            )
        qm_work = qm_has_items and not qm_waiting
        if not pending and not qm_work:
            if not self.exchange_stage_enabled(account):
                reason = "子弹兑换未启用"
            elif not self.exchange.items:
                reason = "未配置兑换子弹"
            else:
                reason = "今日兑换子弹已全部完成"
            if not qm_has_items:
                reason += "，军需处未启用/无待执行物品"
            elif qm_waiting:
                reason += f"，军需处等待补货 {qm_next or '（时间未识别）'}"
            else:
                reason += "，军需处无待执行物品"
            self.log(
                f"[launcher] {reason}；跳过兑换阶段（不启动游戏）"
            )
            return {
                "exchange": "skipped",
                "quartermaster": "skipped",
                "skipped": "no_work",
            }
        delay = float(
            self.config.get("exchange", {}).get("start_delay_seconds", 10)
            or 0
        )
        if delay > 0 and self._find_game() is None:
            self.log(
                f"[launcher] 兑换阶段启动前等待 {delay:g} 秒，"
                f"等游戏完全退出"
            )
            self._wait_game_process_exit(15)
            deadline = time.time() + delay
            while time.time() < deadline:
                cancel.check()
                time.sleep(min(0.5, max(0.0, deadline - time.time())))
        game = self._prepare_game(account)
        results: dict = {}
        # 兑换前补制造：有闲置工位就领取/制作，全部生产中会快速跳过
        if supplement_craft and self.config.get("craft", {}).get("enabled", True):
            try:
                craft_results = self.workshop.run(game)
                results["craft"] = "ok"
                self._maybe_sort_warehouse(game, craft_results, account)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[launcher] 兑换前补制造失败: {exc}")
                results["craft"] = str(exc)
            time.sleep(1.5)
        elif not supplement_craft:
            self.log("[launcher] 仅兑换模式：跳过补制造")

        if self.exchange_stage_enabled(account):
            if not pending:
                if self.exchange.items:
                    self.log(
                        "[launcher] 今日兑换子弹已全部完成，"
                        "跳过交易行（不进入兑换流程）"
                    )
                else:
                    self.log("[launcher] 未配置兑换子弹，跳过交易行")
                results["exchange"] = "skipped"
            else:
                self.log(
                    "[launcher] 今日仍待兑换："
                    + "、".join(pending)
                    + "，进入交易行"
                )
                try:
                    results["exchange"] = self.exchange.run(game, account_key)
                except RunCancelled:
                    raise
                except Exception as exc:
                    self.log(f"[launcher] 交易行兑换失败: {exc}")
                    results["exchange"] = str(exc)
                time.sleep(1.5)

        if qm_has_items:
            if qm_waiting:
                self.log(
                    f"[launcher] 军需处等待补货 {qm_next}，跳过本轮"
                )
                results["quartermaster"] = "skipped"
            else:
                if not self._ensure_teqin_page(game, "军需处"):
                    self.log("[launcher] 未能回到特勤处，跳过军需处")
                    results["quartermaster"] = "未能回到特勤处，跳过军需处"
                else:
                    try:
                        results["quartermaster"] = self.quartermaster.run(
                            game, account_key
                        )
                    except RunCancelled:
                        raise
                    except Exception as exc:
                        self.log(f"[launcher] 军需处兑换失败: {exc}")
                        results["quartermaster"] = str(exc)
                    time.sleep(1.5)

        cancel.check()
        self._quit_game(game, "兑换完成")
        return results

    def run_quartermaster(self, account: dict | None = None) -> list[dict]:
        label = account["label"] if account else "默认"
        account_key = account["key"] if account else ""
        self.log(
            "=" * 24
            + f" 军需处补货 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account)
        try:
            return self.quartermaster.run(game, account_key)
        finally:
            try:
                self._quit_game(game, "军需处补货完成")
            except RunCancelled:
                pass
            except Exception as exc:
                self.log(f"[launcher] 军需处补货退出游戏失败: {exc}")

    def run_weekly(self, account: dict | None = None) -> dict:
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 周日领券 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account, stop_at_lobby=True)
        try:
            if not self._ensure_lobby(game):
                raise LaunchError("未能回到大厅，无法打开活动页")
            return self.weekly_claim.run(game, account, manual=True)
        finally:
            try:
                self._quit_game(game, "领券完成")
            except RunCancelled:
                pass
            except Exception as exc:
                self.log(f"[launcher] 领券后退出游戏失败: {exc}")

    def _ensure_lobby(self, game, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            size, lines = self._ocr(game)
            if size is not None and lines and self._is_lobby(lines, size[1]):
                return True
            if size is not None and lines:
                if activity_continue_hint(lines, size):
                    self.log("[launcher] 底部出现「继续」→ 按空格（全屏活动页）")
                    winutil.press_key("space")
                    time.sleep(2.0)
                    continue
                tab = find_line(lines, "开始游戏", y_max=size[1] * 0.2)
                if tab is not None:
                    self._click(game, tab)
                    time.sleep(1.5)
                    continue
            winutil.press_key("escape")
            time.sleep(1.0)
        return False

    # ---------- 制式套装空闲跑图 ----------
    def ticket_stage_enabled(self, account: dict | None) -> bool:
        return self.ticket_run.account_enabled(account)

    def ticket_should_run(self, account: dict | None, result: dict) -> bool:
        """距离最近工位完工时间超过阈值（小时）时，视为空闲窗口，执行跑图。"""
        if not self.ticket_run.account_enabled(account):
            return False
        if not str((account or {}).get("down_key") or "").strip():
            self.log("[ticket] 账号未配置 C4 键位，跳过自动跑图")
            return False
        threshold = self.ticket_run.min_free_hours()
        if threshold <= 0:
            return False
        timers = (result or {}).get("timers") or {}
        now = datetime.now()
        try:
            captured = datetime.fromisoformat(str(result.get("captured_at")))
        except Exception:
            captured = now
        remaining: list[float] = []
        for data in timers.values():
            if not isinstance(data, dict):
                continue
            seconds = data.get("seconds")
            if seconds is None:
                continue
            try:
                seconds = float(seconds)
            except (TypeError, ValueError):
                continue
            finish = captured + timedelta(seconds=seconds)
            remaining.append((finish - now).total_seconds())
        if not remaining:
            self.log(
                "[ticket] 四个工位均无倒计时（空闲），满足制式套装跑图条件"
            )
            return True
        left = min(remaining)
        self.log(
            f"[ticket] 距下次完工 {left / 3600:.2f} 小时"
            f"（阈值 {threshold:g} 小时）"
        )
        return left > threshold * 3600

    def _maybe_ticket_run(
        self, game, account: dict | None, result: dict
    ) -> dict | None:
        """制造/倒计时读取结束后：空闲窗口足够时留在游戏内跑制式套装。"""
        try:
            if not self.ticket_should_run(account, result):
                return None
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[ticket] 判定是否执行跑图失败: {exc}")
            return None
        try:
            # 该账号本地记录预计未恢复到 ≥N 张（默认5）时直接跳过，不上号进制式套装页
            if not self.ticket_run.recovery_ready(
                account_key=str((account or {}).get("key") or "")
            ):
                return None
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[ticket] 读取券恢复预计时间失败: {exc}")
        self.log("[ticket] 空闲窗口充足且已启用，开始制式套装跑图")
        try:
            if not self._ensure_lobby(game, timeout=25):
                self.log("[ticket] 未能回到大厅，跳过制式套装跑图")
                return None
            return self.ticket_run.run(game, account)
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[ticket] 制式套装跑图异常: {exc}")
            return {"error": str(exc)}

    # ---------- 防具台制造后整理仓库 ----------
    def sort_warehouse_enabled(self, account: dict | None = None) -> bool:
        section = self.config.get("warehouse_sort") or {}
        if not section.get("enabled", False):
            return False
        if account is not None and isinstance(section.get("accounts"), dict):
            key = str(account.get("key") or "")
            return bool(section["accounts"].get(key, True))
        return True

    @staticmethod
    def _armor_station_crafted(craft_results) -> bool:
        for item in craft_results or []:
            if not isinstance(item, dict):
                continue
            if (
                str(item.get("station") or "") == "防具台"
                and item.get("crafted")
            ):
                return True
        return False

    def _maybe_sort_warehouse(self, game, craft_results, account: dict | None = None) -> None:
        """勾选开关且本轮防具台确实制造了物品时：仓库 → 整理仓库 → 整理。"""
        if not self.sort_warehouse_enabled():
            return
        if not self._armor_station_crafted(craft_results):
            self.log("[warehouse] 防具台本轮未制造物品，跳过整理仓库")
            return
        if account is not None and not self.sort_warehouse_enabled(account):
            label = account.get("label") or account.get("key") or "该账号"
            self.log(f"[warehouse] 账号「{label}」未勾选整理仓库，跳过")
            return
        self.log("[warehouse] 防具台本轮制造了物品，进入仓库整理")
        try:
            self._sort_warehouse(game)
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[warehouse] 整理仓库失败: {exc}")
            self._dump_warehouse_fail(game, "fail")
            return
        try:
            self._ensure_teqin_page(game, "整理仓库后")
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[warehouse] 整理仓库后回特勤处失败: {exc}")

    @staticmethod
    def _is_warehouse_view(text: str) -> bool:
        if "全选" in text and ("已选" in text or "退出整理" in text):
            return False
        return "安全箱" in text and (
            "全身价值" in text or "全部移出" in text or "门禁卡包" in text
        )

    @staticmethod
    def _is_sort_mode(text: str) -> bool:
        return ("全选" in text and "整理" in text) or (
            "已选" in text and "箱子" in text
        )

    @staticmethod
    def _load_sort_icon_template():
        path = TPL_DIR / WAREHOUSE_SORT_ICON_TEMPLATE
        try:
            data = np.fromfile(str(path), dtype=np.uint8)
            return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
        except Exception:
            return None

    def _sort_icon_candidates(self, image) -> list[tuple[float, float, str]]:
        """给出「整理仓库」图标候选点击点：模板匹配优先，其次按比例 16:10 / 16:9 兜底"""
        W, H = image.size
        cands: list[tuple[float, float, str]] = []
        tpl = self._load_sort_icon_template()
        if tpl is None:
            self.log(
                f"[warehouse] 缺少整理仓库图标模板（{TPL_DIR / WAREHOUSE_SORT_ICON_TEMPLATE}），"
                "改用比例坐标"
            )
        else:
            x0f, x1f, y0f, y1f = WAREHOUSE_SORT_ICON_ROI
            x0, x1 = int(W * x0f), int(W * x1f)
            y0, y1 = int(H * y0f), int(H * y1f)
            bgr = np.asarray(image.convert("RGB"))[:, :, ::-1]
            roi = cv2.cvtColor(bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
            best_score, best_center = -1.0, None
            for scale in WAREHOUSE_SORT_ICON_SCALES:
                th = int(round(tpl.shape[0] * scale))
                tw = int(round(tpl.shape[1] * scale))
                if th < 8 or tw < 8 or th >= roi.shape[0] or tw >= roi.shape[1]:
                    continue
                tpl_s = cv2.resize(
                    tpl,
                    (tw, th),
                    interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC,
                )
                res = cv2.matchTemplate(roi, tpl_s, cv2.TM_CCOEFF_NORMED)
                _, mx, _, loc = cv2.minMaxLoc(res)
                if mx > best_score:
                    best_score = mx
                    best_center = (x0 + loc[0] + tw / 2.0, y0 + loc[1] + th / 2.0)
            if best_center is not None and best_score >= WAREHOUSE_SORT_ICON_THRESHOLD:
                self.log(
                    f"[warehouse] 模板匹配整理仓库图标 @({best_center[0]:.0f},{best_center[1]:.0f})"
                    f" score={best_score:.2f}"
                )
                cands.append((best_center[0], best_center[1], "模板匹配"))
            else:
                self.log(
                    f"[warehouse] 模板匹配整理仓库图标失败（最高分 {best_score:.2f}），改用比例坐标"
                )
        if is_16_10(image.size):
            ratios = (
                (WAREHOUSE_SORT_RATIO_16_10, "16:10比例"),
                (WAREHOUSE_SORT_RATIO_16_9, "16:9比例"),
            )
        else:
            ratios = (
                (WAREHOUSE_SORT_RATIO_16_9, "16:9比例"),
                (WAREHOUSE_SORT_RATIO_16_10, "16:10比例"),
            )
        for (rx, ry), desc in ratios:
            cands.append((W * rx, H * ry, desc))
        return cands

    def _confirm_sort_warehouse_hover(self, game, x: float, y: float) -> bool:
        """鼠标移到候选点不点击，等浮窗出现并 OCR 确认有「整理仓库」文字"""
        winutil.move_client(game.hwnd, x, y)
        for _ in range(2):
            time.sleep(0.7)
            cancel.check()
            snap = self._ocr_snapshot(game)
            if snap is None:
                continue
            text = self._text(snap[1])
            if any(k in text for k in WAREHOUSE_SORT_TOOLTIP_KEYWORDS):
                return True
        return False

    def _sort_warehouse(self, game) -> None:
        # 1) 从当前页（特勤处等）点击顶部「仓库」进入仓库
        deadline = time.time() + 12
        snapshot = None
        last_click = 0.0
        while time.time() < deadline:
            cancel.check()
            snap = self._ocr_snapshot(game)
            if snap is not None:
                image, lines = snap
                text = self._text(lines)
                if self._is_warehouse_view(text) or self._is_sort_mode(text):
                    snapshot = snap
                    break
                now = time.time()
                if now - last_click >= 1.4:
                    tab = find_line(
                        lines,
                        "仓库",
                        min_score=0.58,
                        y_max=image.size[1] * 0.12,
                        x_min=image.size[0] * 0.08,
                        x_max=image.size[0] * 0.30,
                    )
                    if tab is not None:
                        self.log(
                            f"[warehouse] 点击顶部「仓库」"
                            f"@({tab.cx:.0f},{tab.cy:.0f})"
                        )
                        winutil.click_client(game.hwnd, tab.cx, tab.cy)
                        last_click = now
            time.sleep(0.7)
        if snapshot is None:
            raise LaunchError("未能进入仓库页")
        image, lines = snapshot
        if self._is_sort_mode(self._text(lines)):
            self.log("[warehouse] 已在整理模式")
        else:
            # 定位「整理仓库」图标：模板匹配 → 比例兜底，逐个悬停确认浮窗有「整理仓库」才点击
            confirmed = None
            for cx, cy, desc in self._sort_icon_candidates(image):
                cancel.check()
                self.log(
                    f"[warehouse] 悬停候选点 @({cx:.0f},{cy:.0f})（{desc}）确认浮窗"
                )
                if self._confirm_sort_warehouse_hover(game, cx, cy):
                    confirmed = (cx, cy, desc)
                    break
                self.log(
                    f"[warehouse] 候选点 @({cx:.0f},{cy:.0f})（{desc}）未见「整理仓库」浮窗"
                )
            if confirmed is None:
                raise LaunchError(
                    "未能定位「整理仓库」按钮（悬停候选点均未出现「整理仓库」浮窗）"
                )
            px, py, desc = confirmed
            self.log(
                f"[warehouse] 已确认「整理仓库」浮窗，点击 @({px:.0f},{py:.0f})（{desc}）"
            )
            winutil.click_client(game.hwnd, px, py)
            time.sleep(0.8)
            # 2) 等待进入整理模式（顶部「整理」+ 箱子列表「全选/已选」）
            deadline = time.time() + 10
            snapshot = None
            while time.time() < deadline:
                cancel.check()
                snap = self._ocr_snapshot(game)
                if snap is not None and self._is_sort_mode(self._text(snap[1])):
                    snapshot = snap
                    break
                time.sleep(0.7)
            if snapshot is None:
                raise LaunchError("点击整理仓库后未进入整理模式")
            self.log("[warehouse] 已进入整理模式")
        # 3) 点击右下角「整理」执行整理
        image, lines = snapshot
        clicked = 0.0
        deadline = time.time() + 4
        while time.time() < deadline and not clicked:
            cancel.check()
            snap = self._ocr_snapshot(game)
            if snap is not None:
                image, lines = snap
                W, H = image.size
                btn = find_line(
                    lines,
                    "整理",
                    min_score=0.55,
                    y_min=H * 0.85,
                    x_min=W * 0.70,
                )
                if btn is not None:
                    self.log(
                        f"[warehouse] 点击右下角「整理」"
                        f"@({btn.cx:.0f},{btn.cy:.0f})"
                    )
                    winutil.click_client(game.hwnd, btn.cx, btn.cy)
                    clicked = time.time()
                    break
            time.sleep(0.6)
        if not clicked:
            W, H = image.size
            self.log("[warehouse] 未识别到「整理」按钮，按固定位置兜底点击")
            winutil.click_client(game.hwnd, W * 0.909, H * 0.899)
            clicked = time.time()
        # 4) 等待退出整理模式
        deadline = time.time() + 15
        retried = 0
        while time.time() < deadline:
            cancel.check()
            snap = self._ocr_snapshot(game)
            if snap is None:
                time.sleep(0.6)
                continue
            image, lines = snap
            text = self._text(lines)
            if not self._is_sort_mode(text):
                self.log("[warehouse] 仓库整理完成")
                return
            if time.time() - clicked > 4 and retried < 2:
                W, H = image.size
                btn = find_line(
                    lines,
                    "整理",
                    min_score=0.55,
                    y_min=H * 0.85,
                    x_min=W * 0.70,
                )
                if btn is not None:
                    self.log("[warehouse] 仍在整理模式，再点一次「整理」")
                    winutil.click_client(game.hwnd, btn.cx, btn.cy)
                    clicked = time.time()
                    retried += 1
            time.sleep(0.7)
        raise LaunchError("点击整理后仍停留在整理模式")

    def _dump_warehouse_fail(self, game, label: str) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "warehouse"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            image = winutil.capture_client(game.hwnd)
            image.save(out_dir / f"warehouse_{label}_{stamp}.png")
            lines = []
            try:
                _im, lines = self.reader.ocr(game)
            except Exception:
                pass
            (out_dir / f"warehouse_{label}_{stamp}.txt").write_text(
                "\n".join(
                    f"{normalize(l.text)!r}\tcx={l.cx:.1f}\tcy={l.cy:.1f}\t"
                    f"score={l.score:.2f}"
                    for l in sorted(lines, key=lambda l: (l.cy, l.cx))
                ),
                encoding="utf-8",
            )
            self.log(
                f"[warehouse] 现场已保存: "
                f"{out_dir / f'warehouse_{label}_{stamp}.png'}"
            )
        except Exception as exc:
            self.log(f"[warehouse] 保存现场失败: {exc}")

    def run_ticket(
        self, account: dict | None = None, quit_after: bool = True
    ) -> dict:
        """测试入口：忽略空闲阈值，直接上号跑制式套装直到新兵券 0/10。

        quit_after=False（测试只勾选 1 个跑图账号）：结束/失败后保留游戏窗口不退出；
        勾选多个账号或自动流程仍照旧退出游戏。
        """
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 制式套装跑图 {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account, stop_at_lobby=True)
        try:
            if not self._ensure_lobby(game, timeout=25):
                raise LaunchError("未能回到大厅，无法执行制式套装跑图")
            return self.ticket_run.run(game, account, manual=True)
        finally:
            if quit_after:
                try:
                    self._quit_game(game, "制式套装跑图结束")
                except RunCancelled:
                    pass
                except Exception as exc:
                    self.log(f"[launcher] 跑图后退出游戏失败: {exc}")
            else:
                self.log(
                    "[launcher] 测试只勾选 1 个跑图账号，保留游戏窗口不退出"
                )

    def run_arrange(self, account: dict | None = None) -> dict:
        """整备（测试）入口：上号进仓库，装备胸挂/背包并摆放物资（失败保存现场截图）。"""
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 整备（测试） {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        game = self._prepare_game(account, stop_at_lobby=True)
        if not self._ensure_lobby(game, timeout=25):
            raise LaunchError("未能回到大厅，无法执行整备测试")
        # 进仓库前：先到邮箱领「物资异常丢失补偿」里的胸挂/背包（没识别到也不影响后续）
        flow = ArrangeFlowRunner(self.config, self.log, self.reader)
        claimed = flow.claim_mail_gear(game)
        self.log(f"[launcher] 邮箱领取结果: {claimed or '无'}")
        game = getattr(flow, "game", None) or game
        # 测试阶段：整备结束后保留游戏窗口，方便人工检查结果（不退游戏）
        self.log("[launcher] 整备（测试）结束，保留游戏窗口不退出")
        return self.arrange.run(game, account, manual=True)

    # ---------- 自动整备全流程（防具台制作达标 + 空闲窗口） ----------
    def _arrange_flow_section(self) -> dict:
        return self.config.get("arrange_flow") or {}

    def arrange_flow_auto_enabled(self) -> bool:
        return bool(self._arrange_flow_section().get("auto_enabled", False))

    def arrange_flow_account_enabled(self, account: dict | None) -> bool:
        """自动整备全流程：总开关 + 「整备账号」勾选（复用 arrange.accounts）"""
        if not self.arrange_flow_auto_enabled():
            return False
        key = str((account or {}).get("key") or "")
        accounts = (self.config.get("arrange") or {}).get("accounts") or {}
        return bool(accounts.get(key, True))

    def arrange_flow_craft_target(self) -> int:
        try:
            value = int(
                self._arrange_flow_section().get("craft_success_target", 4) or 4
            )
        except (TypeError, ValueError):
            value = 4
        return max(1, value)

    def arrange_flow_min_free_hours(self) -> float:
        try:
            value = float(
                self._arrange_flow_section().get("min_free_hours", 1.0)
            )
        except (TypeError, ValueError):
            value = 1.0
        return max(0.0, value)

    def load_arrange_state(self) -> dict:
        try:
            data = json.loads(
                self.arrange_state_path.read_text(encoding="utf-8")
            )
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_arrange_state(self, state: dict) -> None:
        try:
            temp = self.arrange_state_path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.arrange_state_path)
        except Exception as exc:
            self.log(f"[flow] 保存自动整备状态失败: {exc}")

    def arrange_craft_count(self, account: dict | None) -> int:
        key = str((account or {}).get("key") or "")
        counts = self.load_arrange_state().get("craft_counts") or {}
        try:
            return int(counts.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0

    def note_armor_station_crafted(
        self, account: dict | None, craft_results
    ) -> int:
        """防具台本轮制作成功 → 该账号累计次数 +1（持久化到 arrange_flow_state.json）。

        只有「防具台制作达标后自动整备全流程」总开关开启时才计数（用户要求）。
        """
        key = str((account or {}).get("key") or "")
        if not key or not self.arrange_flow_auto_enabled():
            return self.arrange_craft_count(account)
        gained = sum(
            1
            for item in (craft_results or [])
            if isinstance(item, dict)
            and str(item.get("station") or "") == "防具台"
            and item.get("crafted")
        )
        if not gained:
            return self.arrange_craft_count(account)
        state = self.load_arrange_state()
        counts = dict(state.get("craft_counts") or {})
        try:
            current = int(counts.get(key, 0) or 0)
        except (TypeError, ValueError):
            current = 0
        current += gained
        counts[key] = current
        state["craft_counts"] = counts
        self.save_arrange_state(state)
        label = (account or {}).get("label") or key
        self.log(
            f"[flow] 防具台制作成功 {gained} 次，{label} 累计 "
            f"{current}/{self.arrange_flow_craft_target()} 次"
        )
        return current

    def reset_arrange_craft_count(self, account: dict | None) -> None:
        key = str((account or {}).get("key") or "")
        if not key:
            return
        state = self.load_arrange_state()
        counts = dict(state.get("craft_counts") or {})
        if not counts.get(key):
            return
        counts[key] = 0
        state["craft_counts"] = counts
        self.save_arrange_state(state)
        label = (account or {}).get("label") or key
        self.log(f"[flow] 整备全流程成功，{label} 防具台制作计数已清零")

    def arrange_flow_should_run(
        self, account: dict | None, result: dict | None
    ) -> bool:
        """防具台累计制作成功达到目标次数，且「当前时间 → 最近一次制造完工」超过
        min_free_hours 时返回 True。四个工位都没有倒计时（全空闲）时不处理（用户要求）。
        """
        if not self.arrange_flow_account_enabled(account):
            return False
        if not str(self._arrange_flow_section().get("pak_dir") or "").strip():
            self.log("[flow] 未填写整备 pak 目录（arrange_flow.pak_dir），跳过自动整备")
            return False
        if not str((account or {}).get("down_key") or "").strip():
            self.log("[flow] 账号未配置 C4 键位，跳过自动整备")
            return False
        target = self.arrange_flow_craft_target()
        count = self.arrange_craft_count(account)
        if count < target:
            return False
        timers = (result or {}).get("timers") or {}
        now = datetime.now()
        try:
            captured = datetime.fromisoformat(
                str((result or {}).get("captured_at"))
            )
        except Exception:
            captured = now
        remaining: list[float] = []
        for data in timers.values():
            if not isinstance(data, dict):
                continue
            seconds = data.get("seconds")
            if seconds is None:
                continue
            try:
                seconds = float(seconds)
            except (TypeError, ValueError):
                continue
            remaining.append(
                (captured + timedelta(seconds=seconds) - now).total_seconds()
            )
        label = (account or {}).get("label") or (account or {}).get("key") or "该账号"
        if not remaining:
            self.log(
                f"[flow] {label} 防具台累计 {count}/{target}，"
                "但四个工位均无倒计时（全空闲），不自动整备"
            )
            return False
        left = min(remaining)
        threshold = self.arrange_flow_min_free_hours()
        self.log(
            f"[flow] {label} 防具台累计制作 {count}/{target}，"
            f"距最近一次制造完工 {left / 3600:.2f} 小时"
            f"（阈值 {threshold:g} 小时）"
        )
        return left > threshold * 3600

    def run_arrange_flow(
        self, account: dict | None = None, auto: bool = False
    ) -> dict:
        """整备全流程：确认配装 → 选干员页 Alt+F4 → WeGame 删资源包重启 → 仓库整备 → 重连收尾。

        auto=False（测试按钮）：失败保留游戏窗口，方便看现场；
        auto=True（防具台达标后自动触发）：出现内部重试纠正不了的意外错误时
        Alt+F4 退出游戏并中断，避免卡在游戏页面影响后续排程。
        成功后清零该账号防具台制作成功计数。
        """
        try:
            result = self._run_arrange_flow_steps(account, auto=auto)
        except RunCancelled:
            raise
        except Exception:
            if auto:
                self._abort_arrange_flow_game()
            raise
        self.reset_arrange_craft_count(account)
        return result

    def _abort_arrange_flow_game(self) -> None:
        """自动整备全流程失败：Alt+F4 退出游戏（游戏没运行则跳过），并尽量把移出的 pak 移回"""
        try:
            game = self._find_game()
        except Exception:
            game = None
        if game is None:
            self.log("[launcher] 自动整备全流程失败，游戏未运行，无需 Alt+F4")
        else:
            self.log("[launcher] 自动整备全流程失败，Alt+F4 退出游戏中断流程")
            try:
                self._quit_game(game, "自动整备全流程失败")
            except RunCancelled:
                pass
            except Exception as exc:
                self.log(f"[launcher] 失败后 Alt+F4 退出游戏失败: {exc}")
        # 中断时两个 pak 可能还在 Paks\新建文件夹（没走到移回那步）→ 尽量恢复，避免下次启动重下 11GB
        try:
            flow = ArrangeFlowRunner(self.config, self.log, self.reader)
            moved = flow.move_paks_back()
            if moved:
                self.log(f"[launcher] 已恢复移出的 pak: {moved}")
        except Exception as exc:
            self.log(f"[launcher] 失败后恢复 pak 跳过: {exc}")

    def _run_arrange_flow_steps(
        self, account: dict | None = None, auto: bool = False
    ) -> dict:
        label = account["label"] if account else "默认"
        self.log(
            "=" * 24
            + f" 整备全流程（{'自动' if auto else '测试'}） {datetime.now():%H:%M:%S}（{label}） "
            + "=" * 24
        )
        flow = ArrangeFlowRunner(self.config, self.log, self.reader)
        game = self._prepare_game(account, stop_at_lobby=True)
        if not self._ensure_lobby(game, timeout=25):
            raise LaunchError("未能回到大厅，无法执行整备全流程")
        if not flow.confirm_to_operator_page(game, timeout=90):
            raise LaunchError("确认配装后未到「请选择干员」页")
        # 切页过程中游戏可能重建窗口，后续一律用 flow 里刷新的最新句柄
        game = getattr(flow, "game", None) or game
        flow.alt_f4_and_wait_exit(game)

        wegame = self._find_main_window()
        if wegame is None:
            raise LaunchError("没找到 WeGame 主窗口")
        flow.wait_wegame_launch_button(wegame, timeout=150)
        # 用户要求：**必须等「游戏资源包管理」窗口出现后再移 pak**，
        # 否则先移走文件会让 WeGame 资源包管理界面检测不到包，删除登记会失败。
        pkg = flow.open_pkg_manager(wegame)
        flow.move_paks_out()
        flow.delete_map_package(pkg)
        launch = flow.wait_cleanup_done(wegame, timeout=900)
        self.log(f"[launcher] 点击 WeGame「启动」@({launch.cx:.0f},{launch.cy:.0f})")
        winutil.click_client(wegame.hwnd, launch.cx, launch.cy)
        game = self._wait_game_window()
        flow.confirm_undownloaded_popups(game, timeout=300)
        flow.tab_to_lobby(game)
        # 进仓库前：主页右上角邮箱 → 前 3 封邮件识别胸挂/背包 → 部分领取 → 领取 → 空格 → Esc 回主页
        claimed = flow.claim_mail_gear(game)
        self.log(f"[launcher] 邮箱领取结果: {claimed or '无'}")
        game = getattr(flow, "game", None) or game
        flow.move_paks_back()
        if not flow.goto_prepare_and_download(game, timeout=180):
            raise LaunchError("未能进入长弓溪谷下载")
        if not flow.enter_warehouse(game, timeout=60):
            raise LaunchError("未能进入仓库页")
        # 进仓库整备前再刷一次窗口句柄（行前备战/下载同样可能触发窗口重建）
        game = getattr(flow, "game", None) or game
        result = self.arrange.run(game, account, manual=True)
        # 装完东西后仍在仓库页：先整理一波仓库，再按 Esc 回主页重连入局（失败只记日志不阻断）
        game = getattr(flow, "game", None) or game
        self.log("[launcher] 装完东西，先在仓库页整理一波仓库")
        try:
            self._sort_warehouse(game)
            self.log("[launcher] 装完东西后的整理仓库完成")
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(
                f"[launcher] 装完东西后的整理仓库失败（不阻断，继续重连入局）: {exc}"
            )
        flow.wait_download_done(game)
        if not flow.esc_to_battlefield_and_reconnect(game, timeout=120):
            raise LaunchError("未能重连入局")
        outcome = flow.wait_normal_then_down(game, account)
        if outcome == "result":
            # 等待期间出现「撤离失败」结算页：算完成 → 直接 Alt+F4 退出游戏
            game = getattr(flow, "game", None) or game
            flow.alt_f4_and_wait_exit(game)
            self.log("[launcher] 出现「撤离失败」结算页 → 已 Alt+F4 退出，整备全流程结束")
            return result
        if outcome == "fallback":
            # 出现「撤离失败」结算页 / 没出现等待救援：已按空格回大厅 → 进仓库触发一次整理仓库再结束
            game = getattr(flow, "game", None) or game
            self.log("[launcher] 整备收尾：已按空格回大厅，触发一次整理仓库后结束")
            try:
                self._sort_warehouse(game)
                self.log("[launcher] 整理仓库完成")
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[launcher] 整理仓库失败（不阻断结束）: {exc}")
        if auto:
            # 自动整备全流程：结束后退出游戏，不保留游戏窗口（测试按钮仍保留窗口）
            game = getattr(flow, "game", None) or game
            try:
                self._quit_game(game, "整备全流程结束（自动，不保留窗口）")
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[launcher] 自动整备全流程结束后退出游戏失败: {exc}")
            self.log("[launcher] 整备全流程结束（自动），已退出游戏")
            return result
        self.log("[launcher] 整备全流程结束，保留游戏窗口")
        return result

    def _expected_uid(self, account: dict | None) -> str:
        if not account:
            return ""
        if account.get("uid"):
            return account["uid"]
        return AccountStore().load_uids().get(account["key"], "")

    def _read_uid(self, game: winutil.WindowInfo) -> str | None:
        cancel.check()
        try:
            _image, lines = self.reader.ocr(game)
            return parse_uid(lines)
        except Exception:
            return None

    def _verify_account(
        self, game: winutil.WindowInfo, account: dict | None
    ) -> None:
        if not account:
            return
        expected = self._expected_uid(account)
        timeout = float(
            self.config.get("timeouts", {}).get("uid", 150) or 150
        )
        deadline = time.time() + timeout
        image = None
        lines: list = []
        space_hits = 0
        last_space = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self.reader.ocr(game)
            except Exception:
                time.sleep(2)
                continue
            text = "".join(normalize(line.text) for line in lines)
            if any(keyword in text for keyword in LOGIN_KEYWORDS):
                self._dump_game_page(game, "uid_login", lines)
                raise LaunchError(
                    f"{account['label']} 处于登录/验证界面，已中止（需要你手动登录）"
                )
            uid = parse_uid(lines)
            if uid:
                if expected and uid != expected:
                    self.log(
                        f"[account] UID 不匹配：期望 {expected}，实际 {uid}"
                    )
                    self._dump_game_page(game, "uid_mismatch", lines)
                    self._clear_wegame_session()
                    self._quit_game(game)
                    raise LaunchError(
                        f"账号校验失败：目标 {account['label']}，实际 UID {uid}"
                    )
                if not expected:
                    store = AccountStore()
                    uids = store.load_uids()
                    other = next(
                        (
                            key
                            for key, value in uids.items()
                            if key != account["key"] and value == uid
                        ),
                        None,
                    )
                    if other:
                        self.log(
                            f"[account] UID {uid} 已属于账号 {other}，"
                            f"拒绝记录给 {account['label']}"
                        )
                        self._dump_game_page(game, "uid_conflict", lines)
                        self._quit_game(game)
                        raise LaunchError(
                            f"账号切换校验失败：UID {uid} 已属于其他账号，"
                            f"不会把它记录为 {account['label']}"
                        )
                    uids[account["key"]] = uid
                    store.save_uids(uids)
                    self.log(
                        f"[account] 首次记录 {account['label']} UID {uid}"
                    )
                self.log(
                    f"[account] {account['label']} UID {uid} 校验通过"
                )
                return
            if (
                image is not None
                and space_hits < 3
                and time.time() - last_space > 6
            ):
                hint = find_line(
                    lines,
                    "继续",
                    min_score=0.55,
                    y_min=image.size[1] * 0.92,
                    x_min=image.size[0] * 0.3,
                    x_max=image.size[0] * 0.7,
                )
                if hint is not None:
                    self.log("[account] UID 等待：底部出现「继续」→ 按空格")
                    winutil.press_key("space")
                    space_hits += 1
                    last_space = time.time()
                    time.sleep(3)
                    continue
            time.sleep(2)
        self._dump_game_page(game, "uid_timeout", lines)
        self._quit_game(game)
        raise LaunchError(f"等待 {account['label']} UID 超时，已退出游戏")

    def _wait_game_process_exit(self, timeout: float = 15.0) -> bool:
        hint = str(self.config.get("game_process_hint") or "")
        if not hint:
            return True
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            if not winutil.is_process_running(hint):
                return True
            time.sleep(0.5)
        self.log("[launcher] 游戏进程仍未完全退出")
        return False

    def _quit_game(self, game: winutil.WindowInfo, reason: str = "读取完成") -> None:
        self.log(f"[launcher] {reason}，退出游戏")
        try:
            winutil.activate(game.hwnd)
            winutil.press_alt_f4()
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[launcher] 退出游戏失败: {exc}")
            return
        started = time.time()
        retried = False
        while time.time() - started < 15:
            if self._find_game() is None:
                self._wait_game_process_exit(10)
                self.log("[launcher] 游戏已退出")
                return
            if not retried and time.time() - started > 6:
                retried = True
                try:
                    winutil.activate(game.hwnd)
                    winutil.press_alt_f4()
                except RunCancelled:
                    raise
                except Exception:
                    pass
            time.sleep(1)
        if self._force_end_game("窗口未关闭"):
            self.log("[launcher] 游戏已退出（结束运行）")
            return
        self._wait_game_process_exit(5)
        self.log("[launcher] 等待游戏退出超时")

    def _force_end_game(self, reason: str = "") -> bool:
        """游戏卡在退出中时，通过 WeGame 菜单「结束运行」强制结束。"""
        label = f"（{reason}）" if reason else ""
        self.log(f"[launcher] 尝试通过 WeGame「结束运行」退出游戏{label}")
        window = self._find_main_window()
        if window is None:
            return self._kill_game_process(reason)
        winutil.activate(window.hwnd)
        size, lines = self._ocr(window)
        points: list[tuple[float, float]] = []
        if size is not None and lines:
            width, height = size
            anchor = find_line(
                lines, "游戏退出中", min_score=0.6
            ) or find_line(lines, "启动", min_score=0.85)
            if anchor is not None:
                points.append((anchor.right + width * 0.01, anchor.cy))
            points.append((width * 0.975, height * 0.965))
            points.append((width * 0.96, height * 0.95))
        for px, py in points:
            cancel.check()
            winutil.click_client(window.hwnd, px, py)
            time.sleep(1.0)
            _size, menu_lines = self._ocr(window)
            end = find_line(menu_lines, "结束运行", min_score=0.8)
            if end is None:
                winutil.press_key("escape")
                time.sleep(0.4)
                continue
            self.log(
                f"[launcher] 点击「结束运行」@({end.cx:.0f},{end.cy:.0f})"
            )
            winutil.click_client(window.hwnd, end.cx, end.cy)
            self._confirm_wegame_exit(window)
            if self._wait_game_process_exit(30):
                return True
            break
        return self._kill_game_process(reason)

    def _confirm_wegame_exit(self, window) -> bool:
        deadline = time.time() + 6
        while time.time() < deadline:
            cancel.check()
            size, lines = self._ocr(window)
            if size is not None and lines:
                button = self._find_exit_confirm_button(lines, size)
                if button is not None:
                    self.log(
                        f"[launcher] 点击「{normalize(button.text)}」"
                        f"@({button.cx:.0f},{button.cy:.0f}) 确认退出"
                    )
                    winutil.click_client(
                        window.hwnd, button.cx, button.cy
                    )
                    time.sleep(0.8)
                    return True
            time.sleep(0.6)
        return False

    @staticmethod
    def _find_exit_confirm_button(lines, size):
        width, height = size
        labels = {"退出", "确定", "确认"}
        for line in lines:
            if (
                normalize(line.text) in labels
                and height * 0.4 <= line.cy <= height * 0.7
                and width * 0.3 <= line.cx <= width * 0.7
            ):
                return line
        for label in ("确定", "确认"):
            hit = find_line(
                lines,
                label,
                min_score=0.85,
                y_min=height * 0.4,
                y_max=height * 0.7,
                x_min=width * 0.3,
                x_max=width * 0.7,
            )
            if hit is not None:
                return hit
        return None

    def _kill_game_process(self, reason: str = "") -> bool:
        hint = str(self.config.get("game_process_hint") or "")
        if not hint:
            return False
        name = Path(hint).name
        if not name:
            return False
        self.log(f"[launcher] 结束运行无效，强制结束进程 {name}")
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", name],
                capture_output=True,
                text=True,
                encoding="mbcs",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.log(f"[launcher] 强制结束进程失败: {exc}")
            return False
        if self._wait_game_process_exit(15):
            self.log("[launcher] 游戏进程已强制结束")
            return True
        return False

    def _find_game(self) -> winutil.WindowInfo | None:
        return winutil.find_window(
            exe_hint=self.config["game_process_hint"],
            title_contains=self.config.get("game_title_hint", ""),
        )

    def _find_wegame(self) -> winutil.WindowInfo | None:
        return self._find_main_window()

    # ---------- WeGame 多账号切换 ----------
    def _wegame_candidates(self) -> list[winutil.WindowInfo]:
        result = []
        for win in winutil.list_windows():
            exe = win.exe_path.lower()
            if "qbblinktrial\\browser.exe" not in exe and not exe.endswith(
                "\\wegame.exe"
            ):
                continue
            try:
                _left, _top, width, height = winutil.client_rect(win.hwnd)
            except Exception:
                continue
            if width < 500 or height < 300:
                continue
            result.append(win)
        result.sort(
            key=lambda win: (
                0 if (win.title or "") == "WeGame" else 1,
                0 if "browser.exe" in win.exe_path.lower() else 1,
            )
        )
        return result

    def _find_main_window(self) -> winutil.WindowInfo | None:
        hint = str(self.config.get("wegeame_process_hint") or "").strip()
        if hint:
            window = winutil.find_window(exe_hint=hint)
            if window is not None:
                return window
        for win in self._wegame_candidates():
            if "browser.exe" in win.exe_path.lower():
                return win
        return None

    def _find_login_window(self) -> winutil.WindowInfo | None:
        main = self._find_main_window()
        for win in self._wegame_candidates():
            if main is not None and win.hwnd == main.hwnd:
                continue
            if "browser.exe" in win.exe_path.lower():
                continue
            try:
                _image, lines = self.reader.ocr(win, fast=False)
            except Exception:
                continue
            text = self._text(lines)
            if any(
                anchor in text
                for anchor in ("记住密码", "QQ扫码登录", "请输入密码", "重新登录")
            ):
                return win
        return None

    def _load_wegame_session(self) -> dict:
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_wegame_session(
        self, qq: str, window: winutil.WindowInfo
    ) -> None:
        data = {
            "qq": str(qq),
            "hwnd": int(window.hwnd),
            "pid": int(window.pid),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            temp = self.session_path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.session_path)
        except OSError as exc:
            self.log(f"[account] 保存 WeGame 会话失败: {exc}")

    def _clear_wegame_session(self) -> None:
        try:
            self.session_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.log(f"[account] 清除 WeGame 会话失败: {exc}")

    def _session_matches(
        self, qq: str, window: winutil.WindowInfo
    ) -> bool:
        data = self._load_wegame_session()
        return (
            str(data.get("qq") or "") == str(qq)
            and int(data.get("hwnd") or 0) == int(window.hwnd)
        )

    def _password_for_qq(self, qq: str) -> str | None:
        for account in get_accounts(self.config):
            if account.get("wegame_account") != qq:
                continue
            try:
                password = self.secrets.get_password(account["key"])
            except SecretStoreError as exc:
                self.log(f"[account] {account['label']} 本地密码读取失败: {exc}")
                continue
            if password:
                return password
        return None

    def _dump_login_fail(
        self, tag: str, window: winutil.WindowInfo | None, lines=None
    ) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "account"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            if window is not None:
                try:
                    winutil.capture_client(window.hwnd).save(
                        out_dir / f"{tag}_{stamp}.png"
                    )
                except Exception:
                    pass
            try:
                winutil.capture_screen().save(
                    out_dir / f"{tag}_desktop_{stamp}.png"
                )
            except Exception:
                pass
            if lines:
                (out_dir / f"{tag}_{stamp}.txt").write_text(
                    "\n".join(
                        f"{normalize(line.text)}\t({line.cx:.0f},{line.cy:.0f})"
                        for line in sorted(
                            lines, key=lambda item: (item.cy, item.cx)
                        )
                    ),
                    encoding="utf-8",
                )
            self.log(f"[account] 现场已保存: {out_dir / f'{tag}_{stamp}.png'}")
        except Exception as exc:
            self.log(f"[account] 保存现场失败: {exc}")

    def _checkbox_state(self, image, label_line) -> tuple[float, float]:
        half = max(6, int(round(label_line.height * 0.65)))
        cx = int(round(label_line.left - label_line.height * 1.05))
        cy = int(round(label_line.cy))
        box = (
            max(0, cx - half),
            max(0, cy - half),
            min(image.size[0], cx + half),
            min(image.size[1], cy + half),
        )
        gray = image.convert("L").crop(box)
        histogram = gray.histogram()
        total = sum(histogram) or 1
        bright = sum(histogram[121:]) / total
        rgb = image.convert("RGB").crop(box)
        pixels = list(rgb.getdata())
        total_px = max(1, len(pixels))
        gold = (
            sum(
                1
                for r, g, b in pixels
                if r >= 160 and g >= 110 and b <= 120 and r >= g + 20
            )
            / total_px
        )
        return bright, gold

    def _ensure_remember_checked(self, login) -> None:
        image, lines = self.reader.ocr(login, fast=False)
        label = find_line(lines, "记住密码", y_min=image.size[1] * 0.6)
        if label is None:
            self.log("[account] 未找到「记住密码」勾选框，跳过")
            return
        bright, gold = self._checkbox_state(image, label)
        checked = bright >= 0.12 or gold >= 0.03
        uncertain = (
            not checked and not (bright < 0.06 and gold < 0.015)
        )
        self.log(
            f"[account] 记住密码状态 bright={bright:.2f} "
            f"gold={gold:.2f}"
        )
        if checked:
            self.log("[account] 记住密码当前已勾选，保持不动")
            return
        if uncertain:
            self.log(
                "[account] 记住密码状态不确定，保持不动（不点击）"
            )
            return
        self.log("[account] 记住密码当前未勾选，点击勾选")
        half = max(6, int(round(label.height * 0.65)))
        cx = int(round(label.left - label.height * 1.05))
        cy = int(round(label.cy))
        winutil.click_client(login.hwnd, cx, cy)
        time.sleep(0.6)
        try:
            image = winutil.capture_client(login.hwnd)
            bright, gold = self._checkbox_state(image, label)
            if bright >= 0.12 or gold >= 0.03:
                self.log("[account] 已勾选「记住密码」")
            else:
                self.log(
                    f"[account] 勾选后仍未确认"
                    f"（bright={bright:.2f} gold={gold:.2f}），"
                    f"不重复点击"
                )
        except Exception as exc:
            self.log(f"[account] 校验「记住密码」失败: {exc}")

    def _login_account_line(self, lines, size):
        height = size[1]
        candidates = []
        for line in lines:
            text = normalize(line.text)
            if not text.isdigit() or not (5 <= len(text) <= 12):
                continue
            if not (size[0] * 0.25 <= line.cx <= size[0] * 0.75):
                continue
            if not (height * 0.45 <= line.cy <= height * 0.78):
                continue
            candidates.append(line)
        if not candidates:
            return None
        candidates.sort(key=lambda line: abs(line.cy - height * 0.617))
        return candidates[0]

    def _select_login_account(self, login, target: str) -> None:
        image, lines = self.reader.ocr(login, fast=False)
        width, height = image.size
        account = self._login_account_line(lines, image.size)
        if account is None:
            self._dump_login_fail("login_account_missing", login, lines)
            raise LaunchError("登录页未识别到当前 QQ 号")
        current = normalize(account.text)
        if current == target:
            self.log(f"[account] 登录页当前账号已是 {target}")
            return

        def dropdown_items(lines_):
            return [
                line
                for line in lines_
                if normalize(line.text).isdigit()
                and 5 <= len(normalize(line.text)) <= 12
                and line.cy > account.cy + height * 0.02
                and line.cy < height * 0.86
            ]

        extras = dropdown_items(lines)
        attempts = 0
        while not extras and attempts < 2:
            attempts += 1
            self.log("[account] 打开账号下拉列表")
            winutil.click_client(login.hwnd, width * 0.585, account.cy)
            time.sleep(0.9)
            image, lines = self.reader.ocr(login, fast=False)
            width, height = image.size
            account = self._login_account_line(lines, image.size) or account
            extras = dropdown_items(lines)

        target_line = next(
            (
                line
                for line in extras
                if normalize(line.text) == target
            ),
            None,
        )
        if target_line is not None:
            self.log(
                f"[account] 选择 QQ {target} "
                f"@({target_line.cx:.0f},{target_line.cy:.0f})"
            )
            winutil.click_client(login.hwnd, target_line.cx, target_line.cy)
            time.sleep(1.0)
            image, lines = self.reader.ocr(login, fast=False)
            account = self._login_account_line(lines, image.size)
            if account is not None and normalize(account.text) == target:
                return
            self.log("[account] 下拉选择后账号未确认，改用输入框")
        else:
            self.log(f"[account] 下拉列表未找到 QQ {target}，改用输入框")

        winutil.click_client(login.hwnd, account.cx, account.cy)
        time.sleep(0.2)
        winutil.press_ctrl("a")
        time.sleep(0.1)
        winutil.type_text_unicode(target)
        time.sleep(0.8)
        image, lines = self.reader.ocr(login, fast=False)
        account = self._login_account_line(lines, image.size)
        if account is None or normalize(account.text) != target:
            self._dump_login_fail("login_account_type_fail", login, lines)
            raise LaunchError(f"WeGame 登录页未能填入 QQ {target}")

    def _fill_login_password(self, login, target: str) -> None:
        image, lines = self.reader.ocr(login, fast=False)
        width, height = image.size
        account = self._login_account_line(lines, image.size)
        if account is None:
            self._dump_login_fail("login_password_account_missing", login, lines)
            raise LaunchError("登录页未识别到当前 QQ 号")
        empty = find_line(
            lines, "请输入密码", y_min=height * 0.6, y_max=height * 0.78
        )
        if empty is not None:
            password = self._password_for_qq(target)
            if not password:
                self._dump_login_fail(
                    "login_password_missing", login, lines
                )
                raise LaunchError(
                    f"WeGame 账号 QQ {target} 未保存密码，"
                    f"请在「账号管理」里填写密码后重试"
                )
            x = empty.cx
            y = empty.cy
            self.log(f"[account] 逐字输入本地密码（QQ {target}）")
            winutil.click_client(login.hwnd, x, y)
            time.sleep(0.2)
            winutil.press_ctrl("a")
            time.sleep(0.1)
            winutil.type_text_keys(password)
            time.sleep(0.6)
            _image, verify_lines = self.reader.ocr(login, fast=False)
            still_empty = find_line(
                verify_lines,
                "请输入密码",
                y_min=height * 0.6,
                y_max=height * 0.78,
            )
            if still_empty is not None:
                self.log("[account] 密码框仍为空，放慢重试逐字输入")
                winutil.click_client(login.hwnd, x, y)
                time.sleep(0.2)
                winutil.press_ctrl("a")
                time.sleep(0.1)
                winutil.type_text_keys(password, interval=0.15)
                time.sleep(0.6)
                _image, verify_lines = self.reader.ocr(login, fast=False)
                still_empty = find_line(
                    verify_lines,
                    "请输入密码",
                    y_min=height * 0.6,
                    y_max=height * 0.78,
                )
                if still_empty is not None:
                    self._dump_login_fail(
                        "login_password_not_filled", login, verify_lines
                    )
                    raise LaunchError(
                        "WeGame 密码框未接收到输入，"
                        "请检查键盘布局或手动登录一次"
                    )
            self.log("[account] 密码已逐字输入")
        else:
            self.log(
                f"[account] WeGame 已记住 QQ {target} 的密码，不覆盖"
            )
        self._ensure_remember_checked(login)

    def _click_login_button(self, login) -> None:
        image, lines = self.reader.ocr(login, fast=False)
        height = image.size[1]
        login_line = None
        for line in lines:
            if normalize(line.text) != "登录":
                continue
            if line.cy < height * 0.75:
                continue
            if not (image.size[0] * 0.3 <= line.cx <= image.size[0] * 0.7):
                continue
            login_line = line
            break
        if login_line is None:
            self.log("[account] 未找到登录按钮，尝试按 Enter")
            winutil.press_key("enter")
            return
        self.log(
            f"[account] 点击登录 @({login_line.cx:.0f},{login_line.cy:.0f})"
        )
        winutil.click_client(login.hwnd, login_line.cx, login_line.cy)

    def _wait_login_result(self, login, target: str):
        timeout = float(
            self.config.get("timeouts", {}).get("wegame_login", 90) or 90
        )
        deadline = time.time() + timeout
        clicks = 1
        retry_at = time.time() + 8
        while time.time() < deadline:
            cancel.check()
            current_login = self._find_login_window()
            if current_login is None:
                main = self._find_main_window()
                if main is not None and main.hwnd != login.hwnd:
                    try:
                        _image, main_lines = self.reader.ocr(main, fast=False)
                    except Exception:
                        main_lines = []
                    main_text = self._text(main_lines)
                    if any(
                        anchor in main_text
                        for anchor in ("商店", "我的游戏", "三角洲行动")
                    ):
                        self.log(
                            f"[account] WeGame 登录成功（QQ {target}）"
                        )
                        return main
                time.sleep(2)
                continue
            login = current_login
            try:
                _image, lines = self.reader.ocr(login, fast=False)
            except Exception:
                time.sleep(2)
                continue
            text = self._text(lines)
            if (
                "密码错误" in text
                or "账号或密码" in text
                or "错误码" in text
            ):
                self._dump_login_fail(
                    f"login_password_error_{target}", login, lines
                )
                raise LaunchError(
                    f"WeGame 登录失败（QQ {target}）：{text[:120]}"
                )
            if any(
                keyword in text
                for keyword in (
                    "安全验证",
                    "滑块",
                    "短信验证",
                    "请完成验证",
                    "验证码",
                )
            ):
                self._dump_login_fail(
                    f"login_verification_{target}", login, lines
                )
                raise LaunchError(
                    f"WeGame 登录需要验证（QQ {target}），请手动处理后重试"
                )
            if (
                clicks < 2
                and time.time() >= retry_at
                and "记住密码" in text
            ):
                self.log("[account] 登录页仍停留，重试点击登录一次")
                self._click_login_button(login)
                clicks += 1
                retry_at = time.time() + 10
            time.sleep(2)
        self._dump_login_fail(f"login_timeout_{target}", login)
        raise LaunchError(f"WeGame 登录超时（QQ {target}）")

    def _wait_login_window(self, timeout: float = 20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            login = self._find_login_window()
            if login is not None:
                return login
            time.sleep(0.8)
        return None

    def _click_switch_confirm(self) -> None:
        deadline = time.time() + 2.5
        while time.time() < deadline:
            for win in self._wegame_candidates():
                try:
                    _image, lines = self.reader.ocr(win, fast=False)
                except Exception:
                    continue
                target = None
                for keyword in ("确定", "确认", "退出登录"):
                    target = find_line(lines, keyword)
                    if target is not None:
                        break
                if target is not None:
                    self.log(
                        f"[account] 点击切换确认「{normalize(target.text)}」"
                    )
                    winutil.click_client(win.hwnd, target.cx, target.cy)
                    time.sleep(0.8)
                    return
            time.sleep(0.4)

    def _switch_user_via_avatar(self, main) -> None:
        image = winutil.capture_client(main.hwnd)
        width, height = image.size
        region = (
            int(width * 0.55),
            int(height * 0.01),
            width,
            int(height * 0.5),
        )
        for attempt in range(4):
            if attempt == 0:
                winutil.press_key("escape")
                time.sleep(0.3)
            x = width * 0.8495
            y = height * (0.0389 if attempt % 2 == 0 else 0.045)
            self.log(
                f"[account] 打开头像菜单 第{attempt + 1}次 "
                f"@({x:.0f},{y:.0f})"
            )
            winutil.click_client(main.hwnd, x, y)
            time.sleep(1.2)
            try:
                _image, lines = self.reader.ocr(
                    main, region=region, fast=False
                )
            except Exception as exc:
                self.log(f"[account] 头像菜单识别失败: {exc}")
                lines = []
            target = find_line(
                lines,
                "切换用户",
                x_min=width * 0.6,
                y_max=height * 0.5,
            ) or find_line(
                lines,
                "切换账号",
                x_min=width * 0.6,
                y_max=height * 0.5,
            )
            if target is None:
                self.log("[account] 头像菜单未出现「切换用户」")
                continue
            self.log(
                f"[account] 点击「{normalize(target.text)}」"
                f"@({target.cx:.0f},{target.cy:.0f})"
            )
            winutil.click_client(main.hwnd, target.cx, target.cy)
            time.sleep(0.8)
            self._click_switch_confirm()
            login = self._wait_login_window(20)
            if login is not None:
                return
            self.log("[account] 切换用户后未出现登录窗口")
        self._dump_login_fail("switch_user_fail", main)
        raise LaunchError("WeGame 切换用户失败（未出现登录窗口）")

    def _login_wegame_account(self, target_qq: str):
        login = self._wait_login_window(20)
        if login is None:
            self._dump_login_fail("login_window_missing", None)
            raise LaunchError("WeGame 登录窗口未出现")
        self._clear_wegame_session()
        for _ in range(2):
            try:
                _image, lines = self.reader.ocr(login, fast=False)
            except Exception:
                lines = []
            text = self._text(lines)
            if "重新登录" in text:
                retry = find_line(lines, "重新登录")
                if retry is not None:
                    self.log("[account] 点击「重新登录」")
                    winutil.click_client(login.hwnd, retry.cx, retry.cy)
                    time.sleep(1.2)
                    login = self._find_login_window() or login
                    continue
            break
        self.log(f"[account] 登录 WeGame QQ {target_qq}")
        self._select_login_account(login, target_qq)
        self._fill_login_password(login, target_qq)
        self._click_login_button(login)
        main = self._wait_login_result(login, target_qq)
        self._save_wegame_session(target_qq, main)
        return main

    def _handle_wegame_login(self, account: dict | None) -> None:
        target = ""
        if account and account.get("switch") in ("wegame", "auto"):
            target = str(account.get("wegame_account") or "")
        if not target:
            target = str(self._load_wegame_session().get("qq") or "")
        if not target:
            for item in get_accounts(self.config):
                if item.get("platform") == "qq" and item.get("wegame_account"):
                    target = item["wegame_account"]
                    break
        if not target:
            login = self._find_login_window()
            if login is not None:
                try:
                    image, lines = self.reader.ocr(login, fast=False)
                except Exception:
                    image, lines = None, []
                if image is not None:
                    current = self._login_account_line(lines, image.size)
                    if current is not None:
                        target = normalize(current.text)
                        self.log(
                            f"[account] 使用登录页当前 QQ {target} 自动登录"
                        )
        if not target:
            raise LaunchError(
                "WeGame 处于登录界面，且没有可用的 WeGame 账号可自动登录"
            )
        self._login_wegame_account(target)

    def _ensure_wegame_account(
        self, account: dict, force: bool = False
    ) -> winutil.WindowInfo:
        target = str(account.get("wegame_account") or "")
        if not target:
            raise LaunchError(
                f"{account['label']} 未配置 WeGame QQ 号，无法切换用户"
            )
        main = self._ensure_wegame(account)
        if not force and self._session_matches(target, main):
            self.log(
                f"[account] WeGame 已是 {account['label']}（QQ {target}），"
                f"跳过切换"
            )
            return main
        self.log(
            f"[account] 切换 WeGame 用户到 {account['label']}（QQ {target}）"
        )
        self._clear_wegame_session()
        self._switch_user_via_avatar(main)
        return self._login_wegame_account(target)

    def close_wegame_window(self, delay_seconds: float = 0) -> None:
        delay = max(0.0, float(delay_seconds or 0))
        if delay > 0:
            self.log(f"[wegame] {delay:g} 秒后关闭 WeGame 窗口")
            deadline = time.time() + delay
            while time.time() < deadline:
                if cancel.requested():
                    self.log("[wegame] 已取消关闭 WeGame 窗口")
                    return
                time.sleep(min(0.5, max(0.0, deadline - time.time())))
        window = self._find_wegame()
        if window is None:
            self.log("[wegame] 未发现 WeGame 窗口（可能已在托盘）")
            return
        self.log("[wegame] 关闭 WeGame 窗口")
        try:
            winutil.close_window(window.hwnd)
        except Exception as exc:
            self.log(f"[wegame] 关闭 WeGame 窗口失败: {exc}")
            return
        deadline = time.time() + 8
        while time.time() < deadline:
            if self._find_wegame() is None:
                self.log(
                    "[wegame] WeGame 窗口已关闭"
                    "（按 WeGame 设置可能最小化到托盘）"
                )
                return
            time.sleep(0.5)
        self.log("[wegame] WeGame 窗口关闭超时（可能弹出了确认框）")

    def _ocr_snapshot(self, window: winutil.WindowInfo):
        cancel.check()
        try:
            return self.reader.ocr(window)
        except Exception as exc:
            self.log(f"[launcher] OCR 失败: {exc}")
            return None

    def _ocr(self, window: winutil.WindowInfo):
        snapshot = self._ocr_snapshot(window)
        if snapshot is None:
            return None, []
        image, lines = snapshot
        return image.size, lines

    @staticmethod
    def _text(lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _click(self, window: winutil.WindowInfo, line) -> None:
        self.log(
            f"[launcher] 点击「{normalize(line.text)}」@({line.cx:.0f},{line.cy:.0f})"
        )
        winutil.click_client(window.hwnd, line.cx, line.cy)

    def _dump_launch_fail(
        self, window, account: dict | None, desktop: bool = False
    ) -> None:
        """保存启动失败现场；首页/窗口激活失败用整屏截图。"""
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "launch"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            prefix = "wegame_home_fail" if desktop else "launch_fail"
            if desktop:
                image = winutil.capture_screen()
            else:
                try:
                    image = winutil.capture_client(window.hwnd)
                except Exception:
                    image = winutil.capture_screen()
            path = out_dir / f"{prefix}_{stamp}.png"
            image.save(path)
            label = "WeGame 首页" if desktop else "详情页"
            self.log(f"[launcher] {label}现场已保存: {path}")
        except Exception as exc:  # 落盘失败不能影响主流程
            self.log(f"[launcher] 保存启动现场失败: {exc}")

    def _ensure_wegame(self, account: dict | None = None) -> winutil.WindowInfo:
        window = self._find_main_window()
        if window:
            self.log("[launcher] WeGame 已在运行")
            winutil.activate(window.hwnd)
            return window

        login = self._find_login_window()
        if login is not None:
            self.log("[launcher] WeGame 处于登录界面，尝试自动登录")
            self._handle_wegame_login(account)
            window = self._find_main_window()
            if window:
                winutil.activate(window.hwnd)
                return window
            raise LaunchError("WeGame 登录后未找到主窗口")

        exe = self.config["wegeame_exe"]
        self.log(f"[launcher] 启动 WeGame: {exe}")
        self._launch_exe(exe)
        timeout = self.config["timeouts"]["wegame_window"]
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            window = self._find_main_window()
            if window:
                winutil.activate(window.hwnd)
                return window
            login = self._find_login_window()
            if login is not None:
                self.log("[launcher] WeGame 启动后处于登录界面，尝试自动登录")
                self._handle_wegame_login(account)
                window = self._find_main_window()
                if window:
                    winutil.activate(window.hwnd)
                    return window
            time.sleep(2)
        raise LaunchError("等待 WeGame 窗口超时")

    def _launch_exe(self, exe: str) -> None:
        try:
            subprocess.Popen([exe], cwd=str(Path(exe).parent))
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) != 740:
                raise
            self.log("[launcher] WeGame 需要管理员权限，调用 ShellExecute 触发 UAC")
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "open", exe, None, str(Path(exe).parent), 1
            )
            if result <= 32:
                raise LaunchError(
                    f"启动 WeGame 失败（ShellExecute 返回 {result}，可能拒绝了 UAC）"
                )

    def _open_delta_and_launch(self, account: dict | None = None) -> None:
        mode = (account or {}).get("switch", "game")
        if account and mode == "wegame":
            self._ensure_wegame_account(account)
            # 切完平台账号后仍要用无痕登录弹窗选具体游戏账号（如微信:晚安）
            self._open_delta_flow(account, use_selector=True)
            return
        try:
            self._open_delta_flow(account, use_selector=True)
        except AccountSelectorError:
            if (
                not account
                or mode != "auto"
                or not account.get("wegame_account")
            ):
                raise
            self.log(
                "[account] 弹窗内不是要执行的账号，切换 WeGame 平台账号后重选"
            )
            self._ensure_wegame_account(account, force=True)
            self._open_delta_flow(account, use_selector=True)

    def _open_delta_flow(
        self, account: dict | None = None, use_selector: bool = True
    ) -> None:
        window = self._ensure_wegame(account)
        timeout = self.config["timeouts"]["wegame_home"]
        deadline = time.time() + timeout
        clicked_my_games = False
        opened_detail = False
        while time.time() < deadline:
            cancel.check()
            current = self._find_main_window()
            if current is not None and current.hwnd != window.hwnd:
                window = current
                winutil.activate(window.hwnd)
            size, lines = self._ocr(window)
            if not lines:
                time.sleep(2)
                continue
            width, height = size
            text = self._text(lines)
            if any(keyword in text for keyword in LOGIN_KEYWORDS):
                raise LaunchError("WeGame 处于登录界面，已中止（需要你手动登录）")

            sidebar = [
                line
                for line in lines
                if match_score("三角洲行动", line.text) >= 0.72
                and line.cx < width * 0.35
            ]
            if sidebar:
                sidebar.sort(key=lambda line: line.cx)
                self._click(window, sidebar[0])
                opened_detail = True
                time.sleep(3)
                break

            if not clicked_my_games:
                my_games = find_line(lines, "我的游戏")
                if my_games is not None:
                    self._click(window, my_games)
                    clicked_my_games = True
            time.sleep(2)

        if not opened_detail:
            self._dump_launch_fail(window, account, desktop=True)
            raise LaunchError("WeGame 首页未找到「三角洲行动」")

        detail_timeout = self.config["timeouts"]["detail_page"]
        if self._wait_detail_start(
            window, account, min(20.0, detail_timeout), use_selector
        ):
            return

        # 冷启动时首页可能还在过渡布局，第一次点击未必打开详情页：
        # ESC 退回首页，重新 OCR 再点一次侧栏里的「三角洲行动」。
        self.log("[launcher] 详情页未出现「启动」，回首页重试")
        winutil.press_key("escape")
        time.sleep(1.5)
        retry_deadline = time.time() + 10
        while time.time() < retry_deadline:
            cancel.check()
            size, lines = self._ocr(window)
            if not lines:
                time.sleep(1.5)
                continue
            width, _height = size
            candidates = [
                line
                for line in lines
                if match_score("三角洲行动", line.text) >= 0.72
                and line.cx < width * 0.35
            ]
            if candidates:
                # 同名横幅通常更靠上；优先侧栏靠下的真实游戏条目
                candidates.sort(key=lambda line: (line.cy, line.cx), reverse=True)
                self._click(window, candidates[0])
                time.sleep(3)
                if self._wait_detail_start(
                    window, account, detail_timeout, use_selector
                ):
                    return
                break
            time.sleep(1.5)
        self._dump_launch_fail(window, account)
        raise LaunchError("三角洲详情页未找到「启动」按钮")

    def _wait_detail_start(
        self,
        window,
        account: dict | None,
        timeout: float,
        use_selector: bool = True,
    ) -> bool:
        deadline = time.time() + timeout
        force_tried = False
        while time.time() < deadline:
            cancel.check()
            size, lines = self._ocr(window)
            if not lines:
                time.sleep(2)
                continue
            text = self._text(lines)
            if not force_tried and "游戏退出中" in text:
                force_tried = True
                self.log(
                    "[launcher] WeGame 显示「游戏退出中」，先结束运行"
                )
                self._force_end_game("游戏退出中")
                continue
            width, height = size
            starts = [
                line
                for line in lines
                if match_score("启动", line.text) >= 0.85
                and line.cx > width * 0.5
                and line.cy > height * 0.6
            ]
            if starts:
                starts.sort(key=lambda line: (line.cy, line.cx))
                start = starts[-1]
                if account is not None and use_selector:
                    self._switch_wegame_account(
                        window, account, start, size, lines
                    )
                    fresh = self._wait_start_button(window)
                    if fresh is not None:
                        start = fresh
                self._click(window, start)
                return True
            time.sleep(2)
        return False

    def _wait_start_button(self, window: winutil.WindowInfo):
        deadline = time.time() + 8
        while time.time() < deadline:
            cancel.check()
            size, lines = self._ocr(window)
            if lines:
                width, height = size
                starts = [
                    line
                    for line in lines
                    if match_score("启动", line.text) >= 0.85
                    and line.cx > width * 0.5
                    and line.cy > height * 0.6
                ]
                if starts:
                    starts.sort(key=lambda line: (line.cy, line.cx))
                    return starts[-1]
            time.sleep(1.0)
        return None

    def _account_identifiers(self) -> list[str]:
        values = {"QQ", "微信"}
        for item in self.config.get("accounts", {}).get("items", []):
            if not isinstance(item, dict):
                continue
            for value in (
                item.get("key"),
                item.get("label"),
                *item.get("matches", []),
            ):
                if value:
                    values.add(str(value))
        return [normalize(value).lower() for value in values if normalize(value)]

    def _find_account_button(self, lines, start, size):
        width, height = size
        band = max(height * 0.035, start.height)
        x_min = start.cx - width * 0.32
        x_max = start.cx - width * 0.015
        identifiers = self._account_identifiers()
        known = []
        generic = []
        for line in lines:
            if abs(line.cy - start.cy) > band:
                continue
            if line.cx < x_min or line.cx > x_max:
                continue
            norm = normalize(line.text).lower()
            if not norm or "启动" in norm or "下载" in norm:
                continue
            if any(identifier in norm for identifier in identifiers):
                known.append(line)
            elif len(norm) <= 10:
                generic.append(line)
        pool = known or generic
        if not pool:
            return None
        pool.sort(
            key=lambda line: (
                line.score,
                -abs(line.cy - start.cy),
                line.cx,
            )
        )
        return pool[-1]

    @staticmethod
    def _account_specific_matches(account: dict) -> list[str]:
        matches = [str(m) for m in account.get("matches", []) if str(m)]
        if account.get("wegame_account") and account.get("switch") in (
            "auto",
            "wegame",
        ):
            generic = {"qq", "微信", "wechat", "wx", "weixin"}
            platform_qq = str(account.get("wegame_account") or "")
            return [
                match
                for match in matches
                if normalize(match).lower() not in generic
                and not (
                    account.get("platform") == "wechat"
                    and bool(platform_qq)
                    and normalize(match) == normalize(platform_qq)
                )
            ]
        return matches

    def _account_menu_region(self, size) -> tuple[int, int, int, int]:
        """账号选择器弹窗的大致区域（客户端像素）。

        弹窗贴在「启动」按钮左侧的账号按钮上方，实测账号行落在
        cy 0.72~0.86、cx 0.55~0.68；这里留足余量以适配不同分辨率/DPI。
        """
        width, height = size
        return (
            int(width * 0.42),
            int(height * 0.60),
            int(width * 0.90),
            int(height * 0.98),
        )

    def _read_account_popup(self, window, account: dict, start, size, timeout=5.0):
        """轮询账号选择器，返回 (目标行, 截图, 该帧全部行, 是否见到弹窗)。

        弹窗只会存活 3~5 秒（WeGame 自己收起），而整屏精读一帧要 2 秒多，
        所以在存活期内根本看不到第二帧。必须只识别弹窗区域，才能连拍多帧。
        """
        region = self._account_menu_region(size)
        deadline = time.time() + timeout
        image = None
        lines: list = []
        popup_seen = False
        # 弹窗收起后的帧里没有账号行，留着当证据没意义，所以记住「见过弹窗」的那一帧
        best_image = None
        best_lines: list = []
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self.reader.ocr(window, region=region)
            except Exception as exc:
                self.log(f"[account] 识别账号选择器失败: {exc}")
                time.sleep(0.4)
                continue
            text = self._text(lines)
            if "无痕登录" in text or any(
                "注销" in normalize(line.text) for line in lines
            ):
                popup_seen = True
                best_image, best_lines = image, lines
                target = self._find_account_line(lines, account, start, size)
                if target is not None:
                    return target, image, lines, True
            time.sleep(0.3)
        if popup_seen:
            return None, best_image, best_lines, True
        return None, image, lines, False

    def _find_account_lines(self, lines, account: dict, start, size):
        """返回选择器里所有可能的账号行，按可靠性排序。

        选择器里同一个账号可能出现多个「微信」文本（左侧平台标识/右侧账号名）；
        不能直接取第一行，优先取账号名列（实测 cx 约 0.60~0.62w）。
        """
        width, height = size
        candidates = []
        matches = self._account_specific_matches(account)
        if not matches:
            return []
        for line in lines:
            norm = normalize(line.text)
            if not norm:
                continue
            if line.cx < width * 0.35:
                continue
            if not (height * 0.35 < line.cy < start.cy - height * 0.01):
                continue
            if not any(match in norm for match in matches):
                continue
            in_name_column = width * 0.58 <= line.cx <= width * 0.72
            candidates.append((in_name_column, line.score, line.cx, line))
        candidates.sort(
            key=lambda item: (item[0], item[1], item[2]), reverse=True
        )
        return [item[3] for item in candidates]

    def _find_account_line(self, lines, account: dict, start, size):
        rows = self._find_account_lines(lines, account, start, size)
        return rows[0] if rows else None

    def _account_click_points(self, target, account: dict | None = None):
        matches = self._account_specific_matches(account) if account else []
        text = normalize(target.text)
        match_x = target.cx
        for match in matches:
            norm_match = normalize(match)
            if not norm_match or norm_match not in text:
                continue
            start = text.index(norm_match)
            ratio = (start + len(norm_match) / 2) / max(1, len(text))
            match_x = target.left + target.width * ratio
            break
        points = [
            (match_x, target.cy),
            (match_x + target.width * 0.06, target.cy),
            (match_x - target.width * 0.06, target.cy),
            (target.left + target.width * 0.85, target.cy),
            (target.cx, target.cy),
        ]
        result = []
        for x, y in points:
            if not any(
                abs(x - px) <= 2 and abs(y - py) <= 2 for px, py in result
            ):
                result.append((x, y))
        return result

    def _popup_visible(self, window, size) -> bool:
        try:
            _image, lines = self.reader.ocr(
                window, region=self._account_menu_region(size)
            )
        except Exception:
            return False
        text = self._text(lines)
        return "无痕登录" in text or any(
            "注销" in normalize(line.text) for line in lines
        )

    def _wait_account_switched(self, window, size, timeout=7.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            if not self._popup_visible(window, size):
                return True, False
            time.sleep(0.35)
        return False, True

    def _dump_account_fail(self, image, lines, account: dict) -> None:
        """选择器里没找到账号时留证据：原图 + 该帧全部识别行。"""
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "account"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            image.save(out_dir / f"account_{stamp}.png")
            dump = "\n".join(
                f"{normalize(line.text)!r}\t"
                f"cx={line.cx:.1f}\tcy={line.cy:.1f}\t"
                f"w={line.width:.1f}\tscore={line.score:.2f}"
                for line in sorted(lines, key=lambda l: (l.cy, l.cx))
            )
            (out_dir / f"account_{stamp}.txt").write_text(
                f"target={account['label']} matches={account['matches']}\n"
                + (dump or "(无识别结果)"),
                encoding="utf-8",
            )
            self.log(f"[account] 选择器现场已保存: {out_dir / f'account_{stamp}.png'}")
        except Exception as exc:  # 落盘失败不能影响主流程
            self.log(f"[account] 保存现场失败: {exc}")

    def _switch_wegame_account(
        self,
        window: winutil.WindowInfo,
        account: dict,
        start,
        size,
        lines=None,
    ) -> None:
        width, height = size
        button = self._find_account_button(lines or [], start, size)
        if button is None:
            time.sleep(1.0)
            _size, retry_lines = self._ocr(window)
            button = self._find_account_button(retry_lines, start, size)

        candidates = []
        if button is not None:
            candidates.append(
                (
                    button.cx,
                    button.cy,
                    f"账号按钮「{normalize(button.text)}」",
                )
            )
        for fraction, name in ((0.183, "图标布局偏移"), (0.145, "固定偏移")):
            x = start.cx - width * fraction
            if not any(
                abs(x - cx) <= 3 and abs(start.cy - cy) <= 3
                for cx, cy, _label in candidates
            ):
                candidates.append((x, start.cy, name))

        last_image = None
        last_lines: list = []
        popup_seen = False
        absence_seen = False
        active_candidate = 0
        for attempt in range(3):
            click_x, click_y, label = candidates[active_candidate]
            suffix = f" 第{attempt + 1}次" if attempt else ""
            self.log(
                f"[account] 打开账号选择器（{label}）"
                f"@({click_x:.0f},{click_y:.0f}){suffix}"
            )
            winutil.click_client(window.hwnd, click_x, click_y)
            _target, image, lines, seen = self._read_account_popup(
                window, account, start, size
            )
            if image is not None:
                last_image, last_lines = image, lines
            popup_seen = popup_seen or seen
            if not seen:
                self.log("[account] 未出现无痕登录选择框")
                active_candidate = min(
                    active_candidate + 1, len(candidates) - 1
                )
                time.sleep(0.8)
                continue

            targets = self._find_account_lines(lines, account, start, size)
            if not targets:
                saw_account_rows = any(
                    "qq" in normalize(line.text).lower()
                    or "微信" in normalize(line.text)
                    for line in lines
                )
                switch_capable = bool(
                    account.get("wegame_account")
                    and account.get("switch") in ("auto", "wegame")
                )
                if switch_capable and saw_account_rows:
                    if not absence_seen:
                        absence_seen = True
                        self.log(
                            f"[account] 弹窗内暂未识别到「{account['label']}」，"
                            f"重开确认一次"
                        )
                        winutil.press_key("escape")
                        time.sleep(0.8)
                        continue
                    self.log(
                        f"[account] 无痕登录弹窗内没有目标账号"
                        f"「{account['label']}」，切换 WeGame 平台账号"
                    )
                    if last_image is not None:
                        self._dump_account_fail(
                            last_image, last_lines, account
                        )
                    winutil.press_key("escape")
                    time.sleep(0.8)
                    raise AccountSelectorError(
                        f"无痕登录弹窗内没有「{account['label']}」，"
                        f"需要切换 WeGame 平台账号"
                    )
                self.log(
                    f"[account] 选择器已打开但未出现「{account['label']}」，"
                    f"收起后重开"
                )
                if last_image is not None:
                    self._dump_account_fail(last_image, last_lines, account)
                winutil.press_key("escape")
                time.sleep(0.8)
                continue

            popup_left = True
            for target in targets[:3]:
                for click_target_x, click_target_y in self._account_click_points(
                    target, account
                ):
                    self.log(
                        f"[account] 选择 {account['label']}"
                        f"「{normalize(target.text)}」"
                        f"@({click_target_x:.0f},{click_target_y:.0f})"
                    )
                    winutil.click_client(
                        window.hwnd, click_target_x, click_target_y
                    )
                    time.sleep(1.0)
                    confirmed, popup_left = self._wait_account_switched(
                        window, size
                    )
                    if confirmed:
                        self.log(
                            f"[account] 账号切换已确认: {account['label']}"
                        )
                        return
                    if not popup_left:
                        break
                    time.sleep(0.4)
                if not popup_left:
                    break

            self.log("[account] 点击目标账号后未确认切换")
            if last_image is not None:
                self._dump_account_fail(last_image, last_lines, account)
            if popup_left:
                winutil.press_key("escape")
            time.sleep(0.8)

        if last_image is not None:
            self._dump_account_fail(last_image, last_lines, account)
        seen = [
            normalize(line.text)
            for line in last_lines
            if normalize(line.text)
        ]
        raise AccountSelectorError(
            f"未能确认 WeGame 账号切换到「{account['label']}」"
            f"（已重开 3 次，最后一次可见文字："
            f"{'、'.join(seen[:12]) or '无'}）"
        )

    def _dump_game_window_timeout(self) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "launch"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            path = out_dir / f"game_window_timeout_{stamp}.png"
            winutil.capture_screen().save(path)
            self.log(f"[launcher] 启动超时现场已保存: {path}")
            wegame = self._find_wegame()
            if wegame is not None:
                try:
                    wegame_path = (
                        out_dir / f"game_window_timeout_wegame_{stamp}.png"
                    )
                    winutil.capture_client(wegame.hwnd).save(wegame_path)
                    self.log(
                        f"[launcher] WeGame 现场已保存: {wegame_path}"
                    )
                except Exception as exc:
                    self.log(f"[launcher] 保存 WeGame 现场失败: {exc}")
            game_hint = str(
                self.config.get("game_process_hint", "")
            ).lower()
            title_hint = self.config.get("game_title_hint", "")
            for win in winutil.list_windows(include_hidden=True):
                if (
                    game_hint
                    and game_hint in win.exe_path.lower()
                ) or (title_hint and title_hint in win.title):
                    self.log(
                        f"[launcher] 超时窗口: hwnd={win.hwnd} "
                        f"进程={win.exe_path} 标题={win.title}"
                    )
        except Exception as exc:
            self.log(f"[launcher] 保存启动超时现场失败: {exc}")

    def _wait_game_window(self) -> winutil.WindowInfo:
        timeout = self.config["timeouts"]["game_window"]
        started = time.time()
        deadline = started + timeout
        last_log = started
        while time.time() < deadline:
            cancel.check()
            window = self._find_game()
            if window:
                self.log("[launcher] 游戏窗口已出现")
                winutil.activate(window.hwnd)
                return window
            now = time.time()
            if now - last_log >= 30:
                self.log(
                    f"[launcher] 等待游戏窗口 {int(now - started)} 秒"
                )
                last_log = now
            time.sleep(2)
        self._dump_game_window_timeout()
        raise LaunchError(
            f"等待三角洲游戏窗口超时（{int(time.time() - started)} 秒）"
        )

    def _is_teqin_page(self, lines, height: float) -> bool:
        hits = 0
        for name in self.config["stations"]:
            if find_line(lines, name, y_min=height * 0.08) is not None:
                hits += 1
        return hits >= 3

    def _is_lobby(self, lines, height: float) -> bool:
        nav = find_line(lines, "特勤处", y_max=height * 0.2)
        start = find_line(lines, "开始游戏", y_max=height * 0.2)
        return nav is not None and start is not None

    def _switch_to_fire_mode(self, game, lines, size) -> bool:
        """模式选择页：确保选中的是「烽火地带」，否则先点它。"""
        width, height = size
        go = find_line(lines, "前往游玩")
        fire = find_line(
            lines, "烽火地带", min_score=0.6, y_min=height * 0.8
        )
        if fire is not None:
            if go is not None and abs(go.cx - fire.cx) <= width * 0.22:
                return False
            self.log("[launcher] 当前不是烽火地带，点击「烽火地带」切换模式")
            self._click(game, fire)
            time.sleep(1.5)
            return True
        if go is not None and go.cx >= width * 0.35:
            x = width * 0.11
            y = go.cy
            self.log(
                f"[launcher] 未识别到「烽火地带」标签，"
                f"点击第一张模式卡 @({x:.0f},{y:.0f})"
            )
            winutil.click_client(game.hwnd, x, y)
            time.sleep(1.5)
            return True
        return False

    def _drive_to_teqin(
        self,
        game: winutil.WindowInfo,
        timeout: float | None = None,
        account: dict | None = None,
        stop_at_lobby: bool = False,
    ) -> None:
        timeouts = self.config["timeouts"]
        total = (
            float(timeout)
            if timeout is not None
            else (
                timeouts["mode_select"]
                + timeouts["activity"]
                + timeouts["lobby"]
                + timeouts["teqin"]
                + 60
            )
        )
        interval = self.config["poll"]["interval"]
        deadline = time.time() + total

        go_clicks = 0
        last_go = 0.0
        mode_clicks = 0
        last_mode = 0.0
        enter_game_clicks = 0
        space_hits = 0
        last_space = 0.0
        last_tab = 0.0
        weekly_tried = False

        while time.time() < deadline:
            cancel.check()
            current = self._find_game()
            if current is not None and current.hwnd != game.hwnd:
                game = current
                winutil.activate(game.hwnd)
            size, lines = self._ocr(game)
            if not lines:
                time.sleep(1.5)
                continue
            height = size[1]
            text = self._text(lines)

            if any(keyword in text for keyword in LOGIN_KEYWORDS):
                raise LaunchError("游戏处于登录/验证界面，已中止（需要你手动登录）")

            if self._is_teqin_page(lines, height):
                self.log("[launcher] 已到达特勤处页面")
                return

            if self._is_lobby(lines, height):
                if stop_at_lobby:
                    return
                if (
                    account is not None
                    and not weekly_tried
                    and self.weekly_claim.is_due(account)
                ):
                    weekly_tried = True
                    self.log("[weekly] 周日自动领取洲末军火库装备券")
                    try:
                        self.weekly_claim.run(game, account)
                    except RunCancelled:
                        raise
                    except Exception as exc:
                        self.log(f"[weekly] 自动领券失败: {exc}")
                    continue
                tab = find_line(lines, "特勤处", y_max=height * 0.2)
                if tab is not None:
                    self._click(game, tab)
                    time.sleep(2.5)
                    continue

            detail_enter = find_line(lines, "进入游戏", min_score=0.7)
            if detail_enter is not None and enter_game_clicks < 2:
                self.log(
                    f"[launcher] 模式详情弹窗，点击「进入游戏」"
                    f"@({detail_enter.cx:.0f},{detail_enter.cy:.0f})"
                )
                self._click(game, detail_enter)
                enter_game_clicks += 1
                time.sleep(3)
                continue

            if (
                mode_clicks < 3
                and time.time() - last_mode > 4
                and self._switch_to_fire_mode(game, lines, size)
            ):
                mode_clicks += 1
                last_mode = time.time()
                continue

            go = find_line(lines, "前往游玩")
            if go is not None and time.time() - last_go > 15 and go_clicks < 3:
                self._click(game, go)
                go_clicks += 1
                last_go = time.time()
                time.sleep(6)
                continue

            now = time.time()
            # 活动页的名称/内容每次都不一样，唯一稳定的信号是底部中央的
            # 「⎵ 继续」提示。全屏 OCR 对这个小字打分偏低（实测 0.67），
            # 所以单独降低阈值，且只认底部中央，避免误匹配正文里的「继续」。
            space_hint = (
                find_line(
                    lines,
                    "继续",
                    min_score=0.55,
                    y_min=height * 0.92,
                    x_min=size[0] * 0.3,
                    x_max=size[0] * 0.7,
                )
                is not None
            )
            if space_hint and space_hits < 4:
                if now - last_space > 6:
                    self.log("[launcher] 底部出现「继续」→ 按空格")
                    winutil.press_key("space")
                    space_hits += 1
                    last_space = now
                    time.sleep(3)
                else:
                    time.sleep(1.5)
                continue

            hint = find_line(lines, "返回大厅") or find_line(lines, "进入特勤处")
            tab_hint = any(
                "tab" in normalize(line.text).lower()
                and line.cy > height * 0.86
                for line in lines
            )
            should_tab = (
                hint is not None
                or tab_hint
                or (space_hits and now - last_space > 6)
                or (go_clicks and now - last_go > 30)
            )
            if should_tab and now - last_tab > 6:
                reason = (
                    "页面提示"
                    if hint is not None
                    else "底部Tab提示"
                    if tab_hint
                    else "空格后等待"
                    if space_hits
                    else "前往游玩后兜底"
                )
                if reason == "前往游玩后兜底" and space_hits == 0:
                    # OCR 没识别到底部提示时的兜底：先按一次空格再退回 Tab
                    self.log("[launcher] 未识别全屏页 → 先按空格")
                    winutil.press_key("space")
                    space_hits += 1
                    last_space = now
                    time.sleep(3)
                    continue
                self.log(f"[launcher] 按 Tab（{reason}）")
                winutil.press_key("tab")
                last_tab = now
                time.sleep(3)
                continue

            time.sleep(interval)

        raise LaunchError("等待进入大厅/特勤处超时")

    def _dump_game_page(self, game, tag: str, lines=None) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "fail"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S_%f}"
            winutil.capture_client(game.hwnd).save(
                out_dir / f"{tag}_{stamp}.png"
            )
            try:
                winutil.capture_screen().save(
                    out_dir / f"{tag}_desktop_{stamp}.png"
                )
            except Exception:
                pass
            if lines:
                (out_dir / f"{tag}_{stamp}.txt").write_text(
                    "\n".join(
                        f"{normalize(line.text)!r}\t"
                        f"cx={line.cx:.1f}\tcy={line.cy:.1f}\t"
                        f"score={line.score:.2f}"
                        for line in sorted(
                            lines, key=lambda item: (item.cy, item.cx)
                        )
                    ),
                    encoding="utf-8",
                )
            self.log(f"[launcher] 游戏现场已保存: {out_dir / f'{tag}_{stamp}.png'}")
        except Exception as exc:
            self.log(f"[launcher] 保存游戏现场失败: {exc}")

    def _recover_exchange_page(self, game) -> bool:
        self.log("[launcher] 页面不在特勤处，尝试重新进入")
        try:
            self._drive_to_teqin(game, timeout=75)
            return True
        except RunCancelled:
            raise
        except Exception as exc:
            self.log(f"[launcher] 重新进入特勤处失败: {exc}")
            self._dump_game_page(game, "exchange_recover_fail")
            return False

    def _is_teqin_snapshot(self, snapshot) -> bool:
        image, lines = snapshot
        return bool(lines) and self._is_teqin_page(lines, image.size[1])

    def _ensure_teqin_page(self, game, stage: str) -> bool:
        """确认特勤处页面；成功时保存校验过的帧供读取复用。"""
        self._teqin_snapshot = None
        snapshot = self._ocr_snapshot(game)
        if snapshot is not None and self._is_teqin_snapshot(snapshot):
            self._teqin_snapshot = snapshot
            return True
        if snapshot is not None:
            image, lines = snapshot
            nav = find_line(lines, "特勤处", y_max=image.size[1] * 0.12)
            if nav is not None:
                self.log(f"[launcher] {stage}前点击顶部「特勤处」")
                self._click(game, nav)
                deadline = time.time() + 8
                while time.time() < deadline:
                    snapshot = self._ocr_snapshot(game)
                    if (
                        snapshot is not None
                        and self._is_teqin_snapshot(snapshot)
                    ):
                        self._teqin_snapshot = snapshot
                        return True
                    time.sleep(0.8)
        if snapshot is not None:
            image, lines = snapshot
            enter = find_line(
                lines, "进入特勤处", y_min=image.size[1] * 0.65
            )
            if enter is not None:
                self.log(f"[launcher] {stage}前点击「进入特勤处」")
                self._click(game, enter)
                deadline = time.time() + 8
                while time.time() < deadline:
                    snapshot = self._ocr_snapshot(game)
                    if (
                        snapshot is not None
                        and self._is_teqin_snapshot(snapshot)
                    ):
                        self._teqin_snapshot = snapshot
                        return True
                    time.sleep(0.8)
        if snapshot is not None:
            image, lines = snapshot
            text = self._text(lines)
            if (
                "前往游玩" not in text
                and any(
                    word in text
                    for word in (
                        "烽火地带",
                        "全面战场",
                        "黑潮爆破",
                        "黑鹰坠落",
                    )
                )
                and "客服" not in text
                and "退出游戏" not in text
            ):
                self.log(
                    f"[launcher] {stage}前在大厅，按一次 ESC 打开菜单"
                )
                winutil.press_key("escape")
                time.sleep(1.2)
                snapshot = self._ocr_snapshot(game)
                if snapshot is not None:
                    image, lines = snapshot
                    enter = find_line(
                        lines, "进入特勤处", y_min=image.size[1] * 0.3
                    )
                    if enter is not None:
                        self.log(f"[launcher] {stage}前点击「进入特勤处」")
                        self._click(game, enter)
                        deadline = time.time() + 8
                        while time.time() < deadline:
                            snapshot = self._ocr_snapshot(game)
                            if (
                                snapshot is not None
                                and self._is_teqin_snapshot(snapshot)
                            ):
                                self._teqin_snapshot = snapshot
                                return True
                            time.sleep(0.8)
        self.log(f"[launcher] {stage}前页面不是特勤处，尝试重新进入")
        return self._recover_exchange_page(game)
