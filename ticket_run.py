from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from PIL import Image

import cancel
import winutil
from cancel import RunCancelled
from ocr_backend import OcrLine, normalize
from reader import BASE_DIR, Reader, find_line

# 16:10 画面下校准的固定相对坐标
# 选干员页「突击」分组的第 2 个格子（第 1 格是「已出战」）
OP_SELECT_RATIO = (0.1526, 0.7675)
# 制式套装页「火力」列的方案 1 按钮
PLAN_BUTTON_RATIO = (0.7833, 0.8792)
# 仓库/背包页安全箱图标区域（拖拽落点兜底）
SAFEBOX_ICON_RATIO = (0.4167, 0.8292)
# 安全箱选择页档位（界面从上到下；安全箱已过期时从下往上逐个点，出现「使用」就点）
SAFEBOX_TIERS = ("基础安全箱", "进阶安全箱", "高级安全箱", "顶级安全箱")

# 基准宽高比（2560×1600 / 1920×1200 等 16:10 画面）；
# 16:10 机器完全沿用上面的固定比例坐标，其它比例（如 16:9）改用 OCR 锚点定位。
BASE_ASPECT = 1.6
ASPECT_TOLERANCE = 0.04


def is_16_10(size) -> bool:
    W, H = size
    if H <= 0:
        return True
    return abs((W / H) - BASE_ASPECT) <= ASPECT_TOLERANCE


def _clamp_xy(x: float, y: float, size) -> tuple[float, float]:
    W, H = size
    return (
        max(1.0, min(float(W) - 1.0, float(x))),
        max(1.0, min(float(H) - 1.0, float(y))),
    )


CALIBER_RE = re.compile(r"\d[.,]\d{1,2}\s*[xX×]\s*\d{2}")
COUNTDOWN_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
# 增强/放大 OCR 常把口径丢掉前导数字（如 "62x54R"、"2X54R"）或只认尾部（如 "4R"）
CALIBER_LOOSE_RE = re.compile(
    r"(?i)(?:\d\s*[.,]?\s*)?\d{0,2}\s*[xX×]\s*\d{2,3}\s*[A-Za-z]{0,2}"
)
CALIBER_TAIL_RE = re.compile(r"^\d{1,3}[Rr]$")
COUNT_RE = re.compile(r"^(\d{1,3})$")
VOUCHER_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
SAFEBOX_RE = re.compile(r"安全箱[:：]?\s*(\d+)\s*/\s*(\d+)")

IN_GAME_KEYWORDS = ("搜索并撤离", "剩余撤离时间", "本局收获", "等待救援", "请求救援")
# 对局结算页（撤离失败/撤离成功）：等待救援期间角色可能直接死亡进入该页面
RESULT_PAGE_KEYWORDS = ("撤离失败", "撤离成功", "淘汰原因")


def activity_continue_hint(lines, size) -> bool:
    """全屏活动页（如「神域华章」等）底部中央的「⎵ 继续」提示。

    活动页名称/内容每次都不一样，唯一稳定信号是底部中央的「继续」；
    全屏 OCR 对这个小字打分偏低（实测 0.67），所以阈值 0.55 且只认底部中央，
    避免误匹配正文里的「继续」。
    """
    W, H = size
    for line in lines or []:
        t = normalize(line.text)
        if (
            "继续" in t
            and len(t) <= 6
            and line.cy > H * 0.90
            and W * 0.30 < line.cx < W * 0.70
            and float(getattr(line, "score", 1.0)) >= 0.55
        ):
            return True
    return False


class TicketRunError(RuntimeError):
    pass


class MatchResultReached(TicketRunError):
    """整备全流程专用：等待救援期间出现对局结算页（撤离失败/撤离成功）"""


def _name_match(target: str, text: str) -> float:
    target = normalize(target).lower()
    text = normalize(text).lower()
    if not target or not text:
        return 0.0
    if target in text or text in target:
        return 1.0
    return SequenceMatcher(None, target, text).ratio()


def estimate_vouchers(state: dict | None, now: datetime | None = None) -> dict:
    """按恢复记录 + 恢复周期推算当前预计新兵券。

    返回 {"count": int|None, "next_recover_at": datetime|None, "full": bool}：
      count：当前预计张数（无记录时为 None）；
      next_recover_at：下一张恢复时间；已满 max（10 张）或记录里没有时为 None；
      full：是否已满（满后不再恢复，界面不显示恢复时间）。
    """
    if not isinstance(state, dict) or state.get("remaining") is None:
        return {"count": None, "next_recover_at": None, "full": False}
    try:
        remaining = int(state.get("remaining"))
        max_v = int(state.get("max") or 10)
        hours = float(state.get("recover_hours") or 4)
    except (TypeError, ValueError):
        return {"count": None, "next_recover_at": None, "full": False}
    max_v = max(1, max_v)
    if remaining >= max_v:
        return {"count": max_v, "next_recover_at": None, "full": True}
    next_dt = None
    if state.get("next_recover_at"):
        try:
            next_dt = datetime.fromisoformat(str(state["next_recover_at"]))
        except Exception:
            next_dt = None
    if next_dt is None:
        return {"count": remaining, "next_recover_at": None, "full": False}
    now = now or datetime.now()
    if now < next_dt:
        return {"count": remaining, "next_recover_at": next_dt, "full": False}
    interval = timedelta(hours=hours if hours > 0 else 4.0)
    steps = 1 + int((now - next_dt) // interval)
    count = min(max_v, remaining + steps)
    if count >= max_v:
        return {"count": max_v, "next_recover_at": None, "full": True}
    return {
        "count": count,
        "next_recover_at": next_dt + interval * steps,
        "full": False,
    }


class TicketRunRunner:
    """制式套装（新兵券 + 火力方案 1）跑图：进图 → 卸子弹进安全箱 → 自倒 → 放弃战斗 → 仓库转移 → 下一轮。"""

    def __init__(self, config: dict, logger=print, reader: Reader | None = None):
        self.config = config
        self.log = logger
        self.reader = reader or Reader(config, logger)

    # 每次读取最新配置，避免界面保存/热更新后仍用旧开关
    @property
    def section(self) -> dict:
        return self.config.get("ticket_run", {}) or {}

    @property
    def timeouts(self) -> dict:
        return self.config.get("timeouts", {}) or {}

    # ---------- 配置 ----------
    def enabled(self) -> bool:
        return bool(self.section.get("enabled", False))

    def account_enabled(self, account: dict | None) -> bool:
        if not self.enabled():
            return False
        key = account["key"] if account else ""
        return bool((self.section.get("accounts") or {}).get(key, True))

    def min_free_hours(self) -> float:
        try:
            return float(self.section.get("min_free_hours", 3.5))
        except (TypeError, ValueError):
            return 3.5

    def _max_rounds(self) -> int:
        try:
            return int(self.section.get("max_rounds", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def recover_hours(self) -> float:
        """新兵券恢复周期（小时/张），默认 4。"""
        try:
            value = float(self.section.get("recover_hours", 4) or 4)
        except (TypeError, ValueError):
            value = 4.0
        return value if value > 0 else 4.0

    def min_vouchers_to_run(self) -> int:
        """自动空闲跑图要求的最低新兵券数量，默认 5；手动测试不受限。"""
        try:
            value = int(self.section.get("min_vouchers_to_run", 5) or 5)
        except (TypeError, ValueError):
            value = 5
        return max(1, value)

    # ---------- 新兵券恢复进度（按账号分别记录） ----------
    def _state_path(self):
        return BASE_DIR / "ticket_state.json"

    def load_recovery_states(self) -> dict[str, dict]:
        """读取全部账号的券恢复记录 {账号key: 记录}。

        旧版单条记录（顶层 remaining/next_recover_at，没有 accounts 层）不知道属于哪个
        账号，直接忽略；该账号下次跑完会按新格式重新写入。
        """
        try:
            data = json.loads(
                self._state_path().read_text(encoding="utf-8")
            )
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        accounts = data.get("accounts")
        if not isinstance(accounts, dict):
            return {}
        return {str(k): v for k, v in accounts.items() if isinstance(v, dict)}

    def load_recovery_state(self, account_key: str = "") -> dict:
        return self.load_recovery_states().get(str(account_key or ""), {})

    def save_recovery_states(self, states: dict[str, dict]) -> None:
        try:
            path = self._state_path()
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps({"accounts": states}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
        except Exception as exc:
            self.log(f"[ticket] 保存券恢复记录失败: {exc}")

    def save_recovery_state(self, state: dict, account_key: str = "") -> None:
        states = self.load_recovery_states()
        states[str(account_key or "")] = state
        self.save_recovery_states(states)

    def recovery_ready(
        self, now: datetime | None = None, account_key: str = ""
    ) -> bool:
        """按该账号的本地记录判断是否已到 ≥min_vouchers 张（无记录时放行去实测）。"""
        state = self.load_recovery_state(account_key)
        if not state:
            return True
        now = now or datetime.now()
        est = estimate_vouchers(state, now)
        count = est["count"]
        if count is None:
            return True
        min_v = self.min_vouchers_to_run()
        if count >= min_v:
            return True
        ready_at = state.get("ready_at")
        if not ready_at:
            return True
        try:
            ready_dt = datetime.fromisoformat(str(ready_at))
        except Exception:
            return True
        if now >= ready_dt:
            return True
        self.log(
            f"[ticket] 预计新兵券 {ready_at} 才恢复到 {min_v} 张"
            f"（当前记录剩余 {int(state.get('remaining', 0))} 张，"
            f"预计现在 {count} 张），跳过本次空闲跑图"
        )
        return False

    def _record_recovery(
        self,
        info: dict | None,
        read_at: datetime | None = None,
        count_override: int | None = None,
        account: dict | None = None,
    ) -> dict:
        """记录该账号的券恢复基准：优先用游戏页面上的下一张倒计时，否则从当前时间起算。"""
        if not info or info.get("count") is None:
            return {}
        key = str((account or {}).get("key") or "")
        label = str((account or {}).get("label") or key or "默认")
        max_v = int(info.get("max") or 10)
        count = int(
            info.get("count") if count_override is None else count_override
        )
        count = max(0, min(count, max_v))
        min_v = self.min_vouchers_to_run()
        hours = self.recover_hours()
        interval = timedelta(hours=hours)
        now = datetime.now()
        read_at = read_at or now
        next_in = info.get("next_in")
        if count >= max_v:
            # 满 10 张：不再恢复，下一张/可跑时间都不需要记录
            next_recover_at = None
            ready_at = None
        elif next_in is not None:
            # 方案B：游戏显示的下一张恢复倒计时（不因跑图重置）
            next_recover_at = read_at + timedelta(seconds=float(next_in))
            if next_recover_at < now - timedelta(minutes=1):
                next_recover_at = now + timedelta(seconds=float(next_in))
            ready_at = (
                now
                if count >= min_v
                else next_recover_at + interval * (min_v - count - 1)
            )
        else:
            # 方案A兜底：从跑完时刻起每 recover_hours 一张
            next_recover_at = now + interval
            ready_at = (
                now
                if count >= min_v
                else next_recover_at + interval * (min_v - count - 1)
            )
        state = {
            "account": key,
            "label": label,
            "last_finish_at": now.isoformat(timespec="seconds"),
            "remaining": count,
            "max": max_v,
            "recover_hours": hours,
            "min_vouchers": min_v,
            "next_recover_at": (
                next_recover_at.isoformat(timespec="seconds")
                if next_recover_at
                else None
            ),
            "ready_at": (
                ready_at.isoformat(timespec="seconds") if ready_at else None
            ),
            "updated_at": now.isoformat(timespec="seconds"),
        }
        self.save_recovery_state(state, key)
        if count >= max_v:
            self.log(
                f"[ticket] 券恢复记录（{label}）：剩余 {count}/{max_v} 张，"
                f"已满不再恢复"
            )
        elif count >= min_v:
            self.log(
                f"[ticket] 券恢复记录（{label}）：剩余 {count}/{max_v} 张，"
                f"已达 {min_v} 张门槛，可随时跑"
                f"（每 {hours:g} 小时恢复 1 张）"
            )
        else:
            self.log(
                f"[ticket] 券恢复记录（{label}）：剩余 {count}/{max_v} 张，"
                f"下一张 {state['next_recover_at']}，"
                f"预计 {min_v} 张可跑时间 {state['ready_at']}"
                f"（每 {hours:g} 小时恢复 1 张）"
            )
        return state

    def _weapon_keywords(self) -> list[str]:
        raw = str(self.section.get("weapon_name") or "").strip().lower()
        parts = [p.strip() for p in re.split(r"[,，|/]", raw) if p.strip()]
        return parts or ["mini-14", "m82", "car-15", "uzi"]

    # ---------- 基础 OCR ----------
    def _ocr(self, game, fast: bool = False, region=None):
        cancel.check()
        return self.reader.ocr(game, region=region, fast=fast)

    @staticmethod
    def _text(lines) -> str:
        return "".join(normalize(line.text) for line in lines)

    @staticmethod
    def _find(lines, keyword: str, min_score: float = 0.62, **bounds):
        return find_line(lines, keyword, min_score=min_score, **bounds)

    @staticmethod
    def _find_short(lines, label: str, min_score: float = 0.66, **bounds):
        """只匹配短按钮文本，避免命中长句里的同名子串。"""
        best = None
        best_score = 0.0
        for line in lines:
            text = normalize(line.text)
            if not text or len(text) > len(label) + 2:
                continue
            cy, cx = line.cy, line.cx
            if bounds.get("y_min") is not None and cy < bounds["y_min"]:
                continue
            if bounds.get("y_max") is not None and cy > bounds["y_max"]:
                continue
            if bounds.get("x_min") is not None and cx < bounds["x_min"]:
                continue
            if bounds.get("x_max") is not None and cx > bounds["x_max"]:
                continue
            if text == normalize(label):
                return line
            score = SequenceMatcher(None, normalize(label), text).ratio()
            if score >= min_score and score > best_score:
                best, best_score = line, score
        return best

    def _dump(self, game, label: str, lines=None) -> None:
        try:
            out_dir = BASE_DIR / "logs" / "debug" / "ticket"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
            image = winutil.capture_client(game.hwnd)
            png_path = out_dir / f"ticket_{label}_{stamp}.png"
            image.save(png_path)
            if lines is None:
                try:
                    _image, lines = self._ocr(game)
                except Exception:
                    lines = []
            if lines:
                (out_dir / f"ticket_{label}_{stamp}.txt").write_text(
                    "\n".join(
                        f"{normalize(line.text)!r}\t"
                        f"cx={line.cx:.1f}\tcy={line.cy:.1f}\t"
                        f"score={line.score:.2f}"
                        for line in sorted(lines, key=lambda l: (l.cy, l.cx))
                    ),
                    encoding="utf-8",
                )
            self.log(f"[ticket] 现场已保存: {png_path}")
        except Exception as exc:
            self.log(f"[ticket] 保存现场失败: {exc}")

    # ---------- 画面识别 ----------
    def _page(self, lines, size) -> str:
        if not lines:
            return "unknown"
        W, H = size
        text = self._text(lines)
        if "入局提醒" in text or "仍要继续" in text:
            return "entry_warning"
        if "请选择干员" in text:
            return "op_select"
        if "拥有" in text and "火力" in text and (
            "均衡" in text or "生存" in text
        ):
            return "plan_page"
        if "确认配装" in text or "制式套装" in text:
            return "loadout"
        if "安全箱" in text and (
            "转移全部" in text or "装备价值" in text or "快捷管理门卡" in text
        ):
            return "warehouse"
        if "本局收获" in text:
            return "inventory"
        if "开始行动" in text:
            return "map_detail"
        if "行前备战" in text:
            return "lobby"
        if "配装" in text and "出发" in text:
            return "lobby"
        if (
            "研发部门" in text
            or "医疗部门" in text
            or (
                "开始游戏" in text
                and "部门" in text
                and "仓库" not in text
                and "交易行" not in text
                and "行前备战" not in text
                and "配装" not in text
            )
        ):
            # 行动基地漫游页（退出对局/放弃战斗后偶尔落到这里）：按 Tab 才回大厅主页
            return "hub"
        if "长弓溪谷" in text and "安全箱" not in text:
            return "map"
        if "等待救援" in text:
            return "downed"
        if "正在跳转观战视角" in text:
            return "spectate"
        if "开始游戏" in text and "交易行" in text:
            # 顶栏页面（仓库/特勤处/部门/交易行等）
            return "nav_other"
        return "unknown"

    def _read_voucher(self, lines, size) -> int | None:
        return self._read_voucher_info(lines, size).get("count")

    def _read_voucher_info(self, lines, size) -> dict:
        """制式套装页顶部「拥有: 3/10(01:02:44) 5/5 ...」。

        返回 {"count": 新兵券数, "max": 上限, "next_in": 下一张恢复秒数或 None}。
        新兵券行后面带恢复倒计时，仍按「拥有」右侧最左匹配取第一列。
        """
        W, H = size
        result: dict = {"count": None, "max": None, "next_in": None}
        anchor = None
        for line in lines:
            if "拥有" in normalize(line.text):
                anchor = line
                break
        if anchor is not None:
            candidates = []
            for line in lines:
                text = normalize(line.text)
                if len(text) > 24:
                    continue
                match = VOUCHER_RE.search(text)
                if not match:
                    continue
                if line.cx < anchor.cx - 10:
                    continue
                if abs(line.cy - anchor.cy) > H * 0.045:
                    continue
                candidates.append((line.cx, line, match))
            if candidates:
                candidates.sort(key=lambda item: item[0])
                _cx, first_line, match = candidates[0]
                result["count"] = int(match.group(1))
                result["max"] = int(match.group(2))
                tm = COUNTDOWN_RE.search(normalize(first_line.text))
                if tm is None:
                    # 倒计时可能被识别成同一行右侧的另一段文字
                    for other in lines:
                        if abs(other.cy - anchor.cy) > H * 0.045:
                            continue
                        if other.cx < first_line.cx:
                            continue
                        tm = COUNTDOWN_RE.search(normalize(other.text))
                        if tm is not None:
                            break
                if tm is not None:
                    hh, mm, ss = (int(tm.group(i)) for i in (1, 2, 3))
                    result["next_in"] = hh * 3600 + mm * 60 + ss
        if result["count"] is None:
            # 兜底：页签「新兵(10)」
            for line in lines:
                text = normalize(line.text)
                if "新兵" not in text:
                    continue
                match = re.search(r"[（(](\d+)", text)
                if match:
                    result["count"] = int(match.group(1))
                    break
        if result["max"] is None:
            max_text = self._voucher_max(lines)
            if str(max_text).isdigit():
                result["max"] = int(max_text)
        return result

    @staticmethod
    def _parse_safebox(lines) -> tuple[int | None, int | None]:
        """从 OCR 行里解析「安全箱: x/N」→ (当前占用 x, 容量 N)"""
        for line in lines:
            text = normalize(line.text)
            if "安全箱" not in text:
                continue
            match = SAFEBOX_RE.search(text) or VOUCHER_RE.search(text)
            if match:
                return int(match.group(1)), int(match.group(2))
        # 兜底：安全箱文字与数字分成两行
        for line in lines:
            if "安全箱" not in normalize(line.text):
                continue
            for other in lines:
                text = normalize(other.text)
                if len(text) > 6:
                    continue
                match = VOUCHER_RE.fullmatch(text)
                if not match:
                    continue
                if abs(other.cy - line.cy) < 45 and other.cx > line.cx - 30:
                    return int(match.group(1)), int(match.group(2))
        return None, None

    def _safebox_info(self, lines, game=None) -> tuple[int | None, int | None]:
        """读仓库页「安全箱: x/N」→ (当前占用 x, 容量 N)。

        整屏 OCR 偶尔把小字「0/9」误读成「6/0」（分母 0 不合法，23:27 实测）；
        校验不通过时对安全箱标签附近局部放大再 OCR 一次。
        """
        count, cap = self._parse_safebox(lines)
        if count is not None and cap and 0 <= count <= cap:
            return count, cap
        if game is None:
            return count, cap
        anchor = None
        for line in lines:
            if "安全箱" in normalize(line.text):
                anchor = line
                break
        if anchor is None:
            return count, cap
        h = anchor.height or 30.0
        region = (
            int(anchor.left - h * 2),
            int(anchor.cy - h * 1.4),
            int(anchor.right + h * 12),
            int(anchor.cy + h * 1.4),
        )
        try:
            _image, zoom_lines = self._ocr(game, region=region)
        except Exception as exc:
            self.log(f"[ticket] 安全箱数量局部 OCR 失败: {exc}")
            return count, cap
        z_count, z_cap = self._parse_safebox(zoom_lines)
        if z_count is not None and z_cap and 0 <= z_count <= z_cap:
            self.log(
                f"[ticket] 安全箱数量整屏识别 {count}/{cap} 不可靠，"
                f"局部放大识别为 {z_count}/{z_cap}"
            )
            return z_count, z_cap
        return count, cap

    def _safebox_count(self, lines) -> int | None:
        count, cap = self._parse_safebox(lines)
        if count is not None and cap and 0 <= count <= cap:
            return count
        return None

    # ---------- 导航 ----------
    def _click_line(self, game, line: OcrLine, what: str) -> None:
        self.log(
            f"[ticket] 点击{what}「{normalize(line.text)}」"
            f"@({line.cx:.0f},{line.cy:.0f})"
        )
        winutil.click_client(game.hwnd, line.cx, line.cy)

    def _wait_page(self, game, expected: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if lines and self._page(lines, image.size) == expected:
                return True
            time.sleep(0.5)
        return False

    def _goto_plan_page(self, game, timeout: float = 45.0) -> int:
        """从大厅/地图/配装页走到制式套装页，返回当前新兵券数量。"""
        deadline = time.time() + timeout
        last_action = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 导航 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if not lines:
                time.sleep(0.8)
                continue
            W, H = image.size
            text = self._text(lines)
            page = self._page(lines, image.size)
            now = time.time()
            if page == "plan_page":
                info = self._read_voucher_info(lines, image.size)
                count = info.get("count")
                if count is None:
                    self.log("[ticket] 制式套装页未识别到券数量，重试一次")
                    time.sleep(0.5)
                    continue
                self._voucher_info = info
                self._voucher_read_at = datetime.now()
                max_v = info.get("max") or self._voucher_max(lines)
                self.log(f"[ticket] 已到制式套装页，新兵券 {count}/{max_v}")
                return count
            if now - last_action < 1.1:
                time.sleep(0.35)
                continue
            if activity_continue_hint(lines, image.size):
                self.log("[ticket] 底部出现「继续」→ 按空格（全屏活动页）")
                winutil.press_key("space")
                last_action = now
                time.sleep(2.5)
                continue
            if page == "hub":
                self.log("[ticket] 处于行动基地漫游页，按 Tab 回到大厅主页")
                winutil.press_key("tab")
                last_action = now
                time.sleep(1.3)
                continue
            if page == "loadout":
                target = self._find(lines, "制式套装")
                if target is not None:
                    self._click_line(game, target, "「制式套装」")
                    last_action = now
                    time.sleep(1.2)
                    continue
            if page == "map_detail":
                target = self._find(lines, "开始行动", min_score=0.58)
                if target is not None:
                    self._click_line(game, target, "「开始行动」")
                    last_action = now
                    time.sleep(1.3)
                    continue
            if page == "map":
                target = self._find(
                    lines,
                    "长弓溪谷",
                    min_score=0.6,
                    y_min=H * 0.12,
                    y_max=H * 0.72,
                    x_min=W * 0.1,
                )
                if target is not None:
                    self._click_line(game, target, "地图「长弓溪谷」")
                    last_action = now
                    time.sleep(1.3)
                    continue
            if page == "nav_other":
                tab = self._find_short(
                    lines,
                    "开始游戏",
                    min_score=0.6,
                    y_max=H * 0.14,
                    x_min=W * 0.06,
                    x_max=W * 0.32,
                )
                if tab is not None:
                    self._click_line(game, tab, "顶部「开始游戏」")
                    last_action = now
                    time.sleep(1.5)
                    continue
            if page == "lobby":
                if "行前备战" in text:
                    target = self._find(
                        lines, "行前备战", min_score=0.58, y_min=H * 0.7
                    )
                    if target is not None:
                        self._click_line(game, target, "「行前备战」")
                        last_action = now
                        time.sleep(1.5)
                        continue
                target = self._find_short(
                    lines,
                    "配装",
                    min_score=0.6,
                    y_min=H * 0.72,
                    x_min=W * 0.55,
                )
                if target is not None:
                    self._click_line(game, target, "「配装」")
                    last_action = now
                    time.sleep(1.5)
                    continue
            time.sleep(0.6)
        self._dump(game, "plan_page_timeout")
        raise TicketRunError("未能进入制式套装页（超时）")

    def _voucher_max(self, lines) -> str:
        anchor = None
        for line in lines:
            if "拥有" in normalize(line.text):
                anchor = line
                break
        if anchor is None:
            return "10"
        candidates = []
        for other in lines:
            text = normalize(other.text)
            if len(text) > 24:
                continue
            match = VOUCHER_RE.search(text)
            if not match:
                continue
            if other.cx < anchor.cx - 10 or abs(other.cy - anchor.cy) > 60:
                continue
            candidates.append((other.cx, match.group(2)))
        if not candidates:
            return "10"
        candidates.sort()
        return candidates[0][1]

    def _back_to_lobby(self, game, timeout: float = 18.0) -> bool:
        deadline = time.time() + timeout
        last_esc = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 回大厅 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if lines and self._page(lines, image.size) == "lobby":
                return True
            if lines and self._page(lines, image.size) == "hub":
                if time.time() - last_esc > 1.4:
                    self.log("[ticket] 处于行动基地漫游页，按 Tab 回到大厅主页")
                    winutil.press_key("tab")
                    last_esc = time.time()
                time.sleep(0.8)
                continue
            if lines and self._page(lines, image.size) == "nav_other":
                image_W = image.size[0]
                image_H = image.size[1]
                tab = self._find_short(
                    lines,
                    "开始游戏",
                    min_score=0.6,
                    y_max=image_H * 0.14,
                    x_min=image_W * 0.06,
                    x_max=image_W * 0.32,
                )
                if tab is not None and time.time() - last_esc > 1.4:
                    self._click_line(game, tab, "顶部「开始游戏」")
                    last_esc = time.time()
                    time.sleep(1.2)
                    continue
            if lines and activity_continue_hint(lines, image.size):
                if time.time() - last_esc > 1.4:
                    self.log("[ticket] 底部出现「继续」→ 按空格（全屏活动页）")
                    winutil.press_key("space")
                    last_esc = time.time()
                    time.sleep(2.0)
                continue
            if time.time() - last_esc > 1.4:
                winutil.press_key("escape")
                last_esc = time.time()
            time.sleep(0.8)
        return False

    # ---------- 选券/配装/出发/选干员 ----------
    def _buy_and_deploy(self, game) -> None:
        """制式套装页：点「火力」→ 方案 1 → 确认配装 → 出发 → 选干员。"""
        image, lines = self._ocr(game)
        W, H = image.size
        fire = self._find(lines, "火力", min_score=0.6)
        if fire is not None:
            self._click_line(game, fire, "「火力」列")
            time.sleep(0.45)
        else:
            self.log("[ticket] 未识别到「火力」列标题，直接点方案 1 按钮")
        point = self._plan_button_point(lines, image.size, fire=fire)
        if point is None:
            if not is_16_10(image.size):
                self.log(
                    "[ticket] 未识别到「火力」列锚点，退回默认比例坐标"
                )
            point = (W * PLAN_BUTTON_RATIO[0], H * PLAN_BUTTON_RATIO[1])
        px, py = point
        self.log(f"[ticket] 点击「火力」方案 1 @({px:.0f},{py:.0f})")
        winutil.click_client(game.hwnd, px, py)
        if not self._wait_page(game, "loadout", 8):
            self.log("[ticket] 方案 1 点击后未回到配装页，再点一次")
            winutil.click_client(game.hwnd, px, py)
            if not self._wait_page(game, "loadout", 10):
                self._dump(game, "plan_fail")
                raise TicketRunError("选择火力方案 1 后未回到配装页")
        # 确认配装 →（可能弹出「入局提醒明细」需点「仍要继续」）→ 大厅「出发」/选干员 → 进图
        if not self._confirm_and_deploy(game, timeout=35):
            self._dump(game, "confirm_fail")
            raise TicketRunError("确认配装/出发后未进入对局")

    def _confirm_and_deploy(self, game, timeout: float = 35.0) -> bool:
        """点「确认配装」并推进到选干员/进图。

        新版游戏在确认配装后会先弹「入局提醒明细」（如未携带异常清除药品），
        需要点「仍要继续」；之后可能回大厅点「出发」，或直接进入选干员/加载。
        """
        deadline = time.time() + timeout
        confirm_clicked = False
        last_click = 0.0
        left_warning = False
        unknown_since = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 配装确认 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if not lines:
                time.sleep(0.5)
                continue
            W, H = image.size
            page = self._page(lines, image.size)
            text = self._text(lines)
            now = time.time()
            if page == "op_select" or "请选择干员" in text:
                self.log("[ticket] 已进入选干员页")
                self._pick_operator(game)
                return True
            if "取消行动" in text:
                # 点「出发」后进入匹配倒计时（画面：长弓溪谷-常规 00:28 + 取消行动）
                self.log("[ticket] 已发起行动（匹配/加载中），等待选干员或进图")
                return True
            if page == "entry_warning":
                unknown_since = 0.0
                warn = self._find_short(lines, "仍要继续", min_score=0.62)
                if warn is not None and now - last_click >= 1.2:
                    self._click_line(game, warn, "入局提醒「仍要继续」")
                    last_click = now
                    left_warning = True
                    time.sleep(0.9)
                    continue
            elif page == "lobby":
                unknown_since = 0.0
                go = self._find_short(
                    lines, "出发", min_score=0.6, y_min=H * 0.72, x_min=W * 0.55
                )
                if go is not None and now - last_click >= 1.2:
                    self._click_line(game, go, "「出发」")
                    last_click = now
                    time.sleep(0.9)
                    continue
            elif not confirm_clicked:
                unknown_since = 0.0
                btn = self._find_short(
                    lines,
                    "确认配装",
                    min_score=0.6,
                    y_min=H * 0.75,
                    x_min=W * 0.55,
                )
                if btn is not None and now - last_click >= 1.2:
                    self._click_line(game, btn, "「确认配装」")
                    confirm_clicked = True
                    last_click = now
                    time.sleep(0.9)
                    continue
            if any(k in text for k in IN_GAME_KEYWORDS) or "普通" in text:
                self.log("[ticket] 已进入对局")
                return True
            if left_warning and page == "unknown":
                if not unknown_since:
                    unknown_since = now
                elif now - unknown_since >= 2.5:
                    # 弹窗点掉后进入加载/过场，画面无可识别文字，交给进图等待
                    self.log("[ticket] 入局提醒已确认，等待加载进图")
                    return True
            else:
                unknown_since = 0.0
            time.sleep(0.5)
        return False

    def _click_until_page(
        self,
        game,
        target: str,
        done_page: str,
        timeout: float,
        what: str,
        short: bool = False,
        bounds: dict | None = None,
    ) -> bool:
        bounds = bounds or {}
        deadline = time.time() + timeout
        last_click = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if not lines:
                time.sleep(0.5)
                continue
            page = self._page(lines, image.size)
            if page == done_page:
                return True
            line = (
                self._find_short(lines, target, min_score=0.6, **bounds)
                if short
                else self._find(lines, target, min_score=0.6, **bounds)
            )
            if line is not None and page != done_page and time.time() - last_click >= 1.4:
                self._click_line(game, line, what)
                last_click = time.time()
                time.sleep(0.9)
                continue
            time.sleep(0.5)
        return False

    def _op_select_point(self, lines, size) -> tuple[float, float] | None:
        """选干员「突击」第 2 格坐标。

        16:10 直接用固定比例；其它比例用底部「突击/已出战」等文字锚点 +
        基准偏移（1920×1200 下：突击 (178,853)，第 2 格 (293,921)；
        已出战在第 1 格内 (297,854)，第 2 格 = 其右下方）。锚点缺失返回 None。
        """
        W, H = size
        if is_16_10(size):
            return W * OP_SELECT_RATIO[0], H * OP_SELECT_RATIO[1]
        anchor = self._find(lines, "突击", min_score=0.55, y_min=H * 0.6)
        if anchor is None:
            return None
        unit = None
        for label in ("支援", "工程", "侦察"):
            other = self._find(lines, label, min_score=0.55, y_min=H * 0.6)
            if other is not None and other.cx - anchor.cx > 80:
                unit = (other.cx - anchor.cx) / 412.0
                break
        if unit is None:
            unit = W / 1920.0
        unit = max(0.5, min(3.0, unit))
        zc = self._find_short(lines, "已出战", min_score=0.55, y_min=H * 0.6)
        if zc is not None and abs(zc.cy - anchor.cy) < 80 * unit:
            x = zc.cx - 4.0 * unit
            y = zc.cy + 67.0 * unit
        else:
            x = anchor.cx + 115.0 * unit
            y = anchor.cy + 68.0 * unit
        x, y = _clamp_xy(x, y, size)
        self.log(
            f"[ticket] 选干员非16:10锚点定位：突击@({anchor.cx:.0f},{anchor.cy:.0f})"
            f" 缩放 {unit:.2f} → ({x:.0f},{y:.0f})"
        )
        return x, y

    def _plan_button_point(
        self, lines, size, fire=None
    ) -> tuple[float, float] | None:
        """制式套装页「火力」列方案 1 按钮坐标。

        16:10 直接用固定比例；其它比例用「火力」列标题 x + 列间距缩放，
        y 锚定底部「返回」行（基准 1920×1200：火力标题 (1355,220)，
        方案 1 按钮中心 (1504,1055)，相对标题 +149 / 相对返回行 -117）。
        """
        W, H = size
        if is_16_10(size):
            return W * PLAN_BUTTON_RATIO[0], H * PLAN_BUTTON_RATIO[1]
        if fire is None:
            fire = self._find(lines, "火力", min_score=0.55, y_max=H * 0.5)
        if fire is None:
            return None
        unit = None
        survive = self._find(lines, "生存", min_score=0.55, y_max=H * 0.5)
        if survive is not None:
            spacing = abs(fire.cx - survive.cx)
            if 100 < spacing < W * 0.5:
                unit = spacing / 544.0
        if unit is None and fire.width:
            unit = fire.width / 191.0
        if unit is None:
            unit = W / 1920.0
        unit = max(0.5, min(3.0, unit))
        x = fire.cx + 149.0 * unit
        back = self._find_short(
            lines, "返回", min_score=0.55, y_min=H * 0.85, x_max=W * 0.35
        )
        if back is not None:
            y = back.cy - 117.0 * unit
        else:
            y = H * PLAN_BUTTON_RATIO[1]
        x, y = _clamp_xy(x, y, size)
        self.log(
            f"[ticket] 方案1非16:10锚点定位：火力@({fire.cx:.0f},{fire.cy:.0f})"
            f" 缩放 {unit:.2f} → ({x:.0f},{y:.0f})"
        )
        return x, y

    def _pick_operator(self, game) -> None:
        """选干员页限时：按固定坐标点「突击」第 2 格；页面离开即视为完成。"""
        start = time.time()
        deadline = start + 12
        clicked = 0
        last_click = 0.0
        saw_page = False
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game, fast=True)
            except Exception as exc:
                self.log(f"[ticket] 选干员 OCR 失败: {exc}")
                time.sleep(0.5)
                continue
            text = self._text(lines)
            if "请选择干员" in text:
                saw_page = True
                if clicked < 4 and time.time() - last_click > 0.85:
                    W, H = image.size
                    point = self._op_select_point(lines, image.size)
                    if point is None and not is_16_10(image.size):
                        # fast 模式没认出锚点文字时，补一次完整 OCR 再定位
                        try:
                            full_image, full_lines = self._ocr(game)
                            point = self._op_select_point(
                                full_lines, full_image.size
                            )
                        except Exception as exc:
                            self.log(f"[ticket] 选干员锚点补识别失败: {exc}")
                    if point is None:
                        if not is_16_10(image.size):
                            self.log(
                                "[ticket] 选干员页未识别到「突击/已出战」锚点，"
                                "退回默认比例坐标"
                            )
                        point = (
                            W * OP_SELECT_RATIO[0],
                            H * OP_SELECT_RATIO[1],
                        )
                    px, py = point
                    winutil.click_client(game.hwnd, px, py)
                    clicked += 1
                    last_click = time.time()
                    self.log(
                        f"[ticket] 选干员：点击「突击」第 2 格 "
                        f"@({px:.0f},{py:.0f})（第{clicked}次）"
                    )
            elif clicked:
                # 点过选干员格后「请选择干员」消失 → 已进入加载
                self.log("[ticket] 已选择干员，等待进图")
                return
            elif not saw_page and lines and time.time() - start > 6:
                # 一直没识别到选干员页（可能已直接进加载）
                break
            time.sleep(0.4)
        self.log("[ticket] 选干员页未再出现，继续等待进图校验")

    def _wait_enter_match(self, game, timeout: float | None = None) -> None:
        timeout = timeout or float(self.timeouts.get("in_game", 150) or 150)
        deadline = time.time() + timeout
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game, fast=True)
            except Exception as exc:
                self.log(f"[ticket] 进图 OCR 失败: {exc}")
                time.sleep(1.0)
                continue
            text = self._text(lines)
            if "请选择干员" in text:
                # 匹配倒计时结束后弹出选干员页（限时）：立即点突击第 2 格
                self.log("[ticket] 出现选干员页，立即选择干员")
                self._pick_operator(game)
                time.sleep(0.8)
                continue
            if any(k in text for k in IN_GAME_KEYWORDS) or "普通" in text:
                self.log("[ticket] 已进入对局")
                return
            time.sleep(1.0)
        self._dump(game, "enter_timeout")
        raise TicketRunError("等待进入对局超时")

    # ---------- 背包：卸载子弹进安全箱 ----------
    def _open_inventory(self, game, timeout: float = 14.0):
        winutil.press_key("tab")
        start = time.time()
        deadline = start + timeout
        retried = False
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 背包 OCR 失败: {exc}")
                time.sleep(0.7)
                continue
            text = self._text(lines)
            if lines and (
                "本局收获" in text or ("安全箱" in text and "胸挂" in text)
            ):
                return image, lines
            if not retried and time.time() - start > 4.5:
                retried = True
                winutil.press_key("tab")
                self.log("[ticket] 未识别到背包界面，再按一次 Tab")
            time.sleep(0.8)
        self._dump(game, "inventory_timeout")
        raise TicketRunError("按 Tab 后未进入背包界面")

    def _weapon_slot_point(self, lines, size) -> tuple[float, float]:
        """武器槽点击位置：优先匹配配置的武器名；其次认槽内「口径」字样（如 7.62x54R）；
        都认不到才退回比例兜底（16:10 用 0.61H，16:9 实测武器槽在 0.68H 附近）。

        实测 2560x1440（16:9）：武器槽 @ y≈937~1100，槽内「SV-98」「7.62x54R」@(676,995)；
        旧兜底 (0.26W, 0.61H)=(666,878) 落在槽外，点开后找不到「卸载子弹」（16:44 日志）。
        """
        W, H = size
        keywords = self._weapon_keywords()
        candidates = []
        for line in lines:
            text = normalize(line.text).lower()
            if not (W * 0.15 < line.cx < W * 0.38):
                continue
            if not (H * 0.30 < line.cy < H * 0.85):
                continue
            if any(keyword in text for keyword in keywords):
                candidates.append(line)
        if candidates:
            candidates.sort(key=lambda l: l.cx)
            return candidates[0].cx, candidates[0].cy
        # 兜底 1：武器槽里的口径字样（就在武器槽格子里，16:9 / 16:10 通用）
        calibers = [
            line
            for line in lines
            if W * 0.15 < line.cx < W * 0.38
            and H * 0.45 < line.cy < H * 0.85
            and self._looks_like_caliber(normalize(line.text))
        ]
        if calibers:
            calibers.sort(key=lambda l: l.cy)
            return calibers[0].cx, calibers[0].cy
        if is_16_10(size):
            return W * 0.26, H * 0.61
        return W * 0.26, H * 0.68

    def _looks_like_caliber(self, text: str) -> bool:
        if not text or len(text) > 12:
            return False
        if CALIBER_RE.search(text) or CALIBER_LOOSE_RE.search(text):
            return True
        # 放大后只认出尾部：如 "4R"（7.62x54R）
        return bool(CALIBER_TAIL_RE.fullmatch(text))

    def _ammo_area_bounds(self, lines, size) -> tuple[float, float, float, float]:
        """弹药堆搜索区 (x_min, x_max, y_min, y_max)。

        16:9（2560×1440 实测）安全箱格子比 16:10 靠上：安全箱标题 y≈1066、格子 y≈1092 起，
        写死 0.78H(1123) 会把安全箱里的弹药堆（上一轮留下的或刚拖进去的）当成身上的
        残留堆，导致 `_ammo_done` 永远不成立。有「门禁卡包/安全箱」标题时以标题上沿为下界。
        """
        W, H = size
        if is_16_10(size):
            return W * 0.36, W * 0.63, H * 0.06, H * 0.70
        x_min, x_max, y_min = W * 0.27, W * 0.73, H * 0.05
        y_max = H * 0.72
        for line in lines or []:
            t = normalize(line.text)
            if not (x_min < line.cx < x_max):
                continue
            if "门禁卡包" in t or "安全箱" in t:
                y_max = min(y_max, line.top - 6 * H / 1200)
        return x_min, x_max, y_min, y_max

    def _ammo_stacks(self, lines, size) -> list[dict]:
        """胸挂/口袋/背包里未进安全箱的弹药堆。

        不依赖固定格子布局：从 OCR 文本里找「口径字样」所在格（如 7.62x54R / 5.56x45），
        再用附近数字取数量。常规/增强多份 OCR 结果可直接合并传入，按位置去重。
        """
        W, H = size
        x_min, x_max, y_min, y_max = self._ammo_area_bounds(lines, size)
        candidates: list[OcrLine] = []
        for line in lines:
            text = normalize(line.text)
            if not self._looks_like_caliber(text):
                continue
            if not (x_min < line.cx < x_max):
                continue
            if not (y_min < line.cy < y_max):
                continue
            candidates.append(line)
        # 同一格可能被不同模式识别出多行（如 "7.62x54R" 和 "54R"），按位置去重保留高分
        candidates.sort(key=lambda l: (-l.score, l.cy, l.cx))
        picked: list[OcrLine] = []
        for line in candidates:
            if any(
                abs(line.cx - other.cx) < W * 0.055
                and abs(line.cy - other.cy) < H * 0.035
                for other in picked
            ):
                continue
            picked.append(line)
        picked.sort(key=lambda l: (l.cy, l.cx))
        stacks: list[dict] = []
        for line in picked:
            stacks.append(
                {
                    "line": line,
                    "count": self._stack_count(lines, line, size),
                    "hover": (
                        line.cx + 8 * W / 1920,
                        line.cy + 20 * H / 1200,
                    ),
                }
            )
        return stacks

    def _stack_count(self, lines, stack_line, size) -> int | None:
        W, H = size
        scale_x, scale_y = W / 1920.0, H / 1200.0
        best = None
        for line in lines:
            text = normalize(line.text)
            if not COUNT_RE.fullmatch(text):
                continue
            dx = line.cx - stack_line.cx
            dy = line.cy - stack_line.cy
            if not (
                -6 * scale_x <= dx <= 70 * scale_x
                and 15 * scale_y <= dy <= 80 * scale_y
            ):
                continue
            deviation = abs(dy - 47 * scale_y)
            if best is None or deviation < best[1]:
                best = (int(text), deviation)
        return best[0] if best else None

    def _ammo_regions(self, lines, size) -> list[tuple[int, int, int, int]]:
        """按当前画面里的容器标题动态划出 胸挂/口袋/背包 段（适配不同装备布局）。

        标题 OCR 可能缺字（如「口袋:1/5」被读成「袋:1/5」），但只要识别到后续任一
        容器标题，上一段就延伸到下一个标题，避免整块口袋/胸挂区落在裁剪空隙里。
        """
        W, H = size
        if is_16_10(size):
            x0, x1 = int(W * 0.35), int(W * 0.64)
            y_min, y_max = H * 0.06, H * 0.70
        else:
            x0, x1 = int(W * 0.27), int(W * 0.73)
            # 16:9 下 0.78H 会盖到安全箱格子（标题 y≈0.74H），收到 0.72H
            y_min, y_max = H * 0.05, H * 0.72
        anchors: dict[str, float] = {}
        for line in lines:
            t = normalize(line.text)
            key = ""
            if "胸挂" in t and (t.startswith("胸挂") or ":" in t or "/" in t):
                key = "chest"
            elif (
                t.startswith("口袋")
                or (t.startswith("袋") and (":" in t or "/" in t))
            ):
                key = "pocket"
            elif "背包" in t and (t.startswith("背包") or ":" in t):
                key = "backpack"
            elif "门禁卡包" in t:
                key = "cards"
            elif "安全箱" in t:
                key = "safebox"
            if key and key not in anchors:
                anchors[key] = line.cy
        for key in ("chest", "pocket", "backpack"):
            # 容器标题都在画面上半部分；避免把物品名里的“胸挂/背包”等当标题
            if key in anchors and anchors[key] > H * 0.62:
                anchors.pop(key, None)
        regions: list[tuple[int, int, int, int]] = []

        def add(y0: float, y1: float) -> None:
            y0 = max(y0, y_min)
            y1 = min(y1, y_max)
            if y1 - y0 >= 24:
                regions.append((x0, int(y0), x1, int(y1)))

        bottom = anchors.get("cards") or anchors.get("safebox")
        labels = ["chest", "pocket", "backpack"]
        found_labels = [k for k in labels if k in anchors]
        if not found_labels:
            fallback_bottom = H * 0.68 if is_16_10(size) else y_max
            add(H * 0.07, (bottom or fallback_bottom) - 2)
            return regions
        for label in found_labels:
            start = anchors[label] + 6
            ends = [
                anchors[later]
                for later in labels[labels.index(label) + 1:]
                if later in anchors
            ]
            if bottom is not None and bottom > anchors[label]:
                ends.append(bottom)
            end = min(ends) if ends else y_max
            add(start, end - 2)
        return regions

    def _ammo_enhanced_pass(
        self, image, regions, sharp: bool = False
    ) -> list[OcrLine]:
        """对容器段做放大/锐化 OCR，补回图标上的小口径字（如 7.62x54R）。"""
        from PIL import ImageEnhance, ImageFilter

        W, _H = image.size
        backend = self.reader._backend()
        # 目标约为 1920 宽截图的 3.5 倍采样；高分辨率截图不用再放那么大
        factor = max(2.0, min(4.0, 3.5 * 1920.0 / max(1, W)))
        result: list[OcrLine] = []
        for x0, y0, x1, y1 in regions:
            try:
                if not sharp:
                    result += backend.recognize(
                        image,
                        region=(x0, y0, x1, y1),
                        upscale=factor,
                        max_dim=3200,
                    )
                    continue
                crop = image.crop((x0, y0, x1, y1))
                width, height = crop.size
                up = max(1, int(round(factor)))
                crop = crop.resize(
                    (width * up, height * up), Image.LANCZOS
                )
                crop = ImageEnhance.Contrast(crop).enhance(1.5).filter(
                    ImageFilter.UnsharpMask(radius=2, percent=180, threshold=2)
                )
                extra = backend.recognize(crop)
                for line in extra:
                    result.append(
                        OcrLine(
                            line.text,
                            line.left / up + x0,
                            line.top / up + y0,
                            line.right / up + x0,
                            line.bottom / up + y0,
                            line.score,
                        )
                    )
            except Exception as exc:
                self.log(f"[ticket] 弹药段增强 OCR 失败: {exc}")
        return result

    @staticmethod
    def _small_and_big(stacks: list[dict]) -> tuple[dict, dict]:
        if len(stacks) == 1:
            return stacks[0], stacks[0]
        counted = [s for s in stacks if s["count"] is not None]
        if len(counted) >= 2:
            ordered = sorted(counted, key=lambda s: s["count"])
            return ordered[0], ordered[-1]
        # 数量没识别出来：胸挂（靠上）是小堆，下方是大堆
        ordered = sorted(stacks, key=lambda s: s["line"].cy)
        return ordered[0], ordered[-1]

    def _safebox_target(self, lines, size) -> tuple[float, float]:
        W, H = size
        for line in lines:
            if "安全箱" in normalize(line.text):
                if is_16_10(size):
                    return (
                        line.cx - 8 * W / 1920,
                        line.cy + 74 * H / 1200,
                    )
                unit = line.height / 20.0 if line.height else W / 1920.0
                unit = max(0.5, min(3.0, unit))
                x, y = _clamp_xy(
                    line.cx - 8.0 * unit, line.cy + 74.0 * unit, size
                )
                self.log(
                    f"[ticket] 安全箱非16:10锚点定位：安全箱@{line.cx:.0f},{line.cy:.0f}"
                    f" → ({x:.0f},{y:.0f})"
                )
                return x, y
        return W * SAFEBOX_ICON_RATIO[0], H * SAFEBOX_ICON_RATIO[1]

    def _hover_and_f(self, game, stack: dict, desc: str) -> None:
        x, y = stack["hover"]
        winutil.move_client(game.hwnd, x, y)
        time.sleep(0.2)
        winutil.press_key("f")
        self.log(
            f"[ticket] {desc}（数量 {stack['count']}）"
            f"@({x:.0f},{y:.0f}) 按 F"
        )
        time.sleep(1.0)
        # 鼠标移开：否则悬停浮窗（物品名，如「7.62x54RT46M」）会被常规 OCR
        # 当成第二个子弹堆，导致一直判「还有 2 堆、未确认成功」
        try:
            winutil.move_client(game.hwnd, 40, 40)
        except Exception:
            pass

    def _peek_ammo_tooltip(self, game, stack: dict, size):
        """鼠标悬停约 1 秒读物品浮窗，判断该格是否弹药并读数量。

        返回 (状态, 数量, 浮窗文本)：状态 "ammo" / "no" / "unknown"。
        浮窗（如「7.62x51mm BPZ」+「511」）字号大，比格子图标上的小口径字可靠。
        """
        W, H = size
        hx, hy = stack["hover"]
        winutil.move_client(game.hwnd, hx, hy)
        time.sleep(1.25)
        try:
            shot = winutil.capture_client(game.hwnd)
            SW, SH = shot.size
            sx = hx * SW / max(1, W)
            sy = hy * SH / max(1, H)
            region = (
                max(0, int(sx - SW * 0.06)),
                max(0, int(sy - SH * 0.05)),
                min(SW, int(sx + SW * 0.24)),
                min(SH, int(sy + SH * 0.16)),
            )
            lines = self.reader._backend().recognize(
                shot, region=region, upscale=1.6, max_dim=2400
            )
        except Exception as exc:
            self.log(f"[ticket] 悬停浮窗 OCR 失败: {exc}")
            return "unknown", None, ""
        text = self._text(lines)
        # 只认「浮窗里某一整行」是弹药名称，避免整段区域把邻近背景小字拼进来误判；
        # 浮窗第二行的数字（如 511 / 462 / 473）不是堆叠数量，不能拿来当数量用。
        ammo_line = None
        for line in lines:
            t = normalize(line.text)
            if not t or len(t) > 24:
                continue
            if (
                re.search(r"(?i)\d+(?:[.,]\d+)?\s*mm", t)
                or CALIBER_RE.search(t)
                or CALIBER_LOOSE_RE.search(t)
                or any(tag in t.upper() for tag in ("T46M", "M855", "BPZ"))
            ):
                ammo_line = line
                break
        if ammo_line is not None:
            self.log(
                f"[ticket] 悬停确认弹药「{normalize(ammo_line.text)[:24]}」"
                f"@({hx:.0f},{hy:.0f})"
            )
            return "ammo", None, text
        if any(
            word in text
            for word in (
                "急救", "医疗", "护甲", "头盔", "防弹", "注射",
                "手术", "针剂", "药品", "食物", "饮料", "护目", "耳机",
            )
        ):
            self.log(f"[ticket] 悬停确认非弹药「{text[:20]}」@({hx:.0f},{hy:.0f})")
            return "no", None, text
        return "unknown", None, text

    def _ammo_probe_candidates(
        self, extra_lines, occupied: list[tuple[float, float]], size
    ) -> list[OcrLine]:
        """增强 OCR 里容器区内其它可疑文字碎片，作为悬停确认的补漏候选。"""
        W, H = size
        skip_words = (
            "胸挂", "口袋", "背包", "安全箱", "门禁", "收获",
            "装备", "显示", "长弓", "溪谷", "容量",
        )
        cands: list[OcrLine] = []
        for line in extra_lines:
            text = normalize(line.text)
            if len(text) < 2 or len(text) > 16:
                continue
            if is_16_10(size):
                b_x0, b_x1, b_y0, b_y1 = W * 0.36, W * 0.63, H * 0.08, H * 0.68
            else:
                b_x0, b_x1, b_y0, b_y1 = W * 0.27, W * 0.73, H * 0.05, H * 0.72
            if not (b_x0 < line.cx < b_x1 and b_y0 < line.cy < b_y1):
                continue
            if any(word in text for word in skip_words):
                continue
            if any(ch in text for ch in (":", "：", "/", "|")):
                continue
            # 只把看起来像口径/弹名的碎片当补漏候选，避免把急救包等杂物当弹药
            if not self._looks_like_caliber(text) and not any(
                tag in text.upper() for tag in ("T46M", "M855", "BPZ")
            ):
                continue
            if any(
                abs(line.cx - cx) < W * 0.045 and abs(line.cy - cy) < H * 0.03
                for cx, cy in occupied
            ):
                continue
            if any(
                abs(line.cx - other.cx) < W * 0.045
                and abs(line.cy - other.cy) < H * 0.03
                for other in cands
            ):
                continue
            cands.append(line)
        cands.sort(key=lambda l: -l.score)
        return cands

    def _verify_ammo_stacks(self, game, stacks, extra_lines, size):
        """悬停 1 秒用浮窗确认候选弹药堆、读准确数量，并尝试补漏。"""
        W, H = size
        occupied = [(s["line"].cx, s["line"].cy) for s in stacks]
        need_peek = len(stacks) < 2 or any(s["count"] is None for s in stacks)
        verified: list[dict] = []
        if need_peek:
            for s in stacks:
                _status, _count, _text = self._peek_ammo_tooltip(game, s, size)
                # 口径候选默认保留（避免悬停浮窗偶发没显示时误删真子弹堆）；
                # 数量仍用图标右下角数字（增强 OCR 已能读出），浮窗数字不是数量
                verified.append(s)
        else:
            verified = list(stacks)
        if len(verified) < 2 and extra_lines:
            for line in self._ammo_probe_candidates(
                extra_lines, occupied, size
            )[:8]:
                probe = {
                    "line": line,
                    "count": None,
                    "hover": (
                        line.cx + 8 * W / 1920,
                        line.cy + 20 * H / 1200,
                    ),
                }
                status, count, _text = self._peek_ammo_tooltip(
                    game, probe, size
                )
                if status != "ammo":
                    continue
                probe["count"] = count
                verified.append(probe)
                occupied.append((line.cx, line.cy))
                if len(verified) >= 2:
                    break
        # 鼠标移开，避免残留浮窗遮挡后续截图
        try:
            winutil.move_client(game.hwnd, W * 0.03, H * 0.03)
        except Exception:
            pass
        verified.sort(key=lambda s: (s["line"].cy, s["line"].cx))
        return verified

    def _inventory_state(self, game, verify: bool = True):
        image, lines = self._ocr(game)
        size = image.size
        stacks = self._ammo_stacks(lines, size)
        safe = self._safebox_count(lines)
        all_extra: list[OcrLine] = []
        if len(stacks) < 2:
            # 图标上的口径字很小（如 7.62x54R），常规 OCR 常漏；按容器标题动态分段
            # 放大 + 锐化补识别（位置/布局随装备变化也能找到）
            try:
                regions = self._ammo_regions(lines, size)
                merged = lines
                for sharp in (False, True):
                    extra = self._ammo_enhanced_pass(image, regions, sharp=sharp)
                    if not extra:
                        continue
                    all_extra += extra
                    cand = list(lines) + all_extra
                    found = self._ammo_stacks(cand, size)
                    if found and len(found) >= len(stacks):
                        better = len(found) > len(stacks) or (
                            sum(1 for s in found if s["count"] is not None)
                            >= sum(1 for s in stacks if s["count"] is not None)
                        )
                        if better:
                            stacks, merged = found, cand
                    if len(stacks) >= 2:
                        break
                if merged is not lines:
                    lines = merged
                    if safe is None:
                        safe = self._safebox_count(lines)
                    desc = "、".join(
                        f"({s['line'].cx:.0f},{s['line'].cy:.0f})"
                        f"「{normalize(s['line'].text)}」x{s['count']}"
                        for s in stacks
                    )
                    self.log(
                        f"[ticket] 增强 OCR 识别到子弹堆 {len(stacks)} 个: {desc}"
                    )
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[ticket] 增强识别弹药失败: {exc}")
        if verify:
            try:
                stacks = self._verify_ammo_stacks(game, stacks, all_extra, size)
            except RunCancelled:
                raise
            except Exception as exc:
                self.log(f"[ticket] 浮窗确认弹药失败: {exc}")
        return image, lines, stacks, safe

    @staticmethod
    def _ammo_done(stacks, safe, safe_before=None) -> bool:
        """仅当身上识别不到弹药堆 且 安全箱占用格数比卸载前增加，才算转移成功。"""
        if stacks:
            return False
        if safe is None:
            return False
        return safe > (safe_before or 0) and safe > 0

    def _try_merge_then_store(self, game, safe_before, state=None) -> bool:
        """方案 2：小堆 F 合并到大堆，再对大堆 F 进安全箱。"""
        if state is None:
            image, lines, stacks, safe = self._inventory_state(game)
        else:
            image, lines, stacks, safe = state
        if self._ammo_done(stacks, safe, safe_before):
            return True
        if len(stacks) < 2:
            if stacks:
                self._hover_and_f(game, stacks[0], "只剩一堆，直接进安全箱")
                image, lines, stacks, safe = self._inventory_state(game)
            ok = self._ammo_done(stacks, safe, safe_before)
            if not ok:
                self.log(
                    f"[ticket] 方案2：stacks={len(stacks)}，"
                    f"安全箱 {safe_before} → {safe}，未确认成功"
                )
            return ok
        small, _big = self._small_and_big(stacks)
        self._hover_and_f(game, small, "方案2：小堆按 F 合并")
        image, lines, stacks, safe = self._inventory_state(game)
        if len(stacks) >= 2:
            # 再试一次小堆（可能 hover 没命中）
            small, _big = self._small_and_big(stacks)
            self._hover_and_f(game, small, "方案2：小堆再按 F 合并")
            image, lines, stacks, safe = self._inventory_state(game)
            if len(stacks) >= 2:
                self.log("[ticket] 方案2：两堆仍在，改用方案1")
                return False
        if not stacks:
            ok = self._ammo_done(stacks, safe, safe_before)
            if not ok:
                self.log(
                    f"[ticket] 方案2：合并后未识别到子弹堆，但安全箱未增加"
                    f"（{safe_before} → {safe}），判定失败"
                )
            return ok
        self._hover_and_f(game, stacks[0], "方案2：大堆按 F 进安全箱")
        image, lines, stacks, safe = self._inventory_state(game)
        ok = self._ammo_done(stacks, safe, safe_before)
        if not ok:
            self.log(
                f"[ticket] 方案2：大堆按 F 后 stacks={len(stacks)}，"
                f"安全箱 {safe_before} → {safe}，未确认成功"
            )
        return ok

    def _try_store_big_then_drag(self, game, safe_before):
        """方案 1：大堆 F 进安全箱，小堆拖到安全箱图标。返回 (ok, 最新 stacks, 最新 safe)"""
        image, lines, stacks, safe = self._inventory_state(game)
        if self._ammo_done(stacks, safe, safe_before):
            return True, stacks, safe
        if not stacks:
            return False, stacks, safe
        _small, big = self._small_and_big(stacks)
        self._hover_and_f(game, big, "方案1：大堆按 F 进安全箱")
        image, lines, stacks, safe = self._inventory_state(game)
        if not stacks:
            return self._ammo_done(stacks, safe, safe_before), stacks, safe
        small = stacks[0]
        tx, ty = self._safebox_target(lines, image.size)
        sx, sy = small["hover"]
        self.log(
            f"[ticket] 方案1：拖拽剩余弹药堆（数量 {small['count']}）"
            f"@({sx:.0f},{sy:.0f}) → 安全箱图标 @({tx:.0f},{ty:.0f})"
        )
        winutil.drag_client(game.hwnd, sx, sy, tx, ty)
        time.sleep(1.0)
        image, lines, stacks, safe = self._inventory_state(game)
        return self._ammo_done(stacks, safe, safe_before), stacks, safe

    def _dump_safe_ammo(self, game) -> None:
        image, lines = self._open_inventory(game)
        safe_before = self._safebox_count(lines) or 0
        W, H = image.size
        wx, wy = self._weapon_slot_point(lines, image.size)
        self.log(f"[ticket] 点击武器槽 @({wx:.0f},{wy:.0f})")
        winutil.click_client(game.hwnd, wx, wy)
        time.sleep(0.9)
        image, lines = self._ocr(game)
        unload = self._find_short(lines, "卸载子弹", min_score=0.55) or self._find(
            lines, "卸载子弹", min_score=0.58
        )
        if unload is None:
            self._dump(game, "unload_btn_missing", lines)
            raise TicketRunError("物品详情未找到「卸载子弹」")
        self._click_line(game, unload, "「卸载子弹」")
        time.sleep(1.1)
        self.log(f"[ticket] 卸载前安全箱占用 {safe_before}")
        image, lines, stacks, safe = self._inventory_state(game)
        if len(stacks) < 2:
            self.log(
                f"[ticket] 卸载后仅识别到 {len(stacks)} 堆子弹，重试一次卸载"
            )
            winutil.click_client(game.hwnd, wx, wy)
            time.sleep(0.8)
            image, lines = self._ocr(game)
            unload = self._find_short(
                lines, "卸载子弹", min_score=0.55
            ) or self._find(lines, "卸载子弹", min_score=0.58)
            if unload is not None:
                self._click_line(game, unload, "「卸载子弹」")
                time.sleep(1.1)
            image, lines, stacks, safe = self._inventory_state(game)
            self.log(
                f"[ticket] 重试卸载后识别到 {len(stacks)} 堆子弹，"
                f"安全箱 {safe_before} → {safe}"
            )
        if not self._try_merge_then_store(
            game, safe_before, (image, lines, stacks, safe)
        ):
            ok, stacks, safe = self._try_store_big_then_drag(game, safe_before)
            if not ok:
                self._dump(game, "ammo_transfer_fail")
                raise TicketRunError(
                    f"子弹转移进安全箱失败（安全箱 {safe_before} → {safe}，"
                    f"残留子弹堆 {len(stacks)}）"
                )
        self.log("[ticket] 子弹已进安全箱，按 Tab 关闭背包")
        winutil.press_key("tab")
        time.sleep(0.9)

    # ---------- 自倒/等待救援/放弃战斗 ----------
    def _yellow_ratio(self, image: Image.Image, box: tuple[int, int, int, int]) -> float:
        x0, y0, x1, y1 = box
        if x1 <= x0 or y1 <= y0:
            return 0.0
        crop = image.convert("RGB").crop((x0, y0, x1, y1))
        pixels = list(crop.getdata())
        if not pixels:
            return 0.0
        hits = sum(
            1
            for r, g, b in pixels
            if r > 150 and g > 110 and b < 110 and r - b > 70 and g - b > 45
        )
        return hits / len(pixels)

    def _plus_state(self, image: Image.Image, lines, name: str) -> str:
        """左下角小队列表里本人名字左侧是否出现黄色「+」。"""
        if not name or image is None:
            return ""
        W, H = image.size
        for line in lines:
            text = normalize(line.text)
            if not text:
                continue
            if line.cx > W * 0.35 or line.cy < H * 0.45:
                continue
            if _name_match(name, text) < 0.72:
                continue
            box = (
                max(0, int(line.left - 70 * W / 1920)),
                max(0, int(line.top - 14 * H / 1200)),
                min(W, int(line.left + 6 * W / 1920)),
                min(H, int(line.bottom + 14 * H / 1200)),
            )
            ratio = self._yellow_ratio(image, box)
            if ratio >= 0.01:
                self.log(
                    f"[ticket] 识别到「{text}」左侧黄色+（黄色占比 {ratio:.3f}）"
                )
                return "plus"
        return ""

    def _is_result_page(self, lines) -> bool:
        """是否出现对局结算页（撤离失败/撤离成功）"""
        text = self._text(lines)
        return any(k in text for k in RESULT_PAGE_KEYWORDS)

    def _down_self_and_wait(
        self, game, account: dict | None, stop_on_result: bool = False
    ) -> None:
        """视角下压 + V 自倒 → 等等待救援 → 长按空格求援 → 等黄色「+」。

        stop_on_result=True（整备全流程用）：等待期间每 5s 检查一次是否出现
        「撤离失败」结算页（角色直接死亡），出现则抛 MatchResultReached，
        由调用方按「成功」处理（直接 Alt+F4 退出）。跑券默认 False，行为不变。
        """
        name = str((account or {}).get("game_name") or "").strip()
        if not name:
            self.log(
                "[ticket] 该账号未配置局内昵称，倒地后只用「等待救援」兜底"
            )
        # C4 键位：账号管理里配置（点输入框按键捕获），必填，不再默认 v
        down_key = str((account or {}).get("down_key") or "").strip().lower()
        if not down_key:
            raise TicketRunError("该账号未配置 C4 键位，请先在「账号管理」里填写")
        try:
            winutil._vk_for(down_key)
        except Exception:
            raise TicketRunError(f"账号配置的 C4 键位「{down_key}」不支持")
        # 先确认背包已关闭（按 Tab 关闭失败时补按）
        for _ in range(3):
            try:
                image, lines = self._ocr(game, fast=True)
            except Exception:
                break
            if "本局收获" not in self._text(lines):
                break
            self.log("[ticket] 背包仍打开，再按一次 Tab")
            winutil.press_key("tab")
            time.sleep(0.8)
        self.log(f"[ticket] 视角下压到底并按 {down_key.upper()} 释放技能自倒")
        winutil.move_mouse_rel(0, 2000, steps=20)
        time.sleep(0.35)

        downed = False
        for attempt in range(3):
            cancel.check()
            winutil.press_key(down_key)
            deadline = time.time() + 12
            while time.time() < deadline:
                cancel.check()
                try:
                    image, lines = self._ocr(game, fast=True)
                except Exception as exc:
                    self.log(f"[ticket] 倒地 OCR 失败: {exc}")
                    time.sleep(0.6)
                    continue
                text = self._text(lines)
                if stop_on_result and self._is_result_page(lines):
                    self.log("[ticket] 等待期间出现「撤离失败」结算页")
                    raise MatchResultReached("出现对局结算页")
                if "等待救援" in text or self._plus_state(image, lines, name):
                    downed = True
                    break
                if "请选择干员" in text or "本局收获" in text:
                    # 不在局内（例如仍在选干员/背包），补一次 Tab/等待
                    time.sleep(0.6)
                    continue
                time.sleep(0.6)
            if downed:
                break
            self.log(
                f"[ticket] 按 {down_key.upper()} 后未检测到倒地（第{attempt + 1}次），准备重试"
            )
            winutil.move_mouse_rel(0, 400, steps=4)
            time.sleep(0.3)
        if not downed:
            self._dump(game, "down_fail")
            raise TicketRunError(f"按 {down_key.upper()} 后未进入倒地/等待救援状态")
        self.log("[ticket] 已进入倒地/等待救援")
        if not name:
            return
        # 倒地后等约 20 秒，长按空格约 5 秒求援，本人名字左侧才会出现黄色「+」
        rescue_wait = float(self.section.get("rescue_wait_seconds", 20) or 0)
        hold_seconds = float(self.section.get("rescue_hold_seconds", 5) or 0)
        if rescue_wait > 0:
            self.log(f"[ticket] 等待救援出现后先等 {rescue_wait:g} 秒再按空格求援")
            wait_deadline = time.time() + rescue_wait
            next_result_check = time.time() if stop_on_result else float("inf")
            while time.time() < wait_deadline:
                cancel.check()
                if time.time() >= next_result_check:
                    next_result_check = time.time() + 5.0
                    try:
                        _img, lines = self._ocr(game, fast=True)
                    except Exception:
                        lines = []
                    if self._is_result_page(lines):
                        self.log("[ticket] 等待期间出现「撤离失败」结算页")
                        raise MatchResultReached("出现对局结算页")
                time.sleep(0.25)
        if hold_seconds > 0:
            self.log(f"[ticket] 长按空格 {hold_seconds:g} 秒求援，触发黄色「+」")
            winutil.hold_key("space", hold_seconds, check_cancel=True)
            time.sleep(1.0)

        timeout = float(self.section.get("down_wait_seconds", 60) or 60)
        deadline = time.time() + timeout
        next_result_check = time.time()
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game, fast=False)
            except Exception as exc:
                self.log(f"[ticket] 等待救援 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if stop_on_result and time.time() >= next_result_check:
                next_result_check = time.time() + 5.0
                if self._is_result_page(lines):
                    self.log("[ticket] 等待期间出现「撤离失败」结算页")
                    raise MatchResultReached("出现对局结算页")
            if self._plus_state(image, lines, name) == "plus":
                self.log("[ticket] 本人名字左侧出现黄色「+」，可以放弃战斗")
                return
            time.sleep(0.9)
        self.log("[ticket] 等待黄色「+」超时，继续执行放弃战斗")

    def _abandon_match(self, game, timeout: float = 60.0) -> None:
        """放弃战斗并回到大厅（最多 timeout 秒，默认 60）。

        实测（2026-12-28，2560x1600）：等待救援/观战页右下角是「[E] 退出观战」，
        按 E 直接弹确认框「你仍然有一次被复活机会，是否退出战斗?」[取消][确认]，
        点「确认」即可退出，不再需要「ESC 菜单 → 放弃战斗」（按 E 3 次还没弹确认框
        时兜底走旧路径）。
        点完确认后可能先弹「赛季通行证进度」页（底部「空格 继续」）或结算/过渡页：
          确认弹窗 → 点「确认」
          等待救援/观战页（downed）→ 按 E
          大厅 → 完成；行动基地 hub → 按 Tab 回大厅
          其它不认识的页面 → 每 5 秒按一次空格
        """
        deadline = time.time() + timeout
        next_space = time.time() + 5
        next_e = 0.0
        e_count = 0
        esc_count = 0
        last_esc = 0.0
        last_tab = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 放弃战斗 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if not lines:
                time.sleep(0.6)
                continue
            W, H = image.size
            text = self._text(lines)
            page = self._page(lines, image.size)
            now = time.time()
            if page == "lobby":
                self.log("[ticket] 已回到大厅")
                return
            if page == "hub":
                if now - last_tab > 1.4:
                    self.log("[ticket] 处于行动基地漫游页，按 Tab 回到大厅主页")
                    winutil.press_key("tab")
                    last_tab = now
                    time.sleep(1.0)
                continue
            # 确认弹窗：「你仍然有一次被复活机会，是否退出战斗?」[取消][确认]
            # 以及旧的「战斗仍在继续，确认放弃战斗?」[取消][确认]
            confirm = self._find_short(
                lines, "确认", min_score=0.7, x_min=W * 0.3, x_max=W * 0.8
            )
            cancel_btn = self._find_short(
                lines, "取消", min_score=0.7, x_min=W * 0.2, x_max=W * 0.8
            )
            if confirm is not None and (
                cancel_btn is not None
                or "放弃战斗" in text
                or "退出战斗" in text
            ):
                self._click_line(game, confirm, "弹窗「确认」")
                time.sleep(1.3)
                continue
            # 旧 ESC 菜单里的「放弃战斗」按钮（兜底）
            item = self._find_short(
                lines,
                "放弃战斗",
                min_score=0.7,
                x_min=W * 0.3,
                x_max=W * 0.7,
                y_max=H * 0.95,
            )
            if item is not None:
                self._click_line(game, item, "「放弃战斗」")
                time.sleep(1.4)
                continue
            if page == "downed":
                # 等待救援/观战页：按 E（退出观战）→ 弹确认框
                if e_count < 3 and now >= next_e:
                    winutil.press_key("e")
                    e_count += 1
                    next_e = now + 1.6
                    self.log(f"[ticket] 按 E 退出观战（第{e_count}次）")
                    time.sleep(1.0)
                    continue
                # 按 E 几次没弹确认框：兜底走旧路径 ESC 菜单 → 放弃战斗
                if now - last_esc > 1.5 and esc_count < 6:
                    winutil.press_key("escape")
                    esc_count += 1
                    last_esc = now
                    self.log(
                        f"[ticket] 按 E 未弹确认框，按 ESC 打开菜单（第{esc_count}次）"
                    )
                    time.sleep(1.0)
                    continue
            if now >= next_space:
                self.log("[ticket] 未识别到大厅页，按空格跳过过渡")
                winutil.press_key("space")
                next_space = now + 5.0
            time.sleep(0.8)
        self._dump(game, "abandon_fail")
        raise TicketRunError("放弃战斗后未能回到大厅")

    # ---------- 仓库转移 ----------
    def _goto_warehouse(self, game, timeout: float | None = None) -> None:
        timeout = timeout or float(self.section.get("warehouse_timeout", 60) or 60)
        deadline = time.time() + timeout
        next_space = time.time() + 5
        next_click = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 仓库页 OCR 失败: {exc}")
                time.sleep(0.8)
                continue
            if not lines:
                time.sleep(0.6)
                continue
            W, H = image.size
            page = self._page(lines, image.size)
            now = time.time()
            if page == "warehouse":
                self.log("[ticket] 已进入仓库页")
                return
            if page == "hub":
                self.log("[ticket] 处于行动基地漫游页，按 Tab 回到大厅主页")
                winutil.press_key("tab")
                time.sleep(1.2)
                continue
            if page == "lobby" and now >= next_click:
                tab = self._find_short(
                    lines,
                    "仓库",
                    min_score=0.74,
                    x_min=W * 0.08,
                    x_max=W * 0.30,
                    y_max=H * 0.14,
                )
                if tab is not None:
                    self._click_line(game, tab, "顶部「仓库」")
                    next_click = now + 3.0
                    time.sleep(1.1)
                    continue
            if now >= next_space:
                self.log("[ticket] 未识别到仓库页，按空格跳过过渡")
                winutil.press_key("space")
                next_space = now + 5.0
            time.sleep(0.9)
        self._dump(game, "warehouse_timeout")
        raise TicketRunError("等待进入仓库页超时（1 分钟）")

    def _find_safebox_expired(self, lines, size):
        """在安全箱标签附近找「已过期」文字（门禁卡包过期提示在上方，不算）。

        找到返回该 OCR 行（点击它=点安全箱图标区域，进入安全箱选择页）。
        """
        W, H = size
        anchor = None
        for line in lines:
            if "安全箱" in normalize(line.text):
                anchor = line
                break
        if anchor is None:
            return None
        best = None
        for line in lines:
            text = normalize(line.text)
            if "过期" not in text:
                continue
            # 只看安全箱标签下方附近（图标区域），排除上方「高级门禁卡包已过期」
            if line.cy < anchor.cy - 5 or line.cy - anchor.cy > H * 0.22:
                continue
            if abs(line.cx - anchor.cx) > W * 0.15:
                continue
            if best is None or line.cy < best.cy:
                best = line
        return best

    def _fix_expired_safebox(self, game, lines, size) -> bool:
        """安全箱图标显示「已过期」时：点图标 → 选择页从下往上逐个点档位 →
        右侧出现「使用」就点 → Esc 回仓库。返回 True 表示处理过（调用方需重新 OCR）。"""
        expired = self._find_safebox_expired(lines, size)
        _count, cap = self._safebox_info(lines, game)
        if expired is None and cap != 0:
            return False
        if expired is not None:
            tx, ty = expired.cx, expired.cy
            self.log(
                f"[ticket] 安全箱显示「{normalize(expired.text)}」，"
                f"点击图标区域 @({tx:.0f},{ty:.0f})"
            )
        else:
            tx, ty = self._safebox_target(lines, size)
            self.log(f"[ticket] 安全箱容量为 0，点击安全箱图标 @({tx:.0f},{ty:.0f})")
        winutil.click_client(game.hwnd, tx, ty)
        time.sleep(1.3)
        # 从下往上：顶级 → 高级 → 进阶 → 基础（基础必然可用）
        for tier in reversed(SAFEBOX_TIERS):
            cancel.check()
            try:
                image, lines2 = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 安全箱选择页 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            W2, _H2 = image.size
            # 右侧详情标题也会出现档位名，取最左边（左侧列表）那个
            cands = [
                l for l in lines2
                if tier in normalize(l.text) and l.cx < W2 * 0.35
            ]
            if not cands:
                self.log(f"[ticket] 安全箱选择页未看到档位「{tier}」，试下一个")
                continue
            pick = min(cands, key=lambda l: l.cx)
            self.log(f"[ticket] 点击安全箱档位「{tier}」@({pick.cx:.0f},{pick.cy:.0f})")
            winutil.click_client(game.hwnd, pick.cx, pick.cy)
            time.sleep(0.9)
            try:
                image, lines3 = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 安全箱选择页 OCR 失败: {exc}")
                continue
            W3, H3 = image.size
            use_btn = self._find_short(
                lines3, "使用", min_score=0.6, x_min=W3 * 0.5, y_min=H3 * 0.5
            )
            if use_btn is None:
                self.log(f"[ticket] 档位「{tier}」右侧没有「使用」，试下一个档位")
                continue
            self.log(f"[ticket] 点击「使用」@({use_btn.cx:.0f},{use_btn.cy:.0f})（{tier}）")
            winutil.click_client(game.hwnd, use_btn.cx, use_btn.cy)
            time.sleep(1.2)
            # 使用后可能直接回仓库，也可能还在选择页：按 Esc 回仓库并确认
            for _ in range(4):
                cancel.check()
                try:
                    image, lines4 = self._ocr(game)
                except Exception as exc:
                    self.log(f"[ticket] 回仓库 OCR 失败: {exc}")
                    time.sleep(0.6)
                    continue
                if lines4 and self._page(lines4, image.size) == "warehouse":
                    self.log(f"[ticket] 已选用「{tier}」并回到仓库页")
                    return True
                winutil.press_key("escape")
                time.sleep(0.9)
            self._dump(game, "safebox_use_fail")
            raise TicketRunError("选择安全箱后未能回到仓库页")
        self._dump(game, "safebox_expired_fail")
        raise TicketRunError("安全箱已过期，但安全箱选择页里没有出现「使用」")

    def _transfer_safebox(self, game) -> int | None:
        """仓库页：先处理安全箱过期 → 直接按 Ctrl+F 转移全部 → 确认安全箱变 0/N。

        返回读到的安全箱容量 N（「安全箱: 0/N」的分母）；读不到返回 None。
        """
        for attempt in range(5):
            cancel.check()
            image, lines = self._ocr(game)
            W, H = image.size
            if attempt == 0 and self._fix_expired_safebox(game, lines, image.size):
                image, lines = self._ocr(game)
                W, H = image.size
            before, cap = self._safebox_info(lines, game)
            if attempt == 0:
                # 到了仓库页直接按 Ctrl+F 转移全部，不需要把鼠标移到安全箱区域
                winutil.press_ctrl("f")
                self.log("[ticket] 仓库页按 Ctrl+F 转移全部")
            else:
                btn = self._find(
                    lines, "转移全部", min_score=0.6, y_min=H * 0.85
                ) or self._find(lines, "转移全部", min_score=0.6)
                if btn is not None:
                    self._click_line(game, btn, "「转移全部」")
                else:
                    winutil.press_ctrl("f")
                    self.log("[ticket] 再次按 Ctrl+F 转移全部")
            time.sleep(1.1)
            image, lines = self._ocr(game)
            after, cap_after = self._safebox_info(lines, game)
            cap = cap_after or cap
            self.log(f"[ticket] 安全箱数量 {before} → {after}（容量 {cap}）")
            if after == 0:
                self.log(f"[ticket] 安全箱已变为 0/{cap if cap else 'x'}，转移成功")
                return cap
        self._dump(game, "safebox_transfer_fail")
        raise TicketRunError("安全箱转移失败（安全箱仍不为 0）")

    def _esc_to_lobby(self, game, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        last_esc = 0.0
        while time.time() < deadline:
            cancel.check()
            try:
                image, lines = self._ocr(game)
            except Exception as exc:
                self.log(f"[ticket] 回大厅 OCR 失败: {exc}")
                time.sleep(0.6)
                continue
            if lines:
                page = self._page(lines, image.size)
                if page == "lobby":
                    return True
                if page == "hub":
                    if time.time() - last_esc > 1.3:
                        self.log("[ticket] 处于行动基地漫游页，按 Tab 回到大厅主页")
                        winutil.press_key("tab")
                        last_esc = time.time()
                        time.sleep(1.0)
                    continue
                if activity_continue_hint(lines, image.size):
                    if time.time() - last_esc > 1.3:
                        self.log("[ticket] 底部出现「继续」→ 按空格（全屏活动页）")
                        winutil.press_key("space")
                        last_esc = time.time()
                        time.sleep(2.0)
                    continue
            if time.time() - last_esc > 1.3:
                winutil.press_key("escape")
                last_esc = time.time()
            time.sleep(0.8)
        return False

    # ---------- 主流程 ----------
    def run(
        self, game, account: dict | None = None, manual: bool = False
    ) -> dict:
        cancel.check()
        label = account["label"] if account else "默认"
        key = account["key"] if account else ""
        if not manual and not self.account_enabled(account):
            self.log("[ticket] 制式套装空闲跑图未启用/账号未勾选，跳过")
            return {"skipped": "disabled"}
        self.log(
            f"[ticket] 开始制式套装跑图（{label}"
            f"{'，手动测试' if manual else ''}；新兵券+火力方案1，直到 0/10）"
        )
        result = {
            "account": key,
            "label": label,
            "rounds": 0,
            "voucher_start": None,
            "manual": manual,
            "error": "",
        }
        rounds = 0
        last_voucher: int | None = None
        last_info: dict | None = None
        last_read_at: datetime | None = None
        consumed_since_read = False
        recorded_state: dict | None = None
        # 每轮占安全箱 1 格：开跑前先清一次并读「安全箱: 0/N」的容量 N，之后每 N 轮才进仓库转移
        transfer_every = 1
        try:
            winutil.activate(game.hwnd)
            # 开跑前先去仓库清一次安全箱（图标显示「已过期」则先换一个可用的安全箱）
            self._goto_warehouse(game)
            capacity = self._transfer_safebox(game)
            if capacity and capacity > 0:
                transfer_every = int(capacity)
            result["safebox_capacity"] = capacity
            self.log(
                f"[ticket] 安全箱容量 {capacity if capacity else '未知'}，"
                f"之后每 {transfer_every} 轮进仓库转移一次"
            )
            if not self._esc_to_lobby(game):
                raise TicketRunError("仓库页按 ESC 未能回到大厅")
            while True:
                cancel.check()
                max_rounds = self._max_rounds()
                if max_rounds and rounds >= max_rounds:
                    self.log(f"[ticket] 达到最大轮数 {max_rounds}，结束跑图")
                    break
                self._voucher_info = None
                self._voucher_read_at = None
                voucher = self._goto_plan_page(game)
                info = getattr(self, "_voucher_info", None)
                read_at = getattr(self, "_voucher_read_at", None)
                if info is not None and info.get("count") is not None:
                    last_info = dict(info)
                    last_read_at = read_at
                    consumed_since_read = False
                if result["voucher_start"] is None:
                    result["voucher_start"] = voucher
                if not manual and rounds == 0:
                    min_v = self.min_vouchers_to_run()
                    if voucher < min_v:
                        self.log(
                            f"[ticket] 实际新兵券 {voucher} 张，未达 {min_v} 张"
                            f"门槛，跳过本次自动跑图"
                        )
                        result["skipped"] = "insufficient_vouchers"
                        if last_info is not None:
                            recorded_state = self._record_recovery(
                                last_info, last_read_at, voucher, account=account
                            )
                            result["voucher_ready_at"] = recorded_state.get(
                                "ready_at"
                            )
                            result["next_recover_at"] = recorded_state.get(
                                "next_recover_at"
                            )
                        self._back_to_lobby(game, timeout=10)
                        break
                if voucher <= 0:
                    self.log("[ticket] 新兵券已用完（0/10），结束跑图")
                    self._back_to_lobby(game, timeout=10)
                    break
                if last_voucher is not None and voucher >= last_voucher:
                    raise TicketRunError(
                        f"新兵券数量未减少（{last_voucher}→{voucher}），"
                        f"停止避免空转"
                    )
                last_voucher = voucher
                self.log(f"[ticket] 第 {rounds + 1} 轮开始（当前新兵券 {voucher}）")
                self._buy_and_deploy(game)
                self._wait_enter_match(game)
                consumed_since_read = True
                self._dump_safe_ammo(game)
                self._down_self_and_wait(game, account)
                # 按 E 退出观战 → 确认弹窗点确认 → 未知页每 5 秒空格，最多 60 秒回大厅
                self._abandon_match(game)
                rounds += 1
                result["rounds"] = rounds
                if rounds % transfer_every == 0:
                    # 安全箱已占满 transfer_every 格：进仓库转移一次并刷新容量
                    self._goto_warehouse(game)
                    capacity = self._transfer_safebox(game)
                    if capacity and capacity > 0:
                        transfer_every = int(capacity)
                    if not self._esc_to_lobby(game):
                        raise TicketRunError("仓库页按 ESC 未能回到大厅")
                    self.log(
                        f"[ticket] 第 {rounds} 轮完成，已转移安全箱并回到大厅"
                        f"（每 {transfer_every} 轮转移一次）"
                    )
                else:
                    # 安全箱还没满：不进仓库，放弃战斗后已直接回到大厅
                    self.log(
                        f"[ticket] 第 {rounds} 轮完成，已回到大厅"
                        f"（安全箱 {rounds % transfer_every}/{transfer_every}，"
                        f"满 {transfer_every} 轮再进仓库转移）"
                    )
        except RunCancelled:
            raise
        except Exception as exc:
            result["error"] = str(exc)
            self.log(f"[ticket] 跑图失败: {exc}")
            self._dump(game, "fail")
        finally:
            if last_info is not None and recorded_state is None:
                free_count = int(last_info.get("count") or 0)
                effective = max(0, free_count - (1 if consumed_since_read else 0))
                state = self._record_recovery(
                    last_info, last_read_at, effective, account=account
                )
                if state:
                    result["voucher_ready_at"] = state.get("ready_at")
                    result["next_recover_at"] = state.get("next_recover_at")
        result["rounds"] = rounds
        self.log(f"[ticket] 跑图结束: {result}")
        return result
