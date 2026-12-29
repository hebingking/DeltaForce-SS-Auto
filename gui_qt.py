"""PySide6 版主界面（方案 B：UI 层用 Qt 重构，业务继续复用现有服务）。

与 gui.py（tkinter/ttkbootstrap 版）对外接口保持一致：
  QtSettingsWindow(config, logger, reader, schedule, base_dir)
  信号 show_requested / close_requested（线程安全，供托盘回调使用）
  方法 show() / hide() / close_for_exit()
"""
from __future__ import annotations

import copy
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QIcon, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import autodetect
from accounts import (
    AccountStore,
    SecretStore,
    SecretStoreError,
    get_accounts,
    normalize_account_item,
)
from arrange import ARMOR_TYPES, DEFAULT_ITEMS
from exchange import format_accounts_history
from planner import compute_schedule
from ticket_run import estimate_vouchers

AUTOSTART_TASK = "orc-sjz"
APP_VERSION = "v0.10"

QSS = """
QMainWindow, QWidget {
    background-color: #f5f7fa;
    color: #202938;
    font-family: "Microsoft YaHei UI";
    font-size: 9pt;
}
QFrame#topBar, QFrame#footerBar {
    background-color: #ffffff;
    border-bottom: 1px solid #e1e6ed;
}
QFrame#footerBar { border-top: 1px solid #e1e6ed; border-bottom: none; }
QLabel#appTitle { font-size: 13pt; font-weight: 700; color: #16324f; }
QLabel#pageTitle { font-size: 12pt; font-weight: 700; color: #16324f; }
QLabel#muted { color: #7a8699; }
QFrame#card {
    background-color: #ffffff;
    border: 1px solid #e1e6ed;
    border-radius: 8px;
}
QFrame#cardClickable {
    background-color: #ffffff;
    border: 1px solid #e1e6ed;
    border-radius: 8px;
}
QFrame#cardClickable:hover {
    border-color: #8bb8f0;
    background-color: #f5f9ff;
}
QLabel#cardTitle { color: #7a8699; font-size: 8.5pt; }
QLabel#cardValue { font-size: 14pt; font-weight: 700; color: #16324f; }
QLabel#cardValueSmall { font-size: 11pt; font-weight: 700; color: #16324f; }
QPushButton {
    background-color: #ffffff;
    border: 1px solid #dce2ea;
    border-radius: 6px;
    padding: 6px 12px;
}
QPushButton:hover { background-color: #edf4ff; border-color: #8bb8f0; }
QPushButton:checked { background-color: #e5efff; color: #1769c2; border-color: #8bb8f0; }
QPushButton#primary {
    background-color: #1f7ae0; color: #ffffff; border-color: #1f7ae0;
}
QPushButton#primary:hover { background-color: #1769c2; }
QPushButton#danger { color: #c0392b; border-color: #e6b0aa; }
QPushButton#nav {
    text-align: left; padding: 8px 12px; border: 1px solid transparent;
    background-color: transparent;
}
QPushButton#nav:hover { background-color: #eef3fa; }
QPushButton#nav:checked {
    background-color: #e5efff; color: #1769c2; border-color: #8bb8f0; font-weight: 600;
}
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit {
    background-color: #ffffff;
    border: 1px solid #d7dee8;
    border-radius: 5px;
    padding: 4px 6px;
    min-height: 20px;
}
QPlainTextEdit { font-family: Consolas; font-size: 9pt; }
QTableWidget {
    background-color: #ffffff;
    alternate-background-color: #f7f9fc;
    border: 1px solid #e1e6ed;
    gridline-color: #edf0f4;
    selection-background-color: #dceaff;
    selection-color: #173b66;
}
QHeaderView::section {
    background-color: #f0f3f7;
    border: none;
    border-bottom: 1px solid #dce2ea;
    padding: 6px;
    font-weight: 600;
}
QGroupBox {
    border: 1px solid #e1e6ed; border-radius: 8px; margin-top: 12px;
    background-color: #ffffff; padding: 10px;
}
QGroupBox::title {
    subcontrol-origin: margin; left: 10px; padding: 0 4px;
    color: #16324f; font-weight: 600;
}
QTabWidget::pane { border: 1px solid #e1e6ed; border-radius: 6px; background: #ffffff; }
QTabBar::tab {
    padding: 7px 16px; border: 1px solid #e1e6ed; border-bottom: none;
    border-top-left-radius: 6px; border-top-right-radius: 6px;
    background: #eef2f7; color: #4a5568; margin-right: 2px;
}
QTabBar::tab:selected { background: #ffffff; color: #1769c2; font-weight: 600; }
"""


def _icon_path() -> Path:
    base = getattr(sys, "_MEIPASS", None) or str(Path(__file__).resolve().parent)
    return Path(base) / "assets" / "icon.ico"


def _muted(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("muted")
    label.setWordWrap(True)
    return label


def _title(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("pageTitle")
    return label


def _button(text: str, slot=None, style: str = "") -> QPushButton:
    btn = QPushButton(text)
    if style:
        btn.setObjectName(style)
    if slot is not None:
        btn.clicked.connect(slot)
    return btn


def _scroll(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(widget)
    return area


class _ClickableCard(QFrame):
    """可点击的统计卡片（新兵券）。"""

    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _TicketDetailDialog(QDialog):
    """新兵券详情：所有账号各一行（账号名 / 剩余张数 / 下一张恢复时间），打开期间每 2 秒刷新。"""

    def __init__(self, parent, accounts_fn, states_fn):
        super().__init__(parent)
        self._accounts_fn = accounts_fn
        self._states_fn = states_fn
        self.setWindowTitle("新兵券详情")
        self.resize(560, 320)
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["账号名", "剩余张数", "下一张恢复时间"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, 1)
        layout.addWidget(
            _muted("数量按记录张数和恢复周期实时推算，每 2 秒刷新；满 10 张后不再显示恢复时间。")
        )
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        self.refresh()
        self._timer.start(2000)
        super().showEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        states = self._states_fn()
        now = datetime.now()
        rows = []
        for key, name in self._accounts_fn():
            est = estimate_vouchers(states.get(key), now)
            count = est["count"]
            rows.append(
                (
                    name,
                    "-" if count is None else str(count),
                    self._format_next(est["next_recover_at"], now),
                )
            )
        self.table.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                self.table.setItem(r, c, QTableWidgetItem(value))

    @staticmethod
    def _format_next(dt, now) -> str:
        if dt is None:
            return "-"
        if dt.date() == now.date():
            return f"{dt:%H:%M:%S}"
        return f"{dt:%m-%d %H:%M}"


class _KeyCaptureEdit(QLineEdit):
    """C4 键位输入框：点击后进入捕获状态，按任意支持的键即填入。"""

    PLACEHOLDER = "请按键…"

    def __init__(self, parent=None):
        super().__init__(parent)
        self._capturing = False
        self._prev = ""
        self.setReadOnly(True)
        self.setPlaceholderText("点击后按 C4 技能键")
        self.setToolTip("点一下输入框，再按游戏里绑定的 C4 技能键（必填）")

    def mousePressEvent(self, event):
        self._capturing = True
        self._prev = self.text()
        self.setText(self.PLACEHOLDER)
        self.setFocus()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if not self._capturing:
            return
        key = self._normalize(event)
        if key is None:
            return
        self.setText(key)
        self._capturing = False

    def focusOutEvent(self, event):
        if self._capturing:
            self._capturing = False
            self.setText(self._prev)
        super().focusOutEvent(event)

    @staticmethod
    def _normalize(event) -> str | None:
        if event.key() in (
            Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta,
            Qt.Key_CapsLock, Qt.Key_NumLock,
        ):
            return None
        mapping = {
            Qt.Key_Space: "space",
            Qt.Key_Tab: "tab",
            Qt.Key_Return: "enter",
            Qt.Key_Enter: "enter",
            Qt.Key_Escape: "escape",
            Qt.Key_Backspace: "backspace",
            Qt.Key_Delete: "delete",
        }
        if event.key() in mapping:
            return mapping[event.key()]
        text = (event.text() or "").lower()
        if len(text) == 1 and (text.isalpha() or text.isdigit()):
            return text
        if Qt.Key_F1 <= event.key() <= Qt.Key_F12:
            return f"f{event.key() - Qt.Key_F1 + 1}"
        return None


class QtSettingsWindow(QMainWindow):
    show_requested = Signal()
    close_requested = Signal()
    ui_call = Signal(object)

    def __init__(self, config, logger, reader, schedule, base_dir):
        super().__init__()
        self.config = config
        self.logger = logger
        self.reader = reader
        self.schedule = schedule
        self.base_dir = Path(base_dir)
        self._last_log = ""
        self._allow_close = False
        self._log_views: list[dict] = []
        self._pages: dict[str, QWidget] = {}
        self._nav_buttons: dict[str, QPushButton] = {}
        self._dash_values: dict[str, QLabel] = {}
        self._dash_recent_text = ""
        self._ticket_dialog = None
        self.setWindowTitle("三角洲特勤处助手")
        icon_file = _icon_path()
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.resize(1280, 820)
        self.setMinimumSize(1000, 680)
        self.show_requested.connect(self.show)
        self.close_requested.connect(self.close_for_exit)
        self.ui_call.connect(self._run_ui_call)
        self._build()
        self._load_fields()
        self._rebuild_account_choices()
        self._refresh_schedule_labels()
        self._refresh_exchange_status()
        self._refresh_log_data()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(2000)

    # ---------- 线程安全 UI 回调 ----------
    def _post(self, fn) -> None:
        try:
            self.ui_call.emit(fn)
        except Exception:
            pass

    def _run_ui_call(self, fn) -> None:
        try:
            fn()
        except Exception:
            pass

    # ---------- 布局 ----------
    def _build(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 顶部状态栏
        top = QFrame()
        top.setObjectName("topBar")
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(14, 8, 14, 8)
        title = QLabel("三角洲特勤处助手")
        title.setObjectName("appTitle")
        top_layout.addWidget(title)
        ver = QLabel(APP_VERSION)
        ver.setObjectName("muted")
        top_layout.addWidget(ver)
        top_layout.addStretch(1)
        self.game_state_label = QLabel("游戏：未启动")
        self.auto_state_label = QLabel("自动化：待机")
        self.save_state_label = QLabel("配置：已保存")
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        self.admin_label = QLabel(f"管理员权限：{'是' if is_admin else '否'}")
        for label in (
            self.game_state_label, self.auto_state_label,
            self.save_state_label, self.admin_label,
        ):
            top_layout.addWidget(label)
        outer.addWidget(top)

        # 主体：左导航 + 工作区 / 底部记录面板
        splitter = QSplitter(Qt.Vertical)
        outer.addWidget(splitter, 1)

        upper = QWidget()
        upper_layout = QHBoxLayout(upper)
        upper_layout.setContentsMargins(10, 10, 10, 6)
        upper_layout.setSpacing(10)

        sidebar = QFrame()
        sidebar.setFixedWidth(168)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(6, 6, 6, 6)
        side_layout.setSpacing(4)
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for text, key in (
            ("运行总览", "dashboard"),
            ("基础配置", "basic"),
            ("物品配置", "items"),
            ("自动化规则", "automation"),
            ("账号管理", "accounts"),
            ("定时任务", "schedule"),
            ("运行日志", "logs"),
        ):
            btn = QPushButton(text)
            btn.setObjectName("nav")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c=False, k=key: self._show_page(k))
            side_layout.addWidget(btn)
            self._nav_group.addButton(btn)
            self._nav_buttons[key] = btn
        side_layout.addStretch(1)
        upper_layout.addWidget(sidebar)

        self.stack = QStackedWidget()
        upper_layout.addWidget(self.stack, 1)
        for key, builder in (
            ("dashboard", self._build_dashboard),
            ("basic", self._build_basic),
            ("items", self._build_items),
            ("automation", self._build_automation),
            ("accounts", self._build_accounts),
            ("schedule", self._build_schedule),
            ("logs", self._build_logs),
        ):
            page = builder()
            self._pages[key] = page
            self.stack.addWidget(page)
        splitter.addWidget(upper)

        # 底部记录面板
        lower = QTabWidget()
        self._task_tab = self._build_task_tab()
        lower.addTab(self._task_tab, "任务执行")
        self._exchange_tab = self._build_exchange_tab()
        lower.addTab(self._exchange_tab, "今日兑换")
        log_tab = QWidget()
        log_layout = QVBoxLayout(log_tab)
        log_layout.setContentsMargins(8, 8, 8, 8)
        self._bottom_log_view = self._make_log_view(log_layout, compact=True)
        lower.addTab(log_tab, "运行日志")
        splitter.addWidget(lower)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([600, 220])

        # 底部操作栏
        footer = QFrame()
        footer.setObjectName("footerBar")
        foot_layout = QHBoxLayout(footer)
        foot_layout.setContentsMargins(14, 8, 14, 8)
        foot_layout.addWidget(_button("保存配置", self._save, "primary"))
        foot_layout.addWidget(_button("重新加载", self._reload))
        foot_layout.addWidget(_button("打开配置文件", self._open_config))
        foot_layout.addWidget(_button("取消当前运行(F12)", self._cancel_run, "danger"))
        foot_layout.addStretch(1)
        self.status_label = QLabel("就绪")
        foot_layout.addWidget(self.status_label)
        outer.addWidget(footer)

        self._show_page("dashboard")

    def _show_page(self, key: str) -> None:
        page = self._pages.get(key)
        if page is None:
            return
        self.stack.setCurrentWidget(page)
        btn = self._nav_buttons.get(key)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        if key == "accounts":
            self._refresh_account_table()

    def _page_frame(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        return page, layout

    # ---------- 运行总览 ----------
    def _build_dashboard(self) -> QWidget:
        page, layout = self._page_frame()
        head = QHBoxLayout()
        head.addWidget(_title("运行总览"))
        head.addStretch(1)
        head.addWidget(_button("暂停/恢复", self._toggle_pause))
        head.addWidget(_button("立即执行", self._run_selected, "primary"))
        layout.addLayout(head)

        cards = QHBoxLayout()
        cards.setSpacing(10)
        for key, title_text in (
            ("game", "游戏状态"),
            ("auto", "自动化状态"),
            ("next", "下次执行"),
            ("exchange", "今日兑换"),
            ("tickets", "新兵券"),
        ):
            clickable = key == "tickets"
            card = _ClickableCard() if clickable else QFrame()
            card.setObjectName("cardClickable" if clickable else "card")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 10, 14, 12)
            caption = QLabel(title_text)
            caption.setObjectName("cardTitle")
            value = QLabel("-")
            value.setObjectName("cardValueSmall" if clickable else "cardValue")
            card_layout.addWidget(caption)
            card_layout.addWidget(value)
            if clickable:
                # 新兵券卡片：只显示最多 4 个账号的预计张数，点击弹窗看全部账号详情
                for label in (caption, value):
                    label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                value.setWordWrap(True)
                card.setToolTip("点击查看所有账号新兵券详情")
                card.clicked.connect(self._show_ticket_dialog)
            cards.addWidget(card, 1)
            self._dash_values[key] = value
        layout.addLayout(cards)

        plan_group = QGroupBox("下一次任务计划")
        plan_layout = QVBoxLayout(plan_group)
        self.dash_table = QTableWidget(0, 4)
        self.dash_table.setHorizontalHeaderLabels(["时间", "账号", "目标", "倒计时"])
        self.dash_table.verticalHeader().setVisible(False)
        self.dash_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.dash_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # 列宽可自由拖拽：时间 / 账号 / 倒计时给足够宽的默认值（ResizeToContents 受 QSS padding
        # 影响会把「01:03:45」「2时52分」截断成省略号），目标列自动填满剩余宽度
        dash_header = self.dash_table.horizontalHeader()
        dash_header.setSectionResizeMode(0, QHeaderView.Interactive)
        dash_header.setSectionResizeMode(1, QHeaderView.Interactive)
        dash_header.setSectionResizeMode(2, QHeaderView.Stretch)
        dash_header.setSectionResizeMode(3, QHeaderView.Interactive)
        self.dash_table.setColumnWidth(0, 110)
        self.dash_table.setColumnWidth(1, 90)
        self.dash_table.setColumnWidth(3, 100)
        plan_layout.addWidget(self.dash_table)
        layout.addWidget(plan_group, 1)

        recent_group = QGroupBox("最近运行记录")
        recent_layout = QVBoxLayout(recent_group)
        self.dash_recent = QPlainTextEdit()
        self.dash_recent.setReadOnly(True)
        self.dash_recent.setMaximumBlockCount(200)
        recent_layout.addWidget(self.dash_recent)
        layout.addWidget(recent_group, 1)
        return page

    # ---------- 基础配置 ----------
    def _build_basic(self) -> QWidget:
        page, layout = self._page_frame()
        layout.addWidget(_title("基础配置"))
        group = QGroupBox("游戏启动")
        form = QFormLayout(group)
        self.wegame_edit = QLineEdit()
        row = QHBoxLayout()
        row.addWidget(self.wegame_edit, 1)
        row.addWidget(_button("浏览", self._browse_wegame))
        row.addWidget(_button("自动获取", self._auto_wegame))
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("WeGame 路径", holder)
        self.proc_edit = QLineEdit()
        row = QHBoxLayout()
        row.addWidget(self.proc_edit, 1)
        row.addWidget(_button("自动获取", self._auto_game))
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("游戏进程名", holder)
        self.title_edit = QLineEdit()
        row = QHBoxLayout()
        row.addWidget(self.title_edit, 1)
        row.addWidget(_button("自动获取", self._auto_game))
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("游戏窗口标题", holder)
        form.addRow("", _button("环境检查", self._env_check))
        layout.addWidget(group)
        layout.addWidget(
            _muted("路径输入框支持复制、粘贴、手动编辑；「浏览」只负责选择文件，不会启动游戏。")
        )
        layout.addStretch(1)
        return _scroll(page)

    # ---------- 物品配置 ----------
    def _build_items(self) -> QWidget:
        page, layout = self._page_frame()
        layout.addWidget(_title("物品配置"))
        group = QGroupBox("四工位目标物品（留空 = 只领取不制作）")
        form = QFormLayout(group)
        self.item_edits: dict[str, QLineEdit] = {}
        for station in self.config["stations"]:
            edit = QLineEdit()
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            row.addWidget(_button("自动获取", lambda _c=False, s=station: self._auto_item(s)))
            holder = QWidget()
            holder.setLayout(row)
            form.addRow(station, holder)
            self.item_edits[station] = edit
        layout.addWidget(group)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(_button("一键自动获取全部（路径 + 游戏 + 物品）", self._auto_all, "primary"))
        layout.addLayout(btn_row)

        # ---- 整备配置（仓库整备）----
        arrange_group = QGroupBox("整备配置（仓库整备）")
        ag = QVBoxLayout(arrange_group)
        ag.addWidget(_muted("胸挂 ×1、背包 ×1 必带（不可取消）；勾选要整备的物品并填数量（数量 0 = 不整备）；双击放入自动进空位，不用选容器"))
        grid = QGridLayout()
        for col, text in enumerate(("物品", "启用", "数量")):
            lab = QLabel(text)
            lab.setObjectName("muted")
            grid.addWidget(lab, 0, col)
        row = 1
        armor_def = next((it for it in DEFAULT_ITEMS if it.get("action") == "armor"), {})
        grid.addWidget(QLabel(str(armor_def.get("name") or "甲")), row, 0)
        grid.addWidget(QLabel("—"), row, 1)
        armor_holder = QWidget()
        ah = QHBoxLayout(armor_holder)
        ah.setContentsMargins(0, 0, 0, 0)
        ah.setSpacing(6)
        ah.addWidget(QLabel("上身"))
        self.arrange_armor_equip_edit = QLineEdit()
        self.arrange_armor_equip_edit.setFixedWidth(44)
        ah.addWidget(self.arrange_armor_equip_edit)
        ah.addWidget(QLabel("进背包"))
        self.arrange_armor_store_edit = QLineEdit()
        self.arrange_armor_store_edit.setFixedWidth(44)
        ah.addWidget(self.arrange_armor_store_edit)
        ah.addStretch(1)
        grid.addWidget(armor_holder, row, 2)
        row += 1
        grid.addWidget(QLabel("甲种类"), row, 0)
        type_holder = QWidget()
        th = QHBoxLayout(type_holder)
        th.setContentsMargins(0, 0, 0, 0)
        th.setSpacing(10)
        self.arrange_armor_type_cbs: dict[str, QCheckBox] = {}
        for t in ARMOR_TYPES:
            cb = QCheckBox(str(t.get("name") or t.get("key")))
            th.addWidget(cb)
            self.arrange_armor_type_cbs[str(t.get("key"))] = cb
        th.addStretch(1)
        grid.addWidget(type_holder, row, 1, 1, 2)
        row += 1
        self.arrange_item_rows: dict[str, dict] = {}
        for it in DEFAULT_ITEMS:
            if it.get("action") != "double_click":
                continue
            key = str(it["key"])
            grid.addWidget(QLabel(str(it.get("name") or key)), row, 0)
            cb = QCheckBox()
            cb.setChecked(bool(it.get("enabled", True)))
            grid.addWidget(cb, row, 1)
            cnt = QLineEdit()
            cnt.setFixedWidth(56)
            cnt.setText(str(int(it.get("count") or 0)))
            grid.addWidget(cnt, row, 2)
            self.arrange_item_rows[key] = {"cb": cb, "count": cnt}
            row += 1
        ag.addLayout(grid)
        th_row = QHBoxLayout()
        th_row.addWidget(QLabel("识别阈值：定位"))
        self.arrange_match_th_edit = QLineEdit()
        self.arrange_match_th_edit.setFixedWidth(56)
        th_row.addWidget(self.arrange_match_th_edit)
        th_row.addSpacing(10)
        th_row.addWidget(QLabel("计数"))
        self.arrange_count_th_edit = QLineEdit()
        self.arrange_count_th_edit.setFixedWidth(56)
        th_row.addWidget(self.arrange_count_th_edit)
        th_row.addStretch(1)
        ag.addLayout(th_row)
        sc_row = QHBoxLayout()
        sc_row.addWidget(QLabel("每页滚轮格数"))
        self.arrange_scroll_notches_edit = QLineEdit()
        self.arrange_scroll_notches_edit.setFixedWidth(44)
        sc_row.addWidget(self.arrange_scroll_notches_edit)
        sc_row.addSpacing(8)
        sc_row.addWidget(QLabel("搜索步长"))
        self.arrange_search_step_edit = QLineEdit()
        self.arrange_search_step_edit.setFixedWidth(44)
        sc_row.addWidget(self.arrange_search_step_edit)
        sc_row.addSpacing(8)
        sc_row.addWidget(QLabel("最多扫几屏"))
        self.arrange_max_pages_edit = QLineEdit()
        self.arrange_max_pages_edit.setFixedWidth(44)
        sc_row.addWidget(self.arrange_max_pages_edit)
        sc_row.addSpacing(8)
        sc_row.addWidget(QLabel("停稳秒数"))
        self.arrange_settle_edit = QLineEdit()
        self.arrange_settle_edit.setFixedWidth(44)
        sc_row.addWidget(self.arrange_settle_edit)
        sc_row.addSpacing(8)
        sc_row.addWidget(QLabel("面板滚动格数"))
        self.arrange_panel_notches_edit = QLineEdit()
        self.arrange_panel_notches_edit.setFixedWidth(44)
        sc_row.addWidget(self.arrange_panel_notches_edit)
        sc_row.addStretch(1)
        ag.addLayout(sc_row)
        reset_row = QHBoxLayout()
        reset_row.addStretch(1)
        reset_row.addWidget(_button("恢复整备默认", self._reset_arrange_defaults))
        ag.addLayout(reset_row)
        layout.addWidget(arrange_group)
        layout.addStretch(1)
        return _scroll(page)

    def _reset_arrange_defaults(self) -> None:
        self.arrange_match_th_edit.setText("0.70")
        self.arrange_count_th_edit.setText("0.82")
        self.arrange_scroll_notches_edit.setText("15")
        self.arrange_search_step_edit.setText("8")
        self.arrange_max_pages_edit.setText("8")
        self.arrange_settle_edit.setText("1.2")
        self.arrange_panel_notches_edit.setText("4")
        armor_def = next((it for it in DEFAULT_ITEMS if it.get("action") == "armor"), {})
        self.arrange_armor_equip_edit.setText(str(armor_def.get("equip_count", 1)))
        self.arrange_armor_store_edit.setText(str(armor_def.get("store_count", 3)))
        for cb in self.arrange_armor_type_cbs.values():
            cb.setChecked(True)
        for key, row in self.arrange_item_rows.items():
            base = next((it for it in DEFAULT_ITEMS if it.get("key") == key), {})
            row["cb"].setChecked(bool(base.get("enabled", True)))
            row["count"].setText(str(int(base.get("count") or 0)))
        self._set_status("已恢复整备默认参数（点「保存配置」生效）")

    # ---------- 自动化规则 ----------
    def _build_automation(self) -> QWidget:
        page, layout = self._page_frame()
        layout.addWidget(_title("自动化规则"))
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)

        # 常规调度
        tab, tab_layout = self._page_frame()
        form = QFormLayout()
        self.buffer_edit = QLineEdit()
        form.addRow("启动缓冲(秒)", self.buffer_edit)
        self.lead_edit = QLineEdit()
        form.addRow("提前量(秒,0=关闭)", self.lead_edit)
        self.limit_edit = QLineEdit()
        form.addRow("一键补齐上限(留空=不限)", self.limit_edit)
        self.inline_wait_edit = QLineEdit()
        form.addRow("等待/分组(秒,0=关闭)", self.inline_wait_edit)
        form.addRow("", _muted("剩余≤该值就在线等待，同时作为排程分组窗口"))
        tab_layout.addLayout(form)
        row = QHBoxLayout()
        self.exit_after_cb = QCheckBox("读取完成后自动退出游戏")
        self.prevent_sleep_cb = QCheckBox("运行期间阻止睡眠")
        self.catch_up_edit = QLineEdit()
        self.catch_up_edit.setFixedWidth(64)
        row.addWidget(self.exit_after_cb)
        row.addWidget(self.prevent_sleep_cb)
        row.addSpacing(12)
        row.addWidget(QLabel("补跑窗口(小时)"))
        row.addWidget(self.catch_up_edit)
        row.addStretch(1)
        tab_layout.addLayout(row)
        row = QHBoxLayout()
        self.close_wegame_cb = QCheckBox("结束后关闭 WeGame 窗口")
        self.close_wegame_delay_edit = QLineEdit()
        self.close_wegame_delay_edit.setFixedWidth(56)
        row.addWidget(self.close_wegame_cb)
        row.addSpacing(12)
        row.addWidget(QLabel("延迟关闭(秒)"))
        row.addWidget(self.close_wegame_delay_edit)
        row.addStretch(1)
        tab_layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("两账号排程间隔超过该值时合并制造+兑换(分钟，0=关闭)"))
        self.full_run_gap_edit = QLineEdit()
        self.full_run_gap_edit.setFixedWidth(56)
        row.addWidget(self.full_run_gap_edit)
        row.addStretch(1)
        tab_layout.addLayout(row)
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "常规调度")

        # 自动领取
        tab, tab_layout = self._page_frame()
        self.weekly_cb = QCheckBox("周日自动领取洲末军火库装备券")
        tab_layout.addWidget(self.weekly_cb)
        tab_layout.addWidget(_muted("手动测试用「定时任务」页的「周日领券(测试)」"))
        self.ticket_cb = QCheckBox("空闲时自动跑制式套装（新兵券·火力方案1，直到 0/10）")
        tab_layout.addWidget(self.ticket_cb)
        form = QFormLayout()
        self.ticket_hours_edit = QLineEdit()
        form.addRow("距下次制造超过(小时)", self.ticket_hours_edit)
        self.ticket_recover_edit = QLineEdit()
        form.addRow("新兵券恢复周期(小时/张)", self.ticket_recover_edit)
        self.ticket_min_vouchers_edit = QLineEdit()
        form.addRow("自动跑图最低新兵券(张)", self.ticket_min_vouchers_edit)
        tab_layout.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(QLabel("跑图账号"))
        self.ticket_accounts_holder = QWidget()
        self.ticket_accounts_holder.setLayout(QHBoxLayout())
        self.ticket_accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.ticket_accounts_holder.layout().setSpacing(12)
        row.addWidget(self.ticket_accounts_holder)
        row.addStretch(1)
        tab_layout.addLayout(row)
        tab_layout.addWidget(_muted("自动空闲跑图只跑勾选的账号；测试按钮只测勾选的账号，不受总开关影响。"))
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "自动领取")
        self.ticket_boxes: dict[str, QCheckBox] = {}

        # 物品兑换
        tab, tab_layout = self._page_frame()
        row = QHBoxLayout()
        self.exchange_cb = QCheckBox("先交易行兑换子弹")
        self.exchange_discount_edit = QLineEdit()
        self.exchange_discount_edit.setFixedWidth(56)
        row.addWidget(self.exchange_cb)
        row.addSpacing(12)
        row.addWidget(QLabel("最低折扣(%)"))
        row.addWidget(self.exchange_discount_edit)
        row.addStretch(1)
        tab_layout.addLayout(row)
        form = QFormLayout()
        self.exchange_items_edit = QLineEdit()
        form.addRow("兑换子弹(用 | 分隔)", self.exchange_items_edit)
        tab_layout.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(QLabel("子弹兑换账号"))
        self.exchange_accounts_holder = QWidget()
        self.exchange_accounts_holder.setLayout(QHBoxLayout())
        self.exchange_accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.exchange_accounts_holder.layout().setSpacing(12)
        row.addWidget(self.exchange_accounts_holder)
        row.addStretch(1)
        tab_layout.addLayout(row)
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "物品兑换")
        self.exchange_boxes: dict[str, QCheckBox] = {}

        # 制造与整理
        tab, tab_layout = self._page_frame()
        self.sort_cb = QCheckBox("防具台制造后自动整理仓库（仓库→整理仓库→整理）")
        tab_layout.addWidget(self.sort_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("整理仓库账号"))
        self.sort_accounts_holder = QWidget()
        self.sort_accounts_holder.setLayout(QHBoxLayout())
        self.sort_accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.sort_accounts_holder.layout().setSpacing(12)
        row.addWidget(self.sort_accounts_holder)
        row.addStretch(1)
        tab_layout.addLayout(row)
        self.arrange_flow_auto_cb = QCheckBox("防具台制作达标后自动整备全流程")
        self.arrange_flow_auto_cb.toggled.connect(self._on_arrange_flow_auto_toggled)
        tab_layout.addWidget(self.arrange_flow_auto_cb)
        form = QFormLayout()
        self.arrange_flow_target_edit = QLineEdit()
        form.addRow("防具台成功制作次数", self.arrange_flow_target_edit)
        self.arrange_flow_hours_edit = QLineEdit()
        form.addRow("距下次制造超过(小时)", self.arrange_flow_hours_edit)
        row = QHBoxLayout()
        self.arrange_pak_edit = QLineEdit()
        row.addWidget(self.arrange_pak_edit, 1)
        row.addWidget(_button("浏览", self._browse_pak_dir))
        holder = QWidget()
        holder.setLayout(row)
        form.addRow("整备 pak 目录", holder)
        tab_layout.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(QLabel("整备账号"))
        self.arrange_accounts_holder = QWidget()
        self.arrange_accounts_holder.setLayout(QHBoxLayout())
        self.arrange_accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.arrange_accounts_holder.layout().setSpacing(12)
        row.addWidget(self.arrange_accounts_holder)
        row.addStretch(1)
        tab_layout.addLayout(row)
        tab_layout.addWidget(_muted("自动整备只跑勾选的整备账号；测试按钮只执行勾选的账号，不受自动总开关影响。"))
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "制造与整理")
        self.sort_boxes: dict[str, QCheckBox] = {}
        self.arrange_boxes: dict[str, QCheckBox] = {}

        # 账号分配
        tab, tab_layout = self._page_frame()
        row = QHBoxLayout()
        row.addWidget(QLabel("执行账号（至少选一个）"))
        self.accounts_holder = QWidget()
        self.accounts_holder.setLayout(QHBoxLayout())
        self.accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.accounts_holder.layout().setSpacing(12)
        row.addWidget(self.accounts_holder)
        row.addStretch(1)
        row.addWidget(_button("账号管理…", self._open_account_manager))
        tab_layout.addLayout(row)
        tab_layout.addWidget(_muted("子弹兑换账号、整理仓库账号、跑图账号、整备账号分别在对应分组里勾选。"))
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "账号分配")
        self.account_boxes: dict[str, QCheckBox] = {}

        # 军需处
        tab, tab_layout = self._page_frame()
        row = QHBoxLayout()
        self.qm_cb = QCheckBox("制造完成后兑换军需处")
        row.addWidget(self.qm_cb)
        row.addSpacing(12)
        row.addWidget(QLabel("兑换账号"))
        self.qm_accounts_holder = QWidget()
        self.qm_accounts_holder.setLayout(QHBoxLayout())
        self.qm_accounts_holder.layout().setContentsMargins(0, 0, 0, 0)
        self.qm_accounts_holder.layout().setSpacing(12)
        row.addWidget(self.qm_accounts_holder)
        row.addStretch(1)
        tab_layout.addLayout(row)
        form = QFormLayout()
        self.qm_items_edit = QLineEdit()
        form.addRow("物品（部门|分类|物品|max，多条用 ; 分隔）", self.qm_items_edit)
        self.qm_limit_edit = QLineEdit()
        form.addRow("材料总价上限(留空=不限)", self.qm_limit_edit)
        self.qm_restock_edit = QLineEdit()
        form.addRow("补货后重试(分钟)", self.qm_restock_edit)
        tab_layout.addLayout(form)
        tab_layout.addStretch(1)
        tabs.addTab(_scroll(tab), "军需处")
        self.qm_boxes: dict[str, QCheckBox] = {}
        return page

    # ---------- 账号管理 ----------
    def _build_accounts(self) -> QWidget:
        page, layout = self._page_frame()
        head = QHBoxLayout()
        head.addWidget(_title("账号管理"))
        head.addStretch(1)
        head.addWidget(_button("打开账号管理…", self._open_account_manager, "primary"))
        layout.addLayout(head)
        layout.addWidget(
            _muted("添加/删除账号、平台、WeGame QQ、切换方式、局内昵称、C4 键位、密码在独立窗口里管理；下方列表只读展示当前账号。")
        )
        self.account_table = QTableWidget(0, 7)
        self.account_table.setHorizontalHeaderLabels(
            ["显示名", "平台", "WeGame QQ", "切换方式", "局内昵称", "C4 键位", "启用"]
        )
        self.account_table.verticalHeader().setVisible(False)
        self.account_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.account_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.account_table, 1)
        return page

    # ---------- 定时任务 ----------
    def _build_schedule(self) -> QWidget:
        page, layout = self._page_frame()
        layout.addWidget(_title("定时任务"))
        system = QGroupBox("系统")
        sys_layout = QVBoxLayout(system)
        row = QHBoxLayout()
        self.autostart_cb = QCheckBox("登录时自动启动（计划任务，最高权限）")
        self.autostart_cb.toggled.connect(self._toggle_autostart)
        row.addWidget(self.autostart_cb)
        self.autostart_status_label = QLabel("")
        self.autostart_status_label.setObjectName("muted")
        row.addWidget(self.autostart_status_label)
        row.addStretch(1)
        sys_layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("定时关机"))
        self.shutdown_hour_spin = QSpinBox()
        self.shutdown_hour_spin.setRange(0, 23)
        self.shutdown_hour_spin.setFixedWidth(64)
        self.shutdown_minute_spin = QSpinBox()
        self.shutdown_minute_spin.setRange(0, 59)
        self.shutdown_minute_spin.setFixedWidth(64)
        row.addWidget(self.shutdown_hour_spin)
        row.addWidget(QLabel("时"))
        row.addWidget(self.shutdown_minute_spin)
        row.addWidget(QLabel("分"))
        row.addWidget(_button("设置", self._set_shutdown))
        row.addWidget(_button("取消定时关机", self._cancel_shutdown))
        self.shutdown_status_label = QLabel("未设置")
        self.shutdown_status_label.setObjectName("muted")
        row.addWidget(self.shutdown_status_label)
        row.addStretch(1)
        sys_layout.addLayout(row)
        layout.addWidget(system)

        sched = QGroupBox("下次自动启动 / 任务计划")
        sched_layout = QVBoxLayout(sched)
        self.schedule_label = QLabel("暂无")
        self.schedule_label.setWordWrap(True)
        self.schedule_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sched_layout.addWidget(self.schedule_label)
        row = QHBoxLayout()
        row.addWidget(_button("立即读取倒计时", self._read_now))
        row.addWidget(_button("立即执行", self._run_selected, "primary"))
        row.addWidget(_button("暂停/恢复自动启动", self._toggle_pause))
        row.addWidget(_button("环境检查", self._env_check))
        row.addStretch(1)
        sched_layout.addLayout(row)
        layout.addWidget(sched)

        manual = QGroupBox("单独执行（手动测试）")
        man_layout = QVBoxLayout(manual)
        row = QHBoxLayout()
        row.addWidget(_button("仅执行兑换（子弹+军需处）", self._run_exchange_only))
        row.addWidget(_button("只执行制造领取", self._run_craft_only))
        row.addWidget(_button("周日领券(测试)", self._run_weekly_test))
        row.addStretch(1)
        man_layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(_button("制式套装(测试)", self._run_ticket_test))
        row.addWidget(_button("整备(测试)", self._run_arrange_test))
        row.addWidget(_button("整备全流程(测试)", self._run_arrange_flow_test))
        row.addStretch(1)
        man_layout.addLayout(row)
        layout.addWidget(manual)
        layout.addStretch(1)
        return _scroll(page)

    # ---------- 运行日志 ----------
    def _build_logs(self) -> QWidget:
        page, layout = self._page_frame()
        layout.addWidget(_title("运行日志"))
        group = QGroupBox("运行日志（支持级别筛选 / 关键字搜索 / 自动滚动 / 复制 / 清空显示）")
        group_layout = QVBoxLayout(group)
        self._full_log_view = self._make_log_view(group_layout, compact=False)
        layout.addWidget(group, 1)
        return page

    # ---------- 底部记录面板 ----------
    def _build_task_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        self.task_table = QTableWidget(0, 2)
        self.task_table.setHorizontalHeaderLabels(["时间", "事件"])
        self.task_table.verticalHeader().setVisible(False)
        self.task_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 时间列加宽且可拖拽（原 ResizeToContents 会把「22:00:59」截断），事件列填满剩余宽度
        task_header = self.task_table.horizontalHeader()
        task_header.setSectionResizeMode(0, QHeaderView.Interactive)
        task_header.setSectionResizeMode(1, QHeaderView.Stretch)
        self.task_table.setColumnWidth(0, 110)
        layout.addWidget(self.task_table)
        return tab

    def _build_exchange_tab(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        self.exchange_status_label = QLabel("暂无记录")
        self.exchange_status_label.setWordWrap(True)
        self.exchange_status_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.exchange_status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.exchange_status_label, 1)
        layout.addWidget(_button("清除今日记录", self._clear_exchange_today, "danger"), 0, Qt.AlignTop)
        return tab

    # ---------- 日志面板 ----------
    def _make_log_view(self, parent_layout: QVBoxLayout, compact: bool) -> dict:
        bar = QHBoxLayout()
        bar.addWidget(QLabel("级别"))
        level = QComboBox()
        level.addItems(["全部", "INFO", "WARNING", "ERROR"])
        level.setFixedWidth(96)
        bar.addWidget(level)
        bar.addWidget(QLabel("搜索"))
        search = QLineEdit()
        search.setPlaceholderText("关键字…")
        search.setFixedWidth(160)
        bar.addWidget(search)
        auto = QCheckBox("自动滚动")
        auto.setChecked(True)
        bar.addWidget(auto)
        bar.addStretch(1)
        edit = QPlainTextEdit()
        edit.setReadOnly(True)
        edit.setMaximumBlockCount(4000)
        edit.setFont(QFont("Consolas", 9))
        view = {"edit": edit, "level": level, "search": search, "auto": auto, "raw": ""}

        def apply_filters(*_args):
            self._render_log_view(view)

        level.currentIndexChanged.connect(apply_filters)
        search.textChanged.connect(apply_filters)
        bar.addWidget(_button("复制", lambda: self._copy_log_view(view)))
        bar.addWidget(_button("清空显示", lambda: self._clear_log_view(view)))
        parent_layout.addLayout(bar)
        parent_layout.addWidget(edit, 1)
        self._log_views.append(view)
        return view

    def _render_log_view(self, view: dict) -> None:
        raw = view.get("raw", "")
        lines = raw.splitlines()
        level = view["level"].currentText()
        kw = view["search"].text().strip().lower()
        if level != "全部":
            lines = [ln for ln in lines if level in ln]
        if kw:
            lines = [ln for ln in lines if kw in ln.lower()]
        edit: QPlainTextEdit = view["edit"]
        edit.setPlainText("\n".join(lines))
        if view["auto"].isChecked():
            edit.moveCursor(QTextCursor.End)

    def _copy_log_view(self, view: dict) -> None:
        edit: QPlainTextEdit = view["edit"]
        text = edit.textCursor().selectedText() or edit.toPlainText()
        QApplication.clipboard().setText(text.replace("\u2029", "\n"))
        self._set_status("已复制日志到剪贴板")

    def _clear_log_view(self, view: dict) -> None:
        view["raw"] = ""
        self._render_log_view(view)

    # ---------- 账号勾选 ----------
    def _account_choice_items(self) -> list[dict]:
        return [
            item
            for item in self.config.get("accounts", {}).get("items", [])
            if isinstance(item, dict) and str(item.get("key") or "").strip()
        ]

    def _fill_account_boxes(self, holder: QWidget, boxes: dict, cfg: dict) -> None:
        layout = holder.layout()
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        boxes.clear()
        for item in self._account_choice_items():
            key = str(item.get("key") or "")
            label = str(item.get("label") or key)
            cb = QCheckBox(label)
            cb.setChecked(bool(cfg.get(key, True)))
            layout.addWidget(cb)
            boxes[key] = cb
        layout.addStretch(1)

    def _rebuild_account_choices(self) -> None:
        exchange_cfg = (self.config.get("exchange") or {}).get("accounts") or {}
        qm_cfg = (self.config.get("quartermaster") or {}).get("accounts") or {}
        sort_cfg = (self.config.get("warehouse_sort") or {}).get("accounts") or {}
        arrange_cfg = (self.config.get("arrange") or {}).get("accounts") or {}
        ticket_cfg = (self.config.get("ticket_run") or {}).get("accounts") or {}
        self._fill_account_boxes(self.accounts_holder, self.account_boxes, {})
        self._fill_account_boxes(self.exchange_accounts_holder, self.exchange_boxes, exchange_cfg)
        self._fill_account_boxes(self.qm_accounts_holder, self.qm_boxes, qm_cfg)
        self._fill_account_boxes(self.sort_accounts_holder, self.sort_boxes, sort_cfg)
        self._fill_account_boxes(self.arrange_accounts_holder, self.arrange_boxes, arrange_cfg)
        self._fill_account_boxes(self.ticket_accounts_holder, self.ticket_boxes, ticket_cfg)
        # 执行账号默认取账号自身 enabled
        for item in self._account_choice_items():
            key = str(item.get("key") or "")
            cb = self.account_boxes.get(key)
            if cb is not None:
                cb.setChecked(bool(item.get("enabled", True)))
        for key, cb in self.ticket_boxes.items():
            cb.toggled.connect(lambda checked, k=key: self._on_ticket_box_toggled(k, checked))
        self._refresh_account_table()

    def _on_ticket_box_toggled(self, key: str, checked: bool) -> None:
        if not checked:
            return
        item = next(
            (
                it for it in self._account_choice_items()
                if str(it.get("key") or "") == key
            ),
            None,
        )
        if item is None:
            return
        label = str(item.get("label") or key)
        if not str(item.get("game_name") or "").strip():
            QMessageBox.information(
                self, "局内昵称未配置",
                f"账号「{label}」未在「账号管理」配置局内昵称（游戏名字），\n请先填写后再跑制式套装。",
            )
            self._open_account_manager()
            return
        if not str(item.get("down_key") or "").strip():
            QMessageBox.information(
                self, "C4 键位未配置",
                f"账号「{label}」未在「账号管理」配置 C4 键位，\n请先填写后再跑制式套装。",
            )
            self._open_account_manager()

    def _account_enabled_keys(self) -> list[str]:
        return [key for key, cb in self.account_boxes.items() if cb.isChecked()]

    def _sync_enabled_accounts(self) -> list[str]:
        keys = self._account_enabled_keys()
        for item in self.config.get("accounts", {}).get("items", []):
            key = str(item.get("key") or "")
            if key in self.account_boxes:
                item["enabled"] = bool(self.account_boxes[key].isChecked())
        return keys

    def _sync_account_sections(self) -> None:
        self._sync_enabled_accounts()
        for section_name, boxes in (
            ("exchange", self.exchange_boxes),
            ("quartermaster", self.qm_boxes),
            ("warehouse_sort", self.sort_boxes),
            ("arrange", self.arrange_boxes),
            ("ticket_run", self.ticket_boxes),
        ):
            section = self.config.setdefault(section_name, {})
            section["accounts"] = {
                key: bool(cb.isChecked()) for key, cb in boxes.items()
            }

    def _open_account_manager(self) -> None:
        if self.schedule.is_busy():
            QMessageBox.warning(self, "账号管理", "当前有流程正在运行，请结束后再修改账号")
            return
        self._sync_account_sections()
        dialog = QtAccountManager(self)
        dialog.exec()
        self._rebuild_account_choices()

    # ---------- 读取配置到界面 ----------
    def _load_fields(self) -> None:
        self.wegame_edit.setText(str(self.config.get("wegeame_exe", "")))
        self.proc_edit.setText(str(self.config.get("game_process_hint", "")))
        self.title_edit.setText(str(self.config.get("game_title_hint", "")))
        rule = self.config.get("rule", {}) or {}
        self.buffer_edit.setText(str(rule.get("buffer_seconds", 60)))
        self.lead_edit.setText(str(rule.get("lead_seconds", 60)))
        self.inline_wait_edit.setText(str(rule.get("inline_wait_seconds", 180)))
        limit = (self.config.get("craft", {}) or {}).get("max_purchase_total")
        self.limit_edit.setText("" if limit is None else str(limit))
        self.exit_after_cb.setChecked(bool(self.config.get("exit_game_after_read", True)))
        self.close_wegame_cb.setChecked(bool(self.config.get("close_wegame_after_run", False)))
        self.close_wegame_delay_edit.setText(str(self.config.get("close_wegame_delay_seconds", 5)))
        self.full_run_gap_edit.setText(str(rule.get("full_run_gap_minutes", 10)))
        self.prevent_sleep_cb.setChecked(bool(self.config.get("prevent_sleep", True)))
        self.catch_up_edit.setText(str(self.config.get("catch_up_hours", 24)))
        self.weekly_cb.setChecked(bool((self.config.get("weekly_claim", {}) or {}).get("enabled", True)))
        ticket = self.config.get("ticket_run", {}) or {}
        self.ticket_cb.setChecked(bool(ticket.get("enabled", False)))
        self.ticket_hours_edit.setText(str(ticket.get("min_free_hours", 3.5)))
        self.ticket_recover_edit.setText(str(ticket.get("recover_hours", 4)))
        self.ticket_min_vouchers_edit.setText(str(ticket.get("min_vouchers_to_run", 5)))
        warehouse_sort = self.config.get("warehouse_sort", {}) or {}
        self.sort_cb.setChecked(bool(warehouse_sort.get("enabled", False)))
        arrange_flow = self.config.get("arrange_flow", {}) or {}
        self.arrange_flow_auto_cb.setChecked(bool(arrange_flow.get("auto_enabled", False)))
        self.arrange_flow_target_edit.setText(str(arrange_flow.get("craft_success_target", 4)))
        self.arrange_flow_hours_edit.setText(str(arrange_flow.get("min_free_hours", 1)))
        self.arrange_pak_edit.setText(str(arrange_flow.get("pak_dir") or ""))
        exchange = self.config.get("exchange", {}) or {}
        self.exchange_cb.setChecked(bool(exchange.get("enabled", True)))
        self.exchange_discount_edit.setText(str(exchange.get("min_discount_percent", 20)))
        self.exchange_items_edit.setText(" | ".join(exchange.get("items", [])))
        quartermaster = self.config.get("quartermaster", {}) or {}
        self.qm_cb.setChecked(bool(quartermaster.get("enabled", False)))
        qm_items = quartermaster.get("items") or [
            {"department": "医疗部门", "category": "药品", "name": "户外医疗箱", "quantity": None},
            {"department": "医疗部门", "category": "药品", "name": "DVE止痛片", "quantity": None},
        ]
        qm_parts = []
        for item in qm_items:
            quantity = item.get("quantity")
            qty = "max" if quantity in (None, "") else str(quantity)
            qm_parts.append(
                "|".join(
                    [
                        str(item.get("department") or ""),
                        str(item.get("category") or ""),
                        str(item.get("name") or ""),
                        qty,
                    ]
                )
            )
        self.qm_items_edit.setText(";".join(qm_parts))
        qm_limit = quartermaster.get("max_material_total")
        self.qm_limit_edit.setText("" if qm_limit is None else str(qm_limit))
        self.qm_restock_edit.setText(str(quartermaster.get("restock_buffer_minutes", 5)))
        for item in (self.config.get("craft", {}) or {}).get("items", []):
            station = item.get("station")
            if station in self.item_edits:
                self.item_edits[station].setText(str(item.get("name") or ""))
        # 整备配置
        arr = self.config.get("arrange", {}) or {}
        self.arrange_match_th_edit.setText(str(arr.get("match_threshold", 0.70)))
        self.arrange_count_th_edit.setText(str(arr.get("count_threshold", 0.82)))
        self.arrange_scroll_notches_edit.setText(str(arr.get("scroll_notches", 15)))
        self.arrange_search_step_edit.setText(str(arr.get("search_step", 8)))
        self.arrange_max_pages_edit.setText(str(arr.get("max_scroll_steps", 8)))
        self.arrange_settle_edit.setText(str(arr.get("scroll_settle_seconds", 1.2)))
        self.arrange_panel_notches_edit.setText(str(arr.get("panel_scroll_notches", 4)))
        cfg_items = {
            str(it.get("key")): it
            for it in (arr.get("items") or [])
            if isinstance(it, dict) and it.get("key")
        }
        armor_def = next((it for it in DEFAULT_ITEMS if it.get("action") == "armor"), {})
        armor_cfg = cfg_items.get("armor", {})
        self.arrange_armor_equip_edit.setText(
            str(armor_cfg.get("equip_count", armor_def.get("equip_count", 1)))
        )
        self.arrange_armor_store_edit.setText(
            str(armor_cfg.get("store_count", armor_def.get("store_count", 3)))
        )
        types_cfg = {
            str(t.get("key")): bool(t.get("enabled", True))
            for t in (armor_cfg.get("types") or [])
            if isinstance(t, dict) and t.get("key")
        }
        for key, cb in self.arrange_armor_type_cbs.items():
            cb.setChecked(types_cfg.get(key, True))
        for key, row in self.arrange_item_rows.items():
            base = next((it for it in DEFAULT_ITEMS if it.get("key") == key), {})
            item_cfg = cfg_items.get(key, {})
            row["cb"].setChecked(bool(item_cfg.get("enabled", base.get("enabled", True))))
            row["count"].setText(str(int(item_cfg.get("count", base.get("count", 0)) or 0)))
        self._refresh_autostart_state()
        self._refresh_shutdown_status()
        try:
            shutdown_at = self.schedule.shutdown_status().get("at")
        except Exception:
            shutdown_at = None
        if shutdown_at:
            at = datetime.fromisoformat(shutdown_at)
            self.shutdown_hour_spin.setValue(at.hour)
            self.shutdown_minute_spin.setValue(at.minute)

    # ---------- 保存配置 ----------
    def _save(self) -> None:
        chosen = self._account_enabled_keys()
        if self.account_boxes and not chosen:
            QMessageBox.critical(self, "账号未选择", "至少勾选一个账号（QQ 或 微信）")
            return
        try:
            buffer_seconds = int(self.buffer_edit.text().strip())
            lead_seconds = float(self.lead_edit.text().strip() or "0")
            inline_wait = float(self.inline_wait_edit.text().strip() or "0")
            limit_text = self.limit_edit.text().strip()
            limit = int(limit_text) if limit_text else None
            catch_up_hours = float(self.catch_up_edit.text().strip() or "0")
            exchange_discount = float(self.exchange_discount_edit.text().strip() or "0")
            close_wegame_delay = float(self.close_wegame_delay_edit.text().strip() or "0")
            full_run_gap = float(self.full_run_gap_edit.text().strip() or "0")
            ticket_hours = float(self.ticket_hours_edit.text().strip() or "3.5")
            ticket_recover = float(self.ticket_recover_edit.text().strip() or "4")
            ticket_min_vouchers = int(self.ticket_min_vouchers_edit.text().strip() or "5")
            arrange_flow_target = int(self.arrange_flow_target_edit.text().strip() or "4")
            arrange_flow_hours = float(self.arrange_flow_hours_edit.text().strip() or "1")
            arr_match_th = float(self.arrange_match_th_edit.text().strip() or "0.70")
            arr_count_th = float(self.arrange_count_th_edit.text().strip() or "0.82")
            arr_scroll_notches = int(self.arrange_scroll_notches_edit.text().strip() or "15")
            arr_search_step = int(self.arrange_search_step_edit.text().strip() or "8")
            arr_max_pages = int(self.arrange_max_pages_edit.text().strip() or "8")
            arr_settle = float(self.arrange_settle_edit.text().strip() or "1.2")
            arr_panel_notches = int(self.arrange_panel_notches_edit.text().strip() or "4")
            arr_armor_equip = int(self.arrange_armor_equip_edit.text().strip() or "1")
            arr_armor_store = int(self.arrange_armor_store_edit.text().strip() or "3")
            arr_item_values = {}
            for key, row in self.arrange_item_rows.items():
                arr_item_values[key] = {
                    "enabled": bool(row["cb"].isChecked()),
                    "count": int(row["count"].text().strip() or "0"),
                }
            qm_limit_text = self.qm_limit_edit.text().strip()
            qm_limit = int(qm_limit_text) if qm_limit_text else None
            qm_restock_buffer = int(self.qm_restock_edit.text().strip() or "0")
            if qm_restock_buffer < 0:
                raise ValueError
            qm_items = []
            for part in self.qm_items_edit.text().split(";"):
                part = part.strip()
                if not part:
                    continue
                pieces = [piece.strip() for piece in part.split("|")]
                if len(pieces) != 4:
                    raise ValueError
                department, category, name, quantity_text = pieces
                if not name:
                    raise ValueError
                if quantity_text.lower() in ("", "max", "满", "限购"):
                    quantity = None
                else:
                    quantity = int(quantity_text)
                    if quantity <= 0:
                        raise ValueError
                qm_items.append(
                    {"department": department, "category": category, "name": name, "quantity": quantity}
                )
            if close_wegame_delay < 0 or full_run_gap < 0:
                raise ValueError
            if not (0 <= lead_seconds <= 300):
                raise ValueError
            if not (0 <= inline_wait <= 600):
                raise ValueError
            if not (0 <= ticket_hours <= 24):
                raise ValueError
            if not (0.1 <= ticket_recover <= 48):
                raise ValueError
            if not (1 <= ticket_min_vouchers <= 10):
                raise ValueError
            if not (1 <= arrange_flow_target <= 20):
                raise ValueError
            if not (0 <= arrange_flow_hours <= 24):
                raise ValueError
            if not (0.30 <= arr_match_th <= 0.99) or not (0.30 <= arr_count_th <= 0.99):
                raise ValueError
            if not (1 <= arr_scroll_notches <= 30) or not (1 <= arr_search_step <= 30):
                raise ValueError
            if not (2 <= arr_max_pages <= 50) or not (0 <= arr_settle <= 10):
                raise ValueError
            if not (1 <= arr_panel_notches <= 20):
                raise ValueError
            if not (0 <= arr_armor_equip <= 2) or not (0 <= arr_armor_store <= 20):
                raise ValueError
            for v in arr_item_values.values():
                if not (0 <= v["count"] <= 50):
                    raise ValueError
        except ValueError:
            QMessageBox.critical(
                self,
                "配置错误",
                "缓冲 / 提前量 / 游戏内等待 / 上限 / 补跑窗口 / 折扣 / "
                "关闭延迟 / 合并间隔 / 跑图空闲阈值必须是数字；提前量 0–300 秒、"
                "游戏内等待 0–600 秒、跑图空闲阈值 0–24 小时，其它不能为负；"
                "新兵券恢复周期 0.1–48 小时、最低券数 1–10 张；"
                "自动整备次数 1–20 次、空闲阈值 0–24 小时；"
                "整备：阈值 0.30–0.99、每页滚轮 1–30、搜索步长 1–30、最多扫 2–50 屏、"
                "停稳 0–10 秒、面板滚动 1–20、甲上身 0–2、进背包 0–20、物品数量 0–50；"
                "军需处物品格式为 部门|分类|物品|数量（多条用 ; 分隔，数量可写 max）",
            )
            return
        self.config["wegeame_exe"] = self.wegame_edit.text().strip()
        self.config["game_process_hint"] = self.proc_edit.text().strip()
        self.config["game_title_hint"] = self.title_edit.text().strip()
        self.config.setdefault("rule", {})
        self.config["rule"]["buffer_seconds"] = buffer_seconds
        self.config["rule"]["lead_seconds"] = lead_seconds
        self.config["rule"]["inline_wait_seconds"] = inline_wait
        self.config["rule"]["full_run_gap_minutes"] = full_run_gap
        self.config.setdefault("craft", {})
        self.config["craft"]["max_purchase_total"] = limit
        self.config["exit_game_after_read"] = bool(self.exit_after_cb.isChecked())
        self.config["close_wegame_after_run"] = bool(self.close_wegame_cb.isChecked())
        self.config["close_wegame_delay_seconds"] = close_wegame_delay
        self.config["prevent_sleep"] = bool(self.prevent_sleep_cb.isChecked())
        self.config["catch_up_hours"] = catch_up_hours
        self.config.setdefault("weekly_claim", {})
        self.config["weekly_claim"]["enabled"] = bool(self.weekly_cb.isChecked())
        self.config["weekly_claim"].setdefault("weekday", 6)
        self.config.setdefault("ticket_run", {})
        self.config["ticket_run"]["enabled"] = bool(self.ticket_cb.isChecked())
        self.config["ticket_run"]["min_free_hours"] = ticket_hours
        self.config["ticket_run"]["recover_hours"] = ticket_recover
        self.config["ticket_run"]["min_vouchers_to_run"] = ticket_min_vouchers
        self.config["ticket_run"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.ticket_boxes.items()
        }
        self.config.setdefault("warehouse_sort", {})
        self.config["warehouse_sort"]["enabled"] = bool(self.sort_cb.isChecked())
        self.config["warehouse_sort"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.sort_boxes.items()
        }
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.arrange_boxes.items()
        }
        arr_cfg = self.config.setdefault("arrange", {})
        arr_cfg["match_threshold"] = arr_match_th
        arr_cfg["count_threshold"] = arr_count_th
        arr_cfg["scroll_notches"] = arr_scroll_notches
        arr_cfg["search_step"] = arr_search_step
        arr_cfg["max_scroll_steps"] = arr_max_pages
        arr_cfg["scroll_settle_seconds"] = arr_settle
        arr_cfg["panel_scroll_notches"] = arr_panel_notches
        arr_items_out = []
        for key, v in arr_item_values.items():
            arr_items_out.append({"key": key, **v})
        arr_items_out.append(
            {
                "key": "armor",
                "enabled": True,
                "equip_count": arr_armor_equip,
                "store_count": arr_armor_store,
                "types": [
                    {"key": k, "enabled": bool(cb.isChecked())}
                    for k, cb in self.arrange_armor_type_cbs.items()
                ],
            }
        )
        arr_cfg["items"] = arr_items_out
        self.config.setdefault("arrange_flow", {})
        self.config["arrange_flow"]["auto_enabled"] = bool(self.arrange_flow_auto_cb.isChecked())
        self.config["arrange_flow"]["craft_success_target"] = arrange_flow_target
        self.config["arrange_flow"]["min_free_hours"] = arrange_flow_hours
        self.config["arrange_flow"]["pak_dir"] = self.arrange_pak_edit.text().strip()
        for account_item in self.config.get("accounts", {}).get("items", []):
            key = str(account_item.get("key") or "")
            if key in self.account_boxes:
                account_item["enabled"] = bool(self.account_boxes[key].isChecked())
        self.config.setdefault("exchange", {})
        self.config["exchange"]["enabled"] = bool(self.exchange_cb.isChecked())
        self.config["exchange"]["min_discount_percent"] = exchange_discount
        self.config["exchange"]["items"] = [
            part.strip() for part in self.exchange_items_edit.text().split("|") if part.strip()
        ]
        self.config["exchange"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.exchange_boxes.items()
        }
        self.config.setdefault("quartermaster", {})
        self.config["quartermaster"]["enabled"] = bool(self.qm_cb.isChecked())
        self.config["quartermaster"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.qm_boxes.items()
        }
        self.config["quartermaster"]["items"] = qm_items
        self.config["quartermaster"]["max_material_total"] = qm_limit
        self.config["quartermaster"]["restock_buffer_minutes"] = qm_restock_buffer
        import winutil

        winutil.set_system_awake(bool(self.prevent_sleep_cb.isChecked()))
        for item in self.config["craft"].get("items", []):
            station = item.get("station")
            if station in self.item_edits:
                item["name"] = self.item_edits[station].text().strip()
        path = self.base_dir / "config.json"
        try:
            temp = path.with_suffix(".json.tmp")
            temp.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(path)
            self.logger("[gui] 配置已保存")
            self.save_state_label.setText("配置：已保存")
            self._set_status("配置已保存")
            self.schedule.reload_accounts()
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", str(exc))

    def _reload(self) -> None:
        try:
            data = json.loads((self.base_dir / "config.json").read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.critical(self, "读取失败", str(exc))
            return
        self.config.clear()
        self.config.update(data)
        self._load_fields()
        self._rebuild_account_choices()
        self.schedule.reload_accounts()
        self._refresh_exchange_status()
        self.save_state_label.setText("配置：已保存")
        self._set_status("配置已重新加载")

    def _open_config(self) -> None:
        try:
            os.startfile(self.base_dir / "config.json")
        except OSError as exc:
            QMessageBox.critical(self, "打开失败", str(exc))

    # ---------- 自动获取 ----------
    def _browse_wegame(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择 WeGame.exe", "", "WeGame (wegame.exe);;可执行文件 (*.exe)")
        if path:
            self.wegame_edit.setText(path)

    def _browse_pak_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择 DeltaForce 的 Paks 目录")
        if path:
            self.arrange_pak_edit.setText(path.replace("/", "\\"))

    def _auto_wegame(self) -> None:
        def work():
            path = autodetect.detect_wegame_exe()
            self._post(lambda: self._finish_auto("WeGame 路径", path, self.wegame_edit))

        threading.Thread(target=work, daemon=True).start()

    def _auto_game(self) -> None:
        def work():
            info = autodetect.detect_game_info()
            if info is None:
                self._post(lambda: self._set_status("未找到运行中的三角洲窗口"))
                return

            def apply():
                self.proc_edit.setText(info["exe"])
                self.title_edit.setText(info["title"])
                self._set_status("已获取游戏进程信息，请保存")

            self._post(apply)

        threading.Thread(target=work, daemon=True).start()

    def _auto_item(self, station: str) -> None:
        def work():
            try:
                items = autodetect.detect_station_items(self.config, self.reader)
            except Exception as exc:
                self.logger(f"[gui] 自动获取物品失败: {exc}")
                items = None
            name = (items or {}).get(station)
            self._post(lambda: self._finish_auto(f"{station} 物品", name, self.item_edits[station]))

        threading.Thread(target=work, daemon=True).start()

    def _auto_all(self) -> None:
        def work():
            self._post(lambda: self._set_status("自动获取中…"))
            wegame = autodetect.detect_wegame_exe()
            info = autodetect.detect_game_info()
            items = None
            try:
                items = autodetect.detect_station_items(self.config, self.reader)
            except Exception as exc:
                self.logger(f"[gui] 自动获取物品失败: {exc}")

            def apply():
                if wegame:
                    self.wegame_edit.setText(wegame)
                if info:
                    self.proc_edit.setText(info["exe"])
                    self.title_edit.setText(info["title"])
                if items:
                    for station, name in items.items():
                        if station in self.item_edits:
                            self.item_edits[station].setText(name)
                missing = [
                    station for station in self.config["stations"] if station not in (items or {})
                ]
                self._set_status(
                    "自动获取完成，请核对后保存"
                    + (f"（{'、'.join(missing)} 未识别到物品）" if missing else "")
                )
                self.show()

            self._post(apply)

        threading.Thread(target=work, daemon=True).start()

    def _finish_auto(self, label, value, edit: QLineEdit) -> None:
        if not value:
            self.show()
            self._set_status(f"{label} 自动获取失败（游戏可能未运行或不在特勤处）")
            return
        edit.setText(value)
        self.show()
        self._set_status(f"{label} 已获取，请保存")

    # ---------- 定时关机 / 自启动 ----------
    def _set_shutdown(self) -> None:
        hour = self.shutdown_hour_spin.value()
        minute = self.shutdown_minute_spin.value()
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        day = "今天"
        if target <= now:
            target += timedelta(days=1)
            day = "明天"
        answer = QMessageBox.question(
            self,
            "定时关机",
            f"确定在{day} {target:%H:%M} 关闭电脑吗？\n"
            "到点有流程在运行时会等流程结束后再关机；程序退出会取消。",
        )
        if answer != QMessageBox.Yes:
            return
        self.schedule.set_shutdown_at(target)
        self._refresh_shutdown_status()
        self._set_status(f"已设置定时关机：{day} {target:%H:%M}")

    def _cancel_shutdown(self) -> None:
        try:
            status = self.schedule.shutdown_status()
        except Exception:
            status = {}
        if not (status.get("at") or status.get("pending") or status.get("os_active")):
            self._set_status("当前没有定时关机")
            return
        self.schedule.cancel_shutdown()
        self._refresh_shutdown_status()
        self._set_status("已取消定时关机")

    def _refresh_shutdown_status(self) -> None:
        try:
            status = self.schedule.shutdown_status()
        except Exception:
            return
        if status.get("os_active"):
            self.shutdown_status_label.setText("已触发：60 秒后关机（可点「取消定时关机」）")
            return
        if status.get("pending"):
            self.shutdown_status_label.setText("已到点：等待流程结束后关机")
            return
        at_text = status.get("at")
        if not at_text:
            self.shutdown_status_label.setText("未设置")
            return
        at = datetime.fromisoformat(at_text)
        remain = max(0, int((at - datetime.now()).total_seconds()))
        hours, rem = divmod(remain, 3600)
        minutes, _seconds = divmod(rem, 60)
        day = "今天" if at.date() == datetime.now().date() else "明天"
        self.shutdown_status_label.setText(
            f"已设置：{day} {at:%H:%M}（剩余 {hours} 小时 {minutes} 分）"
        )

    @staticmethod
    def _autostart_exe():
        if not getattr(sys, "frozen", False):
            return None
        return Path(sys.executable).resolve()

    @staticmethod
    def _run_schtasks(args: list[str]):
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(
            ["schtasks", *args],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            creationflags=creationflags,
        )

    def _autostart_installed(self) -> bool:
        try:
            return self._run_schtasks(["/Query", "/TN", AUTOSTART_TASK]).returncode == 0
        except Exception:
            return False

    def _autostart_command(self) -> str:
        try:
            result = self._run_schtasks(["/Query", "/TN", AUTOSTART_TASK, "/XML"])
            if result.returncode != 0:
                return ""
            match = re.search(r"<Command>(.*?)</Command>", result.stdout or "", re.S)
            return match.group(1).strip() if match else ""
        except Exception:
            return ""

    def _refresh_autostart_state(self) -> None:
        exe = self._autostart_exe()
        installed = self._autostart_installed()
        self.autostart_cb.blockSignals(True)
        self.autostart_cb.setChecked(installed)
        self.autostart_cb.blockSignals(False)
        self.autostart_cb.setEnabled(exe is not None)
        if exe is None:
            self.autostart_status_label.setText("需使用打包后的 exe 安装")
        elif installed:
            command = self._autostart_command()
            if command and os.path.normcase(command) != os.path.normcase(str(exe)):
                self.autostart_status_label.setText("已安装（指向其它路径，取消后重新勾选可更新）")
            else:
                self.autostart_status_label.setText("已安装：登录后 30 秒启动")
        else:
            self.autostart_status_label.setText("未安装")

    def _toggle_autostart(self, checked: bool) -> None:
        exe = self._autostart_exe()
        if exe is None:
            self._refresh_autostart_state()
            QMessageBox.information(self, "登录自启动", "请使用打包后的 orc-sjz.exe 安装自启动。")
            return
        if checked:
            result = self._run_schtasks(
                [
                    "/Create", "/F", "/TN", AUTOSTART_TASK,
                    "/SC", "ONLOGON", "/RL", "HIGHEST",
                    "/TR", f'"{exe}"',
                ]
            )
            if result.returncode != 0:
                QMessageBox.critical(self, "登录自启动", f"安装失败：{(result.stderr or result.stdout or '').strip()}")
            else:
                # 登录后延迟 30 秒
                self._run_schtasks(
                    [
                        "/Create", "/F", "/TN", AUTOSTART_TASK,
                        "/SC", "ONLOGON", "/RL", "HIGHEST", "/DELAY", "0000:30",
                        "/TR", f'"{exe}"',
                    ]
                )
        else:
            self._run_schtasks(["/Delete", "/F", "/TN", AUTOSTART_TASK])
        self._refresh_autostart_state()
        self._set_status("登录自启动已更新")

    # ---------- 动作 ----------
    def _read_now(self) -> None:
        def work():
            self._post(lambda: self._set_status("读取中…"))
            try:
                result = self.reader.read()
                timers = result.get("timers", {})
                lines = "；".join(
                    f"{name} {data['text']}" for name, data in timers.items()
                ) or "无"
                wait_seconds = float(
                    self.config["rule"].get("inline_wait_seconds", 180) or 0
                )
                points = compute_schedule(
                    datetime.fromisoformat(result["captured_at"]),
                    timers,
                    self.config["rule"].get("buffer_seconds", 60),
                    self.config["rule"].get("lead_seconds", 60),
                    wait_seconds / 60,
                )
                preview = "；".join(
                    f"{p['anchor']} {p['at'][5:16].replace('T', ' ')}" for p in points
                ) or "无"
                self._post(self.show)
                self._post(
                    lambda: QMessageBox.information(
                        self, "读取结果",
                        f"倒计时：\n{lines}\n\n下次启动（仅预览，未排程）：\n{preview}",
                    )
                )
                self._post(lambda: self._set_status("读取完成"))
            except Exception as exc:
                message = str(exc)
                self._post(lambda: QMessageBox.critical(self, "读取失败", message))
                self._post(lambda: self._set_status("读取失败"))

        threading.Thread(target=work, daemon=True).start()

    def _run_selected(self) -> None:
        self.schedule.mode = "per_account"
        keys = self._sync_enabled_accounts()
        if self.account_boxes and not keys:
            QMessageBox.critical(self, "账号未选择", "至少勾选一个账号（QQ 或 微信）")
            return
        self.schedule.trigger_now("界面手动", mode="per_account", account_keys=keys or None)
        self._set_status("已开始完整流程（QQ/微信独立排程），完成后排程会自动刷新")

    def _run_weekly_test(self) -> None:
        keys = self._sync_enabled_accounts()
        if self.account_boxes and not keys:
            QMessageBox.critical(self, "账号未选择", "至少勾选一个账号（QQ 或 微信）")
            return
        self.schedule.trigger_now(
            "界面领券测试", mode=self.schedule.mode,
            account_keys=sorted(keys) if self.account_boxes else None, phase="weekly",
        )
        self._set_status("已开始周日领券测试（会启动游戏并真实领取，忽略周日限制）")

    def _run_ticket_test(self) -> None:
        keys = [key for key, cb in self.ticket_boxes.items() if cb.isChecked()]
        if self.ticket_boxes and not keys:
            QMessageBox.critical(self, "跑图账号未选择", "至少勾选一个「跑图账号」（QQ 或 微信）")
            return
        missing_name: list[str] = []
        missing_key: list[str] = []
        for item in self.config.get("accounts", {}).get("items", []):
            key = str(item.get("key") or "")
            cb = self.ticket_boxes.get(key)
            if cb is None or not cb.isChecked():
                continue
            label = str(item.get("label") or key)
            if not str(item.get("game_name") or "").strip():
                missing_name.append(label)
            if not str(item.get("down_key") or "").strip():
                missing_key.append(label)
        if missing_name or missing_key:
            lines = []
            if missing_name:
                lines.append("未配置局内昵称（游戏名字）：" + "、".join(missing_name))
            if missing_key:
                lines.append("未配置 C4 键位：" + "、".join(missing_key))
            QMessageBox.information(
                self, "跑图账号信息未填写",
                "以下账号在「账号管理」里未填写完整：\n" + "\n".join(lines) + "\n\n请先在「账号管理」里填写后再测试。",
            )
            self._open_account_manager()
            return
        self.config.setdefault("ticket_run", {})
        self.config["ticket_run"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.ticket_boxes.items()
        }
        self.schedule.trigger_now(
            "界面制式套装测试", mode=self.schedule.mode,
            account_keys=sorted(keys) if self.ticket_boxes else None, phase="ticket",
        )
        self._set_status("已开始制式套装跑图测试（只跑勾选的跑图账号，忽略空闲阈值与总开关）")

    def _run_arrange_test(self) -> None:
        keys = [key for key, cb in self.arrange_boxes.items() if cb.isChecked()]
        if self.arrange_boxes and not keys:
            QMessageBox.critical(self, "整备账号未选择", "至少勾选一个「整备账号」（QQ 或 微信）")
            return
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.arrange_boxes.items()
        }
        self.schedule.trigger_now(
            "界面整备测试", mode=self.schedule.mode,
            account_keys=sorted(keys) if self.arrange_boxes else None, phase="arrange",
        )
        self._set_status("已开始整备(测试)（只执行勾选的整备账号）")

    def _on_arrange_flow_auto_toggled(self, checked: bool) -> None:
        if not checked:
            return
        if self.arrange_pak_edit.text().strip():
            return
        self.arrange_flow_auto_cb.setChecked(False)
        self._prompt_pak_dir("开启自动整备全流程前需要先填写整备 pak 目录。")

    def _prompt_pak_dir(self, reason: str) -> None:
        QMessageBox.information(
            self, "整备 pak 目录未填写",
            f"{reason}\n请先填写「整备 pak 目录」\n（例如 …\\DeltaForce\\PackContent\\Paks，每台电脑路径可能不同）。",
        )
        self.arrange_pak_edit.setFocus()

    def _run_arrange_flow_test(self) -> None:
        pak_dir = self.arrange_pak_edit.text().strip()
        if not pak_dir:
            self._prompt_pak_dir("执行整备全流程前需要先填写整备 pak 目录。")
            return
        keys = [key for key, cb in self.arrange_boxes.items() if cb.isChecked()]
        if self.arrange_boxes and not keys:
            QMessageBox.critical(self, "整备账号未选择", "至少勾选一个「整备账号」（QQ 或 微信）")
            return
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.arrange_boxes.items()
        }
        self.config.setdefault("arrange_flow", {})["pak_dir"] = pak_dir
        self.schedule.trigger_now(
            "界面整备全流程测试", mode=self.schedule.mode,
            account_keys=sorted(keys) if self.arrange_boxes else None, phase="arrange_flow",
        )
        self._set_status("已开始整备全流程(测试)")

    def _run_exchange_only(self) -> None:
        self.config.setdefault("exchange", {})
        self.config["exchange"]["enabled"] = bool(self.exchange_cb.isChecked())
        self.config["exchange"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.exchange_boxes.items()
        }
        self.config.setdefault("quartermaster", {})
        self.config["quartermaster"]["enabled"] = bool(self.qm_cb.isChecked())
        self.config["quartermaster"]["accounts"] = {
            key: bool(cb.isChecked()) for key, cb in self.qm_boxes.items()
        }
        self.schedule.trigger_now("界面仅兑换", mode=self.schedule.mode, phase="exchange")
        self._set_status("已开始仅执行兑换（子弹+军需处）")

    def _run_craft_only(self) -> None:
        self.schedule.trigger_now("界面只执行制造领取", mode=self.schedule.mode, phase="craft")
        self._set_status("已开始只执行制造领取")

    def _env_check(self) -> None:
        def work():
            self._post(lambda: self._set_status("环境检查中…"))
            try:
                from envcheck import run_env_check

                text = run_env_check(self.config, self.reader, self.base_dir)
                self.logger("[envcheck] " + text.replace("\n", " | "))
                self._post(self.show)
                self._post(lambda: QMessageBox.information(self, "环境检查", text))
                self._post(lambda: self._set_status("环境检查完成"))
            except Exception as exc:
                message = str(exc)
                self._post(lambda: QMessageBox.critical(self, "环境检查失败", message))
                self._post(lambda: self._set_status("环境检查失败"))

        threading.Thread(target=work, daemon=True).start()

    def _toggle_pause(self) -> None:
        paused = self.schedule.toggle_pause()
        self._set_status("已恢复自动启动" if paused else "已暂停自动启动")

    def _cancel_run(self) -> None:
        if self.schedule.request_cancel():
            self._set_status("已请求取消当前流程")
        else:
            self._set_status("当前没有运行中的流程")

    # ---------- 刷新 ----------
    def _refresh_exchange_status(self) -> None:
        try:
            data = json.loads(
                (self.base_dir / "exchange_history.json").read_text(encoding="utf-8")
            )
            history = data.get("entries", [])
        except Exception:
            history = []
        items = [
            part.strip() for part in self.exchange_items_edit.text().split("|") if part.strip()
        ]
        if not items:
            items = list(self.config.get("exchange", {}).get("items", []))
        try:
            threshold = float(self.exchange_discount_edit.text().strip() or "20")
        except ValueError:
            threshold = 20
        self.exchange_status_label.setText(
            format_accounts_history(history, get_accounts(self.config), items, threshold)
        )

    def _clear_exchange_today(self) -> None:
        path = self.base_dir / "exchange_history.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {"entries": []}
        today = date.today().isoformat()
        entries = [entry for entry in data.get("entries", []) if entry.get("date") != today]
        try:
            temp = path.with_suffix(".json.tmp")
            temp.write_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(path)
            self._refresh_exchange_status()
            self._set_status("已清除今日兑换记录")
        except OSError as exc:
            QMessageBox.critical(self, "清除失败", str(exc))

    def _refresh_schedule_labels(self) -> None:
        try:
            text = self.schedule.next_points_text()
            from apscheduler.schedulers.base import STATE_PAUSED

            if self.schedule.scheduler.state == STATE_PAUSED:
                text = "（已暂停）\n" + text
        except Exception:
            text = "暂无"
        self.schedule_label.setText(text)
        self._refresh_shutdown_status()

    def _refresh_account_table(self) -> None:
        table = getattr(self, "account_table", None)
        if table is None:
            return
        switch_names = {
            "game": "游戏内选择",
            "auto": "自动（先游戏内，失败切 WeGame）",
            "wegame": "WeGame 切换用户",
        }
        items = [
            it for it in self.config.get("accounts", {}).get("items", [])
            if isinstance(it, dict) and str(it.get("key") or "")
        ]
        table.setRowCount(len(items))
        for row, item in enumerate(items):
            platform = str(item.get("platform") or "qq")
            values = [
                str(item.get("label") or item.get("key") or ""),
                "微信" if platform == "wechat" else "QQ",
                str(item.get("wegame_account") or ""),
                switch_names.get(str(item.get("switch") or "game"), str(item.get("switch") or "")),
                str(item.get("game_name") or ""),
                str(item.get("down_key") or ""),
                "✓" if item.get("enabled", True) else "",
            ]
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))

    def _refresh_dashboard(self) -> None:
        try:
            game_ok = self.reader.find_game() is not None
        except Exception:
            game_ok = False
        self.game_state_label.setText(f"游戏：{'运行中' if game_ok else '未启动'}")
        self._dash_values["game"].setText("运行中" if game_ok else "未启动")
        busy = self.schedule.is_busy()
        try:
            from apscheduler.schedulers.base import STATE_PAUSED

            paused = self.schedule.scheduler.state == STATE_PAUSED
        except Exception:
            paused = False
        auto = "执行中" if busy else ("已暂停" if paused else "待机")
        self.auto_state_label.setText(f"自动化：{auto}")
        self._dash_values["auto"].setText(auto)
        now = datetime.now()
        upcoming = []
        for point in list(self.schedule.points) + list(self.schedule.qm_points):
            try:
                at = datetime.fromisoformat(str(point.get("at")))
            except Exception:
                continue
            if at > now:
                upcoming.append((at, point))
        upcoming.sort(key=lambda item: item[0])
        if upcoming:
            at, point = upcoming[0]
            self._dash_values["next"].setText(
                f"{at:%H:%M} {point.get('label') or point.get('account') or ''}".strip()
            )
        else:
            self._dash_values["next"].setText("无")
        rows = []
        for at, point in upcoming[:8]:
            target = point.get("anchor") or point.get("department") or "军需处"
            stations = point.get("stations") or []
            if stations:
                target = f"{target}（{'、'.join(str(s) for s in stations)}）"
            minutes = int((at - now).total_seconds() // 60)
            rows.append(
                (
                    f"{at:%H:%M:%S}",
                    str(point.get("label") or point.get("account") or ""),
                    str(target),
                    f"{minutes // 60}时{minutes % 60}分" if minutes >= 60 else f"{minutes}分",
                )
            )
        self.dash_table.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                self.dash_table.setItem(r, c, QTableWidgetItem(value))
        try:
            data = json.loads(
                (self.base_dir / "exchange_history.json").read_text(encoding="utf-8")
            )
            today = date.today().isoformat()
            count = sum(1 for e in data.get("entries", []) if e.get("date") == today)
        except Exception:
            count = 0
        self._dash_values["exchange"].setText(f"{count} 次")
        lines = self._last_log.splitlines()
        tail = "\n".join(lines[-8:])
        if tail != self._dash_recent_text:
            self._dash_recent_text = tail
            self.dash_recent.setPlainText(tail)
            self.dash_recent.moveCursor(QTextCursor.End)
        events = [
            ln for ln in lines
            if "[sched]" in ln or "失败" in ln or "完成" in ln or "[flow]" in ln
        ][-30:]
        self.task_table.setRowCount(len(events))
        for r, ln in enumerate(events):
            time_part = ln[11:19] if len(ln) > 19 and ln[4:5] == "-" else ""
            msg = ln[20:] if time_part else ln
            self.task_table.setItem(r, 0, QTableWidgetItem(time_part))
            self.task_table.setItem(r, 1, QTableWidgetItem(msg))
        self._refresh_ticket_card()

    # ---------- 新兵券卡片 / 详情 ----------
    def _ticket_states(self) -> dict:
        try:
            data = json.loads(
                (self.base_dir / "ticket_state.json").read_text(encoding="utf-8")
            )
        except Exception:
            return {}
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accounts, dict):
            return {}
        return {str(k): v for k, v in accounts.items() if isinstance(v, dict)}

    def _ticket_accounts(self) -> list[tuple[str, str]]:
        """[(账号 key, 显示名)]：配置里的所有账号（按配置顺序），再补上状态文件里多出来的账号"""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in (self.config.get("accounts") or {}).get("items") or []:
            if not isinstance(raw, dict):
                continue
            key = str(raw.get("key") or raw.get("label") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append((key, str(raw.get("label") or key)))
        for key, state in self._ticket_states().items():
            if key in seen:
                continue
            seen.add(key)
            out.append((key, str(state.get("label") or key or "默认")))
        return out

    def _refresh_ticket_card(self) -> None:
        """新兵券卡片：账号1(数量) 账号2(数量)，最多 4 个；数量按恢复记录实时推算"""
        label = self._dash_values.get("tickets")
        if label is None:
            return
        states = self._ticket_states()
        now = datetime.now()
        parts = []
        for key, name in self._ticket_accounts()[:4]:
            count = estimate_vouchers(states.get(key), now)["count"]
            parts.append(f"{name}({'-' if count is None else count})")
        label.setText(" ".join(parts) if parts else "-")

    def _show_ticket_dialog(self) -> None:
        if getattr(self, "_ticket_dialog", None) is None:
            self._ticket_dialog = _TicketDetailDialog(
                self, self._ticket_accounts, self._ticket_states
            )
        self._ticket_dialog.refresh()
        self._ticket_dialog.show()
        self._ticket_dialog.raise_()
        self._ticket_dialog.activateWindow()

    def _refresh_log_data(self) -> None:
        log_path = self.base_dir / "logs" / "app.log"
        try:
            data = log_path.read_text(encoding="utf-8", errors="replace")[-20000:]
        except OSError:
            data = ""
        if data != self._last_log:
            self._last_log = data
            for view in self._log_views:
                view["raw"] = data
                self._render_log_view(view)

    def _tick(self) -> None:
        try:
            self._refresh_log_data()
            self._refresh_dashboard()
            self._refresh_schedule_labels()
            self._refresh_exchange_status()
            if self._pages.get("accounts") is self.stack.currentWidget():
                self._refresh_account_table()
        except Exception:
            pass

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text))

    # ---------- 窗口行为 ----------
    def show(self) -> None:
        super().show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def close_for_exit(self) -> None:
        self._allow_close = True
        self.close()

    def closeEvent(self, event) -> None:
        if not self._allow_close:
            event.ignore()
            self.hide()
            return
        event.accept()
        QApplication.instance().quit()


class QtAccountManager(QDialog):
    PLATFORM_CHOICES = (("QQ", "qq"), ("微信", "wechat"))
    SWITCH_CHOICES = (
        ("游戏内选择", "game"),
        ("自动（先游戏内，失败切 WeGame）", "auto"),
        ("WeGame 切换用户", "wegame"),
    )

    def __init__(self, window: QtSettingsWindow):
        super().__init__(window)
        self.window = window
        self.config = window.config
        self.base_dir = window.base_dir
        self.secret = SecretStore(self.base_dir)
        self.account_store = AccountStore(self.base_dir)
        self.items = copy.deepcopy(self.config.get("accounts", {}).get("items", []))
        self.items = [
            normalize_account_item(item) for item in self.items if isinstance(item, dict)
        ]
        self.original_keys = {str(item.get("key") or "") for item in self.items}
        self.pending_secrets: dict[str, str | None] = {}
        self.current_key: str | None = None
        self.setWindowTitle("账号管理")
        self.resize(900, 680)
        self._build()
        self._refresh_table()
        if self.items:
            self._select(self.items[0])

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["启用", "显示名", "key", "平台", "WeGame QQ", "切换方式", "局内昵称", "C4 键位", "密码"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._on_select_row)
        layout.addWidget(self.table, 1)

        form = QGroupBox("账号信息")
        grid = QGridLayout(form)
        self.label_edit = QLineEdit()
        self.key_edit = QLineEdit()
        self.enabled_cb = QCheckBox("启用")
        self.platform_combo = QComboBox()
        self.platform_combo.addItems([name for name, _ in self.PLATFORM_CHOICES])
        self.qq_edit = QLineEdit()
        self.switch_combo = QComboBox()
        self.switch_combo.addItems([name for name, _ in self.SWITCH_CHOICES])
        self.matches_edit = QLineEdit()
        self.game_name_edit = QLineEdit()
        self.down_key_edit = _KeyCaptureEdit()
        self.pwd_edit = QLineEdit()
        self.pwd_edit.setEchoMode(QLineEdit.Password)
        self.save_pwd_cb = QCheckBox("保存密码")
        self.pwd_status_label = QLabel("未保存")
        self.uid_status_label = QLabel("UID：未学习")
        row = 0
        grid.addWidget(QLabel("显示名"), row, 0)
        grid.addWidget(self.label_edit, row, 1)
        grid.addWidget(self.enabled_cb, row, 2)
        grid.addWidget(QLabel("key"), row, 3)
        grid.addWidget(self.key_edit, row, 4)
        row += 1
        grid.addWidget(QLabel("平台"), row, 0)
        grid.addWidget(self.platform_combo, row, 1)
        grid.addWidget(QLabel("WeGame QQ"), row, 2)
        grid.addWidget(self.qq_edit, row, 3)
        grid.addWidget(QLabel("切换方式"), row, 4)
        grid.addWidget(self.switch_combo, row, 5)
        row += 1
        grid.addWidget(QLabel("匹配文本"), row, 0)
        grid.addWidget(self.matches_edit, row, 1, 1, 5)
        row += 1
        grid.addWidget(QLabel("局内昵称"), row, 0)
        grid.addWidget(self.game_name_edit, row, 1, 1, 2)
        grid.addWidget(_muted("制式套装跑图用：游戏内左下角小队列表里的本人名字"), row, 3, 1, 3)
        row += 1
        grid.addWidget(QLabel("C4 键位"), row, 0)
        grid.addWidget(self.down_key_edit, row, 1, 1, 2)
        grid.addWidget(_muted("点一下输入框再按游戏里绑定的 C4 技能键（必填）"), row, 3, 1, 3)
        row += 1
        grid.addWidget(QLabel("密码"), row, 0)
        grid.addWidget(self.pwd_edit, row, 1)
        grid.addWidget(self.save_pwd_cb, row, 2)
        grid.addWidget(_button("清除已保存密码", self._clear_password), row, 3)
        grid.addWidget(self.pwd_status_label, row, 4, 1, 2)
        row += 1
        grid.addWidget(self.uid_status_label, row, 0, 1, 6)
        layout.addWidget(form)

        buttons = QHBoxLayout()
        buttons.addWidget(_button("新增账号", self._new_account))
        buttons.addWidget(_button("保存到列表", self._save_current))
        buttons.addWidget(_button("删除账号", self._delete_current))
        buttons.addWidget(_button("上移", lambda: self._move(-1)))
        buttons.addWidget(_button("下移", lambda: self._move(1)))
        buttons.addStretch(1)
        buttons.addWidget(_button("取消", self.reject))
        buttons.addWidget(_button("应用并关闭", self._apply, "primary"))
        layout.addLayout(buttons)
        layout.addWidget(_muted("新增/修改后先「保存到列表」，再「应用并关闭」即可热生效。"))

    @staticmethod
    def _switch_display(code: str) -> str:
        return {"game": "游戏内选择", "auto": "自动（先游戏内，失败切 WeGame）", "wegame": "WeGame 切换用户"}.get(code, "游戏内选择")

    @staticmethod
    def _switch_code(name: str) -> str:
        return {"游戏内选择": "game", "自动（先游戏内，失败切 WeGame）": "auto", "WeGame 切换用户": "wegame"}.get(name, "game")

    def _password_state(self, key: str) -> str:
        if key in self.pending_secrets:
            return "将清除" if self.pending_secrets[key] is None else "待保存"
        try:
            return "已保存" if self.secret.has_password(key) else "未保存"
        except SecretStoreError:
            return "读取失败"

    def _refresh_table(self) -> None:
        self.table.setRowCount(len(self.items))
        for r, item in enumerate(self.items):
            key = str(item.get("key") or "")
            platform = str(item.get("platform") or "qq")
            values = [
                "✓" if item.get("enabled", True) else "",
                str(item.get("label") or key),
                key,
                "微信" if platform == "wechat" else "QQ",
                str(item.get("wegame_account") or ""),
                self._switch_display(str(item.get("switch") or "game")),
                str(item.get("game_name") or ""),
                str(item.get("down_key") or ""),
                self._password_state(key),
            ]
            for c, value in enumerate(values):
                self.table.setItem(r, c, QTableWidgetItem(value))

    def _on_select_row(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if 0 <= row < len(self.items):
            self._select(self.items[row])

    def _select(self, item: dict) -> None:
        key = str(item.get("key") or "")
        self.current_key = key
        self.label_edit.setText(str(item.get("label") or key))
        self.key_edit.setText(key)
        self.key_edit.setEnabled(False)
        self.platform_combo.setCurrentText("微信" if str(item.get("platform")) == "wechat" else "QQ")
        self.qq_edit.setText(str(item.get("wegame_account") or ""))
        self.switch_combo.setCurrentText(self._switch_display(str(item.get("switch") or "game")))
        matches = item.get("matches") or []
        self.matches_edit.setText(", ".join(str(m) for m in matches) if isinstance(matches, list) else str(matches))
        self.game_name_edit.setText(str(item.get("game_name") or ""))
        self.down_key_edit.setText(str(item.get("down_key") or ""))
        self.enabled_cb.setChecked(bool(item.get("enabled", True)))
        self.pwd_edit.setText("")
        self.save_pwd_cb.setChecked(False)
        self.pwd_status_label.setText(self._password_state(key))
        uid = self.account_store.load_uids().get(key)
        self.uid_status_label.setText("UID：已学习" if uid else "UID：首次登录后自动学习")
        for r, row_item in enumerate(self.items):
            if str(row_item.get("key") or "") == key:
                self.table.selectRow(r)
                break

    def _new_account(self) -> None:
        self.current_key = None
        self.label_edit.setText("")
        self.key_edit.setText("")
        self.key_edit.setEnabled(True)
        self.platform_combo.setCurrentText("QQ")
        self.qq_edit.setText("")
        self.switch_combo.setCurrentText(self.SWITCH_CHOICES[1][0])
        self.matches_edit.setText("")
        self.game_name_edit.setText("")
        self.down_key_edit.setText("")
        self.enabled_cb.setChecked(True)
        self.pwd_edit.setText("")
        self.save_pwd_cb.setChecked(False)
        self.pwd_status_label.setText("未保存")
        self.uid_status_label.setText("UID：首次登录后自动学习")
        self.table.clearSelection()

    def _clear_password(self) -> None:
        if self.current_key:
            self.pending_secrets[self.current_key] = None
            self.pwd_edit.setText("")
            self.save_pwd_cb.setChecked(False)
            self.pwd_status_label.setText("将清除")

    def _save_current(self) -> bool:
        label = self.label_edit.text().strip()
        if not label:
            QMessageBox.critical(self, "账号错误", "显示名不能为空")
            return False
        key = re.sub(r"\s+", "", self.key_edit.text().strip()) or re.sub(r"\s+", "", label)
        if not key:
            QMessageBox.critical(self, "账号错误", "key 不能为空")
            return False
        duplicate = any(
            str(item.get("key") or "") == key
            and (self.current_key is None or str(item.get("key") or "") != self.current_key)
            for item in self.items
        )
        if duplicate:
            QMessageBox.critical(self, "账号错误", f"key「{key}」已存在")
            return False
        platform = "wechat" if self.platform_combo.currentText() == "微信" else "qq"
        qq = re.sub(r"\D", "", self.qq_edit.text())
        switch = self._switch_code(self.switch_combo.currentText())
        if switch in ("auto", "wegame") and not qq:
            QMessageBox.critical(self, "账号错误", "切换方式为自动/WeGame 切换用户时，必须填写 WeGame QQ 号")
            return False
        matches = [p.strip() for p in re.split(r"[,，;；]", self.matches_edit.text()) if p.strip()]
        if not matches:
            matches = [qq] if (platform == "qq" and qq) else [label]
        if platform == "qq" and switch in ("auto", "wegame") and qq and qq not in matches:
            matches.insert(0, qq)
        if platform == "wechat" and switch in ("auto", "wegame"):
            generic = {"qq", "微信", "wechat", "wx", "weixin"}
            specific = [m for m in matches if m.strip().lower() not in generic and m.strip() != qq]
            if not specific:
                QMessageBox.critical(
                    self, "账号错误",
                    "微信账号选择「自动/WeGame 切换用户」时，匹配文本要填无痕登录弹窗里的微信昵称（不能只填「微信」）",
                )
                return False
        if self.current_key and key != self.current_key:
            QMessageBox.critical(self, "账号错误", "已有账号的 key 不允许修改；如需更换请删除后新增")
            return False
        pwd = self.pwd_edit.text()
        if pwd and not self.save_pwd_cb.isChecked():
            QMessageBox.critical(self, "密码未保存", "已输入密码但未勾选「保存密码」")
            return False
        if self.current_key and self.current_key in self.pending_secrets:
            if pwd:
                self.pending_secrets[self.current_key] = pwd
        elif pwd:
            self.pending_secrets[key] = pwd
        elif self.save_pwd_cb.isChecked():
            existing = (
                key in self.pending_secrets and self.pending_secrets[key] is not None
            ) or (key not in self.pending_secrets and self.secret.has_password(key))
            if not existing:
                QMessageBox.critical(self, "密码未填写", "勾选了「保存密码」但没有输入密码")
                return False
        down_key = self.down_key_edit.text().strip().lower()
        if down_key == _KeyCaptureEdit.PLACEHOLDER:
            down_key = ""
        if not down_key:
            QMessageBox.critical(
                self, "账号错误",
                "请填写 C4 键位：点一下「C4 键位」输入框，再按游戏里绑定的自倒技能键",
            )
            return False
        if not self._valid_down_key(down_key):
            QMessageBox.critical(self, "账号错误", "C4 键位只支持 字母/数字/space/tab/enter/escape/backspace/delete/F1~F12")
            return False
        data = next(
            (item for item in self.items if str(item.get("key") or "") == self.current_key),
            None,
        ) if self.current_key else None
        if data is None:
            data = {}
            self.items.append(data)
        data["key"] = key
        data["label"] = label
        data["platform"] = platform
        data["wegame_account"] = qq
        data["switch"] = switch
        data["matches"] = matches
        data["game_name"] = self.game_name_edit.text().strip()
        data["down_key"] = down_key
        data["enabled"] = bool(self.enabled_cb.isChecked())
        data.pop("match", None)
        old_key = self.current_key
        if old_key and old_key != key and old_key in self.pending_secrets:
            self.pending_secrets[key] = self.pending_secrets.pop(old_key)
        self.current_key = key
        self.key_edit.setText(key)
        self.key_edit.setEnabled(False)
        self.pwd_edit.setText("")
        self.save_pwd_cb.setChecked(False)
        self._refresh_table()
        self._select(data)
        return True

    @staticmethod
    def _valid_down_key(value: str) -> bool:
        value = str(value or "").strip().lower()
        if value in ("space", "tab", "enter", "escape", "backspace", "delete"):
            return True
        if len(value) == 1 and (value.isalpha() or value.isdigit()):
            return True
        if value.startswith("f") and value[1:].isdigit() and 1 <= int(value[1:]) <= 12:
            return True
        return False

    def _delete_current(self) -> None:
        if not self.current_key:
            return
        self.items = [it for it in self.items if str(it.get("key") or "") != self.current_key]
        self.pending_secrets[self.current_key] = None
        self.current_key = None
        self._refresh_table()
        if self.items:
            self._select(self.items[0])
        else:
            self._new_account()

    def _move(self, delta: int) -> None:
        if not self.current_key:
            return
        idx = next(
            (i for i, it in enumerate(self.items) if str(it.get("key") or "") == self.current_key),
            -1,
        )
        target = idx + delta
        if idx < 0 or target < 0 or target >= len(self.items):
            return
        self.items[idx], self.items[target] = self.items[target], self.items[idx]
        self._refresh_table()
        self.table.selectRow(target)

    def _apply(self) -> None:
        if self._save_current() is False:
            return
        for item in self.items:
            key = str(item.get("key") or "")
            label = str(item.get("label") or "")
            if not key or not label:
                QMessageBox.critical(self, "账号错误", "存在 key 或显示名为空的账号")
                return
            if not str(item.get("down_key") or "").strip():
                QMessageBox.critical(
                    self, "账号错误",
                    f"账号「{label}」未填写 C4 键位：点一下「C4 键位」输入框，再按游戏里绑定的自倒技能键",
                )
                return
            platform = str(item.get("platform") or "qq")
            switch = str(item.get("switch") or "game")
            qq = str(item.get("wegame_account") or "")
            if platform != "wechat" and switch in ("auto", "wegame") and not qq:
                QMessageBox.critical(
                    self, "账号错误",
                    f"账号「{label}」选择了 WeGame 切换，但未填写 WeGame QQ",
                )
                return
        if not self.items:
            QMessageBox.critical(self, "账号错误", "至少保留一个账号")
            return
        try:
            for key, value in self.pending_secrets.items():
                if value is None:
                    self.secret.delete_password(key)
                else:
                    self.secret.set_password(key, value)
        except SecretStoreError as exc:
            QMessageBox.critical(self, "密码保存失败", str(exc))
            return
        accounts_section = self.config.setdefault("accounts", {})
        accounts_section["items"] = copy.deepcopy(self.items)
        current_keys = {str(item.get("key") or "") for item in self.items}
        for key in self.original_keys - current_keys:
            self.account_store.remove_uid(key)
            try:
                self.secret.delete_password(key)
            except SecretStoreError:
                pass
        for section_name in (
            "exchange", "quartermaster", "ticket_run", "warehouse_sort", "arrange",
        ):
            section = self.config.setdefault(section_name, {})
            mapping = section.get("accounts")
            if not isinstance(mapping, dict):
                mapping = {}
            mapping = {key: bool(mapping.get(key, True)) for key in current_keys}
            section["accounts"] = mapping
        try:
            path = self.base_dir / "config.json"
            temp = path.with_suffix(".json.tmp")
            temp.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(path)
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return
        self.window.logger("[gui] 账号已更新并保存")
        self.window._rebuild_account_choices()
        self.window.schedule.reload_accounts()
        self.window._set_status("账号已更新并保存")
        self.accept()
