from __future__ import annotations

import copy
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from apscheduler.schedulers.base import STATE_PAUSED

import autodetect
from accounts import (
    AccountStore,
    SecretStore,
    SecretStoreError,
    get_accounts,
    normalize_account_item,
)
from exchange import format_accounts_history
from planner import compute_schedule

AUTOSTART_TASK = "orc-sjz"


class SettingsWindow:
    def __init__(self, config, logger, reader, schedule, base_dir):
        self.config = config
        self.logger = logger
        self.reader = reader
        self.schedule = schedule
        self.base_dir = Path(base_dir)
        self._last_log = ""

        self.root = tk.Tk()
        self.root.title("三角洲特勤处助手")
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        window_width = min(1000, max(820, screen_width - 120))
        window_height = min(1100, max(640, screen_height - 80))
        self.root.geometry(f"{window_width}x{window_height}")
        self.root.minsize(760, 600)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self._build()
        self._load_fields()
        self._rebuild_account_choices()
        self._refresh_schedule()
        self._refresh_exchange_status()
        self._refresh_log()

    # ---------- UI ----------
    def _build(self) -> None:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        footer = ttk.Frame(outer)
        footer.pack(fill="x", side="bottom", padx=10, pady=(0, 8))
        ttk.Button(footer, text="保存配置", command=self._save).pack(side="left")
        ttk.Button(footer, text="重新加载", command=self._reload).pack(
            side="left", padx=6
        )
        ttk.Button(footer, text="打开配置文件", command=self._open_config).pack(
            side="left"
        )
        ttk.Button(
            footer, text="取消当前运行(F12)", command=self._cancel_run
        ).pack(side="left", padx=(8, 0))
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(footer, textvariable=self.status_var).pack(side="right")

        canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        main = ttk.Frame(canvas, padding=10)
        canvas_window = canvas.create_window((0, 0), window=main, anchor="nw")

        def _sync_scrollregion(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _sync_width(event):
            canvas.itemconfig(canvas_window, width=event.width)
            _sync_scrollregion()

        def _on_wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")

        main.bind("<Configure>", _sync_scrollregion)
        canvas.bind("<Configure>", _sync_width)
        canvas.bind_all("<MouseWheel>", _on_wheel)

        header = ttk.Frame(main)
        header.pack(fill="x")
        ttk.Label(
            header, text="三角洲特勤处助手", font=("Microsoft YaHei UI", 14, "bold")
        ).pack(side="left")
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        self.admin_var = tk.StringVar(
            value=f"管理员权限：{'是' if is_admin else '否'}"
        )
        ttk.Label(header, textvariable=self.admin_var).pack(side="right")

        paths = ttk.LabelFrame(main, text="基础配置", padding=8)
        paths.pack(fill="x", pady=(8, 0))
        self.wegame_var = tk.StringVar()
        self.proc_var = tk.StringVar()
        self.title_var = tk.StringVar()
        self._path_row(paths, "WeGame 路径", self.wegame_var, self._auto_wegame, browse=True)
        self._path_row(paths, "游戏进程名", self.proc_var, self._auto_game)
        self._path_row(paths, "游戏窗口标题", self.title_var, self._auto_game)

        items = ttk.LabelFrame(
            main, text="四工位目标物品（留空 = 只领取不制作）", padding=8
        )
        items.pack(fill="x", pady=(8, 0))
        self.item_vars: dict[str, tk.StringVar] = {}
        for station in self.config["stations"]:
            row = ttk.Frame(items)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=station, width=10).pack(side="left")
            var = tk.StringVar()
            self.item_vars[station] = var
            ttk.Entry(row, textvariable=var).pack(
                side="left", fill="x", expand=True, padx=(4, 6)
            )
            ttk.Button(
                row,
                text="自动获取",
                command=lambda s=station: self._auto_item(s),
            ).pack(side="left")
        ttk.Button(
            items, text="一键自动获取全部（路径 + 游戏 + 物品）", command=self._auto_all
        ).pack(anchor="e", pady=(6, 0))

        rules = ttk.LabelFrame(main, text="规则", padding=8)
        rules.pack(fill="x", pady=(8, 0))
        row = ttk.Frame(rules)
        row.pack(fill="x")
        ttk.Label(row, text="启动缓冲(秒)").pack(side="left")
        self.buffer_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.buffer_var, width=8).pack(
            side="left", padx=(4, 16)
        )
        ttk.Label(row, text="提前量(秒,0=关闭)").pack(side="left")
        self.lead_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.lead_var, width=8).pack(
            side="left", padx=(4, 16)
        )
        ttk.Label(row, text="一键补齐上限(留空=不限)").pack(side="left")
        self.limit_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.limit_var, width=12).pack(
            side="left", padx=(4, 0)
        )
        wait_row = ttk.Frame(rules)
        wait_row.pack(fill="x", pady=(4, 0))
        ttk.Label(wait_row, text="等待/分组(秒,0=关闭)").pack(side="left")
        self.inline_wait_var = tk.StringVar(value="180")
        ttk.Entry(wait_row, textvariable=self.inline_wait_var, width=8).pack(
            side="left", padx=(4, 16)
        )
        ttk.Label(
            wait_row,
            text="剩余≤该值就在线等待，同时作为排程分组窗口",
        ).pack(side="left")

        weekly_row = ttk.Frame(rules)
        weekly_row.pack(fill="x", pady=(4, 0))
        self.weekly_enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            weekly_row,
            text="周日自动领取洲末军火库装备券",
            variable=self.weekly_enabled_var,
        ).pack(side="left")
        ttk.Label(
            weekly_row, text="（手动测试用下方「周日领券(测试)」）"
        ).pack(side="left", padx=(8, 0))

        ticket_row = ttk.Frame(rules)
        ticket_row.pack(fill="x", pady=(4, 0))
        self.ticket_enabled_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            ticket_row,
            text="空闲时自动跑制式套装（新兵券·火力方案1，直到 0/10）",
            variable=self.ticket_enabled_var,
        ).pack(side="left")
        ttk.Label(ticket_row, text="距下次制造超过(小时)").pack(
            side="left", padx=(12, 0)
        )
        self.ticket_hours_var = tk.StringVar(value="3.5")
        ttk.Entry(
            ticket_row, textvariable=self.ticket_hours_var, width=5
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            ticket_row, text="（手动测试用下方「制式套装(测试)」）"
        ).pack(side="left", padx=(8, 0))

        ticket_accounts_row = ttk.Frame(rules)
        ticket_accounts_row.pack(fill="x", pady=(2, 0))
        ttk.Label(ticket_accounts_row, text="跑图账号").pack(side="left")
        self.ticket_accounts_choices = ttk.Frame(ticket_accounts_row)
        self.ticket_accounts_choices.pack(side="left", fill="x", expand=True)
        self.ticket_account_vars: dict[str, tk.BooleanVar] = {}
        ttk.Label(
            ticket_accounts_row,
            text="（自动空闲跑图只跑勾选的账号；点「制式套装(测试)」只测勾选的账号，不受上方总开关影响）",
        ).pack(side="left", padx=(8, 0))

        sort_row = ttk.Frame(rules)
        sort_row.pack(fill="x", pady=(4, 0))
        self.sort_warehouse_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            sort_row,
            text="防具台制造后自动整理仓库（仓库→整理仓库→整理）",
            variable=self.sort_warehouse_var,
        ).pack(side="left")

        sort_accounts_row = ttk.Frame(rules)
        sort_accounts_row.pack(fill="x", pady=(2, 0))
        ttk.Label(sort_accounts_row, text="整理仓库账号").pack(side="left")
        self.sort_accounts_choices = ttk.Frame(sort_accounts_row)
        self.sort_accounts_choices.pack(side="left", fill="x", expand=True)
        self.sort_account_vars: dict[str, tk.BooleanVar] = {}

        arrange_flow_row = ttk.Frame(rules)
        arrange_flow_row.pack(fill="x", pady=(4, 0))
        self.arrange_flow_auto_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            arrange_flow_row,
            text="防具台制作达标后自动整备全流程",
            variable=self.arrange_flow_auto_var,
            command=self._on_arrange_flow_auto_toggled,
        ).pack(side="left")
        ttk.Label(arrange_flow_row, text="防具台成功制作次数").pack(
            side="left", padx=(12, 0)
        )
        self.arrange_flow_target_var = tk.StringVar(value="4")
        ttk.Entry(
            arrange_flow_row, textvariable=self.arrange_flow_target_var, width=4
        ).pack(side="left", padx=(4, 0))
        ttk.Label(arrange_flow_row, text="距下次制造超过(小时)").pack(
            side="left", padx=(12, 0)
        )
        self.arrange_flow_hours_var = tk.StringVar(value="1")
        ttk.Entry(
            arrange_flow_row, textvariable=self.arrange_flow_hours_var, width=4
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            arrange_flow_row,
            text="（只自动跑下方勾选的整备账号；全空闲不处理）",
        ).pack(side="left", padx=(8, 0))

        arrange_pak_row = ttk.Frame(rules)
        arrange_pak_row.pack(fill="x", pady=(2, 0))
        ttk.Label(arrange_pak_row, text="整备 pak 目录").pack(side="left")
        self.arrange_pak_dir_var = tk.StringVar(value="")
        self.arrange_pak_entry = ttk.Entry(
            arrange_pak_row, textvariable=self.arrange_pak_dir_var
        )
        self.arrange_pak_entry.pack(
            side="left", fill="x", expand=True, padx=(4, 4)
        )
        ttk.Button(
            arrange_pak_row, text="浏览", command=self._browse_pak_dir
        ).pack(side="left")
        ttk.Label(
            arrange_pak_row,
            text="（如 …\\DeltaForce\\PackContent\\Paks，换电脑路径不同；未填会弹窗提示）",
        ).pack(side="left", padx=(6, 0))

        arrange_accounts_row = ttk.Frame(rules)
        arrange_accounts_row.pack(fill="x", pady=(2, 0))
        ttk.Label(arrange_accounts_row, text="整备账号").pack(side="left")
        self.arrange_accounts_choices = ttk.Frame(arrange_accounts_row)
        self.arrange_accounts_choices.pack(side="left", fill="x", expand=True)
        self.arrange_account_vars: dict[str, tk.BooleanVar] = {}
        ttk.Label(
            arrange_accounts_row,
            text="（测试按钮只执行勾选的账号，不受上方自动总开关影响）",
        ).pack(side="left", padx=(8, 0))

        ticket_gate_row = ttk.Frame(rules)
        ticket_gate_row.pack(fill="x", pady=(2, 0))
        ttk.Label(ticket_gate_row, text="新兵券恢复周期(小时/张)").pack(side="left")
        self.ticket_recover_var = tk.StringVar(value="4")
        ttk.Entry(
            ticket_gate_row, textvariable=self.ticket_recover_var, width=4
        ).pack(side="left", padx=(4, 16))
        ttk.Label(ticket_gate_row, text="自动跑图最低新兵券(张)").pack(side="left")
        self.ticket_min_vouchers_var = tk.StringVar(value="5")
        ttk.Entry(
            ticket_gate_row, textvariable=self.ticket_min_vouchers_var, width=4
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            ticket_gate_row,
            text="（低于该值只记录预计恢复时间不自动跑；手动测试不受限）",
        ).pack(side="left", padx=(8, 0))

        self.exit_after_var = tk.BooleanVar(value=True)
        self.close_wegame_var = tk.BooleanVar(value=False)
        self.close_wegame_delay_var = tk.StringVar(value="5")
        self.prevent_sleep_var = tk.BooleanVar(value=True)
        self.catch_up_var = tk.StringVar(value="24")
        behavior = ttk.Frame(rules)
        behavior.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(
            behavior, text="读取完成后自动退出游戏", variable=self.exit_after_var
        ).pack(side="left")
        ttk.Checkbutton(
            behavior, text="运行期间阻止睡眠", variable=self.prevent_sleep_var
        ).pack(side="left", padx=(16, 0))
        ttk.Label(behavior, text="补跑窗口(小时)").pack(side="left", padx=(16, 0))
        ttk.Entry(behavior, textvariable=self.catch_up_var, width=6).pack(
            side="left", padx=(4, 0)
        )

        close_wegame_row = ttk.Frame(rules)
        close_wegame_row.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(
            close_wegame_row,
            text="结束后关闭 WeGame 窗口",
            variable=self.close_wegame_var,
        ).pack(side="left")
        ttk.Label(close_wegame_row, text="延迟关闭(秒)").pack(
            side="left", padx=(12, 0)
        )
        ttk.Entry(
            close_wegame_row,
            textvariable=self.close_wegame_delay_var,
            width=5,
        ).pack(side="left", padx=(4, 0))

        full_run_row = ttk.Frame(rules)
        full_run_row.pack(fill="x", pady=(6, 0))
        ttk.Label(
            full_run_row,
            text="两账号排程间隔超过该值时合并制造+兑换(分钟，0=关闭)",
        ).pack(side="left")
        self.full_run_gap_var = tk.StringVar(value="10")
        ttk.Entry(
            full_run_row, textvariable=self.full_run_gap_var, width=6
        ).pack(side="left", padx=(4, 0))

        exchange_row = ttk.Frame(rules)
        exchange_row.pack(fill="x", pady=(6, 0))
        self.exchange_enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            exchange_row,
            text="先交易行兑换子弹",
            variable=self.exchange_enabled_var,
        ).pack(side="left")
        ttk.Label(exchange_row, text="最低折扣(%)").pack(
            side="left", padx=(16, 0)
        )
        self.exchange_discount_var = tk.StringVar(value="20")
        ttk.Entry(
            exchange_row, textvariable=self.exchange_discount_var, width=6
        ).pack(side="left", padx=(4, 0))

        exchange_items = ttk.Frame(rules)
        exchange_items.pack(fill="x", pady=(4, 0))
        ttk.Label(exchange_items, text="兑换子弹(用 | 分隔)").pack(
            side="left"
        )
        self.exchange_items_var = tk.StringVar()
        ttk.Entry(
            exchange_items, textvariable=self.exchange_items_var
        ).pack(side="left", fill="x", expand=True, padx=(4, 0))

        exchange_accounts_row = ttk.Frame(rules)
        exchange_accounts_row.pack(fill="x", pady=(4, 0))
        ttk.Label(exchange_accounts_row, text="子弹兑换账号").pack(side="left")
        self.exchange_accounts_choices = ttk.Frame(exchange_accounts_row)
        self.exchange_accounts_choices.pack(
            side="left", fill="x", expand=True
        )
        self.exchange_account_vars: dict[str, tk.BooleanVar] = {}

        accounts_row = ttk.Frame(rules)
        accounts_row.pack(fill="x", pady=(4, 0))
        ttk.Label(accounts_row, text="执行账号（至少选一个）").pack(side="left")
        self.accounts_choices = ttk.Frame(accounts_row)
        self.accounts_choices.pack(side="left", fill="x", expand=True)
        ttk.Button(
            accounts_row,
            text="账号管理…",
            command=self._open_account_manager,
        ).pack(side="right")
        self.account_vars: dict[str, tk.BooleanVar] = {}

        qm = ttk.LabelFrame(
            main, text="军需处兑换（独立阶段：子弹兑换之后）", padding=8
        )
        qm.pack(fill="x", pady=(8, 0))
        qm_top = ttk.Frame(qm)
        qm_top.pack(fill="x")
        self.quartermaster_enabled_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            qm_top,
            text="制造完成后兑换军需处",
            variable=self.quartermaster_enabled_var,
        ).pack(side="left")
        ttk.Label(qm_top, text="兑换账号").pack(side="left", padx=(16, 0))
        self.qm_accounts_choices = ttk.Frame(qm_top)
        self.qm_accounts_choices.pack(side="left", fill="x", expand=True)
        self.quartermaster_account_vars: dict[str, tk.BooleanVar] = {}
        ttk.Label(
            qm,
            text="物品（部门|分类|物品|max，多条用 ; 分隔；max=买满限购）",
        ).pack(anchor="w", pady=(6, 2))
        self.quartermaster_items_var = tk.StringVar()
        ttk.Entry(
            qm, textvariable=self.quartermaster_items_var
        ).pack(fill="x")
        qm_bottom = ttk.Frame(qm)
        qm_bottom.pack(fill="x", pady=(4, 0))
        ttk.Label(qm_bottom, text="材料总价上限(留空=不限)").pack(side="left")
        self.quartermaster_max_total_var = tk.StringVar()
        ttk.Entry(
            qm_bottom, textvariable=self.quartermaster_max_total_var, width=12
        ).pack(side="left", padx=(4, 0))
        ttk.Label(qm_bottom, text="补货后重试(分钟)").pack(
            side="left", padx=(16, 0)
        )
        self.quartermaster_restock_buffer_var = tk.StringVar(value="5")
        ttk.Entry(
            qm_bottom,
            textvariable=self.quartermaster_restock_buffer_var,
            width=6,
        ).pack(side="left", padx=(4, 0))

        system = ttk.LabelFrame(main, text="系统", padding=8)
        system.pack(fill="x", pady=(8, 0))
        autostart_row = ttk.Frame(system)
        autostart_row.pack(fill="x")
        self.autostart_var = tk.BooleanVar(value=False)
        self.autostart_check = ttk.Checkbutton(
            autostart_row,
            text="登录时自动启动（计划任务，最高权限）",
            variable=self.autostart_var,
            command=self._toggle_autostart,
        )
        self.autostart_check.pack(side="left")
        self.autostart_status_var = tk.StringVar(value="")
        ttk.Label(
            autostart_row, textvariable=self.autostart_status_var
        ).pack(side="left", padx=(12, 0))

        shutdown_row = ttk.Frame(system)
        shutdown_row.pack(fill="x", pady=(6, 0))
        ttk.Label(shutdown_row, text="定时关机").pack(side="left")
        self.shutdown_hour_var = tk.StringVar()
        ttk.Spinbox(
            shutdown_row,
            from_=0,
            to=23,
            width=3,
            format="%02.0f",
            textvariable=self.shutdown_hour_var,
        ).pack(side="left", padx=(4, 0))
        ttk.Label(shutdown_row, text="时").pack(side="left")
        self.shutdown_minute_var = tk.StringVar()
        ttk.Spinbox(
            shutdown_row,
            from_=0,
            to=59,
            width=3,
            format="%02.0f",
            textvariable=self.shutdown_minute_var,
        ).pack(side="left", padx=(4, 0))
        ttk.Label(shutdown_row, text="分").pack(side="left")
        ttk.Button(
            shutdown_row, text="设置", command=self._set_shutdown
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            shutdown_row, text="取消定时关机", command=self._cancel_shutdown
        ).pack(side="left", padx=(6, 0))
        self.shutdown_status_var = tk.StringVar(value="未设置")
        ttk.Label(
            shutdown_row, textvariable=self.shutdown_status_var
        ).pack(side="left", padx=(12, 0))

        sched = ttk.LabelFrame(main, text="下次自动启动", padding=8)
        sched.pack(fill="x", pady=(8, 0))
        self.schedule_label = ttk.Label(sched, text="暂无", justify="left")
        self.schedule_label.pack(anchor="w")
        buttons = ttk.Frame(sched)
        buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(buttons, text="立即读取倒计时", command=self._read_now).pack(
            side="left"
        )
        ttk.Button(buttons, text="立即执行", command=self._run_selected).pack(
            side="left", padx=6
        )
        ttk.Label(buttons, text="QQ/微信独立排程").pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(
            buttons, text="暂停/恢复自动启动", command=self._toggle_pause
        ).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="环境检查", command=self._env_check).pack(
            side="left", padx=(6, 0)
        )
        manual = ttk.Frame(sched)
        manual.pack(fill="x", pady=(4, 0))
        ttk.Label(manual, text="单独执行").pack(side="left")
        ttk.Button(
            manual,
            text="仅执行兑换（子弹+军需处）",
            command=self._run_exchange_only,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            manual,
            text="只执行制造领取",
            command=self._run_craft_only,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            manual,
            text="周日领券(测试)",
            command=self._run_weekly_test,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            manual,
            text="制式套装(测试)",
            command=self._run_ticket_test,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            manual,
            text="整备(测试)",
            command=self._run_arrange_test,
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            manual,
            text="整备全流程(测试)",
            command=self._run_arrange_flow_test,
        ).pack(side="left", padx=(6, 0))

        today_frame = ttk.LabelFrame(main, text="今日兑换（交易行）", padding=8)
        today_frame.pack(fill="x", pady=(8, 0))
        today_row = ttk.Frame(today_frame)
        today_row.pack(fill="x")
        self.exchange_status_label = ttk.Label(
            today_row, text="暂无记录", justify="left"
        )
        self.exchange_status_label.pack(side="left", anchor="w")
        ttk.Button(
            today_row,
            text="清除今日记录",
            command=self._clear_exchange_today,
        ).pack(side="right")

        logs = ttk.LabelFrame(main, text="运行日志", padding=8)
        logs.pack(fill="both", expand=True, pady=(8, 0))
        log_body = ttk.Frame(logs)
        log_body.pack(fill="both", expand=True)
        log_scroll = ttk.Scrollbar(log_body, orient="vertical")
        log_scroll.pack(side="right", fill="y")
        self.log_text = tk.Text(
            log_body,
            height=10,
            state="disabled",
            wrap="none",
            yscrollcommand=log_scroll.set,
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.configure(command=self.log_text.yview)

        def _log_wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
            return "break"

        self.log_text.bind("<MouseWheel>", _log_wheel)



    def _path_row(self, parent, label, var, auto_command, browse=False) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=label, width=12).pack(side="left")
        ttk.Entry(row, textvariable=var).pack(
            side="left", fill="x", expand=True, padx=(4, 6)
        )
        ttk.Button(row, text="自动获取", command=auto_command).pack(side="left")
        if browse:
            ttk.Button(row, text="浏览", command=self._browse_wegame).pack(
                side="left", padx=(6, 0)
            )

    # ---------- data ----------
    def _load_fields(self) -> None:
        self.wegame_var.set(self.config.get("wegeame_exe", ""))
        self.proc_var.set(self.config.get("game_process_hint", ""))
        self.title_var.set(self.config.get("game_title_hint", ""))
        rule = self.config.get("rule", {})
        self.buffer_var.set(str(rule.get("buffer_seconds", 60)))
        self.lead_var.set(str(rule.get("lead_seconds", 60)))
        self.inline_wait_var.set(
            str(rule.get("inline_wait_seconds", 180))
        )
        limit = self.config.get("craft", {}).get("max_purchase_total")
        self.limit_var.set("" if limit is None else str(limit))
        self.exit_after_var.set(
            bool(self.config.get("exit_game_after_read", True))
        )
        self.close_wegame_var.set(
            bool(self.config.get("close_wegame_after_run", False))
        )
        self.close_wegame_delay_var.set(
            str(self.config.get("close_wegame_delay_seconds", 5))
        )
        self.full_run_gap_var.set(
            str(rule.get("full_run_gap_minutes", 10))
        )
        self.prevent_sleep_var.set(bool(self.config.get("prevent_sleep", True)))
        self.catch_up_var.set(str(self.config.get("catch_up_hours", 24)))
        self.weekly_enabled_var.set(
            bool(
                self.config.get("weekly_claim", {}).get(
                    "enabled", True
                )
            )
        )
        ticket = self.config.get("ticket_run", {}) or {}
        self.ticket_enabled_var.set(bool(ticket.get("enabled", False)))
        self.ticket_hours_var.set(str(ticket.get("min_free_hours", 3.5)))
        self.ticket_recover_var.set(str(ticket.get("recover_hours", 4)))
        self.ticket_min_vouchers_var.set(
            str(ticket.get("min_vouchers_to_run", 5))
        )
        ticket_accounts = ticket.get("accounts") or {}
        for key, var in self.ticket_account_vars.items():
            var.set(bool(ticket_accounts.get(key, True)))
        warehouse_sort = self.config.get("warehouse_sort", {}) or {}
        self.sort_warehouse_var.set(bool(warehouse_sort.get("enabled", False)))
        sort_accounts = warehouse_sort.get("accounts") or {}
        for key, var in self.sort_account_vars.items():
            var.set(bool(sort_accounts.get(key, True)))
        arrange_accounts = (self.config.get("arrange", {}) or {}).get("accounts") or {}
        for key, var in self.arrange_account_vars.items():
            var.set(bool(arrange_accounts.get(key, True)))
        arrange_flow = self.config.get("arrange_flow", {}) or {}
        self.arrange_flow_auto_var.set(
            bool(arrange_flow.get("auto_enabled", False))
        )
        self.arrange_flow_target_var.set(
            str(arrange_flow.get("craft_success_target", 4))
        )
        self.arrange_flow_hours_var.set(
            str(arrange_flow.get("min_free_hours", 1))
        )
        self.arrange_pak_dir_var.set(str(arrange_flow.get("pak_dir") or ""))
        exchange = self.config.get("exchange", {})
        self.exchange_enabled_var.set(bool(exchange.get("enabled", True)))
        self.exchange_discount_var.set(
            str(exchange.get("min_discount_percent", 20))
        )
        self.exchange_items_var.set(" | ".join(exchange.get("items", [])))
        exchange_accounts = exchange.get("accounts") or {}
        for key, var in self.exchange_account_vars.items():
            var.set(bool(exchange_accounts.get(key, True)))
        quartermaster = self.config.get("quartermaster", {})
        self.quartermaster_enabled_var.set(
            bool(quartermaster.get("enabled", False))
        )
        quartermaster_accounts = quartermaster.get("accounts") or {}
        for key, var in self.quartermaster_account_vars.items():
            var.set(bool(quartermaster_accounts.get(key, True)))
        qm_items = quartermaster.get("items") or [
            {
                "department": "医疗部门",
                "category": "药品",
                "name": "户外医疗箱",
                "quantity": None,
            },
            {
                "department": "医疗部门",
                "category": "药品",
                "name": "DVE止痛片",
                "quantity": None,
            },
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
        self.quartermaster_items_var.set(";".join(qm_parts))
        qm_limit = quartermaster.get("max_material_total")
        self.quartermaster_max_total_var.set(
            "" if qm_limit is None else str(qm_limit)
        )
        self.quartermaster_restock_buffer_var.set(
            str(quartermaster.get("restock_buffer_minutes", 5))
        )
        for account_item in self.config.get("accounts", {}).get("items", []):
            account_key = str(account_item.get("key") or "")
            if account_key in self.account_vars:
                self.account_vars[account_key].set(
                    bool(account_item.get("enabled", True))
                )
        for item in self.config.get("craft", {}).get("items", []):
            station = item.get("station")
            if station in self.item_vars:
                self.item_vars[station].set(item.get("name", ""))
        self._refresh_autostart_state()
        self._refresh_shutdown_status()
        shutdown_at = self.schedule.shutdown_status().get("at")
        if shutdown_at:
            at = datetime.fromisoformat(shutdown_at)
            self.shutdown_hour_var.set(f"{at:%H}")
            self.shutdown_minute_var.set(f"{at:%M}")

    # ---------- shutdown ----------
    def _set_shutdown(self) -> None:
        try:
            hour = int(self.shutdown_hour_var.get().strip())
            minute = int(self.shutdown_minute_var.get().strip())
        except ValueError:
            messagebox.showerror(
                "定时关机", "请选择小时和分钟", parent=self.root
            )
            return
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            messagebox.showerror(
                "定时关机", "小时 0–23，分钟 0–59", parent=self.root
            )
            return
        now = datetime.now()
        target = now.replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        day = "今天"
        if target <= now:
            target += timedelta(days=1)
            day = "明天"
        if not messagebox.askyesno(
            "定时关机",
            f"确定在{day} {target:%H:%M} 关闭电脑吗？\n"
            "到点有流程在运行时会等流程结束后再关机；"
            "程序退出会取消。",
            parent=self.root,
        ):
            return
        self.schedule.set_shutdown_at(target)
        self._refresh_shutdown_status()
        self._set_status(f"已设置定时关机：{day} {target:%H:%M}")

    def _cancel_shutdown(self) -> None:
        status = self.schedule.shutdown_status()
        if not (
            status.get("at")
            or status.get("pending")
            or status.get("os_active")
        ):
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
            self.shutdown_status_var.set(
                "已触发：60 秒后关机（可点「取消定时关机」）"
            )
            return
        if status.get("pending"):
            self.shutdown_status_var.set("已到点：等待流程结束后关机")
            return
        at_text = status.get("at")
        if not at_text:
            self.shutdown_status_var.set("未设置")
            return
        at = datetime.fromisoformat(at_text)
        remain = max(0, int((at - datetime.now()).total_seconds()))
        hours, rem = divmod(remain, 3600)
        minutes, _seconds = divmod(rem, 60)
        day = "今天" if at.date() == datetime.now().date() else "明天"
        self.shutdown_status_var.set(
            f"已设置：{day} {at:%H:%M}（剩余 {hours} 小时 {minutes} 分）"
        )

    # ---------- autostart ----------
    def _autostart_exe(self):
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
            return (
                self._run_schtasks(
                    ["/Query", "/TN", AUTOSTART_TASK]
                ).returncode
                == 0
            )
        except Exception:
            return False

    def _autostart_command(self) -> str:
        try:
            result = self._run_schtasks(
                ["/Query", "/TN", AUTOSTART_TASK, "/XML"]
            )
            if result.returncode != 0:
                return ""
            match = re.search(
                r"<Command>(.*?)</Command>", result.stdout or "", re.S
            )
            return match.group(1).strip() if match else ""
        except Exception:
            return ""

    def _refresh_autostart_state(self) -> None:
        exe = self._autostart_exe()
        installed = self._autostart_installed()
        self.autostart_var.set(installed)
        self.autostart_check.configure(
            state="normal" if exe is not None else "disabled"
        )
        if exe is None:
            self.autostart_status_var.set("需使用打包后的 exe 安装")
        elif installed:
            command = self._autostart_command()
            if command and os.path.normcase(command) != os.path.normcase(
                str(exe)
            ):
                self.autostart_status_var.set(
                    "已安装（指向其它路径，取消后重新勾选可更新）"
                )
            else:
                self.autostart_status_var.set("已安装：登录后 30 秒启动")
        else:
            self.autostart_status_var.set("未安装")

    def _toggle_autostart(self) -> None:
        exe = self._autostart_exe()
        if exe is None:
            self.autostart_var.set(False)
            self.autostart_status_var.set("需使用打包后的 exe 安装")
            messagebox.showinfo(
                "登录自启动",
                "请使用打包后的 orc-sjz.exe 安装自启动。",
                parent=self.root,
            )
            return
        if self.autostart_var.get():
            result = self._run_schtasks(
                [
                    "/Create",
                    "/TN",
                    AUTOSTART_TASK,
                    "/TR",
                    f'"{exe}"',
                    "/SC",
                    "ONLOGON",
                    "/RL",
                    "HIGHEST",
                    "/DELAY",
                    "0000:30",
                    "/F",
                ]
            )
            if result.returncode == 0:
                self.autostart_status_var.set("已安装：登录后 30 秒启动")
                self.logger("[gui] 已安装登录自启动（计划任务 orc-sjz）")
                self._set_status("已安装登录自启动")
                return
            self.autostart_var.set(False)
            self.autostart_status_var.set("安装失败")
            detail = (result.stderr or result.stdout or "").strip()
            self.logger(f"[gui] 安装登录自启动失败: {detail}")
            messagebox.showerror(
                "自启动安装失败",
                detail or "schtasks 执行失败（需要管理员权限）",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "移除自启动",
            "确定要移除登录自启动（计划任务 orc-sjz）吗？",
            parent=self.root,
        ):
            self.autostart_var.set(True)
            return
        result = self._run_schtasks(
            ["/Delete", "/TN", AUTOSTART_TASK, "/F"]
        )
        if result.returncode == 0 or not self._autostart_installed():
            self.autostart_status_var.set("未安装")
            self.logger("[gui] 已移除登录自启动（计划任务 orc-sjz）")
            self._set_status("已移除登录自启动")
            return
        self.autostart_var.set(True)
        self.autostart_status_var.set("移除失败")
        detail = (result.stderr or result.stdout or "").strip()
        self.logger(f"[gui] 移除登录自启动失败: {detail}")
        messagebox.showerror(
            "自启动移除失败",
            detail or "schtasks 执行失败（需要管理员权限）",
            parent=self.root,
        )

    # ---------- account choices ----------
    def _account_choice_items(self) -> list[dict]:
        return [
            item
            for item in self.config.get("accounts", {}).get("items", [])
            if isinstance(item, dict) and str(item.get("key") or "").strip()
        ]

    @staticmethod
    def _clear_frame(frame) -> None:
        for child in frame.winfo_children():
            child.destroy()

    def _rebuild_account_choices(self) -> None:
        items = self._account_choice_items()
        self._clear_frame(self.accounts_choices)
        self._clear_frame(self.exchange_accounts_choices)
        self._clear_frame(self.qm_accounts_choices)
        self._clear_frame(self.sort_accounts_choices)
        self._clear_frame(self.arrange_accounts_choices)
        self._clear_frame(self.ticket_accounts_choices)
        self.account_vars.clear()
        self.exchange_account_vars.clear()
        self.quartermaster_account_vars.clear()
        self.sort_account_vars.clear()
        self.arrange_account_vars.clear()
        self.ticket_account_vars.clear()
        exchange_cfg = (self.config.get("exchange") or {}).get("accounts") or {}
        qm_cfg = (self.config.get("quartermaster") or {}).get("accounts") or {}
        sort_cfg = (self.config.get("warehouse_sort") or {}).get("accounts") or {}
        arrange_cfg = (self.config.get("arrange") or {}).get("accounts") or {}
        ticket_cfg = (self.config.get("ticket_run") or {}).get("accounts") or {}
        for item in items:
            key = str(item.get("key") or "")
            label = str(item.get("label") or key)
            account_var = tk.BooleanVar(
                value=bool(item.get("enabled", True))
            )
            self.account_vars[key] = account_var
            ttk.Checkbutton(
                self.accounts_choices,
                text=label,
                variable=account_var,
            ).pack(side="left", padx=(8, 0))
            exchange_var = tk.BooleanVar(
                value=bool(exchange_cfg.get(key, True))
            )
            self.exchange_account_vars[key] = exchange_var
            ttk.Checkbutton(
                self.exchange_accounts_choices,
                text=label,
                variable=exchange_var,
            ).pack(side="left", padx=(8, 0))
            qm_var = tk.BooleanVar(value=bool(qm_cfg.get(key, True)))
            self.quartermaster_account_vars[key] = qm_var
            ttk.Checkbutton(
                self.qm_accounts_choices,
                text=label,
                variable=qm_var,
            ).pack(side="left", padx=(8, 0))
            sort_var = tk.BooleanVar(value=bool(sort_cfg.get(key, True)))
            self.sort_account_vars[key] = sort_var
            ttk.Checkbutton(
                self.sort_accounts_choices,
                text=label,
                variable=sort_var,
            ).pack(side="left", padx=(8, 0))
            arrange_var = tk.BooleanVar(
                value=bool(arrange_cfg.get(key, True))
            )
            self.arrange_account_vars[key] = arrange_var
            ttk.Checkbutton(
                self.arrange_accounts_choices,
                text=label,
                variable=arrange_var,
            ).pack(side="left", padx=(8, 0))
            ticket_var = tk.BooleanVar(
                value=bool(ticket_cfg.get(key, True))
            )
            self.ticket_account_vars[key] = ticket_var
            ttk.Checkbutton(
                self.ticket_accounts_choices,
                text=label,
                variable=ticket_var,
                command=lambda k=key: self._on_ticket_account_toggled(k),
            ).pack(side="left", padx=(8, 0))
        if not items:
            for frame in (
                self.accounts_choices,
                self.exchange_accounts_choices,
                self.qm_accounts_choices,
                self.sort_accounts_choices,
                self.arrange_accounts_choices,
                self.ticket_accounts_choices,
            ):
                ttk.Label(frame, text="（暂无账号）").pack(side="left", padx=(8, 0))

    def _sync_account_sections(self) -> None:
        self._sync_enabled_accounts()
        exchange = self.config.setdefault("exchange", {})
        exchange["accounts"] = {
            key: bool(var.get())
            for key, var in self.exchange_account_vars.items()
        }
        quartermaster = self.config.setdefault("quartermaster", {})
        quartermaster["accounts"] = {
            key: bool(var.get())
            for key, var in self.quartermaster_account_vars.items()
        }
        warehouse_sort = self.config.setdefault("warehouse_sort", {})
        warehouse_sort["accounts"] = {
            key: bool(var.get())
            for key, var in self.sort_account_vars.items()
        }
        arrange = self.config.setdefault("arrange", {})
        arrange["accounts"] = {
            key: bool(var.get())
            for key, var in self.arrange_account_vars.items()
        }
        ticket = self.config.setdefault("ticket_run", {})
        ticket["accounts"] = {
            key: bool(var.get())
            for key, var in self.ticket_account_vars.items()
        }

    def _open_account_manager(self) -> None:
        if self.schedule.is_busy():
            messagebox.showwarning(
                "账号管理",
                "当前有流程正在运行，请结束后再修改账号",
                parent=self.root,
            )
            return
        self._sync_account_sections()
        AccountManager(self)

    def _save(self) -> None:
        chosen_accounts = [
            key for key, var in self.account_vars.items() if var.get()
        ]
        if self.account_vars and not chosen_accounts:
            messagebox.showerror(
                "账号未选择", "至少勾选一个账号（QQ 或 微信）"
            )
            return
        try:
            buffer_seconds = int(self.buffer_var.get())
            lead_seconds = float(self.lead_var.get().strip() or "0")
            inline_wait = float(
                self.inline_wait_var.get().strip() or "0"
            )
            limit_text = self.limit_var.get().strip()
            limit = int(limit_text) if limit_text else None
            catch_up_hours = float(self.catch_up_var.get().strip() or "0")
            exchange_discount = float(
                self.exchange_discount_var.get().strip() or "0"
            )
            close_wegame_delay = float(
                self.close_wegame_delay_var.get().strip() or "0"
            )
            full_run_gap = float(
                self.full_run_gap_var.get().strip() or "0"
            )
            ticket_hours = float(
                self.ticket_hours_var.get().strip() or "3.5"
            )
            ticket_recover = float(
                self.ticket_recover_var.get().strip() or "4"
            )
            ticket_min_vouchers = int(
                self.ticket_min_vouchers_var.get().strip() or "5"
            )
            arrange_flow_target = int(
                self.arrange_flow_target_var.get().strip() or "4"
            )
            arrange_flow_hours = float(
                self.arrange_flow_hours_var.get().strip() or "1"
            )
            qm_limit_text = self.quartermaster_max_total_var.get().strip()
            qm_limit = int(qm_limit_text) if qm_limit_text else None
            qm_restock_buffer = int(
                self.quartermaster_restock_buffer_var.get().strip() or "0"
            )
            if qm_restock_buffer < 0:
                raise ValueError
            qm_items = []
            for part in self.quartermaster_items_var.get().split(";"):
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
                    {
                        "department": department,
                        "category": category,
                        "name": name,
                        "quantity": quantity,
                    }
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
        except ValueError:
            messagebox.showerror(
                "配置错误",
                "缓冲 / 提前量 / 游戏内等待 / 上限 / 补跑窗口 / 折扣 / "
                "关闭延迟 / 合并间隔 / 跑图空闲阈值必须是数字；提前量 0–300 秒、"
                "游戏内等待 0–600 秒、跑图空闲阈值 0–24 小时，其它不能为负；"
                "新兵券恢复周期 0.1–48 小时、最低券数 1–10 张；"
                "自动整备次数 1–20 次、空闲阈值 0–24 小时；"
                "军需处物品格式为 部门|分类|物品|数量（多条用 ; 分隔，数量可写 max）",
            )
            return

        self.config["wegeame_exe"] = self.wegame_var.get().strip()
        self.config["game_process_hint"] = self.proc_var.get().strip()
        self.config["game_title_hint"] = self.title_var.get().strip()
        self.config.setdefault("rule", {})
        self.config["rule"]["buffer_seconds"] = buffer_seconds
        self.config["rule"]["lead_seconds"] = lead_seconds
        self.config["rule"]["inline_wait_seconds"] = inline_wait
        self.config["rule"]["full_run_gap_minutes"] = full_run_gap
        self.config.setdefault("craft", {})
        self.config["craft"]["max_purchase_total"] = limit
        self.config["exit_game_after_read"] = bool(self.exit_after_var.get())
        self.config["close_wegame_after_run"] = bool(
            self.close_wegame_var.get()
        )
        self.config["close_wegame_delay_seconds"] = close_wegame_delay
        self.config["prevent_sleep"] = bool(self.prevent_sleep_var.get())
        self.config["catch_up_hours"] = catch_up_hours
        self.config.setdefault("weekly_claim", {})
        self.config["weekly_claim"]["enabled"] = bool(
            self.weekly_enabled_var.get()
        )
        self.config["weekly_claim"].setdefault("weekday", 6)
        self.config.setdefault("ticket_run", {})
        self.config["ticket_run"]["enabled"] = bool(
            self.ticket_enabled_var.get()
        )
        self.config["ticket_run"]["min_free_hours"] = ticket_hours
        self.config["ticket_run"]["recover_hours"] = ticket_recover
        self.config["ticket_run"]["min_vouchers_to_run"] = ticket_min_vouchers
        self.config["ticket_run"]["accounts"] = {
            key: bool(var.get())
            for key, var in self.ticket_account_vars.items()
        }
        self.config.setdefault("warehouse_sort", {})
        self.config["warehouse_sort"]["enabled"] = bool(
            self.sort_warehouse_var.get()
        )
        self.config["warehouse_sort"]["accounts"] = {
            key: bool(var.get())
            for key, var in self.sort_account_vars.items()
        }
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(var.get())
            for key, var in self.arrange_account_vars.items()
        }
        self.config.setdefault("arrange_flow", {})
        self.config["arrange_flow"]["auto_enabled"] = bool(
            self.arrange_flow_auto_var.get()
        )
        self.config["arrange_flow"]["craft_success_target"] = arrange_flow_target
        self.config["arrange_flow"]["min_free_hours"] = arrange_flow_hours
        self.config["arrange_flow"]["pak_dir"] = (
            self.arrange_pak_dir_var.get().strip()
        )
        for account_item in self.config.get("accounts", {}).get("items", []):
            account_key = str(account_item.get("key") or "")
            if account_key in self.account_vars:
                account_item["enabled"] = bool(
                    self.account_vars[account_key].get()
                )
        self.config.setdefault("exchange", {})
        self.config["exchange"]["enabled"] = bool(
            self.exchange_enabled_var.get()
        )
        self.config["exchange"]["min_discount_percent"] = exchange_discount
        self.config["exchange"]["items"] = [
            part.strip()
            for part in self.exchange_items_var.get().split("|")
            if part.strip()
        ]
        self.config["exchange"]["accounts"] = {
            key: bool(var.get())
            for key, var in self.exchange_account_vars.items()
        }
        self.config.setdefault("quartermaster", {})
        self.config["quartermaster"]["enabled"] = bool(
            self.quartermaster_enabled_var.get()
        )
        self.config["quartermaster"]["accounts"] = {
            key: bool(var.get())
            for key, var in self.quartermaster_account_vars.items()
        }
        self.config["quartermaster"]["items"] = qm_items
        self.config["quartermaster"]["max_material_total"] = qm_limit
        self.config["quartermaster"]["restock_buffer_minutes"] = (
            qm_restock_buffer
        )
        import winutil

        winutil.set_system_awake(bool(self.prevent_sleep_var.get()))
        for item in self.config["craft"].get("items", []):
            station = item.get("station")
            if station in self.item_vars:
                item["name"] = self.item_vars[station].get().strip()

        path = self.base_dir / "config.json"
        try:
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
            self.logger("[gui] 配置已保存")
            self._set_status("配置已保存")
            self.schedule.reload_accounts()
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc))

    def _reload(self) -> None:
        try:
            data = json.loads(
                (self.base_dir / "config.json").read_text(encoding="utf-8")
            )
        except Exception as exc:
            messagebox.showerror("读取失败", str(exc))
            return
        self.config.clear()
        self.config.update(data)
        self._load_fields()
        self._rebuild_account_choices()
        self.schedule.reload_accounts()
        self._refresh_exchange_status()
        self._set_status("配置已重新加载")

    def _open_config(self) -> None:
        import os

        try:
            os.startfile(self.base_dir / "config.json")
        except OSError as exc:
            messagebox.showerror("打开失败", str(exc))

    def _browse_wegame(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 WeGame.exe",
            filetypes=[("WeGame", "wegame.exe"), ("可执行文件", "*.exe")],
        )
        if path:
            self.wegame_var.set(path)

    # ---------- auto detect ----------
    def _auto_wegame(self) -> None:
        def work():
            path = autodetect.detect_wegame_exe()
            self.root.after(0, lambda: self._finish_auto("WeGame 路径", path, self.wegame_var))

        threading.Thread(target=work, daemon=True).start()

    def _auto_game(self) -> None:
        def work():
            info = autodetect.detect_game_info()
            if info is None:
                self.root.after(0, lambda: self._set_status("未找到运行中的三角洲窗口"))
                return
            def apply():
                self.proc_var.set(info["exe"])
                self.title_var.set(info["title"])
                self._set_status("已获取游戏进程信息，请保存")
            self.root.after(0, apply)

        threading.Thread(target=work, daemon=True).start()

    def _auto_item(self, station: str) -> None:
        def work():
            try:
                items = autodetect.detect_station_items(self.config, self.reader)
            except Exception as exc:
                self.logger(f"[gui] 自动获取物品失败: {exc}")
                items = None
            name = (items or {}).get(station)
            self.root.after(0, lambda: self._finish_auto(f"{station} 物品", name, self.item_vars[station]))

        threading.Thread(target=work, daemon=True).start()

    def _auto_all(self) -> None:
        def work():
            self.root.after(0, lambda: self._set_status("自动获取中…"))
            wegame = autodetect.detect_wegame_exe()
            info = autodetect.detect_game_info()
            items = None
            try:
                items = autodetect.detect_station_items(self.config, self.reader)
            except Exception as exc:
                self.logger(f"[gui] 自动获取物品失败: {exc}")
            def apply():
                if wegame:
                    self.wegame_var.set(wegame)
                if info:
                    self.proc_var.set(info["exe"])
                    self.title_var.set(info["title"])
                if items:
                    for station, name in items.items():
                        if station in self.item_vars:
                            self.item_vars[station].set(name)
                missing = [
                    station
                    for station in self.config["stations"]
                    if station not in (items or {})
                ]
                self._set_status(
                    "自动获取完成，请核对后保存"
                    + (f"（{ '、'.join(missing) } 未识别到物品）" if missing else "")
                )
                self.show()
            self.root.after(0, apply)

        threading.Thread(target=work, daemon=True).start()

    def _finish_auto(self, label, value, var) -> None:
        if not value:
            self.show()
            self._set_status(f"{label} 自动获取失败（游戏可能未运行或不在特勤处）")
            return
        var.set(value)
        self.show()
        self._set_status(f"{label} 已获取，请保存")

    # ---------- actions ----------
    def _read_now(self) -> None:
        def work():
            self.root.after(0, lambda: self._set_status("读取中…"))
            try:
                result = self.reader.read()
                timers = result.get("timers", {})
                lines = "；".join(
                    f"{name} {data['text']}" for name, data in timers.items()
                ) or "无"
                wait_seconds = float(
                    self.config["rule"].get(
                        "inline_wait_seconds", 180
                    )
                    or 0
                )
                points = compute_schedule(
                    datetime.fromisoformat(result["captured_at"]),
                    timers,
                    self.config["rule"].get("buffer_seconds", 60),
                    self.config["rule"].get("lead_seconds", 60),
                    wait_seconds / 60,
                )
                preview = "；".join(
                    f"{p['anchor']} {p['at'][5:16].replace('T', ' ')}"
                    for p in points
                ) or "无"
                self.root.after(0, self.show)
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "读取结果",
                        f"倒计时：\n{lines}\n\n下次启动（仅预览，未排程）：\n{preview}",
                    ),
                )
                self.root.after(0, lambda: self._set_status("读取完成"))
            except Exception as exc:
                message = str(exc)
                self.root.after(0, lambda: messagebox.showerror("读取失败", message))
                self.root.after(0, lambda: self._set_status("读取失败"))

        threading.Thread(target=work, daemon=True).start()

    def _run_selected(self) -> None:
        self.schedule.mode = "per_account"
        self._run_mode()

    def _run_mode(self) -> None:
        keys = None
        if self.account_vars:
            keys = [
                key for key, var in self.account_vars.items() if var.get()
            ]
            if not keys:
                messagebox.showerror(
                    "账号未选择", "至少勾选一个账号（QQ 或 微信）"
                )
                return
            for account_item in self.config.get("accounts", {}).get("items", []):
                account_key = str(account_item.get("key") or "")
                if account_key in self.account_vars:
                    account_item["enabled"] = bool(
                        self.account_vars[account_key].get()
                    )
        self.schedule.trigger_now(
            "界面手动", mode="per_account", account_keys=keys
        )
        self._set_status(
            "已开始完整流程（QQ/微信独立排程），完成后排程会自动刷新"
        )

    def _sync_enabled_accounts(self) -> list[str]:
        keys = [
            key for key, var in self.account_vars.items() if var.get()
        ]
        for account_item in self.config.get("accounts", {}).get("items", []):
            account_key = str(account_item.get("key") or "")
            if account_key in self.account_vars:
                account_item["enabled"] = bool(
                    self.account_vars[account_key].get()
                )
        return keys

    def _run_weekly_test(self) -> None:
        keys = self._sync_enabled_accounts()
        if self.account_vars and not keys:
            messagebox.showerror(
                "账号未选择",
                "至少勾选一个账号（QQ 或 微信）",
                parent=self.root,
            )
            return
        self.schedule.trigger_now(
            "界面领券测试",
            mode=self.schedule.mode,
            account_keys=sorted(keys) if self.account_vars else None,
            phase="weekly",
        )
        self._set_status(
            "已开始周日领券测试（会启动游戏并真实领取，忽略周日限制）"
        )

    def _on_ticket_account_toggled(self, key: str) -> None:
        """勾选跑图账号时：该账号未填局内昵称（游戏名字）→ 弹窗提示，确认后打开账号管理。"""
        var = self.ticket_account_vars.get(key)
        if var is None or not var.get():
            return
        item = next(
            (
                it
                for it in self.config.get("accounts", {}).get("items", [])
                if str(it.get("key") or "") == key
            ),
            None,
        )
        if item is None:
            return
        label = str(item.get("label") or key)
        if not str(item.get("game_name") or "").strip():
            messagebox.showinfo(
                "局内昵称未配置",
                f"账号「{label}」未在「账号管理」配置局内昵称（游戏名字），\n"
                "请先填写后再跑制式套装。",
                parent=self.root,
            )
            self._open_account_manager()
            return
        if not str(item.get("down_key") or "").strip():
            messagebox.showinfo(
                "C4 键位未配置",
                f"账号「{label}」未在「账号管理」配置 C4 键位，\n"
                "请先填写后再跑制式套装。",
                parent=self.root,
            )
            self._open_account_manager()

    def _run_ticket_test(self) -> None:
        # 测试只按「跑图账号」勾选执行；不受「空闲时自动跑制式套装」总开关影响
        keys = [
            key for key, var in self.ticket_account_vars.items() if var.get()
        ]
        if self.ticket_account_vars and not keys:
            messagebox.showerror(
                "跑图账号未选择",
                "至少勾选一个「跑图账号」（QQ 或 微信）",
                parent=self.root,
            )
            return
        missing_name: list[str] = []
        missing_key: list[str] = []
        for item in self.config.get("accounts", {}).get("items", []):
            key = str(item.get("key") or "")
            var = self.ticket_account_vars.get(key)
            if var is None or not var.get():
                continue
            label = str(item.get("label") or key)
            if not str(item.get("game_name") or "").strip():
                missing_name.append(label)
            if not str(item.get("down_key") or "").strip():
                missing_key.append(label)
        if missing_name or missing_key:
            lines: list[str] = []
            if missing_name:
                lines.append(
                    "未配置局内昵称（游戏名字）：" + "、".join(missing_name)
                )
            if missing_key:
                lines.append("未配置 C4 键位：" + "、".join(missing_key))
            messagebox.showinfo(
                "跑图账号信息未填写",
                "以下账号在「账号管理」里未填写完整：\n"
                + "\n".join(lines)
                + "\n\n请先在「账号管理」里填写后再测试。",
                parent=self.root,
            )
            self._open_account_manager()
            return
        self.config.setdefault("ticket_run", {})
        self.config["ticket_run"]["accounts"] = {
            key: bool(var.get())
            for key, var in self.ticket_account_vars.items()
        }
        self.schedule.trigger_now(
            "界面制式套装测试",
            mode=self.schedule.mode,
            account_keys=sorted(keys) if self.ticket_account_vars else None,
            phase="ticket",
        )
        self._set_status(
            "已开始制式套装跑图测试（只跑勾选的跑图账号，忽略空闲阈值与总开关，"
            "直到新兵券 0/10 或 F12 取消）"
        )

    def _run_arrange_test(self) -> None:
        """整备（测试）：只执行「整备账号」里勾选的账号。"""
        keys = [
            key for key, var in self.arrange_account_vars.items() if var.get()
        ]
        if self.arrange_account_vars and not keys:
            messagebox.showerror(
                "整备账号未选择",
                "至少勾选一个「整备账号」（QQ 或 微信）",
                parent=self.root,
            )
            return
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(var.get())
            for key, var in self.arrange_account_vars.items()
        }
        self.schedule.trigger_now(
            "界面整备测试",
            mode=self.schedule.mode,
            account_keys=sorted(keys) if self.arrange_account_vars else None,
            phase="arrange",
        )
        self._set_status(
            "已开始整备(测试)（只执行勾选的整备账号）：进仓库→装备胸挂/背包→双击子弹/红点→拖甲。"
            "按 F12 可取消；失败截图见 logs/debug/arrange/"
        )

    def _browse_pak_dir(self) -> None:
        path = filedialog.askdirectory(title="选择 DeltaForce 的 Paks 目录")
        if path:
            self.arrange_pak_dir_var.set(path.replace("/", "\\"))

    def _prompt_pak_dir(self, reason: str) -> None:
        messagebox.showinfo(
            "整备 pak 目录未填写",
            f"{reason}\n请先填写「整备 pak 目录」\n"
            "（例如 …\\DeltaForce\\PackContent\\Paks，每台电脑路径可能不同）。",
            parent=self.root,
        )
        try:
            self.arrange_pak_entry.focus_set()
        except Exception:
            pass

    def _on_arrange_flow_auto_toggled(self) -> None:
        """勾选「自动整备全流程」时：未填写整备 pak 目录 → 弹窗提示并取消勾选。"""
        if not self.arrange_flow_auto_var.get():
            return
        if self.arrange_pak_dir_var.get().strip():
            return
        self.arrange_flow_auto_var.set(False)
        self._prompt_pak_dir("开启自动整备全流程前需要先填写整备 pak 目录。")

    def _run_arrange_flow_test(self) -> None:
        """整备全流程（测试）：确认配装→Alt+F4→WeGame 删资源包重启→仓库整备→重连收尾。"""
        pak_dir = self.arrange_pak_dir_var.get().strip()
        if not pak_dir:
            self._prompt_pak_dir("执行整备全流程前需要先填写整备 pak 目录。")
            return
        keys = [
            key for key, var in self.arrange_account_vars.items() if var.get()
        ]
        if self.arrange_account_vars and not keys:
            messagebox.showerror(
                "整备账号未选择",
                "至少勾选一个「整备账号」（QQ 或 微信）",
                parent=self.root,
            )
            return
        self.config.setdefault("arrange", {})["accounts"] = {
            key: bool(var.get())
            for key, var in self.arrange_account_vars.items()
        }
        self.config.setdefault("arrange_flow", {})["pak_dir"] = pak_dir
        self.schedule.trigger_now(
            "界面整备全流程测试",
            mode=self.schedule.mode,
            account_keys=sorted(keys) if self.arrange_account_vars else None,
            phase="arrange_flow",
        )
        self._set_status(
            "已开始整备全流程(测试)：确认配装→选干员 Alt+F4→WeGame 删资源包重启→"
            "仓库整备→重连入局。按 F12 可取消。"
        )

    def _run_exchange_only(self) -> None:
        exchange = self.config.setdefault("exchange", {})
        exchange["enabled"] = bool(self.exchange_enabled_var.get())
        exchange["accounts"] = {
            key: bool(var.get())
            for key, var in self.exchange_account_vars.items()
        }
        quartermaster = self.config.setdefault("quartermaster", {})
        quartermaster["enabled"] = bool(
            self.quartermaster_enabled_var.get()
        )
        quartermaster["accounts"] = {
            key: bool(var.get())
            for key, var in self.quartermaster_account_vars.items()
        }
        if not exchange["enabled"] and not quartermaster["enabled"]:
            messagebox.showerror(
                "未启用兑换",
                "请先勾选「先交易行兑换子弹」或「制造完成后兑换军需处」",
            )
            return
        enabled_keys = set(self._sync_enabled_accounts())
        if self.account_vars and not enabled_keys:
            messagebox.showerror(
                "账号未选择", "至少勾选一个执行账号（QQ 或 微信）"
            )
            return
        keys: set[str] = set()
        if exchange["enabled"]:
            keys.update(
                key
                for key, var in self.exchange_account_vars.items()
                if var.get()
            )
        if quartermaster["enabled"]:
            keys.update(
                key
                for key, var in self.quartermaster_account_vars.items()
                if var.get()
            )
        keys &= enabled_keys
        if not keys:
            messagebox.showerror(
                "账号未选择",
                "至少勾选一个已启用的子弹兑换或军需处账号",
            )
            return
        self.schedule.reload_accounts()
        self.schedule.trigger_now(
            "界面仅兑换",
            mode=self.schedule.mode,
            account_keys=sorted(keys),
            phase="exchange",
        )
        self._set_status(
            "已开始仅执行兑换（启动/切换 → 子弹 → 军需处 → 退出）"
        )

    def _run_craft_only(self) -> None:
        keys = self._sync_enabled_accounts()
        if self.account_vars and not keys:
            messagebox.showerror(
                "账号未选择", "至少勾选一个账号（QQ 或 微信）"
            )
            return
        self.schedule.trigger_now(
            "界面制造领取",
            mode=self.schedule.mode,
            account_keys=keys if self.account_vars else None,
            phase="craft",
        )
        self._set_status(
            "已开始只执行制造领取（启动/切换 → 制作/领取 → 读取倒计时 → 刷新排程 → 退出）"
        )

    def _env_check(self) -> None:
        def work():
            self.root.after(0, lambda: self._set_status("环境检查中…"))
            try:
                from envcheck import run_env_check

                text = run_env_check(self.config, self.reader, self.base_dir)
                self.logger("[envcheck] " + text.replace("\n", " | "))
                self.root.after(0, self.show)
                self.root.after(
                    0, lambda: messagebox.showinfo("环境检查", text)
                )
                self.root.after(0, lambda: self._set_status("环境检查完成"))
            except Exception as exc:
                message = str(exc)
                self.root.after(
                    0, lambda: messagebox.showerror("环境检查失败", message)
                )
                self.root.after(0, lambda: self._set_status("环境检查失败"))

        threading.Thread(target=work, daemon=True).start()

    def _toggle_pause(self) -> None:
        paused = self.schedule.toggle_pause()
        self._set_status("已恢复自动启动" if paused else "已暂停自动启动")

    def _cancel_run(self) -> None:
        if self.schedule.request_cancel():
            self._set_status("已请求取消当前流程")
        else:
            self._set_status("当前没有运行中的流程")

    # ---------- periodic ----------
    def _refresh_exchange_status(self) -> None:
        try:
            data = json.loads(
                (self.base_dir / "exchange_history.json").read_text(
                    encoding="utf-8"
                )
            )
            history = data.get("entries", [])
        except Exception:
            history = []
        items = [
            part.strip()
            for part in self.exchange_items_var.get().split("|")
            if part.strip()
        ]
        if not items:
            items = list(self.config.get("exchange", {}).get("items", []))
        try:
            threshold = float(self.exchange_discount_var.get().strip() or "20")
        except ValueError:
            threshold = 20
        self.exchange_status_label.config(
            text=format_accounts_history(
                history, get_accounts(self.config), items, threshold
            )
        )

    def _clear_exchange_today(self) -> None:
        path = self.base_dir / "exchange_history.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {"entries": []}
        today = date.today().isoformat()
        entries = [
            entry
            for entry in data.get("entries", [])
            if entry.get("date") != today
        ]
        try:
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps({"entries": entries}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
            self._refresh_exchange_status()
            self._set_status("已清除今日兑换记录")
        except OSError as exc:
            messagebox.showerror("清除失败", str(exc))

    def _refresh_log(self) -> None:
        log_path = self.base_dir / "logs" / "app.log"
        try:
            data = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            data = ""
        if data != self._last_log:
            self._last_log = data
            self.log_text.config(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.insert("end", data)
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.root.after(2000, self._refresh_log)

    def _refresh_schedule(self) -> None:
        text = self.schedule.next_points_text()
        if self.schedule.scheduler.state == STATE_PAUSED:
            text = "（已暂停）\n" + text
        self.schedule_label.config(text=text)
        self._refresh_exchange_status()
        self._refresh_shutdown_status()
        self.root.after(2000, self._refresh_schedule)

    # ---------- window ----------
    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(300, lambda: self.root.attributes("-topmost", False))

    def hide(self) -> None:
        self.root.withdraw()

    def close_for_exit(self) -> None:
        self.root.destroy()


class AccountManager:
    PLATFORM_CHOICES = (("QQ", "qq"), ("微信", "wechat"))
    SWITCH_CHOICES = (
        ("游戏内选择", "game"),
        ("自动（先游戏内，失败切 WeGame）", "auto"),
        ("WeGame 切换用户", "wegame"),
    )

    def __init__(self, window: SettingsWindow):
        self.window = window
        self.config = window.config
        self.base_dir = window.base_dir
        self.secret = SecretStore(self.base_dir)
        self.account_store = AccountStore(self.base_dir)
        self.items = copy.deepcopy(
            self.config.get("accounts", {}).get("items", [])
        )
        self.items = [
            normalize_account_item(item)
            for item in self.items
            if isinstance(item, dict)
        ]
        self.original_keys = {
            str(item.get("key") or "") for item in self.items
        }
        self.deleted_keys: set[str] = set()
        self.pending_secrets: dict[str, str | None] = {}
        self.current_key: str | None = None
        self.form_snapshot: tuple | None = None
        self._down_key_capturing = False
        self._down_key_prev = ""

        self.top = tk.Toplevel(window.root)
        self.top.title("账号管理")
        self.top.geometry("860x700")
        self.top.minsize(800, 660)
        self.top.transient(window.root)
        self.top.grab_set()
        self.top.protocol("WM_DELETE_WINDOW", self._close)
        self._build()
        self._refresh_tree()
        if self.items:
            first = str(self.items[0].get("key") or "")
            if first:
                self._select_key(first)
        else:
            self._new_account()

    def _build(self) -> None:
        outer = ttk.Frame(self.top, padding=10)
        outer.pack(fill="both", expand=True)

        tree_frame = ttk.LabelFrame(outer, text="账号列表", padding=6)
        tree_frame.pack(fill="both", expand=True)
        columns = (
            "enabled",
            "label",
            "key",
            "platform",
            "qq",
            "switch",
            "game_name",
            "password",
        )
        self.tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=8
        )
        headings = {
            "enabled": "启用",
            "label": "显示名",
            "key": "key",
            "platform": "平台",
            "qq": "WeGame QQ",
            "switch": "切换方式",
            "game_name": "局内昵称",
            "password": "密码",
        }
        widths = {
            "enabled": 45,
            "label": 100,
            "key": 80,
            "platform": 55,
            "qq": 105,
            "switch": 150,
            "game_name": 105,
            "password": 70,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(
                column, width=widths[column], anchor="center", stretch=False
            )
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.tree.yview
        )
        scrollbar.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        form = ttk.LabelFrame(outer, text="账号信息", padding=8)
        form.pack(fill="x", pady=(8, 0))
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        self.label_var = tk.StringVar()
        self.key_var = tk.StringVar()
        self.qq_var = tk.StringVar()
        self.matches_var = tk.StringVar()
        self.game_name_var = tk.StringVar()
        self.pwd_var = tk.StringVar()
        self.enabled_var = tk.BooleanVar(value=True)
        self.save_pwd_var = tk.BooleanVar(value=False)
        self.pwd_status_var = tk.StringVar(value="未保存")
        self.uid_status_var = tk.StringVar(value="UID：未学习")

        ttk.Label(form, text="显示名").grid(
            row=0, column=0, sticky="w", pady=3
        )
        ttk.Entry(form, textvariable=self.label_var).grid(
            row=0, column=1, sticky="ew", padx=(4, 12), pady=3
        )
        ttk.Checkbutton(
            form, text="启用", variable=self.enabled_var
        ).grid(row=0, column=2, sticky="w", pady=3)

        ttk.Label(form, text="key").grid(row=0, column=3, sticky="w", pady=3)
        self.key_entry = ttk.Entry(form, textvariable=self.key_var)
        self.key_entry.grid(
            row=0, column=4, sticky="ew", padx=(4, 0), pady=3
        )

        ttk.Label(form, text="平台").grid(
            row=1, column=0, sticky="w", pady=3
        )
        self.platform_var = tk.StringVar(value="QQ")
        self.platform_box = ttk.Combobox(
            form,
            textvariable=self.platform_var,
            values=[name for name, _code in self.PLATFORM_CHOICES],
            state="readonly",
        )
        self.platform_box.grid(
            row=1, column=1, sticky="w", padx=(4, 12), pady=3
        )
        self.platform_box.bind(
            "<<ComboboxSelected>>", self._on_platform_changed
        )
        ttk.Label(form, text="WeGame QQ").grid(
            row=1, column=2, sticky="w", pady=3
        )
        ttk.Entry(form, textvariable=self.qq_var).grid(
            row=1, column=3, sticky="ew", padx=(4, 12), pady=3
        )
        ttk.Label(form, text="切换方式").grid(
            row=1, column=4, sticky="w", pady=3
        )
        self.switch_var = tk.StringVar(
            value=self.SWITCH_CHOICES[0][0]
        )
        self.switch_box = ttk.Combobox(
            form,
            textvariable=self.switch_var,
            values=[name for name, _code in self.SWITCH_CHOICES],
            state="readonly",
        )
        self.switch_box.grid(
            row=1, column=5, sticky="w", padx=(4, 0), pady=3
        )

        ttk.Label(form, text="匹配文本").grid(
            row=2, column=0, sticky="w", pady=3
        )
        ttk.Entry(form, textvariable=self.matches_var).grid(
            row=2,
            column=1,
            columnspan=5,
            sticky="ew",
            padx=(4, 0),
            pady=3,
        )

        ttk.Label(form, text="局内昵称").grid(
            row=3, column=0, sticky="w", pady=3
        )
        ttk.Entry(form, textvariable=self.game_name_var).grid(
            row=3,
            column=1,
            columnspan=2,
            sticky="ew",
            padx=(4, 12),
            pady=3,
        )
        ttk.Label(
            form,
            text="制式套装跑图用：游戏内左下角小队列表里的本人名字",
            foreground="#666666",
        ).grid(row=3, column=3, columnspan=3, sticky="w", pady=3)

        ttk.Label(form, text="C4 键位").grid(
            row=4, column=0, sticky="w", pady=3
        )
        self.down_key_var = tk.StringVar()
        self.down_key_entry = ttk.Entry(
            form, textvariable=self.down_key_var, width=16
        )
        self.down_key_entry.grid(
            row=4,
            column=1,
            columnspan=2,
            sticky="ew",
            padx=(4, 12),
            pady=3,
        )
        self.down_key_entry.bind("<Button-1>", self._begin_down_key_capture)
        self.down_key_entry.bind("<KeyPress>", self._capture_down_key)
        self.down_key_entry.bind("<FocusOut>", self._end_down_key_capture)
        ttk.Label(
            form,
            text="点一下输入框再按游戏里绑定的 C4 技能键（必填）",
            foreground="#666666",
        ).grid(row=4, column=3, columnspan=3, sticky="w", pady=3)

        ttk.Label(form, text="密码").grid(
            row=5, column=0, sticky="w", pady=3
        )
        ttk.Entry(
            form, textvariable=self.pwd_var, show="*"
        ).grid(row=5, column=1, sticky="ew", padx=(4, 12), pady=3)
        ttk.Checkbutton(
            form, text="保存密码", variable=self.save_pwd_var
        ).grid(row=5, column=2, sticky="w", pady=3)
        ttk.Button(
            form, text="清除已保存密码", command=self._clear_password
        ).grid(row=5, column=3, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(form, textvariable=self.pwd_status_var).grid(
            row=5, column=4, columnspan=2, sticky="w", pady=3
        )
        ttk.Label(form, textvariable=self.uid_status_var).grid(
            row=6, column=0, columnspan=6, sticky="w", pady=3
        )
        ttk.Label(
            form,
            text="密码用 Windows DPAPI 加密保存在本机，"
            "不写入配置/日志/分享包；换电脑需重填。",
            foreground="#666666",
        ).grid(row=7, column=0, columnspan=6, sticky="w", pady=(4, 0))
        self.pwd_var.trace_add("write", self._on_password_edit)

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(
            buttons, text="新增账号", command=self._new_account
        ).pack(side="left")
        ttk.Button(
            buttons, text="保存到列表", command=self._save_current
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="删除账号", command=self._delete_current
        ).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="上移", command=lambda: self._move(-1)).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(buttons, text="下移", command=lambda: self._move(1)).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(
            buttons, text="应用并关闭", command=self._apply
        ).pack(side="right")
        ttk.Button(buttons, text="取消", command=self._close).pack(
            side="right", padx=(0, 6)
        )
        self.hint_var = tk.StringVar(
            value="新增/修改后先“保存到列表”，再“应用并关闭”即可热生效。"
        )
        ttk.Label(outer, textvariable=self.hint_var, foreground="#555555").pack(
            anchor="w", pady=(6, 0)
        )

    def _platform_code(self, value: str) -> str:
        for name, code in self.PLATFORM_CHOICES:
            if name == value:
                return code
        return "qq"

    def _platform_display(self, code: str) -> str:
        for name, value in self.PLATFORM_CHOICES:
            if value == code:
                return name
        return "QQ"

    def _switch_code(self, value: str) -> str:
        for name, code in self.SWITCH_CHOICES:
            if name == value:
                return code
        return "game"

    def _switch_display(self, code: str) -> str:
        for name, value in self.SWITCH_CHOICES:
            if value == code:
                return name
        return "游戏内选择"

    def _password_state(self, key: str) -> str:
        if key in self.pending_secrets:
            return "将清除" if self.pending_secrets[key] is None else "待保存"
        try:
            return "已保存" if self.secret.has_password(key) else "未保存"
        except SecretStoreError:
            return "读取失败"

    def _refresh_tree(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)
        for item in self.items:
            key = str(item.get("key") or "")
            if not key:
                continue
            platform = str(item.get("platform") or "qq")
            self.tree.insert(
                "",
                "end",
                iid=key,
                values=(
                    "✓" if item.get("enabled", True) else "",
                    str(item.get("label") or key),
                    key,
                    self._platform_display(platform),
                    str(item.get("wegame_account") or ""),
                    self._switch_display(str(item.get("switch") or "game")),
                    str(item.get("game_name") or ""),
                    self._password_state(key),
                ),
            )

    def _on_tree_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        self._select_key(selection[0], from_tree=True)

    def _select_key(self, key: str, from_tree: bool = False) -> None:
        item = next(
            (item for item in self.items if str(item.get("key") or "") == key),
            None,
        )
        if item is None:
            return
        self.current_key = key
        self.label_var.set(str(item.get("label") or key))
        self.key_var.set(key)
        self.key_entry.configure(state="disabled")
        platform = str(item.get("platform") or "qq")
        self.platform_var.set(self._platform_display(platform))
        self.qq_var.set(str(item.get("wegame_account") or ""))
        switch = str(item.get("switch") or "game")
        self.switch_var.set(self._switch_display(switch))
        matches = item.get("matches") or []
        if isinstance(matches, list):
            self.matches_var.set(", ".join(str(m) for m in matches))
        else:
            self.matches_var.set(str(matches))
        self.game_name_var.set(str(item.get("game_name") or ""))
        self._down_key_capturing = False
        self.down_key_var.set(str(item.get("down_key") or ""))
        self.enabled_var.set(bool(item.get("enabled", True)))
        self.pwd_var.set("")
        self.save_pwd_var.set(False)
        self.pwd_status_var.set(self._password_state(key))
        uid = self.account_store.load_uids().get(key)
        self.uid_status_var.set(
            "UID：已学习" if uid else "UID：首次登录后自动学习"
        )
        self._update_platform_state()
        self._capture_form_snapshot()
        if from_tree:
            return
        if self.tree.exists(key):
            self.tree.selection_set(key)
            self.tree.see(key)

    def _new_account(self) -> None:
        self.current_key = None
        self.label_var.set("")
        self.key_var.set("")
        self.key_entry.configure(state="normal")
        self.platform_var.set("QQ")
        self.qq_var.set("")
        self.switch_var.set(self.SWITCH_CHOICES[1][0])
        self.matches_var.set("")
        self.game_name_var.set("")
        self._down_key_capturing = False
        self.down_key_var.set("")
        self.enabled_var.set(True)
        self.pwd_var.set("")
        self.save_pwd_var.set(False)
        self.pwd_status_var.set("未保存")
        self.uid_status_var.set("UID：首次登录后自动学习")
        self._update_platform_state()
        self._capture_form_snapshot()
        if self.tree.selection():
            self.tree.selection_remove(self.tree.selection())
        self.hint_var.set(
            "填写显示名、WeGame QQ（QQ/微信都可绑定同一平台号）；"
            "微信自动切换时匹配文本要填弹窗里的微信昵称；"
            "局内昵称填游戏内左下角小队列表里的本人名字（制式套装跑图识别黄色+用）；"
            "C4 键位点一下输入框再按游戏里绑定的自倒技能键；"
            "需要保存密码时输入密码会自动勾选「保存密码」。"
        )

    def _on_platform_changed(self, _event=None) -> None:
        self._update_platform_state()

    def _update_platform_state(self) -> None:
        # 微信也可以绑定 WeGame QQ 并自动切换平台账号
        self.switch_box.configure(state="readonly")

    def _on_password_edit(self, *_args) -> None:
        if self.pwd_var.get():
            self.save_pwd_var.set(True)
            if self.current_key:
                self.pwd_status_var.set("待保存")

    # ---------- 自倒键位捕获 ----------
    DOWN_KEY_PLACEHOLDER = "请按键…"

    @staticmethod
    def _normalize_down_key_event(event) -> str | None:
        """把 tkinter 按键事件转成 winutil.press_key 可用的键名；不支持的键返回 None"""
        keysym = str(getattr(event, "keysym", "") or "")
        low = keysym.lower()
        if low in (
            "shift_l", "shift_r", "control_l", "control_r", "alt_l", "alt_r",
            "caps_lock", "num_lock", "meta_l", "meta_r", "super_l", "super_r",
            "win_l", "win_r", "iso_level3_shift",
        ):
            return None
        mapping = {
            "space": "space",
            "tab": "tab",
            "return": "enter",
            "kp_enter": "enter",
            "escape": "escape",
            "backspace": "backspace",
            "delete": "delete",
        }
        if low in mapping:
            return mapping[low]
        if len(low) == 1 and (low.isalpha() or low.isdigit()):
            return low
        if low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 12:
            return low
        return None

    @classmethod
    def _is_valid_down_key(cls, value: str) -> bool:
        value = str(value or "").strip().lower()
        if not value:
            return True
        if value in ("space", "tab", "enter", "escape", "backspace", "delete"):
            return True
        if len(value) == 1 and (value.isalpha() or value.isdigit()):
            return True
        if value.startswith("f") and value[1:].isdigit() and 1 <= int(value[1:]) <= 12:
            return True
        return False

    def _begin_down_key_capture(self, _event=None):
        self._down_key_capturing = True
        self._down_key_prev = self.down_key_var.get()
        self.down_key_var.set(self.DOWN_KEY_PLACEHOLDER)
        self.down_key_entry.focus_set()
        try:
            self.down_key_entry.icursor("end")
        except Exception:
            pass
        return "break"

    def _capture_down_key(self, event):
        if not self._down_key_capturing:
            return "break"
        key = self._normalize_down_key_event(event)
        if key is None:
            return "break"
        self.down_key_var.set(key)
        self._down_key_capturing = False
        return "break"

    def _end_down_key_capture(self, _event=None) -> None:
        if not getattr(self, "_down_key_capturing", False):
            return
        self._down_key_capturing = False
        self.down_key_var.set(getattr(self, "_down_key_prev", ""))

    def _capture_form_snapshot(self) -> None:
        self.form_snapshot = (
            self.label_var.get(),
            self.key_var.get(),
            self.platform_var.get(),
            self.qq_var.get(),
            self.switch_var.get(),
            self.matches_var.get(),
            self.game_name_var.get(),
            self.down_key_var.get(),
            bool(self.enabled_var.get()),
            self.pwd_var.get(),
            bool(self.save_pwd_var.get()),
        )

    def _form_changed(self) -> bool:
        if self.form_snapshot is None:
            return True
        current = (
            self.label_var.get(),
            self.key_var.get(),
            self.platform_var.get(),
            self.qq_var.get(),
            self.switch_var.get(),
            self.matches_var.get(),
            self.game_name_var.get(),
            self.down_key_var.get(),
            bool(self.enabled_var.get()),
            self.pwd_var.get(),
            bool(self.save_pwd_var.get()),
        )
        return current != self.form_snapshot

    def _save_current(self) -> bool:
        label = self.label_var.get().strip()
        if not label:
            messagebox.showerror("账号错误", "显示名不能为空", parent=self.top)
            return False
        key = self.key_var.get().strip()
        key = re.sub(r"\s+", "", key) or re.sub(r"\s+", "", label)
        if not key:
            messagebox.showerror("账号错误", "key 不能为空", parent=self.top)
            return False
        duplicate = any(
            str(item.get("key") or "") == key
            and (self.current_key is None or str(item.get("key") or "") != self.current_key)
            for item in self.items
        )
        if duplicate:
            messagebox.showerror(
                "账号错误", f"key「{key}」已存在", parent=self.top
            )
            return False
        platform = self._platform_code(self.platform_var.get())
        qq = re.sub(r"\D", "", self.qq_var.get())
        switch = self._switch_code(self.switch_var.get())
        if switch in ("auto", "wegame") and not qq:
            messagebox.showerror(
                "账号错误",
                "切换方式为自动/WeGame 切换用户时，必须填写 WeGame QQ 号",
                parent=self.top,
            )
            return False
        matches = [
            part.strip()
            for part in re.split(r"[,，;；]", self.matches_var.get())
            if part.strip()
        ]
        if not matches:
            matches = [qq] if (platform == "qq" and qq) else [label]
        if (
            platform == "qq"
            and switch in ("auto", "wegame")
            and qq
            and qq not in matches
        ):
            matches.insert(0, qq)
        if platform == "wechat" and switch in ("auto", "wegame"):
            generic = {"qq", "微信", "wechat", "wx", "weixin"}
            specific = [
                match
                for match in matches
                if match.strip().lower() not in generic and match.strip() != qq
            ]
            if not specific:
                messagebox.showerror(
                    "账号错误",
                    "微信账号选择「自动/WeGame 切换用户」时，"
                    "匹配文本要填无痕登录弹窗里的微信昵称（不能只填「微信」）",
                    parent=self.top,
                )
                return False
        if self.current_key and key != self.current_key:
            messagebox.showerror(
                "账号错误",
                "已有账号的 key 不允许修改；如需更换请删除后新增",
                parent=self.top,
            )
            return False

        pwd = self.pwd_var.get()
        if pwd and not self.save_pwd_var.get():
            messagebox.showerror(
                "密码未保存",
                "已输入密码但未勾选「保存密码」",
                parent=self.top,
            )
            return False
        if self.current_key and self.current_key in self.pending_secrets:
            if pwd:
                self.pending_secrets[self.current_key] = pwd
        elif pwd:
            self.pending_secrets[key] = pwd
        elif self.save_pwd_var.get():
            existing = (
                key in self.pending_secrets
                and self.pending_secrets[key] is not None
            ) or (key not in self.pending_secrets and self.secret.has_password(key))
            if not existing:
                messagebox.showerror(
                    "密码未填写",
                    "勾选了「保存密码」但没有输入密码",
                    parent=self.top,
                )
                return False

        down_key = self.down_key_var.get().strip().lower()
        if down_key == self.DOWN_KEY_PLACEHOLDER.lower():
            down_key = ""
        if not down_key:
            messagebox.showerror(
                "账号错误",
                "请填写 C4 键位：点一下「C4 键位」输入框，再按游戏里绑定的自倒技能键",
                parent=self.top,
            )
            return False
        if not self._is_valid_down_key(down_key):
            messagebox.showerror(
                "账号错误",
                "C4 键位只支持 字母/数字/space/tab/enter/escape/backspace/delete/F1~F12",
                parent=self.top,
            )
            return False

        data = (
            next(
                (
                    item
                    for item in self.items
                    if str(item.get("key") or "") == self.current_key
                ),
                None,
            )
            if self.current_key
            else None
        )
        if data is None:
            data = {}
            self.items.append(data)
        data["key"] = key
        data["label"] = label
        data["platform"] = platform
        data["wegame_account"] = qq
        data["switch"] = switch
        data["matches"] = matches
        data["game_name"] = self.game_name_var.get().strip()
        data["down_key"] = down_key
        data["enabled"] = bool(self.enabled_var.get())
        data.pop("match", None)

        if self.current_key is None:
            old_key = None
        else:
            old_key = self.current_key
        if old_key and old_key != key and old_key in self.pending_secrets:
            self.pending_secrets[key] = self.pending_secrets.pop(old_key)
        self.current_key = key
        self.key_var.set(key)
        self.key_entry.configure(state="disabled")
        self.pwd_var.set("")
        self.save_pwd_var.set(False)
        self._refresh_tree()
        if self.tree.exists(key):
            self.tree.selection_set(key)
            self.tree.see(key)
        self.pwd_status_var.set(self._password_state(key))
        uid = self.account_store.load_uids().get(key)
        self.uid_status_var.set(
            "UID：已学习" if uid else "UID：首次登录后自动学习"
        )
        self._capture_form_snapshot()
        self.hint_var.set(f"已保存到列表：{label}（{key}）")
        return True

    def _clear_password(self) -> None:
        key = self.current_key
        self.pwd_var.set("")
        self.save_pwd_var.set(False)
        if key:
            self.pending_secrets[key] = None
            self.pwd_status_var.set("将清除")
            self.hint_var.set("保存到列表并应用后将清除该账号的本地密码。")
        else:
            self.pwd_status_var.set("未保存")
            self.hint_var.set("新账号未保存密码。")

    def _delete_current(self) -> None:
        key = self.current_key
        if not key:
            return
        item = next(
            (item for item in self.items if str(item.get("key") or "") == key),
            None,
        )
        label = str((item or {}).get("label") or key)
        if not messagebox.askyesno(
            "删除账号",
            f"确定删除「{label}」？\n该账号的本地密码、UID 和已排程点会被清除。",
            parent=self.top,
        ):
            return
        self.items = [
            item for item in self.items if str(item.get("key") or "") != key
        ]
        self.deleted_keys.add(key)
        self.pending_secrets.pop(key, None)
        self.current_key = None
        self._refresh_tree()
        if self.items:
            first = str(self.items[0].get("key") or "")
            if first:
                self._select_key(first)
        else:
            self._new_account()
        self.hint_var.set(f"已从列表移除：{label}")

    def _move(self, delta: int) -> None:
        key = self.current_key
        if not key:
            return
        index = next(
            (
                index
                for index, item in enumerate(self.items)
                if str(item.get("key") or "") == key
            ),
            None,
        )
        if index is None:
            return
        target = index + delta
        if target < 0 or target >= len(self.items):
            return
        self.items[index], self.items[target] = (
            self.items[target],
            self.items[index],
        )
        self._refresh_tree()
        self.tree.selection_set(key)
        self.tree.see(key)

    def _validate_all(self) -> bool:
        keys = set()
        enabled = 0
        for item in self.items:
            key = str(item.get("key") or "").strip()
            label = str(item.get("label") or "").strip()
            if not key or not label:
                messagebox.showerror(
                    "账号错误", "存在 key 或显示名为空的账号", parent=self.top
                )
                return False
            if key in keys:
                messagebox.showerror(
                    "账号错误", f"key「{key}」重复", parent=self.top
                )
                return False
            keys.add(key)
            if item.get("enabled", True):
                enabled += 1
            platform = str(item.get("platform") or "qq")
            switch = str(item.get("switch") or "game")
            qq = str(item.get("wegame_account") or "")
            if platform != "wechat" and switch in ("auto", "wegame") and not qq:
                messagebox.showerror(
                    "账号错误",
                    f"账号「{label}」选择了 WeGame 切换，但未填写 WeGame QQ",
                    parent=self.top,
                )
                return False
            if not str(item.get("down_key") or "").strip():
                messagebox.showerror(
                    "账号错误",
                    f"账号「{label}」未填写 C4 键位："
                    "点一下「C4 键位」输入框，再按游戏里绑定的自倒技能键",
                    parent=self.top,
                )
                return False
        if not self.items:
            messagebox.showerror(
                "账号错误", "至少保留一个账号", parent=self.top
            )
            return False
        if enabled == 0:
            messagebox.showerror(
                "账号错误", "至少启用一个账号", parent=self.top
            )
            return False
        return True

    def _apply(self) -> None:
        if self._form_changed() and not self._save_current():
            return
        if not self._validate_all():
            return
        try:
            for key, value in self.pending_secrets.items():
                if value is None:
                    self.secret.delete_password(key)
                else:
                    self.secret.set_password(key, value)
        except SecretStoreError as exc:
            messagebox.showerror("密码保存失败", str(exc), parent=self.top)
            return

        accounts_section = self.config.setdefault("accounts", {})
        accounts_section["items"] = copy.deepcopy(self.items)
        current_keys = {
            str(item.get("key") or "") for item in self.items
        }
        for old_key in self.original_keys - current_keys:
            self.deleted_keys.add(old_key)
        for key in sorted(self.deleted_keys):
            if key and key not in current_keys:
                self.account_store.remove_uid(key)
                try:
                    self.secret.delete_password(key)
                except SecretStoreError:
                    pass
        for section_name in (
            "exchange", "quartermaster", "ticket_run", "warehouse_sort",
            "arrange",
        ):
            section = self.config.setdefault(section_name, {})
            mapping = section.get("accounts")
            if not isinstance(mapping, dict):
                mapping = {}
            mapping = {
                key: bool(mapping.get(key, True)) for key in current_keys
            }
            section["accounts"] = mapping

        path = self.base_dir / "config.json"
        try:
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.top)
            return

        self.window.logger("[gui] 账号已更新并保存")
        self.window._rebuild_account_choices()
        self.window.schedule.reload_accounts()
        self.window._refresh_exchange_status()
        self.window._set_status("账号已更新并生效")
        self._close()

    def _close(self) -> None:
        try:
            self.top.grab_release()
        except Exception:
            pass
        self.top.destroy()
