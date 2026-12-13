from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import cancel
import winutil
from accounts import get_accounts
from cancel import RunCancelled
from ocr_backend import normalize
from reader import BASE_DIR, Reader, find_line
from workshop import Workshop


HISTORY_KEEP_DAYS = 30

EXCHANGE_SUCCESS_WORDS = (
    "购买成功",
    "兑换成功",
    "交易成功",
    "兑换完成",
    "购买完成",
    "已兑换",
)
EXCHANGE_FAILURE_WORDS = (
    "购买失败",
    "兑换失败",
    "交易失败",
    "材料不足",
    "余额不足",
    "库存不足",
    "无法购买",
    "无法兑换",
)
PRICE_CHANGE_WORDS = ("更优惠", "涨价", "降价", "涨幅", "跌幅")
PRICE_SIGN_RE = re.compile(r"[（(]\s*([+＋\-－−])\s*(\d{1,3})\s*[%％]\s*[）)]")
DIALOG_MODAL_WORDS = (
    "清单",
    "军需处兑换",
    "确定用以下物品",
) + EXCHANGE_SUCCESS_WORDS + EXCHANGE_FAILURE_WORDS

# 只识别需要的区域（相对整幅截图的 0~1 比例），大幅降低单次 OCR 耗时。
# 卡片区：交易行搜索结果网格是 3 列 x 6 行，实测物品名 cx 落在 0.25/0.49/0.74、
# cy 落在 0.17~0.85，这里取 x 0.14~0.85、y 0.06~0.92 覆盖整个网格
# （旧值 0.54/0.42 只覆盖左上 2x2，目标排到第 3 列或第 3 行以下就找不到）。
CARD_REGION = (0.14, 0.06, 0.85, 0.92)
# 弹窗区：覆盖军需处兑换/结果弹窗/确认/确定/价格/一键补齐清单
# （x 0.3~0.7、y 0.35~0.9）；「一键补齐清单」标题在约 0.26h，
# 所以向上扩到 0.20h，否则识别不到缺材料清单。
DIALOG_REGION = (0.22, 0.20, 0.80, 0.95)


class ExchangeError(RuntimeError):
    pass


def format_today_history(history: list[dict], items: list[str], threshold: float) -> str:
    today = date.today().isoformat()
    by_item: dict[str, dict] = {}
    for entry in history:
        if entry.get("date") == today:
            by_item[entry.get("item", "")] = entry
    lines: list[str] = []
    for item in items:
        entry = by_item.get(item)
        if entry is None:
            lines.append(f"待处理    {item}")
            continue
        result = entry.get("result")
        stamp = str(entry.get("time", ""))[11:16]
        discount = entry.get("discount")
        if result == "ok":
            suffix = f"（-{discount}%）" if discount is not None else ""
            lines.append(f"✓ 已兑换 {stamp}{suffix}    {item}")
        elif result == "disabled":
            lines.append(f"跳过 {stamp}（置灰）    {item}")
        elif result == "low_discount":
            lines.append(
                f"跳过 {stamp}（折扣 {discount}% < {threshold:g}%）    {item}"
            )
        elif result == "unknown_discount":
            lines.append(f"跳过 {stamp}（折扣未识别）    {item}")
        elif result == "error":
            lines.append(f"失败 {stamp}（见日志）    {item}")
        else:
            lines.append(f"{result} {stamp}    {item}")
    return "\n".join(lines) if lines else "暂无记录"


def format_accounts_history(
    history: list[dict], accounts: list[dict], items: list[str], threshold: float
) -> str:
    if not accounts:
        return format_today_history(history, items, threshold)
    today = date.today().isoformat()
    sections: list[str] = []
    for account in accounts:
        entries = [
            entry
            for entry in history
            if entry.get("date") == today
            and entry.get("account") == account["key"]
        ]
        sections.append(f"【{account['label']}】")
        sections.append(format_today_history(entries, items, threshold))
    return "\n".join(sections)


def count_color_pixels(image, line, kind: str) -> int:
    pixels = image.load()
    width, height = image.size
    pad_x = max(6, int(line.height * 1.2))
    pad_y = max(2, int(line.height * 0.4))
    x0 = max(0, int(line.left) - pad_x)
    x1 = min(width - 1, int(line.right) + pad_x)
    y0 = max(0, int(line.top) - pad_y)
    y1 = min(height - 1, int(line.bottom) + pad_y)
    step_x = max(1, (x1 - x0) // 120)
    step_y = max(1, (y1 - y0) // 24)
    count = 0
    for y in range(y0, y1 + 1, step_y):
        for x in range(x0, x1 + 1, step_x):
            r, g, b = pixels[x, y]
            if max(r, g, b) - min(r, g, b) < 35:
                continue
            if kind == "red" and r > 110 and r > g + 30 and r > b + 30:
                count += 1
            elif kind == "green" and g > 100 and g > r + 30 and g > b + 10:
                count += 1
    return count


def detect_price_change(image, lines) -> tuple[str, str]:
    """返回 (up/down/unknown, 判断依据)；+ 号优先于颜色。"""
    for line in lines:
        match = PRICE_SIGN_RE.search(line.text)
        if match:
            sign, percent = match.group(1), match.group(2)
            change = "up" if sign in "+＋" else "down"
            return change, f"{sign}{percent}%"
    for line in lines:
        if "成本" not in line.text and "预估" not in line.text:
            continue
        match = re.search(r"([+＋\-－−])\s*(\d{1,3})\s*[%％]", line.text)
        if match:
            sign, percent = match.group(1), match.group(2)
            change = "up" if sign in "+＋" else "down"
            return change, f"{sign}{percent}%"
    candidates = [
        line
        for line in lines
        if "%" in line.text
        or "％" in line.text
        or any(word in normalize(line.text) for word in PRICE_CHANGE_WORDS)
    ]
    red = green = 0
    for line in candidates:
        red += count_color_pixels(image, line, "red")
        green += count_color_pixels(image, line, "green")
    if red >= 6 and red >= green * 1.3:
        return "up", f"red={red}, green={green}"
    if green >= 6 and green >= red * 1.3:
        return "down", f"red={red}, green={green}"
    text = "".join(normalize(line.text) for line in lines)
    if "涨价" in text or "涨幅" in text:
        return "up", "文字: 涨价/涨幅"
    if "降价" in text or "更优惠" in text or "跌幅" in text:
        return "down", "文字: 降价/更优惠/跌幅"
    return "unknown", f"red={red}, green={green}"


class ExchangeRunner:
    def __init__(
        self,
        config: dict,
        logger=print,
        reader: Reader | None = None,
        base_dir=None,
        history_path=None,
        recover_page=None,
    ):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self.exchange_config = config.get("exchange", {})
        self.items = self._configured_items()
        self._search_box = None
        self.workshop = Workshop(config, logger, self.reader)
        self.recover_page = recover_page
        self.base_dir = Path(base_dir) if base_dir else BASE_DIR
        self.history_path = (
            Path(history_path)
            if history_path
            else self.base_dir / "exchange_history.json"
        )
        self.history = self._load_history()

    def _configured_items(self) -> list[str]:
        """从当前 config 读出子弹列表。

        GUI 改配置是直接改同一个 dict，所以每次取最新的；
        否则常驻实例会拿启动时的旧快照，“是否需要兑换”的判断会失真。
        """
        return [
            str(item).strip()
            for item in self.exchange_config.get("items", [])
            if str(item).strip()
        ]

    def _default_account_key(self) -> str:
        accounts = get_accounts(self.config)
        return accounts[0]["key"] if accounts else ""

    def _load_history(self) -> list[dict]:
        entries: list[dict] = []
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            raw = data.get("entries", [])
            if isinstance(raw, list):
                entries = raw
        except Exception:
            entries = []
        default_key = self._default_account_key()
        changed = False
        if default_key:
            for entry in entries:
                if "account" not in entry:
                    entry["account"] = default_key
                    changed = True
        if changed:
            self.history = entries
            self._save_history()
        return entries

    def _save_history(self) -> None:
        cutoff = date.today() - timedelta(days=HISTORY_KEEP_DAYS - 1)
        kept: list[dict] = []
        for entry in self.history:
            try:
                entry_date = date.fromisoformat(str(entry.get("date")))
            except Exception:
                continue
            if entry_date >= cutoff:
                kept.append(entry)
        self.history = kept
        try:
            temp = self.history_path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps({"entries": kept}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.history_path)
        except OSError as exc:
            self.log(f"[exchange] 保存兑换记录失败: {exc}")

    def _record(self, item: str, result: str, discount=None, account_key: str = "") -> None:
        today = date.today().isoformat()
        account_key = account_key or self._default_account_key()
        entry = {
            "date": today,
            "account": account_key,
            "item": item,
            "time": datetime.now().isoformat(timespec="seconds"),
            "discount": discount,
            "result": result,
        }
        for index, existing in enumerate(self.history):
            if (
                existing.get("date") == today
                and existing.get("item") == item
                and existing.get("account") == account_key
            ):
                self.history[index] = entry
                break
        else:
            self.history.append(entry)
        self._save_history()

    def today_results(self, account_key: str = "") -> dict[str, str]:
        today = date.today().isoformat()
        account_key = account_key or self._default_account_key()
        return {
            entry.get("item", ""): entry.get("result", "")
            for entry in self.history
            if entry.get("date") == today and entry.get("account") == account_key
        }

    def refresh_history(self) -> None:
        """从磁盘重新读一次兑换记录。

        Launcher 里的 ExchangeRunner 是常驻实例，而 GUI 的「清除今日兑换记录」
        会直接改 exchange_history.json，不刷新就会拿内存里的旧结果误判“已完成”。
        """
        self.history = self._load_history()

    def pending_items(self, account_key: str = "") -> list[str]:
        """今天还没处理完的子弹（已兑换/已置灰的不算）。"""
        if not self.exchange_config.get("enabled", True):
            return []
        items = self._configured_items()
        if not items:
            return []
        self.refresh_history()
        today = self.today_results(account_key)
        return [
            name
            for name in items
            if today.get(name) not in ("ok", "disabled")
        ]

    def run(self, game, account_key: str = "") -> list[dict]:
        account_key = account_key or self._default_account_key()
        if not self.exchange_config.get("enabled", True):
            self.log("[exchange] 未启用，跳过交易行兑换")
            return []
        self.items = self._configured_items()
        if not self.items:
            self.log("[exchange] 没有配置子弹，跳过")
            return []
        self.refresh_history()
        if not self._open_market_with_recovery(game):
            raise ExchangeError("未能进入交易行页面")
        cancel.check()
        results: list[dict] = []
        today = self.today_results(account_key)
        for name in self.items:
            cancel.check()
            status = today.get(name)
            if status in ("ok", "disabled"):
                reason = "今日已兑换" if status == "ok" else "今日已置灰"
                self.log(f"[exchange] {name} {reason}，直接跳过")
                results.append(
                    {
                        "item": name,
                        "ok": status == "ok",
                        "skipped": "done_today",
                    }
                )
                continue
            try:
                result = self._exchange_one(game, name)
                results.append(result)
                self._record(
                    name,
                    "ok" if result.get("ok") else str(result.get("skipped") or "error"),
                    result.get("discount"),
                    account_key,
                )
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[exchange] {name} 处理失败: {exc}")
                self._back_to_search(game)
                results.append({"item": name, "ok": False, "error": str(exc)})
                self._record(name, "error", account_key=account_key)
        self._return_to_teqin(game)
        self.log(f"[exchange] 本轮结果: {results}")
        return results

    # ---------- helpers ----------
    @staticmethod
    def _client_size(game) -> tuple[int, int]:
        _left, _top, width, height = winutil.client_rect(game.hwnd)
        return width, height

    @staticmethod
    def _region_px(size: tuple[int, int], spec):
        if not spec:
            return None
        width, height = size
        x0, y0, x1, y1 = spec
        return (
            int(width * x0),
            int(height * y0),
            int(width * x1),
            int(height * y1),
        )

    def _snapshot(self, game, region=None, fast: bool = True):
        cancel.check()
        try:
            box = self._region_px(self._client_size(game), region)
            return self.reader.ocr(game, region=box, fast=fast)
        except Exception as exc:
            self.log(f"[exchange] OCR 失败: {exc}")
            return None

    def _cached_search_box(self, size: tuple[int, int]):
        cached = self._search_box
        if cached is not None and cached[0] == size[0] and cached[1] == size[1]:
            return cached[2], cached[3]
        return None

    @staticmethod
    def _text(lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _market_ready(self, lines, size) -> bool:
        text = self._text(lines)
        if "请输入想要查找的商品" in text:
            return True
        if "购买" in text and ("我的收藏" in text or "弹药" in text):
            return True
        if "出售" in text and "弹药" in text:
            return True
        return False

    def _open_market(self, game) -> bool:
        snapshot = self._snapshot(game)
        if snapshot is None:
            return False
        image, lines = snapshot
        if self._market_ready(lines, image.size):
            return True
        nav = find_line(lines, "交易行", y_max=image.size[1] * 0.12)
        if nav is None:
            return False
        self.log(f"[exchange] 进入交易行 @({nav.cx:.0f},{nav.cy:.0f})")
        winutil.click_client(game.hwnd, nav.cx, nav.cy)
        deadline = time.time() + 15
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                if self._market_ready(lines, image.size):
                    return True
            time.sleep(0.8)
        return False

    def _is_teqin_page(self, lines, size) -> bool:
        try:
            return len(self.workshop._labels(lines, size)) >= 3
        except Exception:
            return False

    def _market_nav(self, lines, size):
        return find_line(lines, "交易行", y_max=size[1] * 0.12)

    def _dump_page_lost(self, tag, image, lines, attempt=None) -> None:
        if image is None:
            return
        try:
            out_dir = self.base_dir / "logs" / "debug" / "exchange"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S_%f}"
            suffix = f"_try{attempt}" if attempt else ""
            path = out_dir / f"exchange_{tag}_{stamp}{suffix}.png"
            image.save(path)
            try:
                winutil.capture_screen().save(
                    out_dir / f"exchange_{tag}_{stamp}{suffix}_desktop.png"
                )
            except Exception:
                pass
            dump = "\n".join(
                f"{normalize(line.text)!r}\t"
                f"cx={line.cx:.1f}\tcy={line.cy:.1f}\t"
                f"score={line.score:.2f}"
                for line in sorted(lines, key=lambda item: (item.cy, item.cx))
            )
            (out_dir / f"exchange_{tag}_{stamp}{suffix}.txt").write_text(
                dump or "(无识别结果)", encoding="utf-8"
            )
            self.log(f"[exchange] 现场已保存: {path}")
        except Exception as exc:
            self.log(f"[exchange] 保存页面丢失现场失败: {exc}")

    def _recover_entry(self, game) -> bool:
        unknown = 0
        for _ in range(8):
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(1.0)
                continue
            image, lines = snapshot
            size = image.size
            if self._market_ready(lines, size):
                self.log("[exchange] 已在交易行，继续兑换")
                return True
            if self._is_teqin_page(lines, size):
                self.log("[exchange] 已在特勤处，重新点击交易行")
                return self._open_market(game)
            text = self._text(lines)
            if any(
                word in text
                for word in ("在售最低价", "挂单", "平均单价", "清单")
            ) or self._has_any(text, DIALOG_MODAL_WORDS):
                self.log("[exchange] 关闭残留详情/弹窗后重试")
                winutil.press_key("escape")
                time.sleep(1.0)
                unknown = 0
                continue
            if self._market_nav(lines, size) is not None:
                self.log("[exchange] 点击顶部交易行恢复")
                return self._open_market(game)
            unknown += 1
            if unknown < 5:
                # 结果弹窗刚关/页面切换时可能先出现空白帧，等渲染后再判断
                time.sleep(0.8)
                continue
            if self.recover_page is None:
                return False
            self.log("[exchange] 页面不在特勤处/交易行，调用页面导航")
            try:
                if self.recover_page(game):
                    return self._open_market(game)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[exchange] 页面导航失败: {exc}")
            return False
        return self._open_market(game)

    def _open_market_with_recovery(self, game, attempts: int = 3) -> bool:
        for attempt in range(1, attempts + 1):
            if self._open_market(game):
                return True
            snapshot = self._snapshot(game)
            if snapshot is not None:
                self._dump_page_lost(
                    "market_entry_fail", snapshot[0], snapshot[1], attempt
                )
            if attempt >= attempts:
                break
            self.log(
                f"[exchange] 进入交易行失败（第{attempt}次），"
                f"重新定位入口"
            )
            if not self._recover_entry(game):
                time.sleep(1.5)
        return False

    def _search_box_xy(self, image, lines):
        width, height = image.size if image else (1920, 1080)
        cached = self._search_box
        if cached is not None and cached[0] == width and cached[1] == height:
            return cached[2], cached[3]
        box = find_line(
            lines,
            "请输入想要查找的商品",
            min_score=0.55,
            x_max=width * 0.22,
        )
        if box is None:
            for name in self.items:
                box = find_line(
                    lines,
                    name,
                    min_score=0.7,
                    x_max=width * 0.22,
                    y_max=height * 0.2,
                )
                if box is not None:
                    break
        if box is not None:
            self._search_box = (width, height, box.cx, box.cy)
            self.log(f"[exchange] 搜索框 @({box.cx:.0f},{box.cy:.0f})")
            return box.cx, box.cy
        if cached is not None:
            self._search_box = None
        return width * 0.115, height * 0.13

    def _search_text(self, game, name: str, use_unicode: bool = False) -> None:
        size = self._client_size(game)
        xy = self._cached_search_box(size)
        if xy is None:
            # 只有没有缓存时才需要整屏 OCR 去找搜索框
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                xy = self._search_box_xy(image, lines)
        if xy is None:
            xy = (size[0] * 0.115, size[1] * 0.13)
        x, y = xy
        winutil.click_client(game.hwnd, x, y)
        time.sleep(0.25)
        winutil.press_ctrl("a")
        time.sleep(0.1)
        if use_unicode:
            winutil.type_text_unicode(name)
            time.sleep(0.3)
        else:
            winutil.set_clipboard_text(name)
            winutil.press_ctrl("v")
            time.sleep(0.5)
        winutil.press_key("enter")
        time.sleep(2.0)

    def _find_card(self, lines, size, name):
        """在搜索结果卡片网格内找目标物品。

        直接复用 CARD_REGION 的边界，避免两处阈值不一致
        （旧写法 x_max=0.5 会把 cx=0.501 的第 2 列卡片判成越界）。
        """
        width, height = size
        return find_line(
            lines,
            name,
            min_score=0.7,
            x_min=width * CARD_REGION[0],
            x_max=width * CARD_REGION[2],
            y_min=height * CARD_REGION[1],
            y_max=height * CARD_REGION[3],
        )

    def _ensure_market_search(self, game) -> bool:
        for _ in range(2):
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                if self._search_page_ready(lines, image.size):
                    return True
            self._back_to_search(game)
        snapshot = self._snapshot(game)
        return snapshot is not None and self._search_page_ready(
            snapshot[1], snapshot[0].size
        )

    def _search_and_open(self, game, name: str) -> None:
        if not self._ensure_market_search(game):
            raise ExchangeError("交易行搜索页未就绪")
        self._search_text(game, name)
        if self._wait_card_and_click(game, name, 10):
            return
        self.log("[exchange] 剪贴板搜索未命中，改用 Unicode 输入重试")
        self._search_text(game, name, use_unicode=True)
        if not self._wait_card_and_click(game, name, 8):
            raise ExchangeError("搜索结果中未找到目标物品")

    def _wait_card_and_click(self, game, name: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            snapshot = self._snapshot(game, CARD_REGION)
            if snapshot is not None:
                image, lines = snapshot
                card = self._find_card(lines, image.size, name)
                if card is not None:
                    self.log(f"[exchange] 打开搜索结果 @({card.cx:.0f},{card.cy:.0f})")
                    winutil.click_client(game.hwnd, card.cx, card.cy)
                    time.sleep(1.5)
                    return True
            time.sleep(0.8)
        return False

    def _reopen_result(self, game, name: str) -> bool:
        deadline = time.time() + 8
        while time.time() < deadline:
            snapshot = self._snapshot(game, CARD_REGION)
            if snapshot is not None:
                image, lines = snapshot
                card = self._find_card(lines, image.size, name)
                if card is not None:
                    self.log(
                        f"[exchange] 重新打开搜索结果 @({card.cx:.0f},{card.cy:.0f})"
                    )
                    winutil.click_client(game.hwnd, card.cx, card.cy)
                    time.sleep(1.5)
                    return True
            time.sleep(0.7)
        return False

    def _find_exchange_button_once(self, image, lines):
        width, height = image.size
        button = self._exact_button(lines, "兑换", height * 0.8, width * 0.7)
        if button is None:
            button = self._loose_button(lines, "兑换", height * 0.8, width * 0.7)
        return button

    @staticmethod
    def _exact_button(lines, label: str, y_min: float, x_min: float):
        for line in lines:
            if normalize(line.text) == label and line.cy >= y_min and line.cx >= x_min:
                return line
        return None

    @staticmethod
    def _loose_button(lines, label: str, y_min: float, x_min: float):
        for line in lines:
            norm = normalize(line.text)
            if (
                label in norm
                and len(norm) <= len(label) + 2
                and line.cy >= y_min
                and line.cx >= x_min
            ):
                return line
        return None

    @staticmethod
    def _text_brightness(image, line) -> float:
        pixels = image.load()
        left = max(0, int(line.left))
        right = min(image.width - 1, int(line.right))
        top = max(0, int(line.top))
        bottom = min(image.height - 1, int(line.bottom))
        lums = []
        for y in range(top, bottom + 1):
            for x in range(left, right + 1):
                r, g, b = pixels[x, y]
                lums.append((r + g + b) / 3)
        if not lums:
            return 0.0
        lums.sort()
        return lums[min(len(lums) - 1, int(len(lums) * 0.95))]

    @staticmethod
    def _parse_discount(lines) -> int | None:
        preferred = []
        others = []
        for line in lines:
            text = line.text
            if "%" not in text and "％" not in text:
                continue
            if "兑换成本" in text or "预估" in text:
                preferred.append(line)
            elif line.cy > 60:
                others.append(line)
        for line in preferred + others:
            numbers = re.findall(r"(\d{1,3})\s*[%％]", line.text)
            if numbers:
                return int(numbers[-1])
        return None

    @staticmethod
    def _count_color(image, line, kind: str) -> int:
        return count_color_pixels(image, line, kind)

    def _price_change(self, image, lines) -> str:
        """＋号/红色=涨价（不可兑换），－号/绿色=降价（才看折扣）。"""
        change, evidence = detect_price_change(image, lines)
        self.log(f"[exchange] 涨跌判断: {change}（{evidence}）")
        return change

    def _find_modal_exchange(self, lines, size):
        width, height = size
        for line in lines:
            if (
                normalize(line.text) == "兑换"
                and height * 0.6 <= line.cy <= height * 0.8
                and width * 0.4 <= line.cx <= width * 0.6
            ):
                return line
        return None

    def _exchange_one(self, game, name: str) -> dict:
        self.log(f"[exchange] === 处理 {name} ===")
        started = time.time()
        button = None
        image = None
        lines = []
        for open_attempt in range(3):
            if open_attempt == 0:
                self._search_and_open(game, name)
            else:
                if not self._reopen_result(game, name):
                    self._search_and_open(game, name)
            deadline = time.time() + 10
            snapshot = None
            while time.time() < deadline:
                snapshot = self._snapshot(game)
                if snapshot is not None:
                    image, lines = snapshot
                    text = self._text(lines)
                    if "在售最低价" in text or "兑换" in text:
                        break
                time.sleep(0.7)
            if snapshot is not None:
                button = self._find_exchange_button_once(image, lines)
                if button is None:
                    for _ in range(2):
                        time.sleep(1.0)
                        snapshot = self._snapshot(game)
                        if snapshot is not None:
                            image, lines = snapshot
                            button = self._find_exchange_button_once(image, lines)
                            if button is not None:
                                break
            if button is not None:
                break
            if open_attempt < 2:
                self.log(
                    f"[exchange] {name} 第{open_attempt + 1}次未识别到兑换按钮，"
                    f"返回后重试"
                )
                self._back_to_search(game)
                time.sleep(0.8)
                continue
            raise ExchangeError("详情页未找到兑换按钮")
        hint = any("更优惠" in normalize(line.text) for line in lines)
        brightness = self._text_brightness(image, button)
        self.log(
            f"[exchange] 兑换按钮 @({button.cx:.0f},{button.cy:.0f})，"
            f"文字亮度 {brightness:.0f}，优惠提示: {'有' if hint else '无'}"
        )
        if brightness < 140:
            self.log("[exchange] 按钮为灰色（已兑换/不可用），不点击，跳过")
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {"item": name, "ok": False, "skipped": "disabled"}
        winutil.click_client(game.hwnd, button.cx, button.cy)

        modal = None
        wait_started = time.time()
        deadline = wait_started + 15
        next_precise = wait_started + 4
        while time.time() < deadline:
            now = time.time()
            precise = now >= next_precise
            if precise:
                next_precise = now + 6
            snapshot = self._snapshot(
                game, DIALOG_REGION, fast=not precise
            )
            if snapshot is not None:
                image, lines = snapshot
                text = self._text(lines)
                if (
                    "军需处兑换" in text
                    or "预估兑换成本" in text
                    or PRICE_SIGN_RE.search(text)
                ):
                    modal = (image, lines)
                    elapsed = time.time() - wait_started
                    if elapsed > 8:
                        self.log(
                            f"[exchange] 兑换弹窗延迟 {elapsed:.1f}s 才识别到"
                        )
                    break
            time.sleep(0.8)
        if modal is None:
            self.log("[exchange] 点击兑换后 15 秒内未识别到弹窗，保存现场")
            full = self._snapshot(game, None, fast=False)
            if full is not None:
                self._dump_page_lost("exchange_no_modal", full[0], full[1])
            self.log("[exchange] 按按钮置灰处理，跳过")
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {"item": name, "ok": False, "skipped": "disabled"}

        image, lines = modal
        change = "unknown"
        discount = None
        for attempt in range(3):
            change = self._price_change(image, lines)
            discount = self._parse_discount(lines)
            if change == "up":
                break
            if change == "down" and discount is not None:
                break
            if attempt >= 2:
                break
            wait = 1.0 + attempt * 0.3
            self.log(
                f"[exchange] 折扣/涨跌未就绪，{wait:.1f}s 后重试"
                f"（第{attempt + 2}次快照）"
            )
            time.sleep(wait)
            snapshot = self._snapshot(
                game, DIALOG_REGION, fast=(attempt == 0)
            )
            if snapshot is not None:
                image, lines = snapshot
        if change == "up":
            self.log("[exchange] 价格上涨，不兑换")
            winutil.press_key("escape")
            time.sleep(1.0)
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {"item": name, "ok": False, "skipped": "price_up"}
        if change == "unknown":
            self.log("[exchange] 无法判断涨跌颜色，跳过")
            self._dump_page_lost("price_change_unknown", image, lines)
            winutil.press_key("escape")
            time.sleep(1.0)
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {"item": name, "ok": False, "skipped": "unknown_change"}
        if discount is None:
            self.log("[exchange] 未识别到折扣百分比，跳过")
            self._dump_page_lost("discount_unknown", image, lines)
            winutil.press_key("escape")
            time.sleep(1.0)
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {"item": name, "ok": False, "skipped": "unknown_discount"}
        threshold = float(self.exchange_config.get("min_discount_percent", 20))
        if discount < threshold:
            self.log(
                f"[exchange] 折扣 {discount}% 低于阈值 {threshold:g}%，不兑换"
            )
            winutil.press_key("escape")
            time.sleep(1.0)
            self._back_to_search(game)
            self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s（跳过）")
            return {
                "item": name,
                "ok": False,
                "skipped": "low_discount",
                "discount": discount,
            }
        self.log(f"[exchange] 折扣 {discount}% 达标，开始兑换")
        ok = self._complete_exchange(game)
        self._back_to_search(game)
        self.log(f"[exchange] {name} 耗时 {time.time() - started:.1f}s")
        return {"item": name, "ok": ok, "discount": discount}

    @staticmethod
    def _has_any(text: str, words) -> bool:
        return any(word in text for word in words)

    def _find_dismiss_button(self, lines, size):
        width, height = size
        for label in ("确定", "关闭", "完成", "知道了", "好的"):
            button = find_line(
                lines,
                label,
                min_score=0.85,
                x_min=width * 0.3,
                x_max=width * 0.7,
                y_min=height * 0.35,
                y_max=height * 0.9,
            )
            if button is not None:
                return button
        return None

    def _dismiss_result_dialog(self, game) -> bool:
        for _ in range(2):
            snapshot = self._snapshot(game, DIALOG_REGION)
            if snapshot is None:
                time.sleep(0.6)
                continue
            image, lines = snapshot
            text = self._text(lines)
            button = self._find_dismiss_button(lines, image.size)
            if button is not None:
                self.log(
                    f"[exchange] 关闭结果弹窗 @({button.cx:.0f},{button.cy:.0f})"
                )
                winutil.click_client(game.hwnd, button.cx, button.cy)
                time.sleep(0.8)
                continue
            if self._has_any(text, DIALOG_MODAL_WORDS):
                winutil.press_key("escape")
                time.sleep(0.8)
                continue
            return True
        snapshot = self._snapshot(game, DIALOG_REGION)
        if snapshot is None:
            return True
        return not self._has_any(self._text(snapshot[1]), DIALOG_MODAL_WORDS)

    def _wait_exchange_result(self, game) -> bool:
        deadline = time.time() + 15
        while time.time() < deadline:
            snapshot = self._snapshot(game, DIALOG_REGION)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            width, height = image.size
            text = self._text(lines)
            if self._has_any(text, EXCHANGE_SUCCESS_WORDS):
                self.log("[exchange] 识别到兑换成功")
                self._dismiss_result_dialog(game)
                return True
            if self._has_any(text, EXCHANGE_FAILURE_WORDS):
                self.log("[exchange] 识别到兑换失败/材料或余额不足")
                self._dismiss_result_dialog(game)
                return False
            confirm = find_line(
                lines,
                "确认",
                min_score=0.85,
                y_min=height * 0.5,
                y_max=height * 0.8,
                x_min=width * 0.45,
                x_max=width * 0.7,
            )
            if confirm is not None:
                self.log(
                    f"[exchange] 点击第二层确认 @({confirm.cx:.0f},{confirm.cy:.0f})"
                )
                winutil.click_client(game.hwnd, confirm.cx, confirm.cy)
                time.sleep(1.2)
                continue
            if self._has_any(text, DIALOG_MODAL_WORDS):
                button = self._find_dismiss_button(lines, image.size)
                if button is not None:
                    self.log(
                        f"[exchange] 关闭结果弹窗 @({button.cx:.0f},{button.cy:.0f})"
                    )
                    winutil.click_client(game.hwnd, button.cx, button.cy)
                    time.sleep(0.8)
                    continue
                winutil.press_key("escape")
                time.sleep(0.8)
                continue
            # 弹窗区没有对话框文字：用整屏确认是否已经回到可操作页面
            full = self._snapshot(game, None)
            if full is not None:
                full_image, full_lines = full
                if (
                    self._market_ready(full_lines, full_image.size)
                    or "兑换" in self._text(full_lines)
                ):
                    self.log("[exchange] 结果弹窗已关闭，按成功处理")
                    return True
            time.sleep(0.7)
        self.log("[exchange] 等待兑换结果超时，按失败处理")
        self._dismiss_result_dialog(game)
        return False

    def _complete_exchange(self, game) -> bool:
        deadline = time.time() + 50
        clicked = False
        material_clicked = False
        material_clicked_at = 0.0
        material_wait_until = 0.0
        idle_since = None
        last_image = None
        while time.time() < deadline:
            snapshot = self._snapshot(game, DIALOG_REGION)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            last_image = image
            width, height = image.size
            text = self._text(lines)

            if self._has_any(text, EXCHANGE_SUCCESS_WORDS):
                # 自动补齐材料后，游戏可能先弹「购买成功」；这不是兑换成功。
                if (
                    material_clicked
                    and time.time() < material_wait_until
                    and "兑换成功" not in text
                    and "兑换完成" not in text
                ):
                    self.log("[exchange] 材料购买成功，继续兑换")
                    self._dismiss_result_dialog(game)
                    time.sleep(0.8)
                    continue
                self.log("[exchange] 识别到兑换成功")
                self._dismiss_result_dialog(game)
                return True
            if self._has_any(text, EXCHANGE_FAILURE_WORDS):
                self.log("[exchange] 识别到兑换失败/材料或余额不足")
                self._dismiss_result_dialog(game)
                return False

            confirm = find_line(
                lines,
                "确认",
                min_score=0.85,
                y_min=height * 0.5,
                y_max=height * 0.8,
                x_min=width * 0.45,
                x_max=width * 0.7,
            )
            if confirm is not None:
                self.log(f"[exchange] 点击确认 @({confirm.cx:.0f},{confirm.cy:.0f})")
                winutil.click_client(game.hwnd, confirm.cx, confirm.cy)
                clicked = True
                idle_since = None
                time.sleep(1.5)
                return self._wait_exchange_result(game)

            price = self.workshop._modal_price(lines, image.size)
            if price is not None:
                if not material_clicked:
                    self.log(
                        f"[exchange] 缺少兑换材料，自动补齐总价 {price[1]}"
                    )
                    winutil.click_client(game.hwnd, price[0].cx, price[0].cy)
                    material_clicked = True
                    material_clicked_at = time.time()
                    material_wait_until = material_clicked_at + 20
                    time.sleep(2.0)
                    continue
                if time.time() - material_clicked_at > 20:
                    self.log("[exchange] 材料购买未完成（可能余额不足），跳过")
                    full = self._snapshot(game)
                    if full is not None:
                        self._dump_exchange_timeout(full[0], full[1])
                    self._dismiss_result_dialog(game)
                    return False
                time.sleep(1.0)
                continue

            # 绿色按钮是像素判定，仍用整幅截图，不受 OCR 区域影响
            button = self.workshop._find_green_button(image)
            if button is not None:
                self.log(
                    f"[exchange] 点击绿色按钮 @({button[0]},{button[1]})"
                )
                winutil.click_client(game.hwnd, button[0], button[1])
                clicked = True
                idle_since = None
                time.sleep(1.8)
                continue

            modal_exchange = self._find_modal_exchange(lines, image.size)
            if modal_exchange is not None:
                self.log(
                    f"[exchange] 点击弹窗兑换 @({modal_exchange.cx:.0f},{modal_exchange.cy:.0f})"
                )
                winutil.click_client(
                    game.hwnd, modal_exchange.cx, modal_exchange.cy
                )
                clicked = True
                idle_since = None
                time.sleep(1.5)
                continue

            # 点击过兑换后，弹窗可能已经关闭：此时若回到交易行，或
            # 详情页的兑换按钮已置灰，按成功处理，避免误记失败。
            if clicked:
                now = time.time()
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= 4.0:
                    if self._exchange_recovered(game):
                        return True
                    idle_since = now
            time.sleep(0.8)
        full = self._snapshot(game)
        if full is not None:
            self._dump_exchange_timeout(full[0], full[1])
        else:
            self._dump_exchange_timeout(last_image, [])
        self.log("[exchange] 兑换流程超时未完成")
        self._dismiss_result_dialog(game)
        return False

    def _exchange_recovered(self, game) -> bool:
        """弹窗已关闭时判断兑换是否已完成。"""
        snapshot = self._snapshot(game)
        if snapshot is None:
            return False
        image, lines = snapshot
        text = self._text(lines)
        if self._has_any(text, DIALOG_MODAL_WORDS):
            return False
        if self._search_page_ready(lines, image.size):
            self.log("[exchange] 弹窗已关闭，回到交易行，按成功处理")
            return True
        button = self._find_exchange_button_once(image, lines)
        if button is not None and self._text_brightness(image, button) < 140:
            self.log("[exchange] 兑换按钮已置灰，按成功处理")
            return True
        return False

    def _dump_exchange_timeout(self, image, lines) -> None:
        """兑换超时时保存整页截图和 OCR 行，便于定位卡在哪一步。"""
        if image is None:
            return
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "exchange"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            path = out_dir / f"exchange_timeout_{stamp}.png"
            image.save(path)
            dump = "\n".join(
                f"{normalize(line.text)!r}\t"
                f"cx={line.cx:.1f}\tcy={line.cy:.1f}\t"
                f"w={line.width:.1f}\tscore={line.score:.2f}"
                for line in sorted(lines, key=lambda l: (l.cy, l.cx))
            )
            (out_dir / f"exchange_timeout_{stamp}.txt").write_text(
                dump or "(无识别结果)", encoding="utf-8"
            )
            self.log(f"[exchange] 兑换超时现场已保存: {path}")
        except Exception as exc:  # 落盘失败不能影响主流程
            self.log(f"[exchange] 保存兑换超时现场失败: {exc}")

    def _search_page_ready(self, lines, size) -> bool:
        text = self._text(lines)
        # 物品详情页也有「购买/弹药」，且搜索框坐标已缓存；不先排除的话
        # _back_to_search 会把详情页当成搜索页，不再按 ESC 关闭详情页。
        if any(word in text for word in ("在售最低价", "挂单", "平均单价")):
            return False
        if not self._market_ready(lines, size):
            return False
        if find_line(lines, "请输入想要查找的商品", min_score=0.55) is not None:
            return True
        cached = self._search_box
        return bool(
            cached is not None
            and cached[0] == size[0]
            and cached[1] == size[1]
        )

    def _back_to_search(self, game) -> None:
        unknown = 0
        for _ in range(8):
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            text = self._text(lines)
            if self._has_any(
                text, EXCHANGE_SUCCESS_WORDS + EXCHANGE_FAILURE_WORDS
            ):
                self.log("[exchange] 发现结果弹窗，先关闭")
                self._dismiss_result_dialog(game)
                continue
            modal = any(
                key in text for key in ("清单", "军需处兑换", "确定用以下物品")
            )
            if not modal and self._search_page_ready(lines, image.size):
                return
            if (
                self._is_teqin_page(lines, image.size)
                or self._market_nav(lines, image.size) is not None
            ):
                self.log("[exchange] 已离开交易行，停止 ESC，准备重新进入")
                break
            if any(
                word in text
                for word in (
                    "前往游玩",
                    "开始游戏",
                    "返回大厅",
                    "烽火地带",
                    "全面战场",
                )
            ):
                self.log("[exchange] 已退回游戏主页，停止 ESC，准备重新进入")
                break
            dismiss = self._find_dismiss_button(lines, image.size)
            if dismiss is not None:
                self.log(
                    f"[exchange] 关闭弹窗 @({dismiss.cx:.0f},{dismiss.cy:.0f})"
                )
                winutil.click_client(game.hwnd, dismiss.cx, dismiss.cy)
                time.sleep(0.9)
                unknown = 0
                continue
            if modal or any(
                word in text for word in ("在售最低价", "挂单", "平均单价")
            ):
                winutil.press_key("escape")
                time.sleep(0.9)
                unknown = 0
                continue
            unknown += 1
            if unknown <= 4:
                # 结果弹窗刚关/页面切换时可能先出现空白帧，等渲染后再判断
                time.sleep(0.8)
                continue
            self.log("[exchange] 连续多帧未识别当前页面，停止 ESC 并重新定位")
            break

        snapshot = self._snapshot(game)
        if snapshot is not None:
            image, lines = snapshot
            if self._search_page_ready(lines, image.size):
                return
            nav = self._market_nav(lines, image.size)
            if nav is not None:
                self.log("[exchange] 点击顶部交易行恢复")
                winutil.click_client(game.hwnd, nav.cx, nav.cy)
                time.sleep(1.2)
                snapshot = self._snapshot(game)
                if snapshot is not None and self._search_page_ready(
                    snapshot[1], snapshot[0].size
                ):
                    return
            text = self._text(lines)
            if any(
                word in text for word in ("在售最低价", "挂单", "平均单价")
            ):
                # 详情页 ESC 一层就是搜索结果页，逐次确认，避免误退到大厅
                for _ in range(4):
                    winutil.press_key("escape")
                    time.sleep(0.9)
                    snapshot = self._snapshot(game)
                    if snapshot is None:
                        continue
                    image, lines = snapshot
                    if self._search_page_ready(lines, image.size):
                        return
                    text = self._text(lines)
                    if not any(
                        word in text
                        for word in ("在售最低价", "挂单", "平均单价", "清单")
                    ) and not self._has_any(text, DIALOG_MODAL_WORDS):
                        break
        if self.recover_page is not None:
            self.log("[exchange] 仍未回到交易行，调用页面导航")
            if self._recover_entry(game):
                return
        snapshot = self._snapshot(game)
        if snapshot is not None:
            self._dump_page_lost(
                "back_to_search_fail", snapshot[0], snapshot[1]
            )
        self.log("[exchange] 警告：未能回到交易行搜索页")

    def _return_to_teqin(self, game) -> None:
        for _ in range(4):
            snapshot = self._snapshot(game)
            if snapshot is None:
                time.sleep(0.8)
                continue
            image, lines = snapshot
            if self._is_teqin_page(lines, image.size):
                return
            nav = find_line(lines, "特勤处", y_max=image.size[1] * 0.12)
            if nav is not None:
                self.log("[exchange] 返回特勤处")
                winutil.click_client(game.hwnd, nav.cx, nav.cy)
                time.sleep(1.2)
                continue
            text = self._text(lines)
            if any(
                word in text
                for word in (
                    "前往游玩",
                    "开始游戏",
                    "返回大厅",
                    "烽火地带",
                    "全面战场",
                )
            ):
                self.log("[exchange] 已退回游戏主页，停止 ESC，准备导航")
                break
            if self._has_any(text, DIALOG_MODAL_WORDS) or any(
                word in text for word in ("在售最低价", "挂单", "平均单价")
            ):
                winutil.press_key("escape")
                time.sleep(0.9)
                continue
            self.log("[exchange] 未识别当前页面，停止 ESC 并重新定位")
            break

        deadline = time.time() + 15
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                if self._is_teqin_page(lines, image.size):
                    return
            time.sleep(0.8)

        if self.recover_page is not None:
            self.log("[exchange] 没有回到特勤处，调用页面导航")
            try:
                if self.recover_page(game):
                    deadline = time.time() + 8
                    while time.time() < deadline:
                        snapshot = self._snapshot(game)
                        if snapshot is not None:
                            image, lines = snapshot
                            if self._is_teqin_page(lines, image.size):
                                return
                        time.sleep(0.8)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[exchange] 返回特勤处导航失败: {exc}")

        snapshot = self._snapshot(game)
        if snapshot is not None:
            self._dump_page_lost(
                "return_teqin_fail", snapshot[0], snapshot[1]
            )
        self.log("[exchange] 警告：没有回到特勤处页面")
