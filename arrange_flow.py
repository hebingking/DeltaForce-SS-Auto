"""整备完整流程（制式套装流程的「整备」分支）。

流程（用户定义）：
  1. 前段与制式套装相同：启动游戏、登录、进大厅
  2. 配装页**不点「制式套装」**，直接点「确认配装」→ 出发 → 到「选择干员」页
  3. Alt+F4 退出游戏，等 WeGame 出现黄色「启动」按钮
  4. 把两个 pak 文件移到 Paks\\新建文件夹（避免资源包被真正删掉）
  5. WeGame：鼠标移到游戏卡片 → 右下角「⋮」→ 「游戏资源包管理」
  6. 资源包管理器：悬停「烽火地带-长弓溪谷」→ 点出现的垃圾桶 → 确认「确定」
  7. 等按钮从「清理中」变回「启动」→ 点「启动」
  8. 游戏起来后两次弹窗「存在未下载的资源，无法重连入局。」→ 点「确认」
  9. Tab 进主页 → 把 pak 文件移回原目录
 10. 行前备战 → 长弓溪谷（此时是「下载」）→ 进仓库做整备
 11. 整备完成后等右上角绿色下载图标消失 → Esc → 「全面战场」→ 「重连入局」
 12. 出现「普通」后：鼠标下移 + 按 V（没有扣子弹环节）→ 结束

本模块只负责 3~9、11~12 的界面/文件操作；仓库整备本身复用 arrange.ArrangeRunner。
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import cv2
import numpy as np

import cancel
import winutil
from arrange import ArrangeError, TPL_DIR
from reader import Reader

DEFAULT_PAK_DIR = r"D:\WeGameApps\rail_apps\DeltaForce(2001918)\DeltaForce\PackContent\Paks"
DEFAULT_PAK_BACKUP = "新建文件夹"
DEFAULT_PAK_FILES = [
    "pak-0-2-pakchunk90-WindowsClient.pak",
    "pak-0-2-pakchunk90optional-WindowsClient.pak",
]


class ArrangeFlowError(RuntimeError):
    pass


# 对局结束后 WeGame 会弹的「对局教练」战绩浮窗（独立窗口），正好盖住「启动」右侧的「⋮」
OVERLAY_KEYWORDS = (
    "对局教练",
    "本次盈亏",
    "撤离率",
    "弹出价值",
    "对局数据",
    "WeGame官方助手",
)
# 「⋮」圆钮在 WeGame 主窗口内的相对位置（实测 1916x1076：中心 @(1841,1000)，距右 75、距底 76）
MENU_DOT_RATIO = (0.961, 0.930)
MENU_DOT_MARGIN = (75, 76)  # 距右、距底像素（底部栏贴右下角兜底）
# ⋮ 圆钮模板（93x93 灰度，裁自 1916x1076 实测截图：灰圆盘 + 三个白点），多尺度匹配适配不同窗口尺寸
MENU_DOT_TEMPLATE = "menu_dot_icon.png"
MENU_DOT_ROI = (0.60, 1.0, 0.78, 1.0)  # x0, x1, y0, y1（相对 WeGame 客户区）
MENU_DOT_SCALES = tuple(round(0.50 + 0.05 * i, 2) for i in range(21))  # 0.50~1.50
MENU_DOT_THRESHOLD = 0.70
# 橙色「启动」胶囊右边缘 → ⋮ 圆钮中心的水平距离 / 胶囊宽度（实测 56 / 390 ≈ 0.144）
MENU_PILL_DX_RATIO = 0.144
# 旧实现固定像素偏移（1916x1076 窗口实测：启动 OCR 中心 + (226,-22) 落在圆钮内），仅作最后兜底
MENU_DOT_LEGACY_OFFSET = (226, -22)
# 整备全流程点顶部「仓库」后可能弹出的通知（对局服务器异常补偿），必须点「确认」才能进仓库
WAREHOUSE_NOTICE_KEYWORDS = ("对局服务器异常", "邮件补发", "丢失的物资", "指挥部正在核实")
# 邮箱入口：大厅/地图页顶栏右上角的信封图标（2560x1600 实测中心 @(2324,70)）
MAIL_ICON_RATIO = (0.908, 0.044)
# 邮件附件行识别用模板（assets/templates/arrange/，随 arrange 模板一起打包）
MAIL_TEMPLATES = (("胸挂", "mail_chest_rig.png"), ("背包", "mail_backpack.png"))
MAIL_TPL_REF_PITCH = 87.4  # 1920x1200 参考分辨率下附件槽位间距（2560 实测 116.5）
MAIL_TPL_THRESHOLD = 0.80


# ---------------------------------------------------------------- 邮件附件模板匹配
def _runs_of(mask) -> list[tuple[int, int]]:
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


def _mail_band(img) -> tuple[int, int, int, int]:
    """用行中位暖度(R-B)自动找出邮件附件槽位带的 y 范围，返回 (x0,x1,y0,y1)"""
    H, W = img.shape[:2]
    sx0, sx1 = int(W * 0.32), int(W * 0.76)
    y_lo, y_hi = int(H * 0.78), int(H * 0.96)
    sub = img[y_lo:y_hi, sx0:sx1].astype(np.int32)
    warm = np.median(sub[:, :, 2] - sub[:, :, 0], axis=1)
    row_runs = [(a + y_lo, b + y_lo) for a, b in _runs_of(warm > -10)]
    row_runs = [r for r in row_runs if int(H * 0.045) <= r[1] - r[0] + 1 <= int(H * 0.10)]
    if row_runs:
        y0, y1 = max(row_runs, key=lambda r: r[1] - r[0])
        y1 += 1
    else:
        y0, y1 = int(H * 0.843), int(H * 0.912)
    return int(W * 0.29), int(W * 0.795), y0, y1


def _mail_slots(img, x0: int, x1: int, y0: int, y1: int):
    """用列中位暖度找冷色竖直分隔缝 → 槽位 [(lx, rx)]，从左到右；末尾被裁切的半格也算一格"""
    band = img[y0:y1, x0:x1].astype(np.int32)
    col_warm = np.median(band[:, :, 2] - band[:, :, 0], axis=0)
    cold = col_warm < -15
    seams, margins = [], []
    for a, b in _runs_of(cold):
        w = b - a + 1
        if 3 <= w <= 14:
            seams.append((a + x0, b + x0))
        elif w > 14:
            margins.append((a + x0, b + x0))
    if len(seams) < 2:
        return [], None
    centers = [(a + b) / 2.0 for a, b in seams]
    pitch = float(np.median(np.diff(centers)))
    if not (0.03 * img.shape[1] <= pitch <= 0.08 * img.shape[1]):
        return [], None
    slots = []
    left0 = int(round(seams[0][1] - pitch))
    for a, b in margins:
        if b < seams[0][0] and a <= x0 + 2:
            left0 = b + 1
    left0 = max(x0, left0)
    slots.append((left0, seams[0][0] - 1))
    for i in range(1, len(seams)):
        slots.append((seams[i - 1][1] + 1, seams[i][0] - 1))
    tail_l = seams[-1][1] + 1
    if x1 - tail_l >= 0.55 * pitch:
        slots.append((tail_l, x1))
    return slots, pitch


def _mail_mask(tw: int, th: int):
    """模板掩码：挖掉左下角 ~37% 宽、~30% 高的「不可交易」角标区"""
    mask = np.full((th, tw), 255, np.uint8)
    mask[int(0.70 * th):, :int(0.37 * tw)] = 0
    return mask


def _mail_match(
    img, tpl, ref_pitch: float = MAIL_TPL_REF_PITCH, th: float = MAIL_TPL_THRESHOLD
) -> list[dict]:
    """邮件附件行带掩码的模板匹配。返回 [{index, score, cx, cy, box}]（按 x 排序）"""
    x0, x1, y0, y1 = _mail_band(img)
    slots, pitch = _mail_slots(img, x0, x1, y0, y1)
    if slots:
        pitch = pitch or float(np.median([b - a for a, b in slots[:-1]]))
    else:
        pitch = ref_pitch * (img.shape[1] / 1920.0)
    scale = float(np.clip(pitch / ref_pitch, 0.4, 2.5))
    tpl_s = tpl
    if abs(scale - 1.0) > 0.01:
        tpl_s = cv2.resize(
            tpl,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC,
        )
    th_, tw_ = tpl_s.shape[:2]
    strip = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    if strip.shape[0] < th_ or strip.shape[1] < tw_:
        return []
    res = cv2.matchTemplate(strip, tpl_s, cv2.TM_CCOEFF_NORMED, mask=_mail_mask(tw_, th_))
    nms = max(8, int(0.55 * pitch))
    hits = []
    r = res.copy()
    while True:
        _, mx, _, loc = cv2.minMaxLoc(r)
        if mx < th:
            break
        px, py = loc[0] + x0, loc[1] + y0
        cx, cy = px + tw_ / 2.0, py + th_ / 2.0
        idx = None
        for i, (a, b) in enumerate(slots, 1):
            if a - 2 <= cx <= b + 2:
                idx = i
                break
        hits.append(
            {"index": idx, "score": float(mx), "cx": cx, "cy": cy, "box": [int(px), int(py), tw_, th_]}
        )
        x_, y_ = loc
        r[
            max(0, y_ - int(nms * 0.6)) : y_ + int(nms * 0.6) + 1,
            max(0, x_ - nms) : x_ + nms + 1,
        ] = -1
    hits.sort(key=lambda h: h["box"][0])
    return hits


class ArrangeFlowRunner:
    """整备完整流程里除仓库整备以外的环节。"""

    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)

    @property
    def section(self) -> dict:
        return self.config.get("arrange_flow", {}) or {}

    # ------------------------------------------------------------------ 文件
    def pak_dir(self) -> Path:
        return Path(self.section.get("pak_dir") or DEFAULT_PAK_DIR)

    def pak_backup_dir(self) -> Path:
        return self.pak_dir() / (self.section.get("pak_backup_dir") or DEFAULT_PAK_BACKUP)

    def pak_files(self) -> list[str]:
        return list(self.section.get("pak_files") or DEFAULT_PAK_FILES)

    def move_paks_out(self) -> list[str]:
        """把两个 pak 移到 Paks\\新建文件夹（没有就新建）。返回已移动的文件名"""
        src_dir = self.pak_dir()
        dst_dir = self.pak_backup_dir()
        if not src_dir.is_dir():
            raise ArrangeFlowError(f"pak 目录不存在: {src_dir}")
        dst_dir.mkdir(parents=True, exist_ok=True)
        moved = []
        for name in self.pak_files():
            src, dst = src_dir / name, dst_dir / name
            if dst.exists() and not src.exists():
                self.log(f"[flow] {name} 已在备份目录，跳过")
                continue
            if not src.exists():
                raise ArrangeFlowError(f"缺少 pak 文件: {src}")
            if dst.exists():
                dst.unlink()
            shutil.move(str(src), str(dst))
            moved.append(name)
            self.log(f"[flow] 已移出 {name} → {dst_dir}")
        return moved

    def move_paks_back(self) -> list[str]:
        """把备份目录里的 pak 移回原目录。返回已移回的文件名"""
        src_dir = self.pak_dir()
        dst_dir = self.pak_backup_dir()
        moved = []
        for name in self.pak_files():
            src, dst = dst_dir / name, src_dir / name
            if dst.exists() and not src.exists():
                self.log(f"[flow] {name} 已在原目录，跳过")
                continue
            if not src.exists():
                raise ArrangeFlowError(f"备份目录缺少 pak 文件: {src}")
            shutil.move(str(src), str(dst))
            moved.append(name)
            self.log(f"[flow] 已移回 {name} → {src_dir}")
        return moved

    # ------------------------------------------------------------------ 通用
    def _ocr(self, window, fast: bool = False):
        cancel.check()
        return self.reader.ocr(window, fast=fast)

    @staticmethod
    def _text(lines) -> str:
        from arrange import normalize

        return "".join(normalize(line.text) for line in lines)

    @staticmethod
    def _find(lines, keyword: str, min_score: float = 0.6):
        from arrange import normalize

        best = None
        for line in lines or []:
            text = normalize(line.text)
            if keyword in text and (best is None or line.score > best.score):
                best = line
        return best if (best is not None and best.score >= min_score) else best

    # ------------------------------------------------------------------ WeGame
    def close_overlay_windows(self, main_window) -> int:
        """关掉盖住 WeGame 右下角（「启动」右侧「⋮」）的浮窗，返回关掉的数量。

        实测（2026-12-27）：对局结束后 WeGame 会弹「对局教练」战绩浮窗（**独立窗口**，
        标题栏显示「对局教练... 12-27 04:18-04:26」，内容含 弹出价值/本次盈亏/撤离率/
        场次/时长/击杀数，底部「WeGame官方助手」），它正好盖住「⋮」，
        导致 open_pkg_manager 点不到菜单。

        只对「盖住 ⋮ 那个点」且「OCR 命中浮窗关键词」的窗口动手，
        资源包管理窗口（标题含「资源包管理」）会被排除，避免误关。
        """
        mx, my, mw, mh = winutil.client_rect(main_window.hwnd)
        if mw <= 0 or mh <= 0:
            return 0
        px = mx + int(mw * MENU_DOT_RATIO[0])
        py = my + int(mh * MENU_DOT_RATIO[1])
        closed = 0
        for win in winutil.list_windows():
            if win.hwnd == main_window.hwnd:
                continue
            title = (win.title or "").strip()
            if "资源包管理" in title:
                continue
            proc = (win.process_name or "").lower()
            if not any(k in proc for k in ("browser.exe", "wegame.exe")):
                continue
            wx, wy, ww, wh = winutil.client_rect(win.hwnd)
            if ww <= 0 or wh <= 0:
                continue
            # 只看真正盖住「⋮」那个点的窗口
            if not (wx <= px <= wx + ww and wy <= py <= wy + wh):
                continue
            try:
                _img, lines = self.reader.ocr(win)
            except Exception as exc:
                self.log(f"[flow] 浮窗 OCR 失败 hwnd={win.hwnd}: {exc}")
                continue
            text = self._text(lines)
            hit = [k for k in OVERLAY_KEYWORDS if k in text]
            if not hit:
                continue
            self.log(
                f"[flow] 关闭遮挡浮窗「{title or proc}」hwnd={win.hwnd} 命中 {hit}"
            )
            winutil.close_window(win.hwnd)
            closed += 1
            time.sleep(0.6)
        if closed:
            winutil.activate(main_window.hwnd)
            time.sleep(0.8)
        return closed

    def wait_wegame_launch_button(self, window, timeout: float = 90.0):
        """等 WeGame 右下角出现「启动」按钮（游戏退出中可能要几秒）。返回 OcrLine"""
        deadline = time.time() + timeout
        last_overlay_check = 0.0
        while time.time() < deadline:
            cancel.check()
            if time.time() - last_overlay_check > 4.0:
                last_overlay_check = time.time()
                self.close_overlay_windows(window)
            try:
                _image, lines = self._ocr(window)
            except Exception as exc:
                self.log(f"[flow] WeGame OCR 失败: {exc}")
                time.sleep(1.5)
                continue
            line = self._find(lines, "启动", min_score=0.8)
            text = self._text(lines)
            if line is not None and "游戏退出中" not in text and "清理中" not in text:
                self.log(f"[flow] WeGame「启动」按钮已就绪 @({line.cx:.0f},{line.cy:.0f})")
                return line
            time.sleep(1.5)
        raise ArrangeFlowError("等待 WeGame「启动」按钮超时")

    @staticmethod
    def _load_menu_dot_template():
        path = TPL_DIR / MENU_DOT_TEMPLATE
        try:
            data = np.fromfile(str(path), dtype=np.uint8)
            return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
        except Exception:
            return None

    def _match_menu_dot(self, image):
        """模板匹配 WeGame 右下角「⋮」圆钮。返回 (cx, cy, score) 或 None"""
        tpl = self._load_menu_dot_template()
        if tpl is None:
            self.log(f"[flow] 缺少「⋮」模板: {TPL_DIR / MENU_DOT_TEMPLATE}")
            return None
        W, H = image.size
        x0f, x1f, y0f, y1f = MENU_DOT_ROI
        x0, x1 = int(W * x0f), int(W * x1f)
        y0, y1 = int(H * y0f), int(H * y1f)
        gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
        roi = gray[y0:y1, x0:x1]
        best_score, best_center = -1.0, None
        for scale in MENU_DOT_SCALES:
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
                best_score = float(mx)
                best_center = (x0 + loc[0] + tw / 2.0, y0 + loc[1] + th / 2.0)
        if best_center is None:
            return None
        return best_center[0], best_center[1], best_score

    @staticmethod
    def _find_start_pill(image):
        """在 WeGame 窗口底部找橙色「启动」胶囊。返回 (x0, x1, cy) 或 None"""
        W, H = image.size
        rgb = np.asarray(image.convert("RGB")).astype(np.int32)
        y_lo, x_lo = int(H * 0.86), int(W * 0.50)
        sub = rgb[y_lo:, x_lo:]
        r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
        orange = (r > 200) & (g > 120) & (b < 160) & (r - b > 80)
        mask = orange.astype(np.uint8)
        if int(mask.sum()) < 200:
            return None
        n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
        if n <= 1:
            return None
        best = max(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_AREA])
        x, y, w, h, _area = stats[best]
        if w < W * 0.08 or h < H * 0.02:
            return None
        return float(x_lo + x), float(x_lo + x + w - 1), float(y_lo + y + h / 2.0)

    def _menu_dot_candidates(self, image, start) -> list[tuple[str, float, float]]:
        """「⋮」候选点击点，按可靠性排序：
        模板匹配 → 启动胶囊定位 → 窗口比例 → 右下固定边距 → 旧固定偏移（兜底）。"""
        W, H = image.size
        cands: list[tuple[str, float, float]] = []
        seen: list[tuple[float, float]] = []

        def add(name: str, x: float, y: float) -> None:
            x = float(np.clip(x, 0, W - 1))
            y = float(np.clip(y, 0, H - 1))
            if any(abs(x - sx) < 8 and abs(y - sy) < 8 for sx, sy in seen):
                return
            seen.append((x, y))
            cands.append((name, x, y))

        hit = self._match_menu_dot(image)
        if hit is not None:
            cx, cy, score = hit
            if score >= MENU_DOT_THRESHOLD:
                self.log(f"[flow] 模板匹配「⋮」@({cx:.0f},{cy:.0f}) score={score:.2f}")
                add(f"模板匹配 score={score:.2f}", cx, cy)
            else:
                self.log(
                    f"[flow] 模板匹配「⋮」最高分 {score:.2f} 低于阈值 {MENU_DOT_THRESHOLD}，改用其他候选"
                )
        pill = self._find_start_pill(image)
        if pill is not None:
            px0, px1, pcy = pill
            add("启动胶囊定位", px1 + (px1 - px0) * MENU_PILL_DX_RATIO, pcy)
        add("窗口比例", W * MENU_DOT_RATIO[0], H * MENU_DOT_RATIO[1])
        add("右下边距", W - MENU_DOT_MARGIN[0], H - MENU_DOT_MARGIN[1])
        if start is not None:
            dx, dy = MENU_DOT_LEGACY_OFFSET
            add("旧固定偏移", start.cx + dx, start.cy + dy)
        return cands

    def _check_pkg_menu(self, window):
        """OCR 确认 WeGame 菜单里是否已出现「游戏资源包管理」，返回该行或 None"""
        try:
            _img, lines = self._ocr(window)
        except Exception as exc:
            self.log(f"[flow] 菜单 OCR 失败: {exc}")
            return None
        return self._find(lines, "游戏资源包管理", min_score=0.6)

    def open_pkg_manager(self, window, timeout: float = 45.0):
        """点「启动」按钮右侧常驻的「⋮」→ 点「游戏资源包管理」。返回资源包管理窗口。

        实测（2026-12-27，16:10 窗口 1916x1076）：「⋮」是**常驻**按钮（灰圆盘 + 三白点，
        直径约 81px，中心 @(1841,1000)，距右 75 / 距底 76），不依赖鼠标悬停。
        旧实现用「启动」OCR 中心 + 固定像素偏移 (+226,-22)，只在 1916x1076 的窗口标定过；
        换到更小的 WeGame 窗口（失败日志 启动@(1397,850) → 窗口约 1659x914）后偏移不随
        窗口缩放，落点距圆心约 36px > 圆钮半径约 35px，刚好点在圆钮外，菜单弹不出来，
        而且旧循环重试点的还是同一个坐标。

        现在按候选点依次点击，每次点击后 OCR 确认菜单出现「游戏资源包管理」才算成功，
        没出现就换下一个候选；全部候选失败且未超时才进入下一轮重试。
        """
        # 对局结束后可能弹「对局教练」战绩浮窗盖住「⋮」，先清掉
        self.close_overlay_windows(window)
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(window)
            except Exception as exc:
                self.log(f"[flow] WeGame OCR 失败: {exc}")
                time.sleep(1.0)
                continue
            W, H = image.size
            start = self._find(lines, "启动", min_score=0.8)
            candidates = self._menu_dot_candidates(image, start)
            self.log(
                f"[flow] WeGame 窗口 {W}x{H}，「⋮」候选: "
                + " / ".join(f"{name}@({x:.0f},{y:.0f})" for name, x, y in candidates)
            )
            for name, px, py in candidates:
                if time.time() >= deadline:
                    break
                cancel.check()
                self.log(f"[flow] 点击「启动」右侧「⋮」@({px:.0f},{py:.0f})（{name}）")
                winutil.click_client(window.hwnd, px, py)
                time.sleep(1.2)
                item = self._check_pkg_menu(window)
                if item is not None:
                    self.log(f"[flow] 点击「游戏资源包管理」@({item.cx:.0f},{item.cy:.0f})")
                    winutil.click_client(window.hwnd, item.cx, item.cy)
                    time.sleep(1.5)
                    return self.find_pkg_window()
                self.log(f"[flow] 候选「{name}」点击后未见「游戏资源包管理」菜单")
                # 菜单没弹：可能是浮窗又盖上来了，清一次再试下一个候选
                if self.close_overlay_windows(window):
                    self.log("[flow] 已清理遮挡浮窗，继续尝试")
                time.sleep(0.3)
            time.sleep(0.6)
        raise ArrangeFlowError("WeGame 菜单里没找到「游戏资源包管理」")

    def find_pkg_window(self, timeout: float = 15.0):
        """找资源包管理器窗口（独立窗口，标题含「资源包管理」）"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            for win in winutil.list_windows():
                if "资源包管理" in (win.title or ""):
                    return win
            time.sleep(0.8)
        raise ArrangeFlowError("没找到「资源包管理」窗口")

    def delete_map_package(self, pkg_window, name: str = "烽火地带-长弓溪谷", timeout: float = 30.0):
        """资源包管理器：悬停目标地图行 → 点出现的垃圾桶图标 → 确认「确定」→ 关掉管理器窗口。

        实测（2026-12-27）确认框布局（窗口 900x945）：
            「是否确定删除资源包」标题  @(313,392)  score 0.85
            「确定」橙色按钮          @(458,570)  score 0.67
            「取消」灰色按钮          @(689,570)  score 0.66
        旧代码用 `_find(lines, "确定")` 取 **score 最高**的行 → 选中标题文字（0.85 > 0.67），
        点到 (313,392) 而不是按钮，删除根本没发生，随后 wait_cleanup_done 看到「启动」
        就直接点了启动。必须用 `_find_short`（排除长句）+ 位置约束。
        """
        ticket = self._ticket()
        _image, lines = self._ocr(pkg_window)
        target = self._find(lines, name, min_score=0.6)
        if target is None:
            raise ArrangeFlowError(f"资源包管理器里没找到「{name}」")
        before = np.asarray(_image.convert("L"), dtype=np.float32)
        winutil.move_client(pkg_window.hwnd, target.cx, target.cy)
        time.sleep(1.0)
        after_img = winutil.capture_client(pkg_window.hwnd)
        after = np.asarray(after_img.convert("L"), dtype=np.float32)
        diff = np.abs(after - before)
        ys, xs = np.where(diff > 25)
        if len(xs) == 0:
            raise ArrangeFlowError(f"悬停「{name}」后没有出现删除图标")
        # 删除图标出现在该行右侧：取同一水平带里最靠右的变化块
        band = (ys >= target.top - 10) & (ys <= target.bottom + 40)
        if band.any():
            xs, ys = xs[band], ys[band]
        idx = int(np.argmax(xs))
        dx, dy = float(xs[idx]), float(ys[idx])
        self.log(f"[flow] 点击「{name}」删除图标 @({dx:.0f},{dy:.0f})")
        winutil.click_client(pkg_window.hwnd, dx, dy)
        time.sleep(1.0)
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            _img2, lines2 = self._ocr(pkg_window)
            text = self._text(lines2)
            if "是否确定删除资源包" in text or "确定删除" in text:
                W, H = _img2.size
                # 关键：_find_short 只认短按钮文本（长度<=len+2），标题长句会被排除；
                # 再加 y 范围约束（确认框按钮实测 cy/H≈0.60）
                btn = ticket._find_short(
                    lines2, "确定", min_score=0.6, y_min=H * 0.45, y_max=H * 0.75
                )
                if btn is None:
                    time.sleep(0.8)
                    continue
                self.log(f"[flow] 点击「确定」删除资源包 @({btn.cx:.0f},{btn.cy:.0f})")
                winutil.click_client(pkg_window.hwnd, btn.cx, btn.cy)
                time.sleep(1.5)
                # 验证确认框真的消失了，否则说明还是点歪了
                for _ in range(4):
                    cancel.check()
                    _img3, lines3 = self._ocr(pkg_window)
                    if "是否确定删除资源包" not in self._text(lines3):
                        self.log("[flow] 确认框已消失，删除已提交")
                        self.close_pkg_window(pkg_window)
                        return True
                    time.sleep(0.8)
                raise ArrangeFlowError("点了「确定」但确认框没消失，删除未生效")
            time.sleep(0.8)
        raise ArrangeFlowError("删除资源包确认框没出现")

    def close_pkg_window(self, pkg_window) -> None:
        """关掉资源包管理器窗口（它会挡住 WeGame 主窗口的「启动」/「清理中」状态）"""
        self.log("[flow] 关闭资源包管理窗口")
        try:
            winutil.close_window(pkg_window.hwnd)
        except Exception as exc:
            self.log(f"[flow] 关闭资源包管理窗口失败: {exc}")
        time.sleep(1.2)

    def wait_cleanup_done(self, window, timeout: float = 300.0):
        """等 WeGame 从「清理中」变回「启动」。返回「启动」按钮行。

        关键：**必须先观察到「清理中」**才算删除真的生效。实测 04:35 点歪「确定」
        （点到标题文字）后删除没发生，3 秒后代码看到「启动」就直接点了，
        日志「是否见过清理中: False」。现在没见到「清理中」就只等，
        超过 25s 直接报错中止，绝不误点启动。
        """
        start = time.time()
        deadline = start + timeout
        seen_cleaning = False
        last_overlay_check = 0.0
        while time.time() < deadline:
            cancel.check()
            if time.time() - last_overlay_check > 6.0:
                last_overlay_check = time.time()
                self.close_overlay_windows(window)
            try:
                _image, lines = self._ocr(window)
            except Exception as exc:
                self.log(f"[flow] 等待清理 OCR 失败: {exc}")
                time.sleep(2.0)
                continue
            text = self._text(lines)
            if "清理中" in text:
                if not seen_cleaning:
                    self.log("[flow] 检测到「清理中」，等待清理完成")
                seen_cleaning = True
                time.sleep(2.0)
                continue
            launch = self._find(lines, "启动", min_score=0.8)
            if launch is not None and "游戏退出中" not in text:
                if not seen_cleaning:
                    # 还没见过「清理中」：删除可能没生效，绝不能点启动
                    waited = time.time() - start
                    if waited > 25:
                        raise ArrangeFlowError(
                            f"点「确定」后 {waited:.0f}s 仍未出现「清理中」，"
                            "删除资源包可能未生效，已中止（避免误点启动）"
                        )
                    time.sleep(1.5)
                    continue
                self.log(f"[flow] 清理完成，「启动」可用（耗时 {time.time() - start:.0f}s）")
                # 点「启动」前再清一次浮窗，避免点击落在浮窗上
                self.close_overlay_windows(window)
                return launch
            time.sleep(2.0)
        raise ArrangeFlowError("等待 WeGame 清理完成超时")


    # ------------------------------------------------------------------ 游戏内
    def _ticket(self):
        """复用制式套装跑图（ticket_run）的页面判定与点击工具，保证两套流程行为一致。"""
        from ticket_run import TicketRunRunner

        if getattr(self, "_ticket_runner", None) is None:
            self._ticket_runner = TicketRunRunner(self.config, self.log, self.reader)
        return self._ticket_runner

    def _refresh_game(self, game):
        """游戏切页时可能重建窗口（实测点「行前备战」后 hwnd 329904→460736），
        旧句柄 activate/click 都会失效，所以每轮都按进程名重新取一次窗口。"""
        fresh = self.reader.find_game()
        if fresh is not None and fresh.hwnd != game.hwnd:
            self.log(f"[flow] 游戏窗口已重建: hwnd {game.hwnd} → {fresh.hwnd}")
            game = fresh
        self.game = game
        return game

    def confirm_to_operator_page(self, game, timeout: float = 90.0) -> bool:
        """复刻跑券前段：大厅「行前备战」→ 地图「长弓溪谷」→「开始行动」→ 配装页。

        与跑券（ticket_run._confirm_and_deploy）的差别：
          1. 配装页**不点「制式套装」**，直接「确认配装」
          2. 到「请选择干员」**不选干员**，立即返回让上层 Alt+F4
          3. **去掉跑券的提前返回**：跑券见到「取消行动」（匹配倒计时）或入局提醒确认后
             画面 unknown 2.5s 就 return True，因为它后面还有 _wait_enter_match 兜底；
             整备流程没有兜底，**必须真的看到「请选择干员」才返回**，否则会在匹配
             倒计时阶段就 Alt+F4（04:14 实测就是这样退的）。
        """
        ticket = self._ticket()
        nav_deadline = time.time() + timeout

        # ---------- 1) 导航到配装页（对应 ticket_run._goto_plan_page，止于 loadout）
        last_action = 0.0
        while time.time() < nav_deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = ticket._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 导航 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if not lines:
                time.sleep(0.8)
                continue
            W, H = image.size
            text = ticket._text(lines)
            page = ticket._page(lines, image.size)
            now = time.time()
            if page == "op_select":
                self.log("[flow] 已在「请选择干员」页")
                return True
            if page == "loadout":
                self.log("[flow] 已到配装页（不点制式套装）")
                break
            if now - last_action < 1.1:
                time.sleep(0.35)
                continue
            if self._handle_activity_page(lines, image.size):
                last_action = time.time()
                continue
            if page == "hub":
                self.log("[flow] 处于行动基地漫游页，按 Tab 回到大厅主页")
                winutil.press_key("tab")
                last_action = now
                time.sleep(1.3)
                continue
            if page == "map_detail":
                target = ticket._find(lines, "开始行动", min_score=0.58)
                if target is not None:
                    ticket._click_line(game, target, "「开始行动」")
                    last_action = now
                    time.sleep(1.3)
                    continue
            if page == "map":
                target = ticket._find(
                    lines,
                    "长弓溪谷",
                    min_score=0.6,
                    y_min=H * 0.12,
                    y_max=H * 0.72,
                    x_min=W * 0.1,
                )
                if target is not None:
                    ticket._click_line(game, target, "地图「长弓溪谷」")
                    last_action = now
                    time.sleep(1.3)
                    continue
            if page == "nav_other":
                tab = ticket._find_short(
                    lines,
                    "开始游戏",
                    min_score=0.6,
                    y_max=H * 0.14,
                    x_min=W * 0.06,
                    x_max=W * 0.32,
                )
                if tab is not None:
                    ticket._click_line(game, tab, "顶部「开始游戏」")
                    last_action = now
                    time.sleep(1.5)
                    continue
            if page == "lobby":
                if "行前备战" in text:
                    target = ticket._find(
                        lines, "行前备战", min_score=0.58, y_min=H * 0.7
                    )
                    if target is not None:
                        ticket._click_line(game, target, "右下角「行前备战」")
                        last_action = now
                        time.sleep(1.5)
                        continue
                target = ticket._find_short(
                    lines,
                    "配装",
                    min_score=0.6,
                    y_min=H * 0.72,
                    x_min=W * 0.55,
                )
                if target is not None:
                    ticket._click_line(game, target, "「配装」")
                    last_action = now
                    time.sleep(1.5)
                    continue
            time.sleep(0.6)
        else:
            self.log("[flow] 未能导航到配装页（超时）")
            return False

        # ---------- 2) 确认配装 → 仍要继续 → 出发 → **必须等到「请选择干员」页**
        # 点过「出发」后切 fast OCR 抢时间：选干员页是限时的，早一帧看到就少一分错过风险
        confirm_clicked = False
        deployed = False
        matching_logged = False
        last_click = 0.0
        confirm_deadline = time.time() + max(timeout, 180.0)
        while time.time() < confirm_deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = ticket._ocr(game, fast=deployed)
            except Exception as exc:
                self.log(f"[flow] 配装确认 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if not lines:
                time.sleep(0.4)
                continue
            W, H = image.size
            page = ticket._page(lines, image.size)
            text = ticket._text(lines)
            now = time.time()
            if page == "op_select" or "请选择干员" in text:
                self.log("[flow] 已到「请选择干员」页（不选干员，立即 Alt+F4）")
                return True
            if "取消行动" in text:
                # 跑券在这里直接 return True；整备流程只记一次日志，继续等选干员页
                if not matching_logged:
                    self.log("[flow] 已发起行动（匹配倒计时中），继续等「请选择干员」页")
                    matching_logged = True
                time.sleep(0.4)
                continue
            if page == "entry_warning":
                warn = ticket._find_short(lines, "仍要继续", min_score=0.62)
                if warn is not None and now - last_click >= 1.2:
                    ticket._click_line(game, warn, "入局提醒「仍要继续」")
                    last_click = now
                    time.sleep(0.9)
                    continue
            elif page == "lobby":
                go = ticket._find_short(
                    lines, "出发", min_score=0.6, y_min=H * 0.72, x_min=W * 0.55
                )
                if go is not None and now - last_click >= 1.2:
                    ticket._click_line(game, go, "「出发」")
                    last_click = now
                    deployed = True
                    time.sleep(0.9)
                    continue
            elif not confirm_clicked:
                btn = ticket._find_short(
                    lines,
                    "确认配装",
                    min_score=0.6,
                    y_min=H * 0.75,
                    x_min=W * 0.55,
                )
                if btn is not None and now - last_click >= 1.2:
                    ticket._click_line(game, btn, "「确认配装」（不点制式套装）")
                    confirm_clicked = True
                    last_click = now
                    time.sleep(0.9)
                    continue
            time.sleep(0.4 if deployed else 0.5)
        self.log("[flow] 等「请选择干员」页超时（未看到该页面）")
        return False

    def _click(self, game, line, what: str) -> None:
        self.log(f"[flow] 点击{what}「{self._text([line])}」@({line.cx:.0f},{line.cy:.0f})")
        winutil.click_client(game.hwnd, line.cx, line.cy)
        time.sleep(0.9)

    def alt_f4_and_wait_exit(self, game, timeout: float = 60.0) -> None:
        """Alt+F4 退出游戏并等进程结束"""
        game = self._refresh_game(game)
        self.log("[flow] Alt+F4 退出游戏")
        winutil.activate(game.hwnd)
        winutil.press_alt_f4()
        deadline = time.time() + timeout
        retried = False
        while time.time() < deadline:
            cancel.check()
            from launcher import Launcher  # 复用窗口查找

            cfg = self.config
            win = winutil.find_window(
                cfg.get("game_process_hint", ""), cfg.get("game_title_hint", "")
            )
            if win is None:
                self.log("[flow] 游戏窗口已关闭")
                time.sleep(2.0)
                return
            if not retried and time.time() - (deadline - timeout) > 8:
                retried = True
                self.log("[flow] 游戏仍在运行，再按一次 Alt+F4")
                try:
                    winutil.activate(game.hwnd)
                    winutil.press_alt_f4()
                except Exception:
                    pass
            time.sleep(1.0)
        raise ArrangeFlowError("Alt+F4 后游戏窗口一直没关")

    def _enter_fire_mode(self, game, lines, size) -> bool:
        """游玩页面（弹窗后）：点「前往游玩」进入游戏。返回是否点过。

        实测页面布局（2026-12-27 截图 + OCR，游戏 2560x1600）：
            「烽火地带」大标题     @(381,312)   frac(0.149,0.195)  左上角大标题
            「烽火地带」模式卡标签  @(751,1478)  frac(0.293,0.924)  第一张卡右下角小标签
            「前往游玩」          @(248,1468)  frac(0.097,0.917)  第一张卡，绿色高亮=已选中
            「全面战场/黑潮爆破/红鼠窝竞技场」在右侧三张卡

        旧实现的 bug：照搬 `launcher._switch_to_fire_mode`，算出「已选中」
        （|248-751|=503 < 0.22W=563）就 `return False`。但 launcher 收到 False 后
        会接着走 `go = find_line("前往游玩")` 去点它，我的调用方没有这一步 →
        "已选中"等于"什么都不做"，实测弹窗后 30 秒零点击（13:49 日志）。
        """
        ticket = self._ticket()
        W, H = size
        go = ticket._find(lines, "前往游玩", min_score=0.6)
        if go is not None:
            self._click(game, go, "「前往游玩」")
            time.sleep(3.0)
            return True
        # 兜底：认不出「前往游玩」但有模式卡标签 → 点模式卡切换
        fire = ticket._find(lines, "烽火地带", min_score=0.6, y_min=H * 0.8)
        if fire is not None:
            self._click(game, fire, "模式卡「烽火地带」")
            time.sleep(2.0)
            return True
        return False

    def confirm_undownloaded_popups(self, game, timeout: float = 180.0, expect: int = 2) -> int:
        """启动后弹窗「存在未下载的资源，无法重连入局。」**共弹 expect 次（默认 2 次）**，
        逐个点「确认」。返回点掉的弹窗数量。

        顺序（用户确认）：
            弹窗1 → **模式选择页点「烽火地带」/「进入游戏」** → 弹窗2 → 才轮到按 Tab 回主页

        坑1：底部 Tab 提示在**第一次弹窗点完后就已经存在**，绝不能拿它当"弹窗处理完了"
             的信号 —— 否则第二次弹窗会被漏点。
        坑2：原实现 `while clicked < expect` 在弹窗真的只弹 1 次时会干等满 timeout。
             所以没点满就继续等，但最多 30s 无新弹窗就放行。
        坑3：模式选择页必须走 `launcher._switch_to_fire_mode` 那套判定（「烽火地带」只在
             左下角 y>0.8H，且要跟「前往游玩」比水平距离），不能只 grep「烽火地带」文字。
        """
        ticket = self._ticket()
        deadline = time.time() + timeout
        clicked = 0
        entered = False
        enter_game_clicks = 0
        mode_clicks = 0
        last_mode = 0.0
        quiet_since = 0.0
        last_activity = 0.0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 弹窗 OCR 失败: {exc}")
                time.sleep(1.0)
                continue
            W, H = image.size
            text = self._text(lines)
            # 1) 弹窗优先
            if "存在未下载的资源" in text or "无法重连入局" in text:
                btn = self._find(lines, "确认", min_score=0.6)
                if btn is not None:
                    self._click(game, btn, "弹窗「确认」")
                    clicked += 1
                    quiet_since = 0.0
                    self.log(f"[flow] 已确认未下载资源弹窗 {clicked}/{expect}")
                    time.sleep(1.5)
                    continue
            # 1.5) 全屏活动页（底部「⎵ 继续」）→ 空格关掉
            if time.time() - last_activity > 6 and self._handle_activity_page(
                lines, image.size
            ):
                last_activity = time.time()
                continue
            # 2) 模式详情弹窗「进入游戏」
            if clicked and enter_game_clicks < 2:
                detail = ticket._find(lines, "进入游戏", min_score=0.7)
                if detail is not None:
                    self._click(game, detail, "模式详情「进入游戏」")
                    enter_game_clicks += 1
                    entered = True
                    quiet_since = 0.0
                    time.sleep(2.5)
                    continue
            # 3) 游玩页面：点「前往游玩」进入游戏（间隔 8s 防止重复点，launcher 用 15s）
            if clicked and mode_clicks < 3 and time.time() - last_mode > 8:
                if self._enter_fire_mode(game, lines, image.size):
                    mode_clicks += 1
                    last_mode = time.time()
                    entered = True
                    quiet_since = 0.0
                    continue
            if clicked < expect:
                # 还没点满：**必须继续等下一次弹窗**，不能因为底部有 Tab 提示就返回
                if not quiet_since:
                    quiet_since = time.time()
                elif time.time() - quiet_since > 30:
                    self.log(
                        f"[flow] 弹窗只出现 {clicked}/{expect} 次，30s 无新弹窗，按已处理完继续"
                    )
                    return clicked
                time.sleep(1.0)
                continue
            # 弹窗已点满：确认进过烽火地带，最多再等 12s
            if entered:
                self.log(
                    f"[flow] 弹窗 {clicked}/{expect} 次已处理并进入「烽火地带」，交给 Tab 回主页"
                )
                return clicked
            if not quiet_since:
                quiet_since = time.time()
            elif time.time() - quiet_since > 12:
                self.log(
                    f"[flow] 弹窗 {clicked}/{expect} 次已处理，未见模式选择页，交给 Tab 回主页"
                )
                return clicked
            time.sleep(1.0)
        return clicked

    def tab_to_lobby(self, game, timeout: float = 60.0) -> bool:
        """点完「存在未下载的资源」弹窗后，按 Tab 回到大厅主页（等「行前备战」出现）。

        登录/重连后游戏**固定**会先落在一个需要按 Tab 的页面（底部中央有 Tab 提示），
        `launcher._drive_to_teqin` 就是靠「底部 tab 字样 / 返回大厅 / 进入特勤处」判定。

        旧实现有两个错：
          1. 只在识别到「行动基地/研发部门/医疗部门」时才按 Tab —— 登录后那个页面不含这些词，
             于是一次都不按，干等到超时；
          2. 把「开始游戏」当成主页标志 —— 它在顶部导航栏，行动基地等页面也有，
             会误判成"已在主页"直接返回。
        现在：主页只认右下角「行前备战」，否则周期性按 Tab（复用 launcher 的信号 + 兜底）。
        """
        from arrange import normalize

        deadline = time.time() + timeout
        pressed = 0.0
        last_activity = 0.0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 主页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            # 主页标志：右下角绿色「行前备战」按钮（实测 frac≈0.86,0.90），主页独有
            if "行前备战" in text:
                btn = self._find(lines, "行前备战", min_score=0.6)
                if btn is not None and btn.cx > W * 0.70 and btn.cy > H * 0.78:
                    self.log("[flow] 已在主页（右下角「行前备战」可见）")
                    return True
            now = time.time()
            if now - last_activity > 6 and self._handle_activity_page(lines, image.size):
                last_activity = now
                continue
            if now - pressed > 3.0:
                hint = self._find(lines, "返回大厅", min_score=0.6) or self._find(
                    lines, "进入特勤处", min_score=0.6
                )
                tab_hint = any(
                    "tab" in normalize(line.text).lower() and line.cy > H * 0.86
                    for line in lines
                )
                reason = (
                    "页面提示"
                    if hint is not None
                    else "底部Tab提示"
                    if tab_hint
                    else "不在主页兜底"
                )
                self.log(f"[flow] 按 Tab 回主页（{reason}）")
                winutil.press_key("tab")
                pressed = now
                time.sleep(2.5)
                continue
            time.sleep(0.8)
        self.log("[flow] 按 Tab 回主页超时")
        return False

    @staticmethod
    def _find_download_button(lines, W: float, H: float):
        """找长弓溪谷右侧面板的下载按钮。返回 OcrLine 或 None。

        实测（2026-12-27，游戏 2560x1600）：按钮文字是 **「± 16647.7MB」**
        —— `↓` 下载图标被 OCR 识别成 `±`，后面跟资源包大小，**整行没有「下载」二字**，
        位置 @(2207,857) frac(0.862, 0.535)，在右侧「常规行动」面板内。
        旧代码 `if "下载" in text` 永远不成立，于是掉到 else 反复点右侧面板标题
        「长弓溪谷-常规」@(2062,313)，点它没反应 → 死循环。

        **数字绝不写死**：版本更新后包体大小会变（也可能从 MB 变成 GB），
        所以用正则 `\\d[\\d,.]*\\s*(MB|GB)` 匹配任意大小，兼容千分位/小数位/无空格。
        位置约束（右侧面板 cx>0.72W、cy 在 0.40H~0.70H）用来排除页面别处的容量数字。
        多个候选时取 cy 最大（最靠下）的那个 —— 下载按钮在面板底部。
        """
        import re

        size_re = re.compile(r"\d[\d,.]*\s*(?:MB|GB)", re.IGNORECASE)
        for line in lines:
            if "下载" in line.text:
                return line
        candidates = [
            line
            for line in lines
            if size_re.search(line.text)
            and line.cx > W * 0.72
            and H * 0.40 < line.cy < H * 0.70
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda line: line.cy)

    def goto_prepare_and_download(self, game, timeout: float = 120.0) -> bool:
        """主页点「行前备战」→ 选「长弓溪谷」→ 详情页点下载按钮（文字形如「± 16647.7MB」）"""
        deadline = time.time() + timeout
        last = 0.0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 行前备战 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            now = time.time()
            # 1) 下载按钮最优先（认「下载」文字或「数字+MB」且在右侧面板）
            btn = self._find_download_button(lines, W, H)
            if btn is not None and now - last > 1.2:
                self._click(game, btn, f"长弓溪谷下载按钮「{btn.text.strip()}」")
                return True
            if "行前备战" in text and now - last > 1.2:
                # 「行前备战」是右下角绿色大按钮（实测 frac≈0.86,0.90），加位置约束防止误点顶部导航
                item = self._find(lines, "行前备战", min_score=0.6)
                if item is not None and item.cx > W * 0.70 and item.cy > H * 0.78:
                    self._click(game, item, "右下角「行前备战」")
                    last = now
                    continue
            # 2) 地图列表页才点「长弓溪谷」；进了详情页（右侧面板有「常规行动」）就别再点标题
            if (
                "长弓溪谷" in text
                and "常规行动" not in text
                and "机密行动" not in text
                and now - last > 1.2
            ):
                item = self._find(lines, "长弓溪谷", min_score=0.6)
                if item is not None:
                    self._click(game, item, "地图「长弓溪谷」")
                    last = now
                    continue
            time.sleep(0.6)
        return False

    def enter_warehouse(self, game, timeout: float = 60.0) -> bool:
        """点下载按钮后从地图页点顶部「仓库」进仓库。

        实测（2026-12-27）：整备全流程点「仓库」后页面已切到仓库，但可能盖一条通知：
            「检测到您近期的对局服务器异常…丢失的物资在两小时内会通过邮件补发…在此之前可以正常入局。」
            「确认」@(1293,981) frac(0.50,0.61) score 0.65
        不点掉它，arrange.ensure_warehouse 认不出仓库页（只会按 Space），60s 后超时。
        「整备（测试）」不会出现该通知，所以只在整备全流程里调用。
        """
        ticket = self._ticket()
        deadline = time.time() + timeout
        last_click = 0.0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 进仓库 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            # 0) 全屏活动页（底部「⎵ 继续」）→ 空格关掉
            if self._handle_activity_page(lines, image.size):
                continue
            # 1) 通知弹窗优先：点「确认」（y 约束排除正文里的同名文字）
            if any(k in text for k in WAREHOUSE_NOTICE_KEYWORDS):
                btn = ticket._find_short(
                    lines, "确认", min_score=0.6, y_min=H * 0.45, y_max=H * 0.75
                )
                if btn is not None and time.time() - last_click > 1.2:
                    self.log(
                        f"[flow] 点击「对局服务器异常」通知「确认」@({btn.cx:.0f},{btn.cy:.0f})"
                    )
                    winutil.click_client(game.hwnd, btn.cx, btn.cy)
                    last_click = time.time()
                    time.sleep(1.2)
                    continue
            # 2) 已在仓库页
            if (
                "装备价值" in text
                or "整理仓库" in text
                or ("安全箱" in text and "仓库" in text)
            ):
                self.log("[flow] 已进入仓库页")
                self.game = game
                return True
            # 3) 点顶部「仓库」导航
            if time.time() - last_click > 3.0:
                tab = ticket._find_short(
                    lines,
                    "仓库",
                    min_score=0.74,
                    x_min=W * 0.08,
                    x_max=W * 0.30,
                    y_max=H * 0.14,
                )
                if tab is not None:
                    self.log(f"[flow] 点击顶部「仓库」@({tab.cx:.0f},{tab.cy:.0f})")
                    winutil.click_client(game.hwnd, tab.cx, tab.cy)
                    last_click = time.time()
                    time.sleep(1.2)
                    continue
            time.sleep(0.6)
        self.log("[flow] 进入仓库页超时")
        return False

    @staticmethod
    def download_icon_present(image) -> bool:
        """右上角是否还有绿色下载图标"""
        W, H = image.size
        box = (int(W * 0.92), int(H * 0.02), int(W * 0.985), int(H * 0.085))
        sub = np.asarray(image.crop(box).convert("RGB"), dtype=np.int32)
        r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
        green = (g - r > 25) & (g - b > 15)
        return float(green.mean()) > 0.02

    def wait_download_done(self, game, timeout: float = 3600.0) -> bool:
        """等右上角绿色下载图标消失（资源包下载中）"""
        self.log("[flow] 等待右上角下载图标消失")
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image = winutil.capture_client(game.hwnd)
            except Exception as exc:
                self.log(f"[flow] 下载检测截图失败: {exc}")
                time.sleep(3.0)
                continue
            if not self.download_icon_present(image):
                self.log("[flow] 下载图标已消失")
                return True
            time.sleep(5.0)
        return False

    def esc_to_battlefield_and_reconnect(self, game, timeout: float = 120.0) -> bool:
        """按 Esc 打开模式菜单 → 点左侧「全面战场」→ 点「重连入局」。

        实测（2026-12-27 14:29）：整备结束时游戏停在仓库页，此时按 Esc **只会回到大厅主页**，
        不会弹菜单；必须在主页**再按一次 Esc** 才出现左侧模式菜单
        （烽火地带/全面战场/黑潮爆破/黑鹰坠落，2560x1600 下「全面战场」@(235,593) frac(0.092,0.371)）。
        旧实现只在开头按一次 Esc，之后干等 120s 零点击（14:30 用户手动 Esc 才看到菜单）。
        另外旧实现匹配到「再次加入对局」时仍去找「重连入局」文字，找不到就不点，这里一并修掉。
        """
        game = self._refresh_game(game)
        winutil.activate(game.hwnd)
        ticket = self._ticket()
        deadline = time.time() + timeout
        last_esc = 0.0
        last_mode_click = 0.0
        esc_count = 0
        mode_clicks = 0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 菜单 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            now = time.time()
            # 0) 全屏活动页（底部「⎵ 继续」）→ 空格关掉
            if self._handle_activity_page(lines, image.size):
                continue
            # 1) 「重连入局」/「再次加入对局」弹窗
            if "重连入局" in text or "再次加入对局" in text:
                btn = ticket._find_short(
                    lines, "重连入局", min_score=0.6
                ) or ticket._find_short(lines, "再次加入对局", min_score=0.6)
                if btn is not None and now - last_mode_click > 1.2:
                    self._click(game, btn, "「重连入局」")
                    return True
            # 2) 左侧模式菜单「全面战场」
            if "全面战场" in text and now - last_mode_click > 3.0:
                item = ticket._find_short(
                    lines, "全面战场", min_score=0.6, x_max=W * 0.35
                )
                if item is not None:
                    self._click(game, item, "菜单「全面战场」")
                    last_mode_click = now
                    mode_clicks += 1
                    time.sleep(1.2)
                    continue
            # 3) 菜单没出现（仓库页第一次 Esc 只回主页）→ 周期性再按 Esc
            if (
                now - last_esc > 2.5
                and now - last_mode_click > 6.0
                and esc_count < 10
                and mode_clicks < 3
            ):
                esc_count += 1
                last_esc = now
                self.log(f"[flow] 按 Esc 打开模式菜单（第{esc_count}次）")
                winutil.press_key("escape")
                time.sleep(1.2)
                continue
            time.sleep(0.7)
        self.log("[flow] 未能在 Esc 菜单里完成「全面战场」→「重连入局」")
        return False

    def _handle_activity_page(self, lines, size) -> bool:
        """全屏活动页（底部中央「⎵ 继续」）→ 按空格关掉；返回 True 表示刚按了空格"""
        from ticket_run import activity_continue_hint

        if not activity_continue_hint(lines, size):
            return False
        self.log("[flow] 底部出现「继续」→ 按空格（全屏活动页）")
        winutil.press_key("space")
        time.sleep(2.0)
        return True

    def _space_back_to_lobby(self, game, timeout: float = 60.0) -> bool:
        """每 5 秒按一次空格（最多 timeout 秒）退到大厅主页。

        空格跳过结算/活动/通行证等页面；回到大厅后可能停在：
          * 大厅主页（行前备战）→ 成功；
          * 行动基地（hub，特勤处/部门页）→ 按 Tab 回大厅；
          * 「开始游戏」页（非烽火地带模式）→ 按 ESC 打开模式菜单，点「烽火地带」回主页；
          * ESC 模式菜单（烽火地带/全面战场/黑潮爆破/黑鹰坠落）→ 点「烽火地带」。
        所有页面判断/点击都用 OCR 文字定位，不写死坐标。
        """
        ticket = self._ticket()
        deadline = time.time() + timeout
        next_space = time.time() + 5
        next_esc = 0.0
        next_click = 0.0
        last_tab = 0.0
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 回主页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if lines:
                page = ticket._page(lines, image.size)
                text = self._text(lines)
                now = time.time()
                if page == "lobby":
                    self.log("[flow] 已回到大厅主页")
                    return True
                if page == "hub":
                    if now - last_tab > 1.4:
                        self.log("[flow] 处于行动基地漫游页，按 Tab 回到大厅主页")
                        winutil.press_key("tab")
                        last_tab = now
                        time.sleep(1.0)
                    continue
                fire = self._find_firezone_card(lines, image.size)
                if fire is not None:
                    if now >= next_click:
                        ticket._click_line(game, fire, "模式菜单「烽火地带」")
                        next_click = now + 5.0
                        time.sleep(1.2)
                    continue
                if "开始行动" in text and any(
                    k in text for k in ("军械库", "特战干员", "载具")
                ):
                    if self._is_other_mode_start_page(lines, image.size):
                        if now >= next_esc:
                            self.log(
                                "[flow] 「开始游戏」页（非烽火地带模式），按 ESC 打开模式菜单"
                            )
                            winutil.press_key("escape")
                            next_esc = now + 2.5
                            time.sleep(1.0)
                        continue
                    self.log("[flow] 已在烽火地带大厅（开始游戏页）")
                    return True
                if now >= next_space:
                    self.log("[flow] 未识别到主页，按空格跳过当前页面")
                    winutil.press_key("space")
                    next_space = now + 5.0
            time.sleep(0.8)
        self.log(f"[flow] 按空格回主页超时（{timeout:g} 秒）")
        return False

    @staticmethod
    def _find_firezone_card(lines, size):
        """ESC 模式菜单左侧的「烽火地带」卡片（同列还有 全面战场/黑潮爆破/黑鹰坠落）"""
        from arrange import normalize

        W, H = size

        def in_left(line) -> bool:
            return W * 0.02 < line.cx < W * 0.36 and H * 0.08 < line.cy < H * 0.68

        fire = None
        others = 0
        for line in lines:
            if not in_left(line):
                continue
            t = normalize(line.text)
            if "烽火地带" in t and fire is None:
                fire = line
            elif any(k in t for k in ("全面战场", "黑潮爆破", "黑鹰坠落")):
                others += 1
        return fire if (fire is not None and others >= 1) else None

    @staticmethod
    def _is_other_mode_start_page(lines, size) -> bool:
        """「开始游戏」页（非烽火地带模式）：右下是 攻防/全面战场/黑潮爆破 等 + 开始行动"""
        from arrange import normalize

        W, H = size
        text = "".join(normalize(line.text) for line in lines)
        if "开始行动" not in text or "行前备战" in text:
            return False
        if not any(k in text for k in ("军械库", "特战干员", "载具")):
            return False
        return any(
            any(k in normalize(line.text) for k in ("全面战场", "黑潮爆破", "黑鹰坠落", "攻防"))
            for line in lines
            if line.cx > W * 0.55 and line.cy > H * 0.55
        )

    def wait_normal_then_down(self, game, account: dict | None, timeout: float = 180.0) -> bool:
        """重连入局后等真正进图 → 直接视角下压 + V 自倒 → 放弃战斗（复用跑券，不扣子弹）。

        跑券进图后的顺序是 _wait_enter_match → _dump_safe_ammo（按 Tab 等「本局收获」出现
        作为局内就绪屏障）→ _down_self_and_wait → _abandon_match。整备流程按用户要求
        **跳过扣子弹**，所以这里自己等局内 HUD 出现，再直接调跑券的 `_down_self_and_wait`
        （下移鼠标 + 按 V 自倒）和 `_abandon_match`。

        旧实现用 fast OCR 等「普通」：实测（2026-12-27 14:44 局内截图）fast OCR 只认出 4 行，
        左上角那个很小的「普通」标签（@(70,37) score 0.57）直接漏检 → 进图后一直等到取消。
        现在改用完整 OCR，认局内 HUD 信号：左上角「普通」标签 / 血量「xx/100」/「等待救援」/
        跑券的 IN_GAME_KEYWORDS。

        返回："result" = 等待期间出现「撤离失败」结算页（算成功，调用方直接 Alt+F4 退出）；
        "done" = 正常放弃战斗完成；
        "fallback" = 自倒后没出现「等待救援/求援」→ 每 5 秒按空格（最多 60 秒）回大厅
                     （处理模式菜单/行动基地/开始游戏页），调用方随后进仓库整理一次再结束；
        False = 等进图超时。
        """
        import re

        from ticket_run import (
            IN_GAME_KEYWORDS,
            MatchResultReached,
            TicketRunError,
            TicketRunRunner,
        )

        ticket = TicketRunRunner(self.config, self.log, self.reader)
        health_re = re.compile(r"\d{1,3}/100")
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 进图 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            hud_plain = any(
                "普通" in self._text([line])
                and line.cx < W * 0.2
                and line.cy < H * 0.1
                for line in lines
            )
            if (
                hud_plain
                or "等待救援" in text
                or health_re.search(text)
                or any(k in text for k in IN_GAME_KEYWORDS)
            ):
                self.log(
                    "[flow] 已进图（局内 HUD 可见），跳过扣子弹，直接视角下压 + "
                    f"{str((account or {}).get('down_key') or '?').strip().upper()} 自倒"
                )
                try:
                    ticket._down_self_and_wait(game, account, stop_on_result=True)
                except MatchResultReached:
                    # 等待期间出现「撤离失败」结算页：算完成，由调用方直接 Alt+F4 退出游戏
                    self.log("[flow] 等待期间出现「撤离失败」结算页，视为成功")
                    return "result"
                except TicketRunError as exc:
                    if "未进入倒地" not in str(exc):
                        raise
                    # 自倒后没出现「等待救援/求援」：每 5 秒按空格（最多 60 秒）回主页，
                    # 回到主页后由调用方进仓库触发一次整理仓库再结束
                    self.log(
                        f"[flow] 自倒后未出现「等待救援/求援」（{exc}），"
                        "改为每 5 秒按空格回主页（最多 60 秒）"
                    )
                    if not self._space_back_to_lobby(game, timeout=60.0):
                        self._dump(game, "space_back_lobby_fail")
                        raise ArrangeFlowError(
                            "未出现「等待救援/求援」，且按空格 60 秒未能回到主页"
                        )
                    return "fallback"
                ticket._abandon_match(game)
                return "done"
            time.sleep(0.8)
        self.log("[flow] 等待进图超时（未看到局内 HUD）")
        return False

    # ------------------------------------------------------------------ 邮箱领补偿
    @staticmethod
    def _capture_bgr(game):
        image = winutil.capture_client(game.hwnd)
        return np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])

    @staticmethod
    def _load_mail_template(filename: str):
        path = TPL_DIR / filename
        try:
            data = np.fromfile(str(path), dtype=np.uint8)
            return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
        except Exception:
            return None

    @staticmethod
    def _mail_titles(lines, W: int, H: int):
        """邮件页左侧列表的邮件标题行（排除「G.T.I.指挥中心」副标题），按 cy 从上到下"""
        cands = []
        for line in lines:
            text = ArrangeFlowRunner._text([line])
            if len(text) < 3:
                continue
            if line.cx > W * 0.27 or not (H * 0.11 < line.cy < H * 0.82):
                continue
            if "指挥中心" in text or "G.T" in text.upper() or "G.." in text.upper():
                continue
            cands.append(line)
        cands.sort(key=lambda l: l.cy)
        out = []
        for line in cands:
            if out and line.cy - out[-1].cy < H * 0.03:
                continue
            out.append(line)
        return out

    def _back_to_lobby_by_esc(self, game, timeout: float = 15.0) -> bool:
        """邮件页按 Esc 回主页（等右下角「行前备战」出现）"""
        self.log("[flow] 按 Esc 返回主页")
        winutil.press_key("escape")
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 回主页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            W, H = image.size
            if "行前备战" in self._text(lines):
                btn = self._find(lines, "行前备战", min_score=0.6)
                if btn is not None and btn.cx > W * 0.70 and btn.cy > H * 0.78:
                    self.log("[flow] 已回到主页")
                    return True
            time.sleep(0.8)
        self.log("[flow] 按 Esc 回主页超时")
        return False

    def claim_mail_gear(self, game, timeout: float = 120.0) -> list[str]:
        """主页点右上角邮箱 → 前 3 封邮件逐封检查附件行是否补发了「胸挂 / 背包」
        → 有则点「部分领取」→ 点选胸挂/背包 → 点「领取」→ 领取完成页按空格回邮箱页 → Esc 回主页。

        实测（2026-12-27，2560x1600）：
          邮箱图标 @(2324,70) frac(0.908,0.044)（大厅/地图页顶栏同一位置）
          邮件页左侧前 3 封标题 cy≈231/326/420；「部分领取」@(2401,1356)，复选框在其左侧约 43px；
          「领取」按钮 @(2245,1423)；附件行模板匹配：胸挂 0.98（第2槽 @(966,1405)）、背包 0.96（第3槽 @(1082,1404)）；
          「领取完成」页 @(1281,416) → 空格回邮箱页 → Esc 回主页。
        前 3 封都没识别到胸挂/背包：按 Esc 回主页结束（整备测试/全流程都不算失败，不 Alt+F4）。
        """
        ticket = self._ticket()
        game = self._refresh_game(game)
        # 1) 点顶栏右上角邮箱图标
        try:
            shot = winutil.capture_client(game.hwnd)
            W, H = shot.size
        except Exception as exc:
            self.log(f"[flow] 邮箱步骤截图失败: {exc}")
            return []
        mx, my = W * MAIL_ICON_RATIO[0], H * MAIL_ICON_RATIO[1]
        self.log(f"[flow] 点击右上角邮箱图标 @({mx:.0f},{my:.0f})")
        winutil.click_client(game.hwnd, mx, my)
        time.sleep(1.6)

        # 2) 等邮件页出现
        deadline = time.time() + timeout
        mail_lines = None
        mail_size = (W, H)
        while time.time() < deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 邮箱页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            text = self._text(lines)
            if "邮件附件" in text or ("全部领取" in text and "删除已读" in text):
                mail_lines = lines
                mail_size = image.size
                break
            time.sleep(0.8)
        if mail_lines is None:
            self.log("[flow] 未进入邮箱页，跳过邮箱领取步骤")
            return []

        # 3) 前 3 封邮件（OCR 标题；识别不到时按实测行位置兜底）
        W, H = mail_size
        titles = self._mail_titles(mail_lines, W, H)[:3]
        rows = [(t.cx, t.cy, self._text([t])) for t in titles]
        for i in range(len(rows), 3):
            rows.append((W * 0.10, H * (0.144 + 0.0588 * i), f"第{i + 1}封"))
        templates = []
        for label, filename in MAIL_TEMPLATES:
            tpl = self._load_mail_template(filename)
            if tpl is not None:
                templates.append((label, tpl))
            else:
                self.log(f"[flow] 缺少邮箱附件模板: {TPL_DIR / filename}")
        if not templates:
            self.log("[flow] 没有可用的邮件附件模板，按 Esc 返回主页")
            self._back_to_lobby_by_esc(game)
            return []

        # 4) 顺序点前 3 封邮件，检查附件行
        found: dict[str, tuple[float, float, float]] = {}
        for idx, (cx, cy, title) in enumerate(rows, 1):
            cancel.check()
            game = self._refresh_game(game)
            self.log(f"[flow] 点击第{idx}封邮件「{title}」@({cx:.0f},{cy:.0f})")
            winutil.click_client(game.hwnd, cx, cy)
            time.sleep(1.4)
            try:
                bgr = self._capture_bgr(game)
            except Exception as exc:
                self.log(f"[flow] 邮件附件截图失败: {exc}")
                continue
            found = {}
            for label, tpl in templates:
                hits = _mail_match(bgr, tpl)
                if hits:
                    best = max(hits, key=lambda h: h["score"])
                    found[label] = (best["cx"], best["cy"], best["score"])
            if found:
                self.log(
                    f"[flow] 第{idx}封邮件附件识别到: "
                    + "、".join(
                        f"{k} score={v[2]:.2f}@({v[0]:.0f},{v[1]:.0f})"
                        for k, v in found.items()
                    )
                )
                break
            self.log(f"[flow] 第{idx}封邮件附件未识别到胸挂/背包")
        if not found:
            self.log("[flow] 前 3 封邮件均未识别到胸挂/背包，结束邮箱步骤")
            self._back_to_lobby_by_esc(game)
            return []

        # 5) 点「部分领取」复选框（在文字左侧约 43px）
        game = self._refresh_game(game)
        try:
            image, lines = self._ocr(game)
        except Exception as exc:
            self.log(f"[flow] 部分领取 OCR 失败: {exc}")
            lines = []
            image = None
        if image is not None:
            W, H = image.size
        part = self._find(lines, "部分领取", min_score=0.6)
        if part is None:
            self.log("[flow] 没找到「部分领取」，按 Esc 返回主页")
            self._back_to_lobby_by_esc(game)
            return []
        bx = part.left - W * (43.0 / 2560.0)
        by = part.cy
        self.log(f"[flow] 点击「部分领取」@({bx:.0f},{by:.0f})")
        winutil.click_client(game.hwnd, bx, by)
        time.sleep(1.2)

        # 6) 点选胸挂 / 背包
        for label, (cx, cy, _score) in found.items():
            self.log(f"[flow] 点选附件「{label}」@({cx:.0f},{cy:.0f})")
            winutil.click_client(game.hwnd, cx, cy)
            time.sleep(0.8)

        # 7) 点「领取」按钮（右侧 cx>0.75W、cy≈0.89H，排除「部分领取/全部领取」）
        try:
            image, lines = self._ocr(game)
        except Exception as exc:
            self.log(f"[flow] 领取按钮 OCR 失败: {exc}")
            lines = []
            image = None
        if image is not None:
            W, H = image.size
        claim = ticket._find_short(
            lines,
            "领取",
            min_score=0.6,
            x_min=W * 0.75,
            y_min=H * 0.865,
            y_max=H * 0.93,
        )
        if claim is None:
            self.log("[flow] 没找到「领取」按钮，按 Esc 返回主页")
            self._back_to_lobby_by_esc(game)
            return []
        self.log(f"[flow] 点击「领取」@({claim.cx:.0f},{claim.cy:.0f})")
        winutil.click_client(game.hwnd, claim.cx, claim.cy)

        # 8) 等「领取完成」页
        claimed = list(found.keys())
        done = False
        done_deadline = time.time() + 15
        while time.time() < done_deadline:
            cancel.check()
            game = self._refresh_game(game)
            try:
                _img, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[flow] 领取完成页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if "领取完成" in self._text(lines):
                done = True
                break
            time.sleep(0.7)
        if not done:
            self.log("[flow] 未出现「领取完成」页面")
            self._back_to_lobby_by_esc(game)
            return []

        # 9) 空格回邮箱页 → Esc 回主页
        self.log(f"[flow] 领取完成: {'、'.join(claimed)}，按空格回邮箱页")
        winutil.press_key("space")
        time.sleep(1.5)
        back_until = time.time() + 10
        while time.time() < back_until:
            cancel.check()
            game = self._refresh_game(game)
            try:
                _img, lines = self._ocr(game)
            except Exception:
                time.sleep(0.6)
                continue
            text = self._text(lines)
            if "邮件附件" in text or "全部领取" in text:
                break
            time.sleep(0.6)
        self._back_to_lobby_by_esc(game)
        return claimed
