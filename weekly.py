from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path

import cancel
import winutil
from cancel import RunCancelled
from ocr_backend import normalize
from reader import BASE_DIR, Reader, find_line


class WeeklyClaimError(RuntimeError):
    pass


class WeeklyClaimRunner:
    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self.section = config.get("weekly_claim", {}) or {}
        self.history_path = BASE_DIR / "weekly_history.json"

    def enabled(self) -> bool:
        return bool(self.section.get("enabled", True))

    def _weekday(self) -> int:
        try:
            return int(self.section.get("weekday", 6))
        except (TypeError, ValueError):
            return 6

    def _history(self) -> dict:
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _record(self, account_key: str) -> None:
        data = self._history()
        data[account_key] = datetime.now().strftime("%Y-%m-%d")
        try:
            self.history_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self.log(f"[weekly] 保存领券记录失败: {exc}")

    def is_due(self, account: dict | None) -> bool:
        if not self.enabled():
            return False
        if datetime.now().weekday() != self._weekday():
            return False
        key = account["key"] if account else ""
        return self._history().get(key) != datetime.now().strftime("%Y-%m-%d")

    def _ocr(self, game):
        cancel.check()
        try:
            return self.reader.ocr(game, fast=False)
        except Exception as exc:
            self.log(f"[weekly] OCR 失败: {exc}")
            return None, []

    def _text(self, lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _wait_for(self, game, keywords, timeout: float = 12.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            image, lines = self._ocr(game)
            if lines:
                text = self._text(lines)
                if any(keyword in text for keyword in keywords):
                    return image, lines
            time.sleep(1.2)
        return None, []

    def _click_text(
        self, game, lines, keyword, min_score, desc, next_keywords, timeout
    ):
        line = find_line(lines, keyword, min_score=min_score)
        if line is None:
            raise WeeklyClaimError(f"未找到{desc}")
        self.log(
            f"[weekly] 点击{desc}「{normalize(line.text)}」"
            f"@({line.cx:.0f},{line.cy:.0f})"
        )
        winutil.click_client(game.hwnd, line.cx, line.cy)
        time.sleep(1.2)
        image, next_lines = self._wait_for(game, next_keywords, timeout)
        if not next_lines:
            raise WeeklyClaimError(f"{desc}后未进入下一页")
        return image, next_lines

    @staticmethod
    def _title_bright(image, line) -> float:
        box = (
            max(0, int(line.left) - 10),
            max(0, int(line.top) - 8),
            min(image.size[0], int(line.right) + 10),
            min(image.size[1], int(line.bottom) + 8),
        )
        gray = image.convert("L").crop(box)
        histogram = gray.histogram()
        total = sum(histogram) or 1
        return sum(histogram[150:]) / total

    @staticmethod
    def _checkmark_ratio(image, title, counter=None) -> float:
        cx = int(counter.cx) if counter is not None else int(title.cx + 170)
        top = int(title.top + (title.height or 20) * 2.5)
        bottom = top + int((title.height or 20) * 4.5)
        box = (
            max(0, cx - 45),
            max(0, top),
            min(image.size[0], cx + 45),
            min(image.size[1], bottom),
        )
        rgb = image.convert("RGB").crop(box)
        pixels = list(rgb.getdata())
        total = max(1, len(pixels))
        white = sum(
            1 for r, g, b in pixels if r > 225 and g > 225 and b > 225
        )
        return white / total

    @staticmethod
    def _card_titles(lines):
        cards = []
        seen: list[float] = []
        for line in lines:
            text = normalize(line.text)
            if text not in ("标准制式装备券", "精锐制式装备券"):
                continue
            if any(abs(line.cx - cx) < 40 for cx in seen):
                continue
            cards.append(line)
            seen.append(line.cx)
        cards.sort(key=lambda line: line.cx)
        return cards[:3]

    @staticmethod
    def _counter_lines(lines):
        counters = [
            line
            for line in lines
            if "累计登录" in normalize(line.text)
            and re.search(r"\d+\s*/\s*\d+", normalize(line.text))
        ]
        counters.sort(key=lambda line: line.cx)
        return counters

    @staticmethod
    def _counter_for_card(title, counters, used):
        best_index = None
        best_dx = None
        for index, counter in enumerate(counters):
            if index in used:
                continue
            dx = abs(counter.cx - title.cx)
            if best_dx is None or dx < best_dx:
                best_index, best_dx = index, dx
        if best_index is None:
            return None, None
        limit = max(200.0, (title.width or 0) * 1.5)
        if best_dx is not None and best_dx > limit:
            return None, None
        return best_index, counters[best_index]

    @staticmethod
    def _card_click_points(title, counter):
        points = [(title.cx, title.cy)]
        if counter is not None:
            ratio = 0.35
            points.append(
                (
                    counter.cx,
                    title.cy + (counter.cy - title.cy) * ratio,
                )
            )
        points.append((title.cx, title.cy + title.height * 3))
        result = []
        for x, y in points:
            if not any(
                abs(x - px) <= 2 and abs(y - py) <= 2 for px, py in result
            ):
                result.append((x, y))
        return result

    def _dump(self, game, label: str, lines=None) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "weekly"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            image = winutil.capture_client(game.hwnd)
            png_path = out_dir / f"weekly_{label}_{stamp}.png"
            image.save(png_path)
            if lines is None:
                _image, lines = self._ocr(game)
            if lines:
                (out_dir / f"weekly_{label}_{stamp}.txt").write_text(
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
            self.log(f"[weekly] 现场已保存: {png_path}")
        except Exception as exc:
            self.log(f"[weekly] 保存现场失败: {exc}")

    def _back_to_lobby(self, game, attempts: int = 4) -> bool:
        for _ in range(attempts):
            cancel.check()
            image, lines = self._ocr(game)
            if image is not None and lines:
                height = image.size[1]
                if (
                    find_line(lines, "开始游戏", y_max=height * 0.2)
                    is not None
                    and find_line(lines, "特勤处", y_max=height * 0.2)
                    is not None
                    and "周末爽打" not in self._text(lines)
                ):
                    return True
            winutil.press_key("escape")
            time.sleep(1.2)
        return False

    def run(self, game, account: dict | None, manual: bool = False) -> dict:
        cancel.check()
        key = account["key"] if account else ""
        label = account["label"] if account else "默认"
        if not manual:
            if not self.enabled():
                self.log("[weekly] 未启用周日领券，跳过")
                return {"skipped": "disabled"}
            if not self.is_due(account):
                self.log("[weekly] 今日不是配置的领券日或今日已领，跳过")
                return {"skipped": "not_due"}
        self.log(
            f"[weekly] 开始领取洲末军火库装备券（{label}"
            f"{'，手动测试' if manual else ''}）"
        )
        result = {
            "claimed": [],
            "already": [],
            "failed": [],
            "error": "",
            "manual": manual,
        }
        opened = False
        dumped = False
        try:
            winutil.activate(game.hwnd)
            winutil.press_key("f7")
            time.sleep(1.5)
            image, lines = self._wait_for(
                game, ["周末爽打", "限时活动"], 12
            )
            if not lines:
                raise WeeklyClaimError("按 F7 后未进入活动页")
            opened = True
            image, lines = self._click_text(
                game,
                lines,
                "周末爽打",
                0.7,
                "「周末爽打」",
                ["洲末军火库"],
                10,
            )
            image, lines = self._click_text(
                game,
                lines,
                "洲末军火库",
                0.6,
                "「洲末军火库」",
                ["累计登录", "装备券详情"],
                12,
            )
            cards = self._card_titles(lines)
            if not cards:
                raise WeeklyClaimError("详情页未识别到三张装备券")
            counters = self._counter_lines(lines)
            used_counters: set[int] = set()
            for index, title in enumerate(cards):
                cancel.check()
                counter_index, counter = self._counter_for_card(
                    title, counters, used_counters
                )
                if counter_index is not None:
                    used_counters.add(counter_index)
                counter_text = (
                    normalize(counter.text) if counter is not None else ""
                )
                bright = self._title_bright(image, title)
                name = f"第{index + 1}张券"
                if bright < 0.05:
                    self.log(
                        f"[weekly] {name}已领取/不可用"
                        f"（{counter_text}，标题亮度 {bright:.2f}），跳过"
                    )
                    result["already"].append(counter_text or name)
                    continue
                self.log(
                    f"[weekly] 点击{name}"
                    f"（{counter_text}，标题亮度 {bright:.2f}）"
                )
                claimed = False
                for px, py in self._card_click_points(title, counter):
                    winutil.double_click_client(game.hwnd, px, py)
                    time.sleep(1.2)
                    image2 = winutil.capture_client(game.hwnd)
                    bright2 = self._title_bright(image2, title)
                    mark = self._checkmark_ratio(image2, title, counter)
                    if bright2 < 0.06 or mark >= 0.015:
                        claimed = True
                        self.log(
                            f"[weekly] {name}领取成功"
                            f"（亮度 {bright2:.2f}，对勾 {mark:.3f}）"
                        )
                        break
                    self.log(
                        f"[weekly] {name}点击后未确认"
                        f"（亮度 {bright2:.2f}，对勾 {mark:.3f}）"
                    )
                if claimed:
                    result["claimed"].append(counter_text or name)
                else:
                    result["failed"].append(counter_text or name)
                    self._dump(game, label)
                    dumped = True
            if not dumped and len(result["claimed"]) < len(cards):
                self.log(
                    "[weekly] 本轮未全部领取，保存当前页面现场"
                )
                self._dump(game, label)
                dumped = True
            if not manual and not result["failed"] and not result["error"]:
                self._record(key)
        except RunCancelled:
            raise
        except Exception as exc:
            result["error"] = str(exc)
            self.log(f"[weekly] 领券失败: {exc}")
            self._dump(game, label)
            dumped = True
        finally:
            if opened:
                if not self._back_to_lobby(game):
                    self.log("[weekly] 警告：未能返回大厅")
        self.log(f"[weekly] 本轮结果: {result}")
        return result
