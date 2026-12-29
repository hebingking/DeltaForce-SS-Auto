"""arrange.py —— 整备（测试）：装备胸挂/背包 → 双击放子弹/红点 → 拖拽放甲

定位原则（不写死坐标）：
  * 页面状态：OCR 关键词；点击目标用 OCR 文本行坐标
  * 仓库网格 / 容器网格：对画面做高通剖面 + 自相关求格子间距(pitch)，
    再用梳状拟合求相位得到每条网格线；分辨率/UI 缩放变化会自动重算
  * 物品：模板匹配 assets/templates/arrange/*.png，按实测格子间距自动缩放；
    掩码忽略右下角数量/耐久数字
  * 护甲装备槽：轮廓检测装备栏方形槽位，第 2 个方块即护甲槽
  * 拖拽落点：容器网格内扫描 3×4 空格块；容器宽度(4 列=胸挂 / 5 列=背包)判断当前展开面板
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from difflib import SequenceMatcher

import cv2
import numpy as np

import cancel
import winutil
from cancel import RunCancelled
from ocr_backend import OcrLine, normalize
from reader import BASE_DIR, Reader, find_line

TPL_DIR = BASE_DIR / "assets" / "templates" / "arrange"
_BUNDLE = getattr(__import__("sys"), "_MEIPASS", None)
if not TPL_DIR.exists() and _BUNDLE:
    TPL_DIR = __import__("pathlib").Path(_BUNDLE) / "assets" / "templates" / "arrange"
REF_CELL = 64.0  # 1920x1200 基准下格子间距(px)，模板也按该基准裁切
RATIO_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
ARMOR_COLS, ARMOR_ROWS = 4, 3  # 兜底占格（正常按模板尺寸自动算：宽/64 × 高/64）

# 甲的种类（优先级按列表顺序；每种模板横竖各一张，64px/格基准）
# 占格自动从模板尺寸算出：armor_elite_h.png 256×192 → 4×3，armor_elite_v.png 192×256 → 3×4
ARMOR_TYPES = [
    {"key": "armor_elite", "name": "精英防弹背心·阿萨拉", "patterns": ["armor_elite_*.png"]},
]

# 顺序按实测：先双击装备胸挂/背包（必带）-> 拖甲（按种类优先级凑 上身 + 进背包）
# -> 双击子弹/配件进容器（自动进 口袋→胸挂→背包 的第一个空位）
# 胸挂/背包 required=True（GUI 不可取消）；其它 enabled/count 可在 GUI「整备配置」里改
DEFAULT_ITEMS = [
    {"key": "chest_rig", "name": "胸挂", "keywords": ["胸挂"], "patterns": ["chest_rig*.png"], "action": "equip", "verify": "胸挂", "required": True, "enabled": True},
    {"key": "backpack", "name": "背包", "keywords": ["背包"], "patterns": ["backpack*.png"], "action": "equip", "verify": "背包", "required": True, "enabled": True},
    {"key": "armor", "name": "甲", "keywords": ["防弹"], "patterns": [], "action": "armor", "equip_count": 1, "store_count": 3, "enabled": True},
    {"key": "ammo_46", "name": "4.6 子弹", "keywords": ["4.6"], "patterns": ["ammo_46*.png"], "action": "double_click", "count": 10, "count_threshold": 0.90, "enabled": True},
    {"key": "reddot", "name": "全景红点", "keywords": ["全景红点"], "patterns": ["reddot*.png"], "action": "double_click", "count": 6, "enabled": True},
    {"key": "ammo_762x51", "name": "7.62x51 子弹", "keywords": ["7.62x51"], "patterns": ["ammo_762x51*.png"], "action": "double_click", "count": 0, "match_threshold": 0.93, "count_threshold": 0.93, "enabled": False},
    {"key": "ammo_556x45", "name": "5.56x45 子弹", "keywords": ["5.56x45"], "patterns": ["ammo_556x45*.png"], "action": "double_click", "count": 0, "count_threshold": 0.90, "enabled": False},
    {"key": "ammo_762x54", "name": "7.62x54 子弹", "keywords": ["7.62x54"], "patterns": ["ammo_762x54*.png"], "action": "double_click", "count": 0, "match_threshold": 0.93, "count_threshold": 0.93, "enabled": False},
]


class ArrangeError(RuntimeError):
    pass


# ---------------------------------------------------------------- 网格线探测
def _runs(mask) -> list[tuple[int, int]]:
    out, start = [], None
    for i, value in enumerate(mask):
        if value and start is None:
            start = i
        elif not value and start is not None:
            out.append((start, i - 1))
            start = None
    if start is not None:
        out.append((start, len(mask) - 1))
    return out


def _highpass(profile: np.ndarray, kernel: int) -> np.ndarray:
    kernel = max(5, int(kernel) | 1)
    base = cv2.blur(profile.reshape(1, -1).astype(np.float32), (kernel, 1)).ravel()
    return profile.astype(np.float32) - base


def detect_axis(profile: np.ndarray, min_pitch: float, max_pitch: float):
    """一维网格线探测：返回 (pitch, lines相对坐标list, quality)；失败返回 (None, [], 0)"""
    prof = profile.astype(np.float32)
    if prof.size < 60 or float(prof.std()) < 0.3:
        return None, [], 0.0
    hp = _highpass(prof, max(9, min_pitch * 0.45))
    pos = np.clip(hp, 0, None)
    if float(pos.sum()) <= 1e-3:
        return None, [], 0.0
    x = pos - pos.mean()
    best_val, best_lag = -1.0, 0
    for lag in range(max(6, int(min_pitch)), int(max_pitch) + 1):
        if lag >= x.size - 4:
            break
        val = float(np.dot(x[:-lag], x[lag:]) / (x.size - lag))
        if val > best_val:
            best_val, best_lag = val, lag
    if best_lag <= 0 or best_val <= 0:
        return None, [], 0.0
    pitch = float(best_lag)
    vals = []
    for lag in (best_lag - 1, best_lag, best_lag + 1):
        if 1 <= lag < x.size - 1:
            vals.append(float(np.dot(x[:-lag], x[lag:]) / (x.size - lag)))
        else:
            vals.append(best_val)
    denom = vals[0] - 2 * vals[1] + vals[2]
    if abs(denom) > 1e-9:
        pitch += 0.5 * (vals[0] - vals[2]) / denom
    pitch = float(np.clip(pitch, min_pitch, max_pitch))

    # 梳状拟合相位
    n = prof.size
    best_phase, best_gain = 0, -1.0
    for s in range(int(round(pitch))):
        idx = np.arange(s, n - 1, pitch)
        if idx.size < 4:
            continue
        i0 = idx.astype(int)
        frac = idx - i0
        vals_line = pos[i0] * (1 - frac) + pos[np.minimum(i0 + 1, n - 1)] * frac
        gain = float(vals_line.mean())
        if gain > best_gain:
            best_gain, best_phase = gain, s
    if best_gain <= 0:
        return None, [], 0.0

    # 生成网格线候选：保留响应足够强的线，允许中间缺 1 格（被物品图标盖住）
    rel = np.arange(best_phase, n - 1, pitch)
    resp = []
    for r in rel:
        i0 = int(r)
        frac = r - i0
        resp.append(float(pos[i0] * (1 - frac) + pos[min(i0 + 1, n - 1)] * frac))
    if len(resp) < 3:
        return None, [], 0.0
    mx = max(resp)
    if mx <= 1e-6:
        return None, [], 0.0
    kept = [(k, float(r), v) for k, (r, v) in enumerate(zip(rel, resp)) if v >= 0.20 * mx]
    if len(kept) < 3:
        return None, [], 0.0
    groups, cur = [], [kept[0]]
    for item in kept[1:]:
        if item[0] - cur[-1][0] <= 2:
            cur.append(item)
        else:
            groups.append(cur)
            cur = [item]
    groups.append(cur)
    best_group = max(groups, key=len)
    lines = [r for _k, r, _v in best_group]
    if len(lines) < 3:
        return None, [], 0.0
    quality = best_gain / (float(pos.mean()) + 1e-6)
    return pitch, lines, float(quality)


def find_warehouse_grid(image):
    """定位右侧仓库网格：返回 {x_lines, y_lines, pitch, box, search} 或 None（不写死像素坐标）。

    实机发现：仓库滚到最底部时整片空网格的竖线非常淡，单轴探测可能失败；
    此时只要横/纵任一轴能测出正确间距即可（模板缩放和搜索区只依赖 pitch）。
    """
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    H, W = gray.shape
    bx0, bx1 = int(W * 0.60), int(W * 0.965)
    by0, by1 = int(H * 0.16), int(H * 0.86)
    sub = gray[by0:by1, bx0:bx1]
    px, xl, qx = detect_axis(sub.mean(axis=0), W * 0.022, W * 0.060)
    py, yl, qy = detect_axis(sub.mean(axis=1), H * 0.035, H * 0.095)
    cands = []
    if px is not None and qx >= 1.8:
        cands.append(float(px))
    if py is not None and qy >= 1.8:
        cands.append(float(py))
    if not cands:
        return None
    if len(cands) == 2 and abs(cands[0] - cands[1]) > 0.10 * min(cands):
        return None
    pitch = float(np.mean(cands))
    xl = [round(x + bx0, 1) for x in (xl or [])]
    yl = [round(y + by0, 1) for y in (yl or [])]
    # 搜索区取整块仓库面板：被物品盖住的格子线测不到，不能只按探测到的线枚举
    search = (W * 0.605, H * 0.075, W * 0.975, H * 0.955)
    if xl and yl:
        box = (xl[0], yl[0], xl[-1], yl[-1])
    else:
        box = search
    return {
        "x_lines": xl,
        "y_lines": yl,
        "pitch": pitch,
        "box": box,
        "search": search,
    }


def _runs_gap(values, gap: int = 0):
    """布尔序列连续段；gap>0 时把间距<=gap 的段合并"""
    out, start = [], None
    for i, v in enumerate(values):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append([start, i - 1])
            start = None
    if start is not None:
        out.append([start, len(values) - 1])
    if gap:
        merged = []
        for a, b in out:
            if merged and a - merged[-1][1] <= gap:
                merged[-1][1] = b
            else:
                merged.append([a, b])
        out = merged
    return out


HEADER_RE = re.compile(r"^(\D{2,6}?)[:：;；]?\s*(\d+)\s*/\s*(\d+)$")


def header_kind(text: str):
    """分区标题判定：'胸挂:0/24' / '背包:0/45' -> '胸挂'/'背包'；'DAR突击手胸挂' 等物品名返回 None"""
    t = normalize(text).replace(" ", "")
    m = HEADER_RE.match(t)
    if not m:
        return None
    head = m.group(1)
    if head in ("胸挂", "背包"):
        return head
    if "胸挂" in head and len(head) <= 4:
        return "胸挂"
    if "背包" in head and len(head) <= 4:
        return "背包"
    return None


SECTION_LABELS = ("胸挂", "口袋", "背包", "门禁卡包", "安全箱")


def _section_label(text: str):
    t = normalize(text).replace(" ", "").replace("：", ":").replace("；", ";")
    for lab in SECTION_LABELS:
        if t == lab:
            return lab
        if t.startswith(lab):
            rest = t[len(lab):]
            if re.fullmatch(r"[:;?？]?\d+/\d+[?？]?", rest):
                return lab
    return None


def panel_headers(lines, W: int, H: int) -> dict:
    """左侧装备面板各分区标题行 {名称: OcrLine}（取最靠上的匹配行）"""
    out: dict = {}
    for line in lines or []:
        if not (0.30 * W <= line.cx <= 0.52 * W and 0.05 * H <= line.cy <= 0.95 * H):
            continue
        lab = _section_label(line.text)
        if lab and (lab not in out or line.cy < out[lab].cy):
            out[lab] = line
    return out


def panel_open_kind(lines, W: int, H: int, pitch: float):
    """当前展开的容器栏目：'胸挂' / '背包' / None。

    实机里空格子与面板底色只差 2~3 个灰阶，像素阈值靠不住；改用 OCR 分区标题的
    垂直间距判断：展开的分组下面挂着整片网格，会把下一个分区标题顶下去。
    """
    hs = panel_headers(lines, W, H)
    if not hs:
        return None
    ys = sorted(line.cy for line in hs.values())
    opened = []
    for lab in ("胸挂", "口袋", "背包"):
        line = hs.get(lab)
        if line is None:
            continue
        below = [y for y in ys if y > line.cy + 0.5 * pitch]
        gap = (min(below) - line.cy) if below else 1e9
        if lab == "胸挂" and gap > 4.0 * pitch:
            opened.append((line.cy, "胸挂"))
        elif lab == "背包" and gap > 5.0 * pitch:
            opened.append((line.cy, "背包"))
        elif lab == "口袋" and gap > 3.0 * pitch:
            opened.append((line.cy, "口袋"))
    if not opened:
        return None
    opened.sort()
    return opened[0][1]


def bag_grid_from_header(lines, W: int, H: int, pitch: float):
    """背包展开时由 OCR 标题「背包: x/45」位置推算 5×9 网格。
    基准实测（1920x1200，标题 left=682.2 bottom=226.6，网格 x0=805 y0=237，格子 64）：
    网格左 = 标题左 + 1.92×格子间距，网格顶 = 标题底 + 0.17×格子间距。"""
    hs = panel_headers(lines, W, H)
    line = hs.get("背包")
    if line is None:
        return None
    gx0 = line.left + 1.92 * pitch
    gy0 = line.bottom + 0.17 * pitch
    xl = [round(gx0 + k * pitch, 1) for k in range(6)]
    yl = [round(gy0 + k * pitch, 1) for k in range(10)]
    return {
        "kind": "背包",
        "cols": 5,
        "rows": 9,
        "x_lines": xl,
        "y_lines": yl,
        "pitch": pitch,
        "box": (xl[0], yl[0], xl[-1], yl[-1]),
    }


# ---------------------------------------------------------------- 模板匹配
def _load_tpl(path):
    img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None, None
    h, w = img.shape
    mask = np.full((h, w), 255, np.uint8)
    if "ammo" in path.name.lower():
        mask[int(h * 0.64):, int(w * 0.60):] = 0  # 去掉右下角堆叠数字
    else:
        mask[int(h * 0.82):, int(w * 0.68):] = 0  # 去掉右下角数量/耐久数字
    return img, mask


def _match_all(gray, tpl, mask, region, scale, threshold: float, max_hits: int = 80):
    """同 _match，但返回所有 >= threshold 的峰值（已按模板尺寸做 NMS 去重）"""
    x0, y0, x1, y1 = [int(round(v)) for v in region]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(gray.shape[1], x1), min(gray.shape[0], y1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return []
    if abs(scale - 1.0) > 0.02:
        tw = max(8, int(round(tpl.shape[1] * scale)))
        th = max(8, int(round(tpl.shape[0] * scale)))
        t2 = cv2.resize(tpl, (tw, th), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
        m2 = cv2.resize(mask, (tw, th), interpolation=cv2.INTER_NEAREST)
    else:
        t2, m2 = tpl, mask
    sub = np.clip(gray[y0:y1, x0:x1], 0, 255).astype(np.uint8)
    if sub.shape[0] < t2.shape[0] or sub.shape[1] < t2.shape[1]:
        return []
    res = cv2.matchTemplate(sub, t2, cv2.TM_CCOEFF_NORMED, mask=m2)
    r = res.copy()
    rad = int(max(t2.shape[0], t2.shape[1]) * 0.6)
    hits = []
    for _ in range(max_hits):
        _minv, maxv, _minl, loc = cv2.minMaxLoc(r)
        if maxv < threshold:
            break
        hits.append({
            "score": float(maxv),
            "cx": float(x0 + loc[0] + t2.shape[1] / 2.0),
            "cy": float(y0 + loc[1] + t2.shape[0] / 2.0),
            "w": t2.shape[1], "h": t2.shape[0],
            "box": (x0 + loc[0], y0 + loc[1], t2.shape[1], t2.shape[0]),
        })
        xx, yy = loc
        r[max(0, yy - rad):yy + rad, max(0, xx - rad):xx + rad] = -1
    return hits


def _match(gray, tpl, mask, region, scale):
    x0, y0, x1, y1 = [int(round(v)) for v in region]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(gray.shape[1], x1), min(gray.shape[0], y1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    if abs(scale - 1.0) > 0.02:
        tw = max(8, int(round(tpl.shape[1] * scale)))
        th = max(8, int(round(tpl.shape[0] * scale)))
        t2 = cv2.resize(tpl, (tw, th), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
        m2 = cv2.resize(mask, (tw, th), interpolation=cv2.INTER_NEAREST)
    else:
        t2, m2 = tpl, mask
    sub = np.clip(gray[y0:y1, x0:x1], 0, 255).astype(np.uint8)
    if sub.shape[0] < t2.shape[0] or sub.shape[1] < t2.shape[1]:
        return None
    res = cv2.matchTemplate(sub, t2, cv2.TM_CCOEFF_NORMED, mask=m2)
    _minv, maxv, _minl, maxl = cv2.minMaxLoc(res)
    cx = x0 + maxl[0] + t2.shape[1] / 2.0
    cy = y0 + maxl[1] + t2.shape[0] / 2.0
    return {"score": float(maxv), "cx": float(cx), "cy": float(cy),
            "w": t2.shape[1], "h": t2.shape[0], "box": (x0 + maxl[0], y0 + maxl[1], t2.shape[1], t2.shape[0])}


def _tpl_variants(tpl, mask):
    """模板原图 + 90° 旋转（非正方形模板横放/竖放都能匹配；正方形不需要旋转）"""
    out = [(tpl, mask)]
    if tpl.shape[0] != tpl.shape[1]:
        out.append((
            cv2.rotate(tpl, cv2.ROTATE_90_CLOCKWISE),
            cv2.rotate(mask, cv2.ROTATE_90_CLOCKWISE),
        ))
    return out


def _box_iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0.0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0.0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    return inter / (aw * ah + bw * bh - inter + 1e-6)


# ---------------------------------------------------------------- 主流程
class ArrangeRunner:
    """整备（测试）执行器：仓库内动态定位并双击/拖拽摆放物品。"""

    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)
        self._inv: dict | None = None      # scan_warehouse() 的结果缓存
        self._screen: int = 0              # 当前处于第几页（0=仓库顶部）
        self._wh_pos: int = 0              # 仓库已向下滚动的格数（0=顶部，往上滚减到 0 即到顶）
        self._wh_bottom: bool = False      # 是否已探测到底
        self._panel_pos: int = 0           # 中部面板已向下滚动的格数（0=顶部）
        self._panel_bag_pos: int | None = None  # 背包完整露出时的面板滚动格数（记住后下次直接滚过去）

    @property
    def section(self) -> dict:
        return self.config.get("arrange", {}) or {}

    def _items(self) -> list[dict]:
        """内置物品清单 + config.arrange.items 按 key 合并；配置里新 key 直接追加（支持扩展物品）"""
        merged: dict[str, dict] = {item["key"]: dict(item) for item in DEFAULT_ITEMS}
        raw = self.section.get("items")
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                key = item.get("key")
                if not key:
                    continue
                if key in merged:
                    merged[key].update(item)
                else:
                    merged[key] = dict(item)
        return list(merged.values())

    def _active_items(self) -> list[dict]:
        """启用的整备物品（enabled=False 或数量为 0 的跳过；胸挂/背包必带）"""
        out: list[dict] = []
        for item in self._items():
            if not item.get("enabled", True):
                continue
            action = item.get("action")
            if action == "double_click":
                if int(item.get("count") or 0) <= 0:
                    continue
            elif action == "armor":
                if int(item.get("equip_count") or 0) + int(item.get("store_count") or 0) <= 0:
                    continue
            out.append(item)
        return out

    def _armor_types(self, item: dict) -> list[dict]:
        """甲的种类（按优先级顺序）：内置 ARMOR_TYPES 合并配置 item["types"]（[{key, enabled}]）"""
        builtin = {t["key"]: dict(t) for t in ARMOR_TYPES}
        raw = item.get("types")
        if isinstance(raw, list) and raw:
            out: list[dict] = []
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                key = str(entry.get("key") or "")
                base = builtin.get(key)
                if base is None:
                    if not key:
                        continue
                    base = {
                        "key": key,
                        "name": str(entry.get("name") or key),
                        "patterns": list(entry.get("patterns") or []),
                    }
                merged = dict(base)
                if entry.get("name"):
                    merged["name"] = str(entry["name"])
                if entry.get("patterns"):
                    merged["patterns"] = list(entry["patterns"])
                if entry.get("enabled", True):
                    out.append(merged)
            return out
        return [dict(t) for t in ARMOR_TYPES]

    # ---------- 基础 ----------
    def _ocr(self, game):
        cancel.check()
        for attempt in range(3):
            try:
                return self.reader.ocr(game)
            except Exception as exc:
                if "无法切到前台" in str(exc) and attempt < 2:
                    try:
                        winutil.activate(game.hwnd, timeout=3.0)
                    except Exception:
                        pass
                    time.sleep(0.5)
                    continue
                raise

    @staticmethod
    def _text(lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    def _page(self, text: str) -> str:
        if "装备价值" in text or "整理仓库" in text or ("安全箱" in text and "仓库" in text):
            return "warehouse"
        if any(k in text for k in ("开始行动", "行前备战", "开始游戏", "特战干员", "交易行")):
            return "lobby"
        return "unknown"

    def _dump(self, game, label: str, lines=None) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "arrange"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            image = winutil.capture_client(game.hwnd)
            png = out_dir / f"arrange_{label}_{stamp}.png"
            image.save(png)
            if lines is None:
                try:
                    _img, lines = self._ocr(game)
                except Exception:
                    lines = []
            if lines:
                (out_dir / f"arrange_{label}_{stamp}.txt").write_text(
                    "\n".join(
                        f"{normalize(l.text)!r}\tcx={l.cx:.1f}\tcy={l.cy:.1f}\tscore={l.score:.2f}"
                        for l in sorted(lines, key=lambda l: (l.cy, l.cx))
                    ),
                    encoding="utf-8",
                )
            self.log(f"[arrange] 现场已保存: {png}")
        except Exception as exc:
            self.log(f"[arrange] 保存现场失败: {exc}")

    def _click_line(self, game, line: OcrLine, what: str) -> None:
        self.log(f"[arrange] 点击{what}「{normalize(line.text)}」@({line.cx:.0f},{line.cy:.0f})")
        winutil.click_client(game.hwnd, line.cx, line.cy)
        time.sleep(0.6)

    # ---------- 仓库页 ----------
    def ensure_warehouse(self, game, timeout: float = 60.0) -> None:
        deadline = time.time() + timeout
        next_space = time.time() + 5
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[arrange] 仓库页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if not lines:
                time.sleep(0.6)
                continue
            W, H = image.size
            page = self._page(self._text(lines))
            if page == "warehouse":
                return
            if page == "lobby":
                tab = self._find_nav(lines, "仓库", W, H)
                if tab is not None:
                    self._click_line(game, tab, "顶部「仓库」")
                    time.sleep(1.2)
                    continue
            if time.time() >= next_space:
                winutil.press_key("space")
                next_space = time.time() + 5
            time.sleep(0.8)
        self._dump(game, "warehouse_timeout")
        raise ArrangeError("等待进入仓库页超时")

    @staticmethod
    def _find_nav(lines, label: str, W: int, H: int) -> OcrLine | None:
        best, best_score = None, 0.0
        for line in lines:
            text = normalize(line.text)
            if text != label and SequenceMatcher(None, label, text).ratio() < 0.8:
                continue
            if line.cy > H * 0.13 or line.cx > W * 0.35 or line.cx < W * 0.06:
                continue
            score = 1.0 if text == label else SequenceMatcher(None, label, text).ratio()
            if score > best_score:
                best, best_score = line, score
        return best

    def _header_line(self, lines, label: str, W: int, H: int) -> OcrLine | None:
        """左侧面板的分区标题行（只认 '胸挂: x/24' 这类标题，绝不认 'DAR突击手胸挂' 物品名）"""
        best = None
        for line in lines:
            if header_kind(line.text) != label:
                continue
            if not (0.30 * W <= line.cx <= 0.52 * W and 0.06 * H <= line.cy <= 0.90 * H):
                continue
            if best is None or line.cy < best.cy:
                best = line
        return best

    def _counter(self, lines, label: str):
        """解析分区计数：如 '胸挂: 0/24' -> (0, 24)。支持文字与数字分行"""
        for line in lines:
            text = normalize(line.text)
            if label not in text:
                continue
            m = RATIO_RE.search(text)
            if m:
                return int(m.group(1)), int(m.group(2))
        for line in lines:
            if label not in normalize(line.text):
                continue
            for other in lines:
                if other is line:
                    continue
                text = normalize(other.text)
                m = RATIO_RE.fullmatch(text.replace(" ", ""))
                if not m:
                    continue
                if abs(other.cy - line.cy) < 50 and other.cx > line.cx - 20:
                    return int(m.group(1)), int(m.group(2))
        return None

    # ---------- 物品查找（含滚动） ----------
    def _item_templates(self, item: dict) -> list[tuple]:
        patterns = list(item.get("patterns") or [])
        if not patterns and item.get("action") == "armor":
            for t in self._armor_types(item):
                patterns += list(t.get("patterns") or [])
        found = []
        for pattern in patterns:
            for path in sorted(TPL_DIR.glob(pattern)):
                tpl, mask = _load_tpl(path)
                if tpl is not None:
                    found.append((path.name, tpl, mask))
        return found

    def _scan(self, image, grid, item):
        tpls = self._item_templates(item)
        if not tpls:
            return None
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        scale = grid["pitch"] / REF_CELL
        region = grid.get("search") or grid["box"]
        th = float(
            item.get("match_threshold")
            or self.section.get("match_threshold", 0.70)
        )
        best = None
        for name, tpl, mask in tpls:
            for t, m in _tpl_variants(tpl, mask):
                hit = _match(gray, t, m, region, scale)
                if hit is None:
                    continue
                if hit["score"] >= th and (best is None or hit["score"] > best["score"]):
                    hit["tpl"] = name
                    best = hit
        return best

    def _scan_all(self, image, grid, item, threshold: float | None = None):
        """当前帧里该物品的**全部**命中（用于统计数量；多模板/旋转按外接框 IoU 去重）"""
        tpls = self._item_templates(item)
        if not tpls:
            return []
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        scale = grid["pitch"] / REF_CELL
        region = grid.get("search") or grid["box"]
        th = float(
            threshold if threshold is not None
            else item.get("count_threshold", self.section.get("count_threshold", 0.82))
        )
        raw = []
        for name, tpl, mask in tpls:
            for t, m in _tpl_variants(tpl, mask):
                for h in _match_all(gray, t, m, region, scale, th):
                    h["tpl"] = name
                    raw.append(h)
        raw.sort(key=lambda h: -h["score"])
        out = []
        for h in raw:
            if all(_box_iou(h["box"], o["box"]) < 0.3 for o in out):
                out.append(h)
        return out

    @staticmethod
    def _row_activity(image, grid):
        """仓库面板按行统计纹理强度，返回每行 (std, p95, 是否有物品)"""
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        H, W = gray.shape
        x0, x1 = int(W * 0.605), int(W * 0.975)
        y0, y1 = int(H * 0.075), int(H * 0.955)
        p = grid["pitch"]
        sub = gray[y0:y1, x0:x1]
        rows = int(sub.shape[0] // p)
        out = []
        for r in range(rows):
            band = sub[int(r * p + p * 0.1):int((r + 1) * p - p * 0.1)]
            if band.size == 0:
                continue
            std = float(band.std())
            p95 = float(np.percentile(band, 95))
            out.append((std, p95, bool(std >= 14.0 or p95 >= 70.0)))
        return out

    def _empty_bottom_rows(self, image, grid) -> int:
        """面板底部连续“空行”（没有物品图标）的行数；>=4 视为已滚到仓库底部"""
        rows = self._row_activity(image, grid)
        body = rows[:-2] if len(rows) > 6 else rows  # 面板最底下 2 行有边缘渐变，不算
        n = 0
        for _std, _p95, has in reversed(body):
            if has:
                break
            n += 1
        return n

    @staticmethod
    def _content_shift(a, b, expected: float, pitch: float) -> int:
        """两次截图间仓库内容上移的像素数（向下滚动为正）。

        仓库里大量重复物品会让行剖面自相关出现多个周期峰，所以只在期望位移
        （实测滚轮 1 格≈2/3 行）±1.5 格范围内搜索，避免误判。
        """
        x0, x1 = int(a.shape[1] * 0.605), int(a.shape[1] * 0.975)
        y0, y1 = int(a.shape[0] * 0.075), int(a.shape[0] * 0.955)
        pa = a[y0:y1, x0:x1].mean(axis=1)
        pb = b[y0:y1, x0:x1].mean(axis=1)
        pa = pa - pa.mean()
        pb = pb - pb.mean()
        lo = max(0, int(expected - 1.5 * pitch))
        hi = int(expected + 1.5 * pitch)
        best = (1e18, int(round(expected)))
        for d in range(lo, hi + 1, 2):
            va, vb = pa[d:], pb[:len(pb) - d]
            if len(va) < 300:
                break
            v = float(np.mean((va - vb) ** 2))
            if v < best[0]:
                best = (v, d)
        return best[1]

    @staticmethod
    def _sig(image, grid) -> np.ndarray:
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        x0, y0, x1, y1 = [int(v) for v in (grid.get("search") or grid["box"])]
        sub = gray[max(0, y0):y1, max(0, x0):x1]
        if sub.size == 0:
            return np.zeros((8, 8), np.float32)
        return cv2.resize(sub, (24, 24), interpolation=cv2.INTER_AREA)

    # ---------- 仓库抓帧 / 按屏滚动 ----------
    def _grab_warehouse(self, game, hint: dict):
        """截图 + 仓库网格；空网格探测不到时沿用上一帧实测间距。返回 (image, grid) 或 (None, None)"""
        for _ in range(3):
            cancel.check()
            if not winutil.is_foreground(game.hwnd):
                try:
                    winutil.activate(game.hwnd, timeout=2.0)
                    time.sleep(0.25)
                except Exception:
                    pass
            try:
                im = winutil.capture_client(game.hwnd)
            except Exception:
                time.sleep(0.3)
                continue
            g = find_warehouse_grid(im)
            if g is None:
                time.sleep(0.45)
                try:
                    im = winutil.capture_client(game.hwnd)
                except Exception:
                    continue
                g = find_warehouse_grid(im)
            if g is not None:
                hint["pitch"] = g["pitch"]
                return im, g
            if hint["pitch"] > 0:
                W2, H2 = im.size
                box = (W2 * 0.605, H2 * 0.075, W2 * 0.975, H2 * 0.955)
                return im, {"x_lines": [], "y_lines": [], "pitch": hint["pitch"],
                            "box": box, "search": box}
            time.sleep(0.3)
        return None, None

    # 仓库滚轮位置：面板右侧滚动条处（实测放这里滚动不会触发物品悬停提示/tooltip）
    WH_SCROLL_X = 0.949
    WH_SCROLL_Y = 0.30

    def _wh_scroll_params(self):
        notches = max(1, int(self.section.get("scroll_notches", 15)))      # 每页滚轮下数（实测 1 格=1 行，15 格=一页）
        settle = float(self.section.get("scroll_settle_seconds", 1.2))      # 停稳再识别
        max_screens = max(2, int(self.section.get("max_scroll_steps", 8)))  # 最多扫几屏
        return notches, settle, max_screens

    def _park_mouse(self, game, image):
        """把鼠标停在仓库右侧滚动条处（红线位置）：不遮挡物品，也不会触发悬停提示"""
        W, H = image.size
        try:
            winutil.move_client(game.hwnd, W * self.WH_SCROLL_X, H * self.WH_SCROLL_Y)
        except Exception:
            pass

    def _wheel_screen(self, game, image, direction: int, notches: int | None = None):
        """滚一页（滚轮 N 下）并等停稳，返回 (image, grid, moved)"""
        _n, settle, _max = self._wh_scroll_params()
        notches = int(notches if notches else _n)
        W, H = image.size
        prev = self._sig(image, {"search": (W * 0.605, H * 0.075, W * 0.975, H * 0.955)})
        self._wheel(game, W * self.WH_SCROLL_X, H * self.WH_SCROLL_Y, direction * notches)
        self._park_mouse(game, image)
        time.sleep(settle)
        hint = {"pitch": 0.0}
        im2, g2 = self._grab_warehouse(game, hint)
        if g2 is None:
            return None, None, False
        cur = self._sig(im2, g2)
        moved = float(np.abs(cur - prev).mean()) >= 3.0
        if moved:
            # 滚动位置计数：向下滚加、向上滚减，减到 0 就是回到顶部
            self._wh_pos = max(0, self._wh_pos - direction * notches)
        else:
            if direction < 0:
                self._wh_bottom = True          # 向下滚不动 = 到底
            else:
                self._wh_pos = 0                # 向上滚不动 = 到顶
        return im2, g2, moved

    def scroll_warehouse_to_top(self, game, image, grid, hint):
        """把仓库滚回顶部（滚动计数减到 0）。返回 (image, grid)"""
        notches, _settle, _max = self._wh_scroll_params()
        for _ in range(12):
            cancel.check()
            if self._wh_pos <= 0:
                break
            step = min(notches, self._wh_pos)
            im2, g2, moved = self._wheel_screen(game, image, +1, notches=step)
            if g2 is None:
                break
            image, grid = im2, g2
            if not moved:
                self._wh_pos = 0
                break
        self._wh_pos = 0
        return image, grid

    def scan_warehouse(self, game, items=None) -> dict:
        """从仓库顶部开始逐页向下扫描（模板匹配计数，不做 OCR）：

        每页滚轮 15 下（1 格=1 行，刚好接上），滚完等停稳再截图识别；跨页重叠带用
        「已滚动格数 × 格距」换算成绝对位置去重；页面下方出现大片空格即到底停止。
        每个物品记下「第几页 + 页内坐标」，之后按 滚轮格数 + 坐标 直接定位。

        返回 {"pages": n, "counts": {key: n}, "hits": {key: [{page,cx,cy,score,pos}]}}
        """
        items = items or self._active_items()
        hint = {"pitch": 0.0}
        image, grid = self._grab_warehouse(game, hint)
        if grid is None:
            raise ArrangeError("仓库网格定位失败")
        image, grid = self.scroll_warehouse_to_top(game, image, grid, hint)
        self._screen = 0
        notches, _settle, max_pages = self._wh_scroll_params()
        self.log(f"[arrange] 仓库回到顶部，开始逐页扫描（每页滚轮 {notches} 下，停稳后模板识别）")

        counts = {it["key"]: 0 for it in items}
        hits = {it["key"]: [] for it in items}
        seen: set = set()
        pages = 0
        while pages < max_pages:
            cancel.check()
            pages += 1
            page = pages - 1
            pitch = grid["pitch"]
            new = {it["key"]: 0 for it in items}
            for it in items:
                for h in self._scan_all(image, grid, it):
                    ay = h["cy"] + self._wh_pos * pitch      # 相对仓库顶部的绝对位置
                    cell = (it["key"], int(round(h["cx"] / pitch)), int(round(ay / pitch)))
                    if cell in seen:
                        continue
                    seen.add(cell)
                    hits[it["key"]].append({"page": page, "cx": h["cx"], "cy": h["cy"],
                                            "score": h["score"], "pos": self._wh_pos})
                    counts[it["key"]] += 1
                    new[it["key"]] += 1
            empty = self._empty_bottom_rows(image, grid)
            self.log(
                f"[arrange] 第{pages}页(已滚{self._wh_pos}格): "
                + "，".join(f"{it.get('name') or it['key']}x{new[it['key']]}" for it in items)
                + f"（底部连续空行 {empty}）"
            )
            if empty >= 4:
                self.log("[arrange] 下方已是大片空格，仓库到底，停止下滚")
                break
            im2, g2, moved = self._wheel_screen(game, image, -1)
            if g2 is None or not moved:
                self.log("[arrange] 仓库已滚不动（到底），停止下滚")
                break
            image, grid = im2, g2
            self._screen = pages
        self._inv = {"pages": pages, "counts": counts, "hits": hits}
        self.log(
            f"[arrange] 仓库扫描完成，共 {pages} 页："
            + "，".join(f"{it.get('name') or it['key']}x{counts[it['key']]}" for it in items)
        )
        return self._inv

    def _goto_pos(self, game, pos: int, hint: dict):
        """把仓库滚到「已滚动 pos 格」的位置，返回 (image, grid)"""
        notches, settle, _max = self._wh_scroll_params()
        image, grid = self._grab_warehouse(game, hint)
        if grid is None:
            return None, None
        W, H = image.size
        guard = 0
        while self._wh_pos != pos and guard < 20:
            cancel.check()
            guard += 1
            step = min(notches, abs(pos - self._wh_pos))
            direction = -1 if pos > self._wh_pos else 1
            self._wheel(game, W * self.WH_SCROLL_X, H * self.WH_SCROLL_Y, direction * step)
            self._park_mouse(game, image)
            time.sleep(settle)
            self._wh_pos = max(0, self._wh_pos - direction * step)
            im2, g2 = self._grab_warehouse(game, hint)
            if g2 is not None:
                image, grid = im2, g2
        return image, grid

    def find_in_warehouse(self, game, item: dict, scroll: bool = True):
        """在右边仓库找物品（模板匹配定位）。

        流程：当前帧识别 ->（有扫描缓存）滚到缓存记录的滚动格数处再识别
        -> 向下逐页滚到出现大片空白（到底）-> 再向上滚，滚动计数减到 0（到顶）
        -> 上下这样反复最多 2 轮，还没有就停，不硬凑。
        返回 (image, grid, hit) 或 None
        """
        hint = {"pitch": 0.0}
        image, grid = self._grab_warehouse(game, hint)
        if grid is None:
            raise ArrangeError("仓库网格定位失败")
        hit = self._scan(image, grid, item)
        if hit is not None:
            return image, grid, hit
        if not scroll:
            return None

        # 扫描缓存：直接滚到该物品记录的滚动位置
        for entry in (self._inv or {}).get("hits", {}).get(item.get("key")) or []:
            im2, g2 = self._goto_pos(game, int(entry.get("pos", 0)), hint)
            if g2 is None:
                break
            hit = self._scan(im2, g2, item)
            if hit is not None:
                self.log(f"[arrange] 「{item.get('name')}」在已滚 {self._wh_pos} 格处找到")
                return im2, g2, hit

        notches, _settle, max_pages = self._wh_scroll_params()
        # 搜索阶段用更小的步长（默认 8 格）：15 格一页几乎没有重叠，4 行高的大甲会被页面边缘裁掉
        step = max(1, int(self.section.get("search_step", 8)))

        def look(im, g):
            return self._scan(im, g, item)

        for round_no in range(2):
            # 向下：滚到出现大片空白（到底）
            for _ in range(max_pages * 3):
                cancel.check()
                h = look(image, grid)
                if h is not None:
                    return image, grid, h
                if self._empty_bottom_rows(image, grid) >= 4:
                    self.log(f"[arrange] 下方大片空格，到底（已滚 {self._wh_pos} 格）")
                    break
                im2, g2, moved = self._wheel_screen(game, image, -1, notches=step)
                if g2 is None or not moved:
                    self.log(f"[arrange] 仓库滚不动，到底（已滚 {self._wh_pos} 格）")
                    break
                image, grid = im2, g2
            # 向上：滚动计数减到 0 = 到顶
            while self._wh_pos > 0:
                cancel.check()
                up = min(step, self._wh_pos)
                im2, g2, moved = self._wheel_screen(game, image, +1, notches=up)
                if g2 is None:
                    break
                image, grid = im2, g2
                if not moved:
                    self._wh_pos = 0
                    break
                h = look(image, grid)
                if h is not None:
                    return image, grid, h
            h = look(image, grid)
            if h is not None:
                return image, grid, h
            self.log(f"[arrange] 第 {round_no + 1} 轮上下滚动结束，仍未找到「{item.get('name')}」")
        return None

    def _verify_counter(self, game, label: str, tries: int = 3):
        image, lines = None, []
        for _ in range(tries):
            image, lines = self._ocr(game)
            cnt = self._counter(lines, label)
            if cnt is not None:
                return cnt, image, lines
            time.sleep(0.6)
        return None, image, lines

    def equip_container(self, game, item: dict) -> dict:
        """在仓库双击胸挂/背包 -> 装备到角色；返回结果"""
        label = item.get("verify") or item.get("name") or ""
        res = self.find_in_warehouse(game, item)
        if res is None:
            self.log(f"[arrange] 仓库里没找到「{item.get('name')}」的模板匹配（或需要滚动也未找到）")
            return {"ok": False, "reason": "not_found"}
        image, grid, hit = res
        self.log(f"[arrange] 双击装备「{item.get('name')}」@({hit['cx']:.0f},{hit['cy']:.0f}) score={hit['score']:.2f}")
        winutil.double_click_client(game.hwnd, hit["cx"], hit["cy"])
        time.sleep(1.1)
        cnt, image, lines = self._verify_counter(game, label)
        if cnt is None:
            self.log(f"[arrange] 双击后 OCR 没读到「{label}」的 x/y 计数（可能已装备但未展开，继续）")
            return {"ok": True, "verified": False}
        self.log(f"[arrange] 「{label}」计数 {cnt[0]}/{cnt[1]}，已装备")
        return {"ok": True, "verified": True, "counter": cnt}

    # ---------- 左侧面板滚动（实机：面板是长列表+底部固定的门禁卡包/安全箱，靠滚轮露出目标容器） ----------
    @staticmethod
    def _panel_sig(image) -> np.ndarray:
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        H, W = gray.shape
        sub = gray[int(H * 0.08):int(H * 0.72), int(W * 0.33):int(W * 0.62)]
        if sub.size == 0:
            return np.zeros((8, 8), np.float32)
        return cv2.resize(sub, (16, 16), interpolation=cv2.INTER_AREA)

    def _close_popup_if_any(self, game, lines) -> bool:
        """物品详情弹窗（误点物品名会打开）时按 Esc 关闭"""
        text = self._text(lines)
        if "搜索关联" in text or "携带空间" in text or ("出售" in text and "卸下" in text):
            self.log("[arrange] 检测到物品详情弹窗，按 Esc 关闭")
            winutil.press_key("escape")
            time.sleep(0.6)
            return True
        return False

    def _wheel(self, game, cx: float, cy: float, notches: int) -> None:
        """像真实鼠标滚轮：一格一格发（一次"下滑四下" = 4 个独立滚轮事件），每格之间留间隔"""
        count = abs(int(notches))
        step = 1 if notches >= 0 else -1
        interval = max(0.03, float(self.section.get("scroll_notch_interval_seconds", 0.12)))
        for _ in range(count):
            cancel.check()
            winutil.scroll_client(game.hwnd, cx, cy, step)
            time.sleep(interval)

    def _wheel_panel(self, game, direction: int, notches: int | None = None, size=None):
        """在左侧面板区滚动 direction 方向若干格（-1 向下露出背包 / +1 回到顶部）；返回滚动后的 OCR。

        notches 不传时用配置的默认步长（panel_scroll_notches）；
        self._panel_pos 由调用方（ensure_bag_visible / scroll_panel_to_top）维护。
        """
        if size is None:
            im, _lines = self._ocr(game)
            W, H = im.size
        else:
            W, H = size
        if notches is None:
            notches = max(1, int(self.section.get("panel_scroll_notches", 4)))
        notches = max(1, int(notches))
        self._wheel(game, W * 0.47, H * 0.42, direction * notches)
        # 滚动有惯性动画：必须等停稳再截图/OCR，否则抓到滚动中的帧，OCR 读不清标题/计数
        time.sleep(float(self.section.get("scroll_settle_seconds", 1.1)))
        return self._ocr(game)

    def scroll_panel_to_top(self, game, max_steps: int = 3):
        """把左侧面板滚回顶部（胸挂/口袋/背包标题都露出来），返回 (image, lines)"""
        image, lines = self._ocr(game)
        prev = self._panel_sig(image)
        for _ in range(max_steps):
            cancel.check()
            image, lines = self._wheel_panel(game, +1)
            sig = self._panel_sig(image)
            if float(np.abs(sig - prev).mean()) < 1.0:
                break
            prev = sig
        self._panel_pos = 0
        return image, lines

    def _find_bag_lattice(self, image, pitch: float):
        """不靠 OCR：在左侧中部区域按实测格距找背包 5×9 网格线（6 竖线 + 10 横线），
        整片完整露出才返回网格。网格线是比格子略暗的细线（实测暗线极性），ROI 留足边距"""
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        H, W = gray.shape
        x0, x1 = int(W * 0.40), int(W * 0.62)
        y0, y1 = int(H * 0.03), int(H * 0.78)
        sub = gray[y0:y1, x0:x1]
        if sub.size == 0:
            return None

        def lines_of(profile, min_n):
            prof = profile.astype(np.float32)
            hp = prof - cv2.blur(prof.reshape(1, -1), (9, 1)).ravel()
            n = prof.size
            if n < 2.5 * pitch:
                return None
            # 暗线/亮线自适应：取尾部更极端的一侧
            neg = max(0.0, -float(np.percentile(hp, 2)))
            posv = max(0.0, float(np.percentile(hp, 98)))
            raw = -hp if neg >= posv else hp
            pos = np.clip(raw, 0.0, None)
            if float(pos.max()) <= 0.3:
                return None
            best_gain, best_ph = -1.0, 0.0
            for ph in np.arange(0.0, pitch, 0.5):
                idx = np.arange(ph, n - 1, pitch)
                if idx.size < 2:
                    continue
                i0 = idx.astype(int)
                f = idx - i0
                g = float((pos[i0] * (1 - f) + pos[np.minimum(i0 + 1, n - 1)] * f).mean())
                if g > best_gain:
                    best_gain, best_ph = g, float(ph)
            if best_gain <= 0:
                return None
            xs = []
            k = 0
            while True:
                x = best_ph + k * pitch
                if x >= n - 1:
                    break
                i0 = int(x)
                f = x - i0
                v = float(pos[i0] * (1 - f) + pos[min(i0 + 1, n - 1)] * f)
                if pitch * 0.55 <= x <= n - pitch * 0.55:
                    xs.append((x, v))
                k += 1
            if len(xs) < min_n:
                return None
            mx = max(v for _x, v in xs)
            if mx <= 0:
                return None
            keep = [x for x, v in xs if v >= 0.15 * mx]
            if len(keep) < min_n:
                return None
            groups, cur = [], [keep[0]]
            for a, b in zip(keep, keep[1:]):
                if round((b - a) / pitch) <= 2:
                    cur.append(b)
                else:
                    groups.append(cur)
                    cur = [b]
            groups.append(cur)
            run = max(groups, key=len)
            return run if len(run) >= min_n else None

        xr = lines_of(sub.mean(axis=0), 6)
        if xr is None:
            return None
        ys_sub = gray[y0:y1, int(x0 + xr[0]):int(x0 + xr[-1]) + 1]
        yr = lines_of(ys_sub.mean(axis=1), 10)
        if yr is None:
            return None
        gx0 = x0 + xr[0]
        gy0 = y0 + yr[0]
        xl = [round(gx0 + k * pitch, 1) for k in range(6)]
        yl = [round(gy0 + k * pitch, 1) for k in range(10)]
        return {
            "kind": "背包", "cols": 5, "rows": 9, "x_lines": xl, "y_lines": yl,
            "pitch": pitch, "box": (xl[0], yl[0], xl[-1], yl[-1]),
        }

    def _bag_fully_visible(self, image, lines, pitch: float):
        """背包整片 5×9 网格是否完整露出：优先 OCR 标题推算，读不到标题就看画面网格线"""
        W, H = image.size
        hs = panel_headers(lines, W, H)
        bag = hs.get("背包")
        if bag is not None:
            gy0 = bag.bottom + 0.17 * pitch
            gy1 = gy0 + 9 * pitch
            footers = [hs[k].cy for k in ("门禁卡包", "安全箱") if k in hs]
            footer = min(footers) if footers else H * 0.75
            if bag.top >= H * 0.03 and gy1 <= footer - 0.15 * pitch:
                return bag_grid_from_header(lines, W, H, pitch)
        return self._find_bag_lattice(image, pitch)

    def _bag_scroll_plan(self, lines, W: int, H: int, pitch: float):
        """决定中部面板下一次滚动 (方向, 格数)。方向：-1 向下 / +1 向上。

        滚动量不写死：
          * 背包标题可见但网格没露全 → 按「网格底部超出底栏多少像素 ÷ 每格像素」算要滚几格
            （实测 1 格滚轮 ≈ 1 行格距 pitch 像素），只滚到刚好露出为止；
          * 看不到背包、但能看到胸挂/口袋（前序分区）→ 背包还在下面，向下滚 3 格；
          * 看不到背包、只看到门禁卡包/安全箱（后序分区）→ 背包滑到上面去了，向上滚 1 格找回；
          * 都认不出 → 向上滚 1 格试探。
        """
        hs = panel_headers(lines, W, H)
        bag = hs.get("背包")
        px = pitch or 85.0
        if bag is not None:
            gy0 = bag.bottom + 0.17 * pitch
            gy1 = gy0 + 9 * pitch
            footers = [hs[k].cy for k in ("门禁卡包", "安全箱") if k in hs]
            footer = min(footers) if footers else H * 0.75
            limit = footer - 0.15 * pitch
            if gy1 > limit:
                need = gy1 - limit
                notches = max(1, min(4, int(round(need / px)) or 1))
                return -1, notches      # 网格底部被底栏挡住 → 内容往上移 → 向下滚
            if bag.top < H * 0.03:
                return +1, 1            # 标题被顶栏裁掉 → 向上滚露出标题
            return -1, 1
        if any(k in hs for k in ("胸挂", "口袋")):
            return -1, 3                # 看到前序分区 → 背包在下面
        if any(k in hs for k in ("门禁卡包", "安全箱")):
            return +1, 1                # 只看到门禁卡包/安全箱、看不到背包 → 往上滚找回
        return +1, 1

    def ensure_bag_visible(self, game, pitch: float, tries: int = 16):
        """让「背包」5×9 整片网格完整露出。

        滚动量不写死，自己记面板滚了多少格（self._panel_pos，0=顶部，向下为正）：
          * 背包完整露出后记住这个格数（self._panel_bag_pos），下次直接滚这么多格过去；
          * 搜索时按当前画面算方向和格数（见 _bag_scroll_plan）：
            看到门禁卡包/安全箱但看不到背包 → 往上滚；看到胸挂/口袋 → 往下滚；
            标题可见时按「网格底部还差多少像素」只滚刚好露出的格数，避免一步滚过头来回震荡。
        """
        image, lines = self._ocr(game)
        # 快路径：记住过「背包完整露出」的位置 → 直接滚过去
        if self._panel_bag_pos is not None and self._panel_pos != self._panel_bag_pos:
            delta = self._panel_bag_pos - self._panel_pos
            direction = -1 if delta > 0 else +1
            self.log(
                f"[arrange] 按记忆位置滚面板 {abs(delta)} 格到背包"
                f"（{self._panel_pos} → {self._panel_bag_pos} 格）"
            )
            image, lines = self._wheel_panel(game, direction, abs(delta), size=image.size)
            grid = self._bag_fully_visible(image, lines, pitch)
            if grid is not None:
                return image, lines, grid
            self.log("[arrange] 记忆位置没露出背包，重新自适应滚动")
        for _ in range(tries):
            cancel.check()
            if self._close_popup_if_any(game, lines):
                image, lines = self._ocr(game)
                continue
            grid = self._bag_fully_visible(image, lines, pitch)
            if grid is not None:
                self._panel_bag_pos = self._panel_pos
                self.log(f"[arrange] 背包完整露出（面板已滚 {self._panel_pos} 格，已记住）")
                return image, lines, grid
            W, H = image.size
            direction, notches = self._bag_scroll_plan(lines, W, H, pitch)
            prev = self._panel_sig(image)
            self.log(
                f"[arrange] 背包未完整露出，滚轮{'上' if direction > 0 else '下'}滚 {notches} 格"
                f"（累计 {self._panel_pos} 格）"
            )
            image, lines = self._wheel_panel(game, direction, notches, size=(W, H))
            if float(np.abs(self._panel_sig(image) - prev).mean()) >= 1.0:
                self._panel_pos = max(0, self._panel_pos - direction * notches)
                continue
            # 该方向滚不动（到顶/到底）：到顶则计数归零，然后换反向再试
            if direction > 0:
                self._panel_pos = 0
            direction = -direction
            prev = self._panel_sig(image)
            self.log(f"[arrange] 滚不动，反向{'上' if direction > 0 else '下'}滚 {notches} 格")
            image, lines = self._wheel_panel(game, direction, notches, size=(W, H))
            if float(np.abs(self._panel_sig(image) - prev).mean()) < 1.0:
                break
            self._panel_pos = max(0, self._panel_pos - direction * notches)
        grid = self._bag_fully_visible(image, lines, pitch)
        if grid is not None:
            self._panel_bag_pos = self._panel_pos
            return image, lines, grid
        self.log("[arrange] 滚动后仍未让「背包」整片网格完整露出")
        return None

    # ---------- 双击放入（子弹/红点） ----------
    def fill_double_click(self, game, item: dict, pitch: float) -> dict:
        """双击放入：游戏自动放进 口袋→胸挂→背包 第一个能放的格子，不指定容器，
        只要计数增加（任一容器）就算成功。"""
        name = item.get("name") or item.get("key")
        need = int(item.get("count") or 0)
        if need <= 0:
            self.log(f"[arrange] 「{name}」数量为 0，跳过")
            return {"ok": True, "done": 0, "skipped": True}
        if not self._item_templates(item):
            self.log(f"[arrange] 缺少「{name}」模板（{TPL_DIR}），跳过")
            return {"ok": False, "reason": "no_template", "done": 0}
        watch = ("口袋", "胸挂", "背包")

        def counts(ls):
            return {k: self._counter(ls, k) for k in watch}

        # 先把左侧面板滚回顶部，保证 口袋/胸挂/背包 三个计数都能 OCR 到
        _im, lines = self.scroll_panel_to_top(game)
        before = counts(lines)
        done = 0
        self.log(f"[arrange] 开始双击放置「{name}」×{need}（当前 {before}）")
        for i in range(need):
            cancel.check()
            res = self.find_in_warehouse(game, item)
            if res is None:
                self.log(f"[arrange] 「{name}」已找不到（已放 {done}/{need}）")
                break
            image, grid, hit = res
            winutil.move_client(game.hwnd, hit["cx"], hit["cy"])
            winutil.double_click_client(game.hwnd, hit["cx"], hit["cy"])
            time.sleep(0.85)
            image, lines = self._ocr(game)
            if self._close_popup_if_any(game, lines):
                image, lines = self._ocr(game)
            cur = counts(lines)
            dests = [k for k in watch if before[k] and cur[k] and cur[k][0] > before[k][0]]
            if dests:
                done += 1
                dest = dests[0]
                self.log(f"[arrange] 放入「{name}」{done}/{need}（{dest} {cur[dest][0]}/{cur[dest][1]}）")
                before = cur
            elif not any(before.values()):
                done += 1
                self.log(f"[arrange] 双击了「{name}」{done}/{need}（未读到计数，按次数计）")
            else:
                self.log(f"[arrange] 双击「{name}」后计数没变（{before} → {cur}），可能容器已满，停止")
                self._dump(game, f"fill_{item.get('key')}")
                break
        return {"ok": done >= need, "done": done, "need": need}

    # ---------- 护甲：装备槽 + 拖进容器 ----------
    def armor_slot(self, image, pitch: float):
        """轮廓检测左侧装备槽方块，第 2 个（从上到下）即护甲槽；返回中心点或 None"""
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        H, W = gray.shape
        x0, x1 = int(W * 0.245), int(W * 0.36)
        y0, y1 = int(H * 0.06), int(H * 0.80)
        roi = gray[y0:y1, x0:x1]
        if roi.size == 0:
            return None
        edges = cv2.Canny(cv2.GaussianBlur(roi.astype(np.uint8), (3, 3), 0), 12, 45)
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        cnts, _hier = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        lo, hi = pitch * 1.75, pitch * 2.55
        boxes = []
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if not (lo <= w <= hi and lo <= h <= hi):
                continue
            if not (0.72 <= w / max(1, h) <= 1.38):
                continue
            boxes.append((x + x0, y + y0, w, h))
        if len(boxes) < 2:
            return None
        # 合并重叠（同一槽位的多层轮廓）
        boxes.sort(key=lambda b: -b[2] * b[3])
        picked = []
        for b in boxes:
            cx, cy = b[0] + b[2] / 2.0, b[1] + b[3] / 2.0
            if all(abs(cx - p[0]) > pitch or abs(cy - p[1]) > pitch for p in picked):
                picked.append((cx, cy, b[2], b[3]))
        if len(picked) < 2:
            return None
        picked.sort(key=lambda p: p[1])
        return picked[1][0], picked[1][1]

    @staticmethod
    def _patch(image, center, pitch: float):
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        H, W = gray.shape
        r = int(pitch * 0.95)
        x0, x1 = max(0, int(center[0]) - r), min(W, int(center[0]) + r)
        y0, y1 = max(0, int(center[1]) - r), min(H, int(center[1]) + r)
        return gray[y0:y1, x0:x1]

    @staticmethod
    def _patch_diff(a, b) -> float:
        if a is None or b is None or a.size == 0 or a.shape != b.shape:
            return 999.0
        return float(np.abs(a - b).mean())

    @staticmethod
    def _is_empty_block(gray, grid, col: int, row: int, cols: int, rows: int) -> bool:
        xl, yl = grid["x_lines"], grid["y_lines"]
        if col + cols >= len(xl) or row + rows >= len(yl):
            return False
        # 多格块逐格判断：整块平均 std/mean 会把「只被甲占了一条边」的块误判成空格
        # （实测第 2/3 件甲时产生重叠落点，拖过去游戏拒绝、白白浪费 2 次拖拽）
        if cols > 1 or rows > 1:
            for c in range(col, col + cols):
                for r in range(row, row + rows):
                    if not ArrangeRunner._is_empty_block(gray, grid, c, r, 1, 1):
                        return False
            return True
        x0, x1 = xl[col] + 4, xl[col + cols] - 4
        y0, y1 = yl[row] + 4, yl[row + rows] - 4
        if x1 - x0 < 8 or y1 - y0 < 8:
            return False
        sub = gray[int(y0):int(y1), int(x0):int(x1)]
        if sub.size == 0:
            return False
        return float(sub.std()) < 9.0 and float(sub.mean()) < 95.0

    def _armor_drop_spots(self, image, grid, cols=ARMOR_COLS, rows=ARMOR_ROWS):
        """在容器网格中找空的 3×4 块；返回候选落点 [(cx, cy, col, row)]（含块中心与首格中心两档）"""
        gray = np.asarray(image.convert("L"), dtype=np.float32)
        n_cols, n_rows = len(grid["x_lines"]) - 1, len(grid["y_lines"]) - 1
        spots = []
        for r in range(0, max(0, n_rows - rows + 1)):
            for c in range(0, max(0, n_cols - cols + 1)):
                if not self._is_empty_block(gray, grid, c, r, cols, rows):
                    continue
                xl, yl = grid["x_lines"], grid["y_lines"]
                # 块中心（优先）与左上格中心（锚点假设）
                spots.append(((xl[c] + xl[c + cols]) / 2.0, (yl[r] + yl[r + rows]) / 2.0, c, r))
                spots.append(((xl[c] + xl[c + 1]) / 2.0, (yl[r] + yl[r + 1]) / 2.0, c, r))
        return spots

    def drag_armor(self, game, item: dict, pitch: float) -> dict:
        """甲：按种类优先级凑「上身 equip_count + 进背包 store_count」件。

        占格由模板尺寸自动算（宽/64 × 高/64 格）；进背包放不下（例如 4×4 甲背包只能放 2 件）
        就停止并按实际放入数算完成，不报错。
        """
        name = item.get("name") or item.get("key")
        equip_need = int(item.get("equip_count") or 0)
        store_need = int(item.get("store_count") or 0)
        types = self._armor_types(item)
        result: dict = {"equipped": 0, "stored": 0, "types": {}}

        def type_item(t: dict) -> dict:
            return {
                "key": item.get("key") or "armor",
                "name": t.get("name") or t.get("key") or "甲",
                "patterns": list(t.get("patterns") or []),
                "action": "armor_type",
            }

        if not types:
            self.log(f"[arrange] 未启用任何「{name}」种类，跳过")
            return {"ok": False, "reason": "no_type", **result}
        if not any(self._item_templates(type_item(t)) for t in types):
            self.log(f"[arrange] 缺少「{name}」模板（{TPL_DIR}），跳过")
            return {"ok": False, "reason": "no_template", **result}
        self.log(
            "[arrange] 甲种类（按优先级）: "
            + "、".join(str(t.get("name") or t.get("key")) for t in types)
            + f"；需要上身 {equip_need} 件 + 进背包 {store_need} 件"
        )

        # 1) 拖到护甲装备槽（按种类优先级找）
        for _i in range(equip_need):
            cancel.check()
            equipped = False
            for t in types:
                ti = type_item(t)
                res = self.find_in_warehouse(game, ti)
                if res is None:
                    continue
                image, grid, hit = res
                slot = self.armor_slot(image, grid["pitch"])
                if slot is None:
                    self.log("[arrange] 没检测到装备槽方块，无法拖护甲上身")
                    self._dump(game, "armor_slot")
                    break
                self.log(
                    f"[arrange] 拖「{ti['name']}」({hit['cx']:.0f},{hit['cy']:.0f})"
                    f" → 护甲槽({slot[0]:.0f},{slot[1]:.0f}) score={hit['score']:.2f}"
                )
                # 装备成功判定：护甲槽方块区域从空剪影变成护甲图标（区域内画面变化）
                before_patch = self._patch(image, slot, grid["pitch"])
                winutil.drag_client(game.hwnd, hit["cx"], hit["cy"], slot[0], slot[1], duration=0.6, steps=16)
                time.sleep(1.2)
                image, lines = self._ocr(game)
                after_patch = self._patch(image, slot, grid["pitch"])
                diff = self._patch_diff(before_patch, after_patch)
                if diff >= 6.0:
                    result["equipped"] += 1
                    result["types"][t["key"]] = result["types"].get(t["key"], 0) + 1
                    self.log(
                        f"[arrange] 护甲槽画面变化 diff={diff:.1f}，护甲已上身"
                        f"（{result['equipped']}/{equip_need}）"
                    )
                    equipped = True
                else:
                    self.log(f"[arrange] 护甲槽画面几乎没变 diff={diff:.1f}，可能未装备成功")
                    self._dump(game, "armor_equip_failed")
                break
            if not equipped:
                if result["equipped"] < equip_need:
                    self.log(f"[arrange] 找不到可装备的「{name}」，已装备 {result['equipped']}/{equip_need}")
                break

        # 2) 拖进背包：按种类优先级凑 store_need 件；按该件模板占格找空位，放不下就停
        space_full = False
        if store_need:
            opened = self.ensure_bag_visible(game, pitch)
            if opened is None:
                self._dump(game, "armor_bag_scroll")
                return {"ok": False, "reason": "bag_not_visible", **result}
            image, lines, cgrid = opened
            for _i in range(store_need):
                cancel.check()
                placed = False
                found_any = False
                for t in types:
                    ti = type_item(t)
                    res = self.find_in_warehouse(game, ti)
                    if res is None:
                        continue
                    found_any = True
                    image, grid, hit = res
                    # 拖拽前把鼠标移开（停到滚动条），避免物品浮窗盖住背包空格导致找不到落点
                    self._park_mouse(game, image)
                    time.sleep(0.5)
                    image, lines = self._ocr(game)
                    cgrid = self._bag_fully_visible(image, lines, grid["pitch"])
                    if cgrid is None:
                        opened = self.ensure_bag_visible(game, grid["pitch"])
                        if opened is None:
                            break
                        image, lines, cgrid = opened
                    p = grid["pitch"]
                    cols = max(1, int(round(hit["w"] / p)))
                    rows = max(1, int(round(hit["h"] / p)))
                    before = self._counter(lines, "背包")
                    # 实测（2026-12-30）：竖 3×4 的甲拖进背包会被游戏横着放（4×3），
                    # 按 3×4 找的落点放不进 → 统一优先按「横向」(宽×高) 找空位，
                    # 横向没空位再回退按原方向找（4×4 横竖相同只试一种）
                    wide = (max(cols, rows), min(cols, rows))
                    tall = (min(cols, rows), max(cols, rows))
                    shapes = [wide] if wide == tall else [wide, tall]
                    spots = []
                    for fcols, frows in shapes:
                        for cx, cy, col, row in self._armor_drop_spots(image, cgrid, fcols, frows):
                            spots.append((fcols, frows, cx, cy, col, row))
                    if not spots:
                        self.log(
                            f"[arrange] 背包放不下「{ti['name']}」（占格 {cols}×{rows}，剩余空间不足），试下一种甲"
                        )
                        space_full = True
                        continue
                    tried: dict = {}
                    for fcols, frows, cx, cy, col, row in spots:
                        if tried.get((fcols, frows), 0) >= 2:
                            continue
                        tried[(fcols, frows)] = tried.get((fcols, frows), 0) + 1
                        self.log(
                            f"[arrange] 拖「{ti['name']}」({hit['cx']:.0f},{hit['cy']:.0f}) → 背包[{row},{col}]"
                            f" 按 {fcols}×{frows} 落点({cx:.0f},{cy:.0f})"
                        )
                        winutil.drag_client(game.hwnd, hit["cx"], hit["cy"], cx, cy, duration=0.6, steps=18)
                        time.sleep(1.2)
                        self._park_mouse(game, image)
                        time.sleep(0.4)
                        image, lines = self._ocr(game)
                        now = self._counter(lines, "背包")
                        if now is not None and before is not None and now[0] > before[0]:
                            result["stored"] += 1
                            result["types"][t["key"]] = result["types"].get(t["key"], 0) + 1
                            self.log(
                                f"[arrange] 「{ti['name']}」已放入背包 {result['stored']}/{store_need}"
                                f"（背包 {now[0]}/{now[1]}，占格 {cols}×{rows}）"
                            )
                            placed = True
                            break
                        self.log(f"[arrange] 背包计数未变（{before} → {now}），换落点重试")
                        res = self.find_in_warehouse(game, ti)
                        if res is None:
                            break
                        image, grid, hit = res
                        self._park_mouse(game, image)
                        time.sleep(0.4)
                        image, lines = self._ocr(game)
                        cg = self._bag_fully_visible(image, lines, grid["pitch"])
                        if cg is not None:
                            cgrid = cg
                            before = self._counter(lines, "背包")
                    if placed:
                        break
                if not placed:
                    if not found_any:
                        self.log(f"[arrange] 找不到可放入背包的「{name}」，已放 {result['stored']}/{store_need}")
                    else:
                        self.log(
                            f"[arrange] 背包已放不下更多甲，停止拖拽（实际放入 {result['stored']}/{store_need} 件，按实际数量算完成）"
                        )
                    break
        ok = result["equipped"] >= equip_need and (result["stored"] >= store_need or space_full)
        return {"ok": ok, **result}

    # ---------- 主流程 ----------
    def run(self, game, account: dict | None = None, manual: bool = True) -> dict:
        cancel.check()
        label = account["label"] if account else "默认"
        self.log(f"[arrange] ===== 整备（测试）开始（{label}）=====")
        self.ensure_warehouse(game)
        self._panel_pos = 0   # 刚进仓库页，中部面板从顶部算起（_panel_bag_pos 保留上次学到的）
        image, lines = self._ocr(game)
        grid = find_warehouse_grid(image)
        if grid is None:
            self._dump(game, "no_grid", lines)
            raise ArrangeError("仓库网格定位失败")
        self.log(
            f"[arrange] 仓库网格: 间距 {grid['pitch']:.1f}px, "
            f"横线 {len(grid['x_lines'])} 条, 纵线 {len(grid['y_lines'])} 条"
        )
        # 先把仓库从上到下扫一遍：逐屏识别并累加数量，底部大片空格即停
        try:
            inv = self.scan_warehouse(game)
            for item in self._active_items():
                action = item.get("action")
                if action == "equip":
                    need = 1
                elif action == "armor":
                    need = int(item.get("equip_count") or 0) + int(item.get("store_count") or 0)
                else:
                    need = int(item.get("count") or 0)
                have = inv["counts"].get(item["key"], 0)
                flag = "够" if have >= need else "不够（按实际数量执行，不硬凑）"
                self.log(f"[arrange] 数量检查「{item.get('name')}」需要 {need}，仓库里有 {have} → {flag}")
        except ArrangeError as exc:
            self.log(f"[arrange] 仓库扫描失败（继续按需查找）: {exc}")
        summary: dict = {"equip": {}, "fill": {}, "armor": {}}
        try:
            for item in self._active_items():
                action = item.get("action")
                cancel.check()
                if action == "equip":
                    summary["equip"][item["key"]] = self.equip_container(game, item)
                elif action == "double_click":
                    summary["fill"][item["key"]] = self.fill_double_click(game, item, grid["pitch"])
                elif action == "armor":
                    summary["armor"][item["key"]] = self.drag_armor(game, item, grid["pitch"])
        except RunCancelled:
            raise
        except ArrangeError as exc:
            self.log(f"[arrange] 失败: {exc}")
            self._dump(game, "error")
            summary["error"] = str(exc)
        except Exception as exc:
            self.log(f"[arrange] 异常: {exc}")
            self._dump(game, "exception")
            summary["error"] = str(exc)
        self.log(f"[arrange] ===== 整备结束: {json.dumps(summary, ensure_ascii=False)} =====")
        return summary


# ---------------------------------------------------------------- 离线检测自测
def offline(path: str) -> None:
    """在截图上验证网格探测/模板匹配（不进游戏）。python arrange.py --offline <截图>"""
    from PIL import Image

    image = Image.open(path).convert("RGB")
    grid = find_warehouse_grid(image)
    if grid is None:
        print("仓库网格探测: 失败")
        return
    print(
        f"仓库网格: pitch={grid['pitch']:.2f}  x_lines={len(grid['x_lines'])}  y_lines={len(grid['y_lines'])}  "
        f"box={[round(v) for v in grid['box']]}"
    )
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    scale = grid["pitch"] / REF_CELL
    x0, y0, x1, y1 = grid["box"]
    region = grid["search"]
    print("  search region:", [round(v) for v in region])
    for item in DEFAULT_ITEMS:
        found = False
        patterns = list(item.get("patterns") or [])
        if not patterns and item.get("action") == "armor":
            for t in ARMOR_TYPES:
                patterns += list(t.get("patterns") or [])
        for pattern in patterns:
            for p in sorted(TPL_DIR.glob(pattern)):
                tpl, mask = _load_tpl(p)
                if tpl is None:
                    continue
                hit = _match(gray, tpl, mask, region, scale)
                if hit:
                    col = (hit["cx"] - x0) / grid["pitch"]
                    row = (hit["cy"] - y0) / grid["pitch"]
                    print(
                        f"  {item['key']:10s} {p.name:18s} score={hit['score']:.3f} "
                        f"@({hit['cx']:.0f},{hit['cy']:.0f}) ≈ 第 {row:.1f} 行/第 {col:.1f} 列"
                    )
                    found = True
        if not found and not any(TPL_DIR.glob(pt) for pt in patterns):
            print(f"  {item['key']:10s} 缺少模板 {patterns}")


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 3 and sys.argv[1] == "--offline":
        offline(sys.argv[2])
    else:
        print("用法: python arrange.py --offline <仓库截图.png>")
