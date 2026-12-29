"""整备「拖甲进背包」落点实测脚本（会真实控制鼠标在游戏里拖动）。

用法（先登录进游戏，停在任意页面即可，脚本会自己点顶部「仓库」并展开背包）：
  python test_armor_drag.py --dry            # 只识别并打印落点计划，不拖拽
  python test_armor_drag.py --pieces 1       # 拖 1 件并核对结果
  python test_armor_drag.py --pieces 3       # 连续拖 3 件（验证第 2、3 件的落点计算）

每件都会打印：
  甲在仓库的位置 / 模板 / 占格方向、背包当前计数与占用图、
  算出来的候选落点（块中心、首格中心）、实际拖拽后背包计数与占用图变化。
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

import winutil
from arrange import ArrangeRunner, find_warehouse_grid
from ocr_backend import normalize
from reader import Reader

BASE = Path(__file__).resolve().parent


def load_config() -> dict:
    for name in ("dist_new/config.json", "config.json", "config.example.json"):
        path = BASE / name
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
    raise SystemExit("找不到 config.json")


class ArmorDragTester:
    def __init__(self, config: dict, log=print):
        self.config = config
        self.log = log
        self.reader = Reader(config, log)
        self.runner = ArrangeRunner(config, log, self.reader)
        winutil._set_dpi_awareness()
        self.game = winutil.find_window(
            config.get("game_process_hint", ""), config.get("game_title_hint", "")
        )
        if self.game is None:
            raise SystemExit("未找到游戏窗口（游戏没在运行？）")
        self.pitch = 0.0

    # ---------- 基础 ----------
    def park_and_ocr(self):
        """鼠标先停到滚动条处（避免物品浮窗干扰 OCR）再截图 OCR"""
        image, lines = self.runner._ocr(self.game)
        try:
            self.runner._park_mouse(self.game, image)
            time.sleep(0.5)
        except Exception:
            pass
        return self.runner._ocr(self.game)

    def bag_map(self, image, cgrid) -> list[str]:
        """背包占用图：'#'=有东西，'.'=空"""
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        n_cols = len(cgrid["x_lines"]) - 1
        n_rows = len(cgrid["y_lines"]) - 1
        rows = []
        for r in range(n_rows):
            line = ""
            for c in range(n_cols):
                empty = ArrangeRunner._is_empty_block(gray, cgrid, c, r, 1, 1)
                line += "." if empty else "#"
            rows.append(line)
        return rows

    def print_map(self, title: str, rows: list[str]) -> None:
        self.log(f"  {title}:")
        for i, line in enumerate(rows):
            self.log(f"    r{i}: {line}")

    # ---------- 准备：进仓库 + 展开背包 ----------
    def prepare(self):
        try:
            winutil.activate(self.game.hwnd, timeout=3.0)
        except Exception:
            pass
        time.sleep(0.6)
        r = winutil.client_rect(self.game.hwnd)
        W, H = r[2] - r[0], r[3] - r[1]
        self.log(f"游戏窗口客户区: {W}x{H}")
        self.runner._panel_pos = 0
        self.log("进入仓库页…")
        self.runner.ensure_warehouse(self.game)
        image, lines = self.runner._ocr(self.game)
        grid = find_warehouse_grid(image)
        if grid is None:
            raise SystemExit("仓库网格定位失败（没在仓库页？）")
        self.pitch = grid["pitch"]
        self.log(f"仓库网格间距 pitch={self.pitch:.1f}")
        self.log("展开背包 5×9 网格…")
        opened = self.runner.ensure_bag_visible(self.game, self.pitch)
        if opened is None:
            raise SystemExit("背包网格没有完整露出")
        image, lines, cgrid = opened
        counter = self.runner._counter(lines, "背包")
        self.log(f"背包计数: {counter}")
        self.print_map("背包当前占用", self.bag_map(image, cgrid))

    # ---------- 识别 ----------
    def find_armor(self, image, grid):
        armor = next(
            (it for it in self.runner._items() if it.get("action") == "armor"), None
        )
        if armor is None:
            return None, None
        for t in self.runner._armor_types(armor):
            ti = {
                "key": armor.get("key") or "armor",
                "name": t.get("name") or t.get("key"),
                "patterns": list(t.get("patterns") or []),
                "action": "armor_type",
            }
            hit = self.runner._scan(image, grid, ti)
            if hit is not None:
                return ti, hit
        return None, None

    def plan_spots(self, image, cgrid, hit):
        """和 drag_armor 一样的落点计算：优先横向(宽×高)空块 → 再回退原方向"""
        p = self.pitch
        cols = max(1, int(round(hit["w"] / p)))
        rows = max(1, int(round(hit["h"] / p)))
        wide = (max(cols, rows), min(cols, rows))
        tall = (min(cols, rows), max(cols, rows))
        shapes = [wide] if wide == tall else [wide, tall]
        spots = []
        for fcols, frows in shapes:
            for cx, cy, col, row in self.runner._armor_drop_spots(
                image, cgrid, fcols, frows
            ):
                spots.append((fcols, frows, cx, cy, col, row))
        return cols, rows, spots

    # ---------- 主流程 ----------
    def run(self, pieces: int = 1, dry: bool = False) -> None:
        self.prepare()
        for i in range(1, pieces + 1):
            self.log(f"===== 第 {i} 件 =====")
            image, lines = self.park_and_ocr()
            grid = find_warehouse_grid(image)
            if grid is None:
                self.log("仓库网格定位失败，停止")
                return
            cgrid = self.runner._bag_fully_visible(image, lines, self.pitch)
            if cgrid is None:
                opened = self.runner.ensure_bag_visible(self.game, self.pitch)
                if opened is None:
                    self.log("背包未露出，停止")
                    return
                image, lines, cgrid = opened
            before = self.runner._counter(lines, "背包")
            ti, hit = self.find_armor(image, grid)
            if hit is None:
                self.log("当前仓库画面里没识别到甲（可能需要滚动仓库），停止")
                return
            cols, rows, spots = self.plan_spots(image, cgrid, hit)
            self.log(
                f"甲: 「{ti['name']}」模板 {hit.get('tpl')} @({hit['cx']:.0f},{hit['cy']:.0f})"
                f" score={hit['score']:.2f} → 占格 {cols}×{rows}"
            )
            if not spots:
                self.log("背包里没有空位（放不下），停止")
                return
            # 去重后按顺序打印前 6 个候选
            uniq = []
            for s in spots:
                if all(
                    (s[0], s[1], s[3], s[4]) != (u[0], u[1], u[3], u[4])
                    for u in uniq
                ):
                    uniq.append(s)
            self.log(
                "候选落点(前6): "
                + "，".join(
                    f"{s[0]}×{s[1]} 背包[{s[5]},{s[4]}] @({s[2]:.0f},{s[3]:.0f})"
                    for s in uniq[:6]
                )
            )
            if dry:
                self.log("--dry：只打印计划，不拖拽")
                return
            # 按 drag_armor 的规则：每个占格方向最多试 2 个落点
            tried: dict = {}
            ok = False
            for fcols, frows, cx, cy, col, row in spots:
                if tried.get((fcols, frows), 0) >= 2:
                    continue
                tried[(fcols, frows)] = tried.get((fcols, frows), 0) + 1
                self.log(
                    f"拖拽 @({hit['cx']:.0f},{hit['cy']:.0f}) → 背包[{row},{col}]"
                    f" 按 {fcols}×{frows} 落点({cx:.0f},{cy:.0f})"
                )
                winutil.drag_client(
                    self.game.hwnd, hit["cx"], hit["cy"], cx, cy, duration=0.6, steps=18
                )
                time.sleep(1.2)
                image2, lines2 = self.park_and_ocr()
                now = self.runner._counter(lines2, "背包")
                self.log(f"  背包计数: {before} → {now}")
                cgrid2 = self.runner._bag_fully_visible(image2, lines2, self.pitch)
                if cgrid2 is not None:
                    self.print_map("拖拽后背包占用", self.bag_map(image2, cgrid2))
                if now is not None and before is not None and now[0] > before[0]:
                    ok = True
                    self.log(f"第 {i} 件：成功（背包 {now[0]}/{now[1]}）")
                    break
                self.log("  计数没变，换下一个落点…")
                # 重新识别甲（可能位置/浮窗变化）
                ti2, hit2 = self.find_armor(image2, grid)
                if hit2 is not None:
                    hit = hit2
            if not ok:
                self.log(f"第 {i} 件：所有候选落点都没放进，停止")
                return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pieces", type=int, default=1, help="连续拖几件（默认 1）")
    parser.add_argument("--dry", action="store_true", help="只识别并打印落点计划，不拖拽")
    args = parser.parse_args()
    tester = ArmorDragTester(load_config())
    tester.run(pieces=args.pieces, dry=args.dry)


if __name__ == "__main__":
    main()
