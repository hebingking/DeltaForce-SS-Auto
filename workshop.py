from __future__ import annotations

import re
import time
from datetime import datetime

import cancel
import winutil
from cancel import RunCancelled
from ocr_backend import OcrLine, normalize
from reader import BASE_DIR, Reader, find_line, parse_timer


class WorkshopError(RuntimeError):
    pass


class Workshop:
    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self.craft_config = config.get("craft", {})
        self.items = {
            item["station"]: item for item in self.craft_config.get("items", [])
        }

    def run(self, game, wait_seconds: float = 0) -> list[dict]:
        cancel.check()
        if not self.craft_config.get("enabled", True):
            self.log("[craft] craft.enabled=false，跳过领取与制作")
            return []

        snapshot = self._snapshot(game)
        if snapshot is None:
            raise WorkshopError("特勤处页面 OCR 失败，无法开始领取/制作")
        image, lines = snapshot
        size = image.size
        labels = self._labels(lines, size)
        if len(labels) < len(self.config["stations"]):
            raise WorkshopError("特勤处工位标签不完整，无法开始领取/制作")

        timers = self.reader._assign_timers(
            labels, self._timers(lines), size[1]
        )
        producing = set(timers.keys())
        self.log(f"[craft] 生产中的工位: {sorted(producing) or '无'}")

        results: list[dict] = []
        opened = False
        for station in self.config["stations"]:
            cancel.check()
            item = self.items.get(station, {})

            if station in producing:
                self.log(f"[craft] {station} 仍在生产，跳过")
                results.append(
                    {"station": station, "claimed": False, "crafted": False,
                     "skipped": "producing"}
                )
                continue

            opened = True
            results.append(self._run_station(game, station, item))

        if opened:
            self._back_to_teqin(game)
        extra = self._wait_and_run(
            game,
            results,
            wait_seconds,
            producing,
            # 未打开过工位时页面没有变化，可直接用开工快照预判等待
            initial_timers=None if opened else timers,
        )
        results.extend(extra)
        if opened or extra:
            self._back_to_teqin(game)
        self.log(f"[craft] 本轮结果: {results}")
        return results

    def _wait_and_run(
        self, game, results, wait_seconds: float, producing_at_start: set,
        initial_timers: dict | None = None,
    ) -> list[dict]:
        """对即将完成的工位做会话内等待，到点后立即处理。"""
        budget = max(0.0, float(wait_seconds or 0))
        if budget <= 3:
            return []
        if initial_timers is not None and all(
            data["seconds"] > budget for data in initial_timers.values()
        ):
            # 全部工位都超出等待预算，不必再截屏
            return []
        processed = {
            item["station"]
            for item in results
            if item.get("skipped") != "producing"
        }
        extra: list[dict] = []
        waited = 0.0
        while budget > 3:
            cancel.check()
            snapshot = self._snapshot(game)
            if snapshot is None:
                break
            image, lines = snapshot
            size = image.size
            labels = self._labels(lines, size)
            if len(labels) < len(self.config["stations"]):
                break
            timers = self.reader._assign_timers(
                labels, self._timers(lines), size[1]
            )
            # 初始快照里还在生产、现在已没有倒计时的工位：本次会话内已完成
            completed = [
                station
                for station in producing_at_start
                if station not in timers and station not in processed
            ]
            if completed:
                for station in completed:
                    self.log(
                        f"[craft] {station} 已在本次流程内完成，"
                        f"立即领取/制作"
                    )
                    processed.add(station)
                    results[:] = [
                        item
                        for item in results
                        if not (
                            item.get("station") == station
                            and item.get("skipped") == "producing"
                        )
                    ]
                    extra.append(
                        self._run_station(
                            game, station, self.items.get(station, {})
                        )
                    )
                continue
            candidates = [
                (data["seconds"], station)
                for station, data in timers.items()
                if station not in processed
                and 0 < data["seconds"] <= budget - 3
            ]
            if not candidates:
                break
            seconds, station = min(candidates)
            self.log(
                f"[craft] 等待 {station} 剩余 {seconds}s 完成后继续"
                f"（会话内等待）"
            )
            time.sleep(seconds + 3)
            budget -= seconds + 3
            waited += seconds + 3
            processed.add(station)
            results[:] = [
                item
                for item in results
                if not (
                    item.get("station") == station
                    and item.get("skipped") == "producing"
                )
            ]
            extra.append(
                self._run_station(game, station, self.items.get(station, {}))
            )
        if waited:
            self.log(f"[craft] 会话内等待共 {int(waited)}s")
        return extra

    def _run_station(self, game, station: str, item: dict) -> dict:
        name = (item.get("name") or "").strip()
        claimed = False
        for attempt in range(3):
            cancel.check()
            try:
                state = self._open_station(game, station)
                if state == "reward":
                    self._dismiss_reward(game)
                    claimed = True
                    self.log(f"[craft] {station} 已领取奖励")
                    if not name:
                        return {
                            "station": station, "claimed": True,
                            "crafted": False, "skipped": "no_item",
                        }
                    state = self._open_station(game, station)

                if not name:
                    self.log(f"[craft] {station} 未配置目标物品，只领取不制作")
                    self._back_to_teqin(game)
                    return {
                        "station": station, "claimed": claimed,
                        "crafted": False, "skipped": "no_item",
                    }

                self._craft_on_page(game, station, item)
                return {"station": station, "claimed": claimed, "crafted": True}
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[craft] {station} 第{attempt + 1}次失败: {exc}")
                try:
                    image = winutil.capture_client(game.hwnd)
                    self._save_craft_failure(image, station)
                except Exception as save_exc:
                    self.log(f"[craft] 保存失败现场失败: {save_exc}")
                if attempt < 2:
                    self.log(f"[craft] {station} 重试（{attempt + 1}/2）")
                    self._back_to_teqin(game)
                    time.sleep(1.0)
                    continue
                self._back_to_teqin(game)
                return {
                    "station": station, "claimed": claimed,
                    "crafted": False, "error": str(exc),
                }
        return {"station": station, "claimed": claimed,
                "crafted": False, "error": "未知错误"}

    # ---------- 页面辅助 ----------
    def _snapshot(self, game):
        cancel.check()
        try:
            return self.reader.ocr(game)
        except Exception as exc:
            self.log(f"[craft] OCR 失败: {exc}")
            return None

    def _snapshot_lines(self, game) -> list[OcrLine]:
        snapshot = self._snapshot(game)
        return [] if snapshot is None else snapshot[1]

    @staticmethod
    def _text(lines: list[OcrLine]) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _labels(self, lines: list[OcrLine], size) -> dict[str, OcrLine]:
        height = size[1]
        labels: dict[str, OcrLine] = {}
        for name in self.config["stations"]:
            line = find_line(lines, name, y_min=height * 0.08)
            if line is not None:
                labels[name] = line
        return labels

    @staticmethod
    def _timers(lines: list[OcrLine]) -> list[tuple[OcrLine, int]]:
        timers = []
        for line in lines:
            seconds = parse_timer(line.text)
            if seconds is not None:
                timers.append((line, seconds))
        return timers

    @staticmethod
    def _is_craft_page(lines: list[OcrLine]) -> bool:
        text = Workshop._text(lines)
        return any(
            keyword in text
            for keyword in ("一键补齐", "放入生产图纸", "参考价格", "仓库数量")
        )

    def _wait_for_teqin(self, game, timeout: float = 8.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                if len(self._labels(lines, image.size)) >= 3:
                    return True
            time.sleep(1.0)
        return False

    @staticmethod
    def _is_menu_or_lobby(text: str) -> bool:
        return any(
            word in text
            for word in (
                "客服",
                "退出游戏",
                "进入特勤处",
                "烽火地带",
                "全面战场",
                "黑潮爆破",
                "黑鹰坠落",
            )
        )

    def _enter_teqin_from_menu(self, game, lines) -> bool:
        enter = find_line(lines, "进入特勤处")
        if enter is None:
            return False
        self.log(
            f"[craft] 点击「进入特勤处」返回 @({enter.cx:.0f},{enter.cy:.0f})"
        )
        winutil.click_client(game.hwnd, enter.cx, enter.cy)
        return self._wait_for_teqin(game, 7)

    def _back_to_teqin(self, game) -> None:
        snapshot = self._snapshot(game)
        if snapshot is not None:
            image, lines = snapshot
            text = self._text(lines)
            if (
                len(self._labels(lines, image.size)) >= 3
                and "清单" not in text
            ):
                return
            if self._is_menu_or_lobby(text):
                self.log("[craft] 已在大厅/ESC菜单，停止 ESC")
                if self._enter_teqin_from_menu(game, lines):
                    return
                self.log("[craft] 警告：大厅/ESC 菜单未能自动进入特勤处")
                return
        winutil.press_key("escape")
        if self._wait_for_teqin(game, 7):
            return
        snapshot = self._snapshot(game)
        if snapshot is not None:
            image, lines = snapshot
            text = self._text(lines)
            if self._is_menu_or_lobby(text):
                self.log("[craft] 出现大厅/ESC菜单，停止 ESC，尝试进入特勤处")
                if self._enter_teqin_from_menu(game, lines):
                    return
                self.log("[craft] 警告：ESC 后停在大厅/菜单")
                return
            if self._is_craft_page(lines) or "清单" in text:
                self.log("[craft] 仍在制作面板，再按一次 ESC")
                winutil.press_key("escape")
                if self._wait_for_teqin(game, 7):
                    return
        self.log("[craft] 警告：ESC 后没有回到特勤处页面")

    def _open_station(self, game, station: str) -> str:
        snapshot = self._snapshot(game)
        if snapshot is None:
            raise WorkshopError("特勤处页面 OCR 失败")
        image, lines = snapshot
        size = image.size
        label = self._labels(lines, size).get(station)
        if label is None:
            raise WorkshopError(f"页面上找不到工位「{station}」")

        points = [
            (label.cx, label.cy + size[1] * 0.125),
            (label.cx, label.cy + size[1] * 0.165),
            (label.cx, label.cy + size[1] * 0.09),
        ]
        for px, py in points:
            self.log(f"[craft] 打开 {station} @({px:.0f},{py:.0f})")
            winutil.click_client(game.hwnd, px, py)
            deadline = time.time() + 8
            while time.time() < deadline:
                lines = self._snapshot_lines(game)
                text = self._text(lines)
                if "获得奖励" in text:
                    return "reward"
                if self._is_craft_page(lines):
                    return "craft"
                time.sleep(1.0)
        raise WorkshopError(f"{station} 点击后未进入奖励页或制作页")

    def _dismiss_reward(self, game) -> None:
        winutil.press_key("space")
        if self._wait_for_teqin(game, 8):
            return
        winutil.press_key("space")
        if self._wait_for_teqin(game, 8):
            return
        raise WorkshopError("奖励页未能关闭（空格无效）")

    def _bottom_button(
        self, lines: list[OcrLine], size, label: str
    ) -> OcrLine | None:
        width, height = size
        return find_line(
            lines,
            label,
            min_score=0.85,
            y_min=height * 0.72,
            x_min=width * 0.55,
        )

    def _find_item(self, lines: list[OcrLine], size, name: str) -> OcrLine | None:
        width, height = size
        hit = find_line(
            lines,
            name,
            min_score=0.8,
            x_max=width * 0.42,
            y_min=height * 0.08,
            y_max=height * 0.92,
        )
        if hit is not None:
            return hit
        return find_line(
            lines,
            name,
            min_score=0.8,
            y_min=height * 0.12,
            y_max=height * 0.92,
        )

    @staticmethod
    def _modal_price(lines: list[OcrLine], size) -> tuple[OcrLine, int] | None:
        width, height = size
        if not any("清单" in normalize(line.text) for line in lines):
            return None
        pattern = re.compile(r"\d{1,3}(?:,\d{3})+|\d{3,}")
        best: tuple[OcrLine, int] | None = None
        for line in lines:
            if line.cy < height * 0.5 or line.cy > height * 0.9:
                continue
            if line.cx < width * 0.3 or line.cx > width * 0.7:
                continue
            match = pattern.search(normalize(line.text))
            if not match:
                continue
            try:
                value = int(match.group(0).replace(",", ""))
            except ValueError:
                continue
            if value < 100:
                continue
            if best is None or value > best[1]:
                best = (line, value)
        return best

    @staticmethod
    def _find_green_button(image) -> tuple[int, int] | None:
        width, height = image.size
        pixels = image.load()
        y_start, y_end = int(height * 0.5), int(height * 0.9)
        x_start, x_end = int(width * 0.25), int(width * 0.75)
        step_y = max(1, height // 600)
        step_x = max(1, width // 640)

        def is_green(pixel) -> bool:
            r, g, b = pixel[0], pixel[1], pixel[2]
            return g > 110 and g > r + 35 and g > b + 5

        best_y = None
        best_count = 0
        for y in range(y_start, y_end, step_y):
            count = 0
            for x in range(x_start, x_end, step_x):
                if is_green(pixels[x, y]):
                    count += 1
            if count > best_count:
                best_count, best_y = count, y
        if best_y is None or best_count < 5:
            return None

        xs = [
            x
            for x in range(x_start, x_end, max(1, step_x // 2))
            if is_green(pixels[x, best_y])
        ]
        if not xs:
            return None
        x0, x1 = min(xs), max(xs)
        if x1 - x0 < width * 0.06:
            return None
        cx = (x0 + x1) // 2
        ys = [
            y
            for y in range(y_start, y_end, max(1, step_y // 2))
            if is_green(pixels[cx, y])
        ]
        if not ys:
            return None
        y0, y1 = min(ys), max(ys)
        if y1 - y0 < height * 0.015:
            return None
        return cx, (y0 + y1) // 2

    def _click_button(self, game, label: str, line: OcrLine) -> None:
        self.log(f"[craft] 点击「{label}」@({line.cx:.0f},{line.cy:.0f})")
        winutil.click_client(game.hwnd, line.cx, line.cy)

    def _save_craft_failure(self, image, station: str) -> None:
        if image is None:
            return
        try:
            out_dir = BASE_DIR / "logs" / "debug"
            out_dir.mkdir(parents=True, exist_ok=True)
            path = (
                out_dir
                / f"craft_fail_{station}_{datetime.now():%Y%m%d_%H%M%S}.png"
            )
            image.save(path)
            self.log(f"[craft] 已保存失败现场: {path}")
        except Exception:
            pass

    def _find_item_scrolling(self, game, size, name: str) -> OcrLine | None:
        width, height = size
        sx, sy = width * 0.2, height * 0.5
        for _ in range(6):
            winutil.scroll_client(game.hwnd, sx, sy, 5)
        time.sleep(1.0)
        lines = self._snapshot_lines(game)
        hit = self._find_item(lines, size, name)
        if hit is not None:
            return hit
        for _ in range(6):
            winutil.scroll_client(game.hwnd, sx, sy, -3)
            time.sleep(0.8)
            lines = self._snapshot_lines(game)
            hit = self._find_item(lines, size, name)
            if hit is not None:
                return hit
        return None

    def _craft_on_page(self, game, station: str, item: dict) -> None:
        name = (item.get("name") or "").strip()
        snapshot = self._snapshot(game)
        if snapshot is None:
            raise WorkshopError("制作页 OCR 失败")
        image, lines = snapshot
        size = image.size

        hit = self._find_item(lines, size, name)
        if hit is None:
            self.log(f"[craft] 列表首屏未找到「{name}」，开始滚动查找")
            hit = self._find_item_scrolling(game, size, name)
        if hit is not None:
            self.log(f"[craft] 选择物品「{name}」@({hit.cx:.0f},{hit.cy:.0f})")
            click_x, click_y = hit.cx, hit.cy
        else:
            fallback = item.get("fallback_xy")
            if not fallback:
                raise WorkshopError(
                    f"制作列表未找到「{name}」，可在 config 里配置 fallback_xy"
                )
            self.log(
                f"[craft] 使用坐标兜底选择「{name}」@({fallback[0]},{fallback[1]})"
            )
            click_x, click_y = fallback[0], fallback[1]
        winutil.click_client(game.hwnd, click_x, click_y)

        # 选择后等待制作面板出现；面板没出来时重新选一次，避免一次点击
        # 落在过渡布局/滚动动画上就直接判失败。
        panel_ready = False
        last_image = None
        for attempt in range(2):
            if attempt:
                self.log(f"[craft] 未出现制作面板，重新选择「{name}」")
                snapshot = self._snapshot(game)
                if snapshot is not None:
                    image, lines = snapshot
                    size = image.size
                    again = self._find_item(lines, size, name)
                    if again is not None:
                        click_x, click_y = again.cx, again.cy
                    winutil.click_client(game.hwnd, click_x, click_y)
            deadline = time.time() + 8
            while time.time() < deadline:
                snapshot = self._snapshot(game)
                if snapshot is not None:
                    image, lines = snapshot
                    size = image.size
                    last_image = image
                    if (
                        self._bottom_button(lines, size, "生产") is not None
                        or self._bottom_button(lines, size, "一键补齐")
                        is not None
                    ):
                        panel_ready = True
                        break
                time.sleep(0.8)
            if panel_ready:
                break
        if not panel_ready:
            self._save_craft_failure(last_image, station)
            raise WorkshopError("未找到「一键补齐」或「生产」按钮")

        produce = self._bottom_button(lines, size, "生产")
        if produce is not None:
            self._click_button(game, "生产", produce)
            time.sleep(0.5)
            self._back_to_teqin(game)
            return

        fill = self._bottom_button(lines, size, "一键补齐")
        if fill is None:
            raise WorkshopError("未找到「一键补齐」或「生产」按钮")
        self._click_button(game, "一键补齐", fill)
        time.sleep(0.5)

        price_line: OcrLine | None = None
        total: int | None = None
        last_image = None
        deadline = time.time() + 18
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                size = image.size
                last_image = image
                found = self._modal_price(lines, size)
                if found is not None:
                    price_line, total = found
                    break
                if self._bottom_button(lines, size, "生产") is not None:
                    break
            time.sleep(1.2)

        max_total = self.craft_config.get("max_purchase_total")
        if price_line is None:
            produce = self._bottom_button(lines, size, "生产")
            if produce is not None:
                self._click_button(game, "生产", produce)
                time.sleep(0.5)
                self._back_to_teqin(game)
                return
            button = (
                self._find_green_button(last_image)
                if last_image is not None
                else None
            )
            if button is not None and max_total is None:
                self.log(
                    f"[craft] 价格未识别，按绿色按钮定位购买"
                    f" @({button[0]},{button[1]})"
                )
                winutil.click_client(game.hwnd, button[0], button[1])
                time.sleep(0.5)
            else:
                self._save_craft_failure(last_image, station)
                raise WorkshopError("一键补齐清单未出现购买按钮")
        else:
            if max_total is not None and total is not None and total > max_total:
                self.log(f"[craft] 清单总价 {total} 超过上限 {max_total}，放弃购买")
                winutil.press_key("escape")
                time.sleep(1.5)
                self._back_to_teqin(game)
                raise WorkshopError(f"购买总价 {total} 超过上限 {max_total}")

            self.log(f"[craft] 一键补齐 总价 {total}，点击购买")
            winutil.click_client(game.hwnd, price_line.cx, price_line.cy)
            time.sleep(0.5)

        produced = False
        deadline = time.time() + 20
        while time.time() < deadline:
            snapshot = self._snapshot(game)
            if snapshot is not None:
                image, lines = snapshot
                size = image.size
                produce = self._bottom_button(lines, size, "生产")
                if produce is not None:
                    self._click_button(game, "生产", produce)
                    produced = True
                    break
            time.sleep(1.5)
        if not produced:
            raise WorkshopError("购买完成后未出现「生产」按钮")
        time.sleep(0.5)
        self._back_to_teqin(game)
