from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import cancel
import winutil
from cancel import RunCancelled
from exchange import PRICE_SIGN_RE, detect_price_change
from ocr_backend import normalize
from reader import BASE_DIR, Reader, find_line
from workshop import Workshop

# 军需处卡片区：左侧/中间卡片；右侧详情面板不参与找物品
CARD_REGION = (0.02, 0.10, 0.78, 0.92)
QM_SUCCESS_WORDS = ("兑换成功", "购买成功", "已兑换", "兑换完成", "交易成功")
QM_FAILURE_WORDS = (
    "兑换失败",
    "购买失败",
    "材料不足",
    "余额不足",
    "库存不足",
    "无法兑换",
)


class QuartermasterError(RuntimeError):
    pass


class QuartermasterRunner:
    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self.qm_config = config.get("quartermaster", {})
        self.base_dir = BASE_DIR
        self.history = self._load_history()

    # ---------- 配置 / 历史 ----------
    def _configured_items(self) -> list[dict]:
        items: list[dict] = []
        for raw in self.qm_config.get("items", []):
            if not isinstance(raw, dict):
                continue
            if not raw.get("enabled", True):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            items.append(
                {
                    "department": str(raw.get("department") or "").strip(),
                    "category": str(raw.get("category") or "").strip(),
                    "name": name,
                    "quantity": raw.get("quantity"),
                }
            )
        return items

    def _history_path(self) -> Path:
        return self.base_dir / "quartermaster_history.json"

    def _load_history(self) -> list[dict]:
        try:
            data = json.loads(self._history_path().read_text(encoding="utf-8"))
            return data.get("entries", [])
        except Exception:
            return []

    def _next_times_path(self) -> Path:
        return self.base_dir / "quartermaster_next.json"

    def _load_next_times(self) -> dict:
        try:
            data = json.loads(
                self._next_times_path().read_text(encoding="utf-8")
            )
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"accounts": {}}

    def _save_next_times(self, data: dict) -> None:
        try:
            path = self._next_times_path()
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(data, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            temp.replace(path)
        except Exception as exc:
            self.log(f"[quartermaster] 保存补货时间失败: {exc}")

    @staticmethod
    def _item_key(item: dict) -> str:
        return "|".join(
            str(item.get(key) or "").strip()
            for key in ("department", "category", "name")
        )

    @staticmethod
    def _normalize_quantity(value):
        if value is None or str(value).strip().lower() in (
            "",
            "max",
            "满",
            "限购",
        ):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value).strip()

    def waiting_for_restock(self, account_key: str):
        """所有配置物品都有未来补货时间时，返回 (True, 最早时间)。"""
        self.qm_config = self.config.get("quartermaster", {})
        if not self.qm_config.get("enabled", False):
            return False, None
        accounts = self.qm_config.get("accounts") or {}
        if not accounts.get(account_key, True):
            return False, None
        items = self._configured_items()
        if not items:
            return False, None
        account_map = (
            self._load_next_times().get("accounts", {}).get(account_key) or {}
        )
        now = datetime.now()
        times = []
        for item in items:
            entry = account_map.get(self._item_key(item))
            if not isinstance(entry, dict):
                return False, None
            if (
                entry.get("department") != item["department"]
                or entry.get("category") != item["category"]
                or entry.get("name") != item["name"]
                or self._normalize_quantity(entry.get("quantity"))
                != self._normalize_quantity(item.get("quantity"))
            ):
                return False, None
            try:
                at = datetime.fromisoformat(entry["next_at"])
            except (KeyError, TypeError, ValueError):
                return False, None
            if at <= now:
                return False, None
            times.append(at)
        return True, min(times).isoformat(timespec="seconds")

    def _save_wait_times(self, account_key: str, results) -> None:
        if not isinstance(results, list):
            return
        items = self._configured_items()
        by_name = {item["name"]: item for item in items}
        allowed = {self._item_key(item) for item in items}
        data = self._load_next_times()
        accounts = data.setdefault("accounts", {})
        account_map = accounts.get(account_key)
        if not isinstance(account_map, dict):
            account_map = {}
        account_map = {
            key: value
            for key, value in account_map.items()
            if key in allowed
        }
        now = datetime.now().isoformat(timespec="seconds")
        for result in results:
            if not isinstance(result, dict):
                continue
            item = by_name.get(str(result.get("item") or ""))
            if item is None:
                continue
            key = self._item_key(item)
            restock_at = result.get("restock_at")
            if restock_at:
                try:
                    datetime.fromisoformat(restock_at)
                except (TypeError, ValueError):
                    continue
                account_map[key] = {
                    "department": item["department"],
                    "category": item["category"],
                    "name": item["name"],
                    "quantity": item.get("quantity"),
                    "next_at": restock_at,
                    "updated_at": now,
                }
            else:
                account_map.pop(key, None)
        if account_map:
            accounts[account_key] = account_map
        else:
            accounts.pop(account_key, None)
        self._save_next_times(data)

    def _record(self, account_key: str, item: dict, quantity, status: str) -> None:
        entry = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "account": account_key,
            "department": item.get("department", ""),
            "category": item.get("category", ""),
            "item": item.get("name", ""),
            "quantity": quantity,
            "result": status,
        }
        self.history.append(entry)
        cutoff = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
        self.history = [e for e in self.history if e.get("time", "") >= cutoff]
        try:
            path = self._history_path()
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps({"entries": self.history}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            temp.replace(path)
        except Exception as exc:
            self.log(f"[quartermaster] 保存历史失败: {exc}")

    # ---------- OCR / 页面辅助 ----------
    def _snapshot(self, game, region=None, fast=True):
        cancel.check()
        try:
            return self.reader.ocr(game, region=region, fast=fast)
        except Exception as exc:
            self.log(f"[quartermaster] OCR 失败: {exc}")
            return None

    @staticmethod
    def _text(lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _click(self, game, line) -> None:
        self.log(
            f"[quartermaster] 点击「{normalize(line.text)}」"
            f"@({line.cx:.0f},{line.cy:.0f})"
        )
        winutil.click_client(game.hwnd, line.cx, line.cy)

    def _save_fail(self, game, label: str) -> None:
        try:
            out_dir = self.base_dir / "logs" / "debug" / "quartermaster"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            safe = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", label)[:40]
            path = out_dir / f"quartermaster_fail_{safe}_{stamp}.png"
            image = winutil.capture_client(game.hwnd)
            image.save(path)
            self.log(f"[quartermaster] 现场已保存: {path}")
        except Exception as exc:
            self.log(f"[quartermaster] 保存现场失败: {exc}")

    def _open_page(self, game) -> bool:
        snapshot = self._snapshot(game)
        if snapshot is None:
            return False
        image, lines = snapshot
        text = self._text(lines)
        if "军需处" in text and any(
            name in text for name in ("医疗部门", "战斗部门", "后勤部门")
        ):
            return True
        nav = find_line(lines, "部门", min_score=0.9, y_max=image.size[1] * 0.12)
        if nav is None:
            nav = find_line(lines, "部门", min_score=0.75, y_max=image.size[1] * 0.12)
        if nav is None:
            self.log("[quartermaster] 顶部未找到「部门」")
            return False
        self._click(game, nav)
        time.sleep(1.5)

        snapshot = self._snapshot(game)
        if snapshot is None:
            return False
        image, lines = snapshot
        tab = find_line(lines, "军需处", min_score=0.8, y_max=image.size[1] * 0.2)
        if tab is None:
            self.log("[quartermaster] 未找到「军需处」页签")
            return False
        self._click(game, tab)
        time.sleep(2.0)
        snapshot = self._snapshot(game)
        if snapshot is None:
            return False
        image, lines = snapshot
        text = self._text(lines)
        return "军需处" in text or any(
            name in text for name in ("医疗部门", "战斗部门", "后勤部门")
        )

    def _select_category(self, game, department: str, category: str) -> bool:
        for attempt in range(5):
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(1.0)
                continue
            image, lines = snapshot
            height = image.size[1]
            # 军需处首页是五个大部门卡片，部门名约在 0.5h；进入后
            # 才变成顶部部门页签，所以这里要在整页找并点击。
            dept = None
            if department:
                dept = find_line(
                    lines,
                    department,
                    min_score=0.8,
                    y_min=height * 0.03,
                    y_max=height * 0.9,
                )
                if dept is None:
                    self.log(
                        f"[quartermaster] 未找到部门「{department}」，"
                        f"页面可能仍在加载，重试 {attempt + 1}/5"
                    )
                    time.sleep(1.2)
                    continue
                self._click(game, dept)
                time.sleep(2.0)
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(1.0)
                continue
            image, lines = snapshot
            height = image.size[1]
            cat = None
            if category:
                cat = find_line(
                    lines,
                    category,
                    min_score=0.8,
                    y_min=height * 0.03,
                    y_max=height * 0.26,
                )
            if cat is not None:
                self._click(game, cat)
                time.sleep(1.5)
                return True
            if not category:
                return True
            self.log(
                f"[quartermaster] 点击「{department}」后未出现分类「{category}」，重试"
            )
            time.sleep(1.0)
        return False

    @staticmethod
    def _find_card(lines, size, name: str):
        width, height = size
        return find_line(
            lines,
            name,
            min_score=0.68,
            x_min=width * CARD_REGION[0],
            x_max=width * CARD_REGION[2],
            y_min=height * CARD_REGION[1],
            y_max=height * CARD_REGION[3],
        )

    def _selected_sold_out(self, lines, size, card) -> tuple[bool, str]:
        width, height = size
        for line in lines:
            if "已售罄" not in normalize(line.text):
                continue
            if (
                abs(line.cx - card.cx) <= width * 0.15
                and abs(line.cy - card.cy) <= height * 0.15
            ):
                nearby = [
                    normalize(item.text)
                    for item in lines
                    if abs(item.cx - card.cx) <= width * 0.16
                    and abs(item.cy - card.cy) <= height * 0.20
                ]
                return True, "|".join(nearby)
        return False, ""

    def _wait_selected_sold_out(self, game, card, timeout: float = 4.0):
        """选中物品后等页面稳定，识别已售罄并读取补货时间。"""
        deadline = time.time() + timeout
        latest = None
        no_button = 0
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.6)
                continue
            image, lines = snapshot
            size = image.size
            text = self._text(lines)
            detail_text = self._detail_text(lines, size)
            detail_restock, detail_restock_text = self._restock_at(
                detail_text
            )
            button = self._detail_button(lines, size)
            sold_out, sold_text = self._selected_sold_out(
                lines, size, card
            )
            if not sold_out:
                sold_out = "已售罄" in detail_text
            if not sold_out and button is None and detail_restock:
                # 游戏里的「已售罄」是美术字，OCR 常识别不到；
                # 详情没有兑换按钮但显示补货倒计时，即已完成/售罄。
                no_button += 1
                if no_button >= 2:
                    sold_out = True
            else:
                no_button = 0
            if sold_out:
                restock_at = detail_restock or self._restock_at(
                    sold_text or text
                )[0]
                restock_text = detail_restock_text or sold_text
                return True, restock_at, restock_text, snapshot
            if button is not None:
                return False, None, "", snapshot
            latest = snapshot
            time.sleep(0.6)
        return False, None, "", latest

    def _current_restock(self, game) -> str | None:
        snapshot = self._snapshot(game)
        if snapshot is None:
            return None
        image, lines = snapshot
        restock_at, _restock_text = self._restock_at(
            self._detail_text(lines, image.size)
        )
        if restock_at:
            self.log(f"[quartermaster] 读取到下次补货时间 {restock_at}")
        return restock_at

    def _scroll_to_top(self, game, size) -> None:
        width, height = size
        for _ in range(7):
            winutil.scroll_client(
                game.hwnd, width * 0.4, height * 0.55, -6
            )
            time.sleep(0.1)
        time.sleep(0.5)

    def _find_item_scrolling(self, game, name: str):
        # 物品名是小字，fast OCR 容易漏识别，这里用完整 OCR。
        snapshot = self._snapshot(game, fast=False)
        if snapshot is None:
            return None
        image, lines = snapshot
        size = image.size
        self._scroll_to_top(game, size)
        last_text = None
        for _page in range(9):
            snapshot = self._snapshot(game, fast=False)
            if snapshot is None:
                break
            image, lines = snapshot
            hit = self._find_card(lines, image.size, name)
            if hit is not None:
                return hit
            text = self._text(lines)
            if last_text == text:
                break
            last_text = text
            winutil.scroll_client(
                game.hwnd, size[0] * 0.4, size[1] * 0.55, 5
            )
            time.sleep(0.8)
        return None

    @staticmethod
    def _parse_limit(lines, size, card) -> int | None:
        width, _height = size
        candidates = []
        for line in lines:
            norm = normalize(line.text)
            if "限购" not in norm:
                continue
            match = re.search(r"(\d+)", norm)
            if not match:
                continue
            if line.cy < card.cy:
                continue
            dx = abs(line.cx - card.cx)
            if dx > width * 0.20:
                continue
            candidates.append((abs(line.cy - card.cy), dx, int(match.group(1))))
        if candidates:
            candidates.sort()
            return candidates[0][2]
        for line in lines:
            norm = normalize(line.text)
            if "限购" not in norm:
                continue
            match = re.search(r"(\d+)", norm)
            if match:
                return int(match.group(1))
        return None

    def _set_quantity(self, game, size, target: int, limit: int) -> int:
        width, height = size
        target = max(1, min(int(target), int(limit)))
        # 16:10 游戏窗口下数量行约在 0.794h；0.878h 是「兑换/一键补齐」按钮，
        # 用错会直接打开材料清单，数量仍停在 1。
        y = height * 0.794
        # 数量框里的单个数字 OCR 不稳定，改为先把减号点到底归 1，
        # 再按目标数量点加号，避免多买。
        reset_clicks = max(3, min(20, int(limit) + 2))
        for _ in range(reset_clicks):
            winutil.click_client(game.hwnd, width * 0.782, y)
            time.sleep(0.18)
        for _ in range(max(0, target - 1)):
            winutil.click_client(game.hwnd, width * 0.92, y)
            time.sleep(0.22)
        time.sleep(0.5)
        self.log(
            f"[quartermaster] 数量重置后点击 +{max(0, target - 1)} 次"
            f"（目标 {target}/{limit}）"
        )
        return target

    @staticmethod
    def _detail_button(lines, size):
        width, height = size
        for label in ("兑换", "一键补齐"):
            button = find_line(
                lines,
                label,
                min_score=0.85,
                y_min=height * 0.78,
                x_min=width * 0.72,
            )
            if button is not None:
                return button
        return None

    def _wait_detail_button(
        self, game, label: str = "兑换", timeout: float = 6.0
    ):
        deadline = time.time() + timeout
        while time.time() < deadline:
            snapshot = self._snapshot(game, fast=False)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            button = self._detail_button(lines, image.size)
            if button is not None and label in normalize(button.text):
                return button, snapshot
            time.sleep(0.8)
        return None, None

    @staticmethod
    def _is_material_list(text: str) -> bool:
        return "一键补齐清单" in text or (
            "清单" in text and "总价" in text
        )

    @staticmethod
    def _detail_text(lines, size) -> str:
        width = size[0]
        return "|".join(
            normalize(line.text)
            for line in lines
            if line.cx > width * 0.74
        )

    def _state_after_exchange_timeout(self, game, card, old_limit: int):
        """兑换提交后没读到结果时，轮询限购/售罄和补货时间。"""
        deadline = time.time() + 6
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            text = self._text(lines)
            current = self._parse_limit(lines, image.size, card)
            if current is not None and current < old_limit:
                self.log(
                    f"[quartermaster] 限购 {old_limit} -> {current}，"
                    f"判定兑换成功"
                )
                return "ok", None, ""
            detail_text = self._detail_text(lines, image.size)
            detail_restock, detail_restock_text = self._restock_at(
                detail_text
            )
            button = self._detail_button(lines, image.size)
            sold_out, sold_text = self._selected_sold_out(
                lines, image.size, card
            )
            if not sold_out and button is None and detail_restock:
                sold_out = True
                sold_text = detail_restock_text
            if sold_out:
                restock_at = detail_restock or self._restock_at(
                    sold_text or text
                )[0]
                restock_text = detail_restock_text or sold_text
                self.log(
                    "[quartermaster] 已售罄，读取补货时间"
                    + (f" {restock_at}" if restock_at else "（未识别）")
                )
                return "sold_out", restock_at, restock_text
            time.sleep(1.0)
        return "unknown", None, ""

    def _wait_first_exchange_click(self, game, timeout: float = 8.0):
        """第一次点兑换后的状态：material / ok / failed / sold_out。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            size = image.size
            text = self._text(lines)
            if self._is_material_list(text):
                return "material", snapshot
            if any(word in text for word in QM_SUCCESS_WORDS):
                return "ok", snapshot
            if any(word in text for word in QM_FAILURE_WORDS):
                return "failed", snapshot
            if "已售罄" in text:
                return "sold_out", snapshot
            if "预估兑换成本" in text or PRICE_SIGN_RE.search(text):
                return "price_modal", snapshot
            confirm = None
            for label in ("确认", "确定"):
                confirm = find_line(
                    lines,
                    label,
                    min_score=0.85,
                    y_min=size[1] * 0.45,
                    y_max=size[1] * 0.8,
                    x_min=size[0] * 0.4,
                    x_max=size[0] * 0.7,
                )
                if confirm is not None:
                    break
            if confirm is not None:
                self._click(game, confirm)
                time.sleep(1.2)
                continue
            time.sleep(0.8)
        return "unknown", None

    def _wait_for_material_list(self, game):
        deadline = time.time() + 10
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            text = self._text(lines)
            if self._is_material_list(text):
                # 标题先出来时价格可能还没加载，等购买按钮/总价出现再返回
                if (
                    Workshop._modal_price(lines, image.size) is not None
                    or Workshop._find_green_button(image) is not None
                ):
                    return image, lines
            time.sleep(0.8)
        return None

    def _buy_materials(self, game) -> bool:
        snapshot = self._wait_for_material_list(game)
        if snapshot is None:
            self.log("[quartermaster] 未出现一键补齐清单")
            return False
        image, lines = snapshot
        size = image.size
        price = Workshop._modal_price(lines, size)
        total = price[1] if price is not None else None
        cap = self.qm_config.get("max_material_total")
        if total is not None and cap is not None and total > float(cap):
            self.log(f"[quartermaster] 材料总价 {total} 超过上限 {cap}，放弃")
            winutil.press_key("escape")
            time.sleep(1.0)
            return False
        if price is not None:
            self.log(f"[quartermaster] 一键补齐材料总价 {total}，点击购买")
            winutil.click_client(game.hwnd, price[0].cx, price[0].cy)
        else:
            button = Workshop._find_green_button(image)
            if button is None:
                self.log("[quartermaster] 一键补齐清单未找到购买按钮")
                return False
            self.log(
                f"[quartermaster] 价格未识别，按绿色按钮购买 @({button[0]},{button[1]})"
            )
            winutil.click_client(game.hwnd, button[0], button[1])
        time.sleep(2.0)

        deadline = time.time() + 30
        while time.time() < deadline:
            cancel.check()
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(1.0)
                continue
            image, lines = snapshot
            size = image.size
            text = self._text(lines)
            if any(word in text for word in QM_FAILURE_WORDS):
                self.log("[quartermaster] 材料购买失败/不足")
                self._dismiss_result(game, lines, size)
                return False
            confirm = find_line(
                lines,
                "确认",
                min_score=0.85,
                y_min=size[1] * 0.45,
                y_max=size[1] * 0.8,
                x_min=size[0] * 0.4,
                x_max=size[0] * 0.7,
            )
            if confirm is not None:
                self._click(game, confirm)
                time.sleep(1.2)
                continue
            button = self._detail_button(lines, size)
            if button is not None and "兑换" in normalize(button.text):
                self.log("[quartermaster] 材料已补齐，可以兑换")
                return True
            if "一键补齐清单" not in text:
                # 清单关闭但没有识别到兑换按钮，再等一轮
                pass
            time.sleep(1.0)
        self.log("[quartermaster] 材料购买后未回到可兑换状态")
        return False

    def _dismiss_result(self, game, lines, size) -> None:
        width, height = size
        button = None
        for label in ("确定", "确认", "关闭"):
            button = find_line(
                lines,
                label,
                min_score=0.82,
                y_min=height * 0.45,
                y_max=height * 0.85,
            )
            if button is not None:
                break
        if button is not None:
            self._click(game, button)
            time.sleep(0.8)
        else:
            winutil.press_key("escape")
            time.sleep(0.8)

    def _wait_exchange_result(self, game) -> tuple[str, str | None]:
        deadline = time.time() + 15
        while time.time() < deadline:
            cancel.check()
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            size = image.size
            text = self._text(lines)
            detail_text = self._detail_text(lines, size)
            if self._is_material_list(text):
                self.log("[quartermaster] 第二次兑换仍弹出材料清单")
                self._dismiss_result(game, lines, size)
                return "failed", None
            if any(word in text for word in QM_SUCCESS_WORDS):
                self.log("[quartermaster] 识别到兑换成功")
                self._dismiss_result(game, lines, size)
                return "ok", self._restock_at(detail_text)[0]
            if any(word in text for word in QM_FAILURE_WORDS):
                self.log("[quartermaster] 识别到兑换失败/材料不足")
                self._dismiss_result(game, lines, size)
                return "failed", self._restock_at(detail_text)[0]
            if "已售罄" in text:
                self.log("[quartermaster] 物品已售罄")
                return "sold_out", self._restock_at(detail_text)[0]
            confirm = find_line(
                lines,
                "确认",
                min_score=0.85,
                y_min=size[1] * 0.45,
                y_max=size[1] * 0.8,
                x_min=size[0] * 0.4,
                x_max=size[0] * 0.7,
            )
            if confirm is not None:
                self._click(game, confirm)
                time.sleep(1.2)
                continue
            time.sleep(0.8)
        self.log("[quartermaster] 兑换提交后未识别到结果，按失败处理")
        return "unknown", None

    def _restock_at(self, text: str) -> tuple[str | None, str]:
        norm = normalize(text)
        match = re.search(
            r"(?:(\d+)时(?:(\d+)分)?|(\d+)分)后更新上架", norm
        )
        if not match:
            return None, ""
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or match.group(3) or 0)
        if hours == 0 and minutes == 0:
            return None, ""
        buffer_minutes = float(
            self.qm_config.get("restock_buffer_minutes", 5) or 0
        )
        at = datetime.now() + timedelta(
            hours=hours, minutes=minutes, seconds=buffer_minutes * 60
        )
        return at.isoformat(timespec="seconds"), norm

    def _exchange_item(self, game, item: dict, account_key: str) -> dict:
        name = item["name"]
        department = item.get("department", "")
        category = item.get("category", "")
        self.log(
            f"[quartermaster] === 处理 {department}/{category}/{name} ==="
        )
        if not self._select_category(game, department, category):
            self._save_fail(game, name)
            return {"item": name, "ok": False, "error": "部门/分类未找到"}
        hit = self._find_item_scrolling(game, name)
        if hit is None:
            self.log(f"[quartermaster] 商品未找到「{name}」")
            self._save_fail(game, name)
            return {"item": name, "ok": False, "skipped": "not_found"}
        self._click(game, hit)
        time.sleep(1.5)

        sold_out, restock_at, restock_text, snapshot = (
            self._wait_selected_sold_out(game, hit)
        )
        if sold_out:
            self.log(
                f"[quartermaster] {name} 已售罄，跳过"
                + (f"（补货 {restock_at}）" if restock_at else "")
            )
            self._record(account_key, item, 0, "sold_out")
            return {
                "item": name,
                "ok": False,
                "skipped": "sold_out",
                "restock_at": restock_at,
                "restock_text": restock_text,
            }
        if snapshot is None:
            self._save_fail(game, name)
            return {"item": name, "ok": False, "error": "选择物品后 OCR 失败"}
        image, lines = snapshot
        size = image.size
        text = self._text(lines)
        limit = self._parse_limit(lines, size, hit)
        if not limit:
            self.log(f"[quartermaster] {name} 未识别到限购数量，跳过")
            self._save_fail(game, name)
            return {"item": name, "ok": False, "skipped": "no_limit"}
        wanted = item.get("quantity")
        try:
            target = min(int(wanted), limit) if wanted else limit
        except (TypeError, ValueError):
            target = limit
        if target <= 0:
            target = limit
        self.log(f"[quartermaster] {name} 限购 {limit}，目标数量 {target}")
        target = self._set_quantity(game, size, target, limit)

        snapshot = self._snapshot(game)
        if snapshot is None:
            self._save_fail(game, name)
            return {"item": name, "ok": False, "error": "设置数量后 OCR 失败"}
        image, lines = snapshot
        size = image.size
        text = self._text(lines)
        if self._is_material_list(text):
            self.log(f"[quartermaster] {name} 已在一键补齐清单，先买材料")
        else:
            button = self._detail_button(lines, size)
            if button is None:
                self._save_fail(game, name)
                return {
                    "item": name,
                    "ok": False,
                    "error": "未找到兑换/一键补齐按钮",
                }
            self.log(
                f"[quartermaster] 第一次点击「{normalize(button.text)}」"
                f"（{name}，数量 {target}）"
            )
            self._click(game, button)
            state, first_snapshot = self._wait_first_exchange_click(game)
            if state == "price_modal":
                change, evidence = detect_price_change(
                    first_snapshot[0], first_snapshot[1]
                )
                self.log(
                    f"[quartermaster] {name} 涨跌判断: {change}（{evidence}）"
                )
                if change == "up":
                    self._save_fail(game, name)
                    winutil.press_key("escape")
                    time.sleep(1.0)
                    self._record(account_key, item, target, "price_up")
                    return {
                        "item": name,
                        "ok": False,
                        "quantity": target,
                        "limit": limit,
                        "skipped": "price_up",
                    }
                self._save_fail(game, name)
                winutil.press_key("escape")
                time.sleep(1.0)
                self._record(account_key, item, target, "price_modal")
                return {
                    "item": name,
                    "ok": False,
                    "quantity": target,
                    "limit": limit,
                    "skipped": "price_modal",
                    "error": "兑换确认弹窗未处理",
                }
            if state == "ok":
                first_detail = self._detail_text(
                    first_snapshot[1], first_snapshot[0].size
                )
                restock_at = self._restock_at(first_detail)[0]
                self._dismiss_result(
                    game, first_snapshot[1], first_snapshot[0].size
                )
                restock_at = restock_at or self._current_restock(game)
                self._record(account_key, item, target, "ok")
                result = {
                    "item": name,
                    "ok": True,
                    "quantity": target,
                    "limit": limit,
                }
                if restock_at:
                    result["restock_at"] = restock_at
                return result
            if state == "failed":
                self._save_fail(game, name)
                self._dismiss_result(
                    game, first_snapshot[1], first_snapshot[0].size
                )
                self._record(account_key, item, target, "error")
                return {"item": name, "ok": False, "error": "兑换失败"}
            if state == "sold_out":
                first_detail = self._detail_text(
                    first_snapshot[1], first_snapshot[0].size
                )
                restock_at, restock_text = self._restock_at(first_detail)
                self._record(account_key, item, target, "sold_out")
                return {
                    "item": name,
                    "ok": False,
                    "quantity": target,
                    "limit": limit,
                    "skipped": "sold_out",
                    "restock_at": restock_at,
                    "restock_text": restock_text,
                }
            if state != "material":
                fallback, restock_at, restock_text = (
                    self._state_after_exchange_timeout(game, hit, limit)
                )
                if fallback == "ok":
                    restock_at = restock_at or self._current_restock(game)
                    self._record(account_key, item, target, "ok")
                    result = {
                        "item": name,
                        "ok": True,
                        "quantity": target,
                        "limit": limit,
                    }
                    if restock_at:
                        result["restock_at"] = restock_at
                    return result
                if fallback == "sold_out":
                    self._record(account_key, item, target, "sold_out")
                    return {
                        "item": name,
                        "ok": False,
                        "quantity": target,
                        "limit": limit,
                        "skipped": "sold_out",
                        "restock_at": restock_at,
                        "restock_text": restock_text,
                    }
                self._save_fail(game, name)
                self._record(account_key, item, target, "error")
                return {
                    "item": name,
                    "ok": False,
                    "error": "第一次兑换后未识别到结果",
                }
            self.log(f"[quartermaster] {name} 弹出材料清单，开始购买材料")

        if not self._buy_materials(game):
            self._save_fail(game, name)
            self._record(account_key, item, target, "material_fail")
            return {"item": name, "ok": False, "skipped": "material_fail"}
        button, _snapshot = self._wait_detail_button(
            game, "兑换", timeout=6.0
        )
        if button is None:
            self._save_fail(game, name)
            self._record(account_key, item, target, "exchange_button_missing")
            return {
                "item": name,
                "ok": False,
                "skipped": "exchange_button_missing",
            }
        self.log(
            f"[quartermaster] 材料已购买，第二次点击兑换「{name}」"
            f"数量 {target}"
        )
        self._click(game, button)
        status, restock_at = self._wait_exchange_result(game)
        restock_text = ""
        if status == "unknown":
            fallback, fallback_at, fallback_text = (
                self._state_after_exchange_timeout(game, hit, limit)
            )
            if fallback == "ok":
                status = "ok"
            elif fallback == "sold_out":
                status = "sold_out"
                restock_at = fallback_at
                restock_text = fallback_text
        if status == "ok" and not restock_at:
            restock_at = self._current_restock(game)
        if status == "sold_out":
            self._record(account_key, item, target, "sold_out")
            result = {
                "item": name,
                "ok": False,
                "quantity": target,
                "limit": limit,
                "skipped": "sold_out",
            }
            if restock_text:
                result["restock_text"] = restock_text
        else:
            ok = status == "ok"
            self._record(account_key, item, target, "ok" if ok else "error")
            result = {
                "item": name,
                "ok": ok,
                "quantity": target,
                "limit": limit,
            }
            if not ok:
                self._save_fail(game, name)
                result["error"] = (
                    "兑换失败" if status == "failed" else "兑换结果未识别"
                )
        if restock_at:
            result["restock_at"] = restock_at
        return result

    # ---------- 入口 ----------
    def run(self, game, account_key: str = "") -> list[dict]:
        self.qm_config = self.config.get("quartermaster", {})
        if not self.qm_config.get("enabled", False):
            self.log("[quartermaster] 未启用，跳过")
            return []
        accounts = self.qm_config.get("accounts") or {}
        if not accounts.get(account_key, True):
            self.log(f"[quartermaster] {account_key or '默认'} 未启用，跳过")
            return []
        items = self._configured_items()
        if not items:
            self.log("[quartermaster] 没有配置物品，跳过")
            return []
        if not self._open_page(game):
            raise QuartermasterError("未能进入军需处")
        results: list[dict] = []
        for item in items:
            cancel.check()
            try:
                results.append(self._exchange_item(game, item, account_key))
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(
                    f"[quartermaster] {item.get('name')} 处理失败: {exc}"
                )
                self._save_fail(game, str(item.get("name") or "item"))
                self._record(
                    account_key, item, item.get("quantity"), "error"
                )
                results.append(
                    {"item": item.get("name"), "ok": False, "error": str(exc)}
                )
        self._save_wait_times(account_key, results)
        self.log(f"[quartermaster] 本轮结果: {results}")
        return results