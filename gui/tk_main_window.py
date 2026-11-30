"""
桌面可视化 GUI 模块：
- 优先使用 PySide6 + PyQtGraph 现代化界面 (gui/main_window.py)
- 当环境尚未安装 PySide6 时，自动启用内置的 Tkinter 原生桌面 GUI (gui/tk_main_window.py)。
支持：
1. 自动识别实体 Joulescope JS220 型号与序列号 (如 JS220 | SN: 000001)。
2. 阶段表格支持【双击任意单元格直接原地修改】+【弹窗表单添加/编辑阶段】+【上移/下移/复制/删除阶段】。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional, Tuple

from core.analyzer import PowerAnalyzer
from core.dut_serial import Esp32SerialController
from core.jls_recorder import open_jls_in_viewer
from core.js220_driver import (
    DEMO_CMD_REFERENCE_MA,
    JS220Controller,
    SampleChunk,
)
from core.models import (
    DeviceInfo,
    SamplingConfig,
    SerialConfig,
    StageMetrics,
    TestSessionConfig,
    TestSessionResult,
    TestStage,
)
from core.orchestrator import TestOrchestrator
from core.reporter import TestReporter


class StageEditDialog(tk.Toplevel):
    """添加 / 编辑单个测试阶段的表单对话框。"""

    def __init__(
        self,
        parent: tk.Misc,
        title: str,
        initial_stage: Optional[TestStage] = None,
    ) -> None:
        super().__init__(parent)
        self.title(title)
        self.geometry("540x430")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result_stage: Optional[TestStage] = None
        st = initial_stage or TestStage(
            name="Custom_Stage",
            description="",
            uart_cmd="",
            start_trigger="immediate",
            start_uart_regex="",
            settle_time_s=0.5,
            duration_s=3.0,
            stop_trigger="duration",
            stop_uart_regex="",
            expected_avg_mA=None,
        )

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        # 表单字段变量
        self.var_name = tk.StringVar(value=st.name)
        self.var_desc = tk.StringVar(value=st.description)
        self.var_cmd = tk.StringVar(value=st.uart_cmd)
        self.var_start_trig = tk.StringVar(value=st.start_trigger or "immediate")
        self.var_start_regex = tk.StringVar(value=st.start_uart_regex)
        self.var_settle = tk.StringVar(value=str(st.settle_time_s))
        self.var_duration = tk.StringVar(value=str(st.duration_s))
        self.var_stop_trig = tk.StringVar(value=st.stop_trigger or "duration")
        self.var_stop_regex = tk.StringVar(value=st.stop_uart_regex)
        self.var_expected = tk.StringVar(
            value="" if st.expected_avg_mA is None else str(st.expected_avg_mA)
        )

        row_idx = 0
        ttk.Label(frame, text="阶段名称 *:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ent_name = ttk.Entry(frame, textvariable=self.var_name, width=44)
        ent_name.grid(row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6)

        row_idx += 1
        ttk.Label(frame, text="阶段说明:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_desc, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="串口指令 (uart_cmd):").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        cmd_presets = [""] + list(DEMO_CMD_REFERENCE_MA.keys())
        cmb_cmd = ttk.Combobox(frame, textvariable=self.var_cmd, values=cmd_presets, width=42)
        cmb_cmd.grid(row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6)
        cmb_cmd.bind("<<ComboboxSelected>>", self._on_cmd_preset_selected)

        row_idx += 1
        ttk.Label(frame, text="开始触发方式:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Combobox(
            frame,
            textvariable=self.var_start_trig,
            values=["immediate", "uart_regex", "gpi_high", "gpi_low"],
            state="readonly",
            width=42,
        ).grid(row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6)

        row_idx += 1
        ttk.Label(frame, text="开始触发串口正则:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_start_regex, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="稳定等待时间 (s):").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_settle, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="正式采样时长 (s) *:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_duration, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="停止触发方式:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Combobox(
            frame,
            textvariable=self.var_stop_trig,
            values=["duration", "uart_regex", "gpi_high", "gpi_low"],
            state="readonly",
            width=42,
        ).grid(row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6)

        row_idx += 1
        ttk.Label(frame, text="停止触发串口正则:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_stop_regex, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="预期参考电流 (mA):").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_expected, width=44).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        frame.columnconfigure(1, weight=1)

        btn_bar = ttk.Frame(frame)
        btn_bar.grid(row=row_idx + 1, column=0, columnspan=2, pady=(16, 0))
        ttk.Button(btn_bar, text="保存确定", width=14, command=self._on_ok).pack(side=tk.LEFT, padx=8)
        ttk.Button(btn_bar, text="取消", width=12, command=self.destroy).pack(side=tk.LEFT, padx=8)

        ent_name.focus_set()
        self.bind("<Return>", lambda _: self._on_ok())
        self.bind("<Escape>", lambda _: self.destroy())

    def _on_cmd_preset_selected(self, _event=None) -> None:
        cmd = self.var_cmd.get().strip()
        if cmd in DEMO_CMD_REFERENCE_MA and not self.var_expected.get().strip():
            self.var_expected.set(str(DEMO_CMD_REFERENCE_MA[cmd]))

    def _on_ok(self) -> None:
        name = self.var_name.get().strip()
        if not name:
            messagebox.showwarning("提示", "阶段名称不能为空！", parent=self)
            return
        try:
            settle_s = float(self.var_settle.get().strip() or 0.5)
            dur_s = float(self.var_duration.get().strip() or 3.0)
            if dur_s <= 0:
                raise ValueError("采样时长必须大于 0")
            exp_str = self.var_expected.get().strip()
            exp_val = float(exp_str) if exp_str else None
        except ValueError as exc:
            messagebox.showerror("格式错误", f"请检查数字字段格式 (稳定等待、采样时长或预期电流):\n{exc}", parent=self)
            return

        self.result_stage = TestStage(
            name=name,
            description=self.var_desc.get().strip(),
            uart_cmd=self.var_cmd.get().strip(),
            start_trigger=self.var_start_trig.get().strip() or "immediate",
            start_uart_regex=self.var_start_regex.get().strip(),
            settle_time_s=settle_s,
            duration_s=dur_s,
            stop_trigger=self.var_stop_trig.get().strip() or "duration",
            stop_uart_regex=self.var_stop_regex.get().strip(),
            expected_avg_mA=exp_val,
        )
        self.destroy()


class NewProjectDialog(tk.Toplevel):
    """新建空白测试工程对话框（不依赖内置预设，可手动添加阶段并可选保存至 configs 目录）。"""

    def __init__(
        self,
        parent: tk.Misc,
        configs_dir: Path,
        default_serial_enabled: bool = True,
    ) -> None:
        super().__init__(parent)
        self.title("新建空工程")
        self.geometry("500x310")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.configs_dir = configs_dir
        self.result_payload: Optional[dict] = None

        default_name = TestSessionConfig.suggest_unique_project_name(configs_dir, "Custom_Power_Test")
        self.var_name = tk.StringVar(value=default_name)
        self.var_fw = tk.StringVar(value="v1.0.0")
        self.var_rounds = tk.StringVar(value="1")
        self.var_delay = tk.StringVar(value="1.0")
        self.var_serial_en = tk.BooleanVar(value=default_serial_enabled)
        self.var_save_now = tk.BooleanVar(value=True)
        self.var_preview = tk.StringVar()

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        row_idx = 0
        ttk.Label(frame, text="工程 / 任务名称 *:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ent_name = ttk.Entry(frame, textvariable=self.var_name, width=38)
        ent_name.grid(row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6)

        row_idx += 1
        ttk.Label(frame, text="固件版本号:").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_fw, width=38).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="测试轮数 (Rounds):").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_rounds, width=38).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Label(frame, text="轮间间隔 (s):").grid(row=row_idx, column=0, sticky=tk.W, pady=5)
        ttk.Entry(frame, textvariable=self.var_delay, width=38).grid(
            row=row_idx, column=1, sticky=tk.EW, pady=5, padx=6
        )

        row_idx += 1
        ttk.Checkbutton(frame, text="启用 ESP32 串口联动", variable=self.var_serial_en).grid(
            row=row_idx, column=0, columnspan=2, sticky=tk.W, pady=(6, 2)
        )

        row_idx += 1
        ttk.Checkbutton(
            frame,
            text="立即保存为空工程 YAML 文件到 configs/ 目录（方便后续直接切换）",
            variable=self.var_save_now,
            command=self._update_preview,
        ).grid(row=row_idx, column=0, columnspan=2, sticky=tk.W, pady=(2, 2))

        row_idx += 1
        ttk.Label(frame, textvariable=self.var_preview, foreground="#475569").grid(
            row=row_idx, column=0, columnspan=2, sticky=tk.W, pady=(0, 6)
        )

        frame.columnconfigure(1, weight=1)

        btn_bar = ttk.Frame(frame)
        btn_bar.grid(row=row_idx + 1, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(btn_bar, text="创建空工程", width=14, command=self._on_ok).pack(side=tk.LEFT, padx=8)
        ttk.Button(btn_bar, text="取消", width=12, command=self.destroy).pack(side=tk.LEFT, padx=8)

        self.var_name.trace_add("write", lambda *_: self._update_preview())
        self._update_preview()

        ent_name.focus_set()
        ent_name.select_range(0, tk.END)
        self.bind("<Return>", lambda _: self._on_ok())
        self.bind("<Escape>", lambda _: self.destroy())

    def _target_path(self) -> Path:
        stem = TestSessionConfig.safe_config_stem(self.var_name.get())
        return self.configs_dir / f"{stem}.yaml"

    def _update_preview(self) -> None:
        if self.var_save_now.get():
            target = self._target_path()
            exists_hint = "（已存在，创建时将询问是否覆盖）" if target.exists() else ""
            self.var_preview.set(f"将保存至: configs/{target.name} {exists_hint}")
        else:
            self.var_preview.set("仅创建临时空工程（稍后可点击「保存工程」或「另存为 YAML...」保存）")

    def _on_ok(self) -> None:
        name = self.var_name.get().strip()
        if not name:
            messagebox.showwarning("提示", "工程 / 任务名称不能为空！", parent=self)
            return
        try:
            rounds = int(self.var_rounds.get().strip() or 1)
            delay_s = float(self.var_delay.get().strip() or 1.0)
            if rounds < 1:
                raise ValueError("测试轮数必须 >= 1")
            if delay_s < 0:
                raise ValueError("轮间间隔不能为负数")
        except ValueError as exc:
            messagebox.showerror("格式错误", f"请检查测试轮数或轮间间隔格式:\n{exc}", parent=self)
            return

        save_now = bool(self.var_save_now.get())
        save_path: Optional[Path] = None
        if save_now:
            target = self._target_path()
            if target.exists():
                if not messagebox.askyesno(
                    "确认覆盖",
                    f"配置文件 configs/{target.name} 已存在，是否覆盖为空工程？",
                    parent=self,
                ):
                    return
            save_path = target

        self.result_payload = {
            "session_name": name,
            "firmware_version": self.var_fw.get().strip() or "v1.0.0",
            "rounds": rounds,
            "inter_round_delay_s": delay_s,
            "serial_enabled": bool(self.var_serial_en.get()),
            "save_to_configs": save_now,
            "save_path": save_path,
        }
        self.destroy()


class TkMainWindow:
    """基于 Windows 标准库 Tkinter/ttk 的桌面可视化主界面（支持双击原地修改与弹窗编辑）。"""

    STAGE_COLS = (
        "name",
        "description",
        "uart_cmd",
        "start_trigger",
        "start_uart_regex",
        "settle_time_s",
        "duration_s",
        "stop_trigger",
        "stop_uart_regex",
        "expected_avg_mA",
    )

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.root = tk.Tk()
        self.root.title("Joulescope JS220 - ESP32 自动化功耗测试平台 (Windows)")
        self.root.geometry("1440x860")

        self._orchestrator: Optional[TestOrchestrator] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._detected_devices: List[DeviceInfo] = []
        self._latest_result: Optional[TestSessionResult] = None
        self._comparison_sessions: List[TestSessionResult] = []

        self._wave_pts: List[Tuple[float, float]] = []
        self._wave_t0: Optional[float] = None
        self._stage_samples: List[float] = []
        self._stage_metrics_map: dict[str, StageMetrics] = {}
        self._inline_editor: Optional[tk.Widget] = None
        self._current_config_path: Optional[Path] = None
        self._project_entries: List[Tuple[str, Path]] = []

        self._build_ui()
        self.refresh_project_list()

        default_yaml = self.base_dir / "configs" / "default_esp32_test.yaml"
        if default_yaml.exists():
            self.load_config_from_file(default_yaml)
        elif self._project_entries:
            self.load_config_from_file(self._project_entries[0][1])

        self.scan_hardware()
        self.refresh_serial_ports()
        self.scan_results_for_comparison()

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")

        # 1. 顶部硬件与采样参数栏
        top_frame = ttk.LabelFrame(self.root, text="硬件识别与采样参数配置 (Joulescope JS220 & ESP32 串口)", padding=8)
        top_frame.pack(fill=tk.X, padx=8, pady=5)

        ttk.Label(top_frame, text="Joulescope 设备:").grid(row=0, column=0, sticky=tk.W, padx=4, pady=3)
        self.var_device = tk.StringVar()
        self.cmb_device = ttk.Combobox(top_frame, textvariable=self.var_device, width=30, state="readonly")
        self.cmb_device.grid(row=0, column=1, padx=4, pady=3)

        ttk.Button(top_frame, text="扫描 JS220", command=self.scan_hardware).grid(row=0, column=2, padx=4, pady=3)

        self.var_mock = tk.BooleanVar(value=False)
        ttk.Checkbutton(top_frame, text="模拟设备模式 (Mock)", variable=self.var_mock, command=self.scan_hardware).grid(
            row=0, column=3, padx=6, pady=3
        )

        ttk.Label(top_frame, text="采样模式:").grid(row=0, column=4, sticky=tk.W, padx=4, pady=3)
        self.var_mode = tk.StringVar(value="stream")
        ttk.Combobox(top_frame, textvariable=self.var_mode, values=["stream", "statistics"], width=10, state="readonly").grid(
            row=0, column=5, padx=4, pady=3
        )

        ttk.Label(top_frame, text="采样率(Hz):").grid(row=0, column=6, sticky=tk.W, padx=4, pady=3)
        self.var_sr = tk.StringVar(value="100000")
        ttk.Combobox(
            top_frame,
            textvariable=self.var_sr,
            values=[str(r) for r in JS220Controller.SUPPORTED_STREAM_RATES],
            width=10,
        ).grid(row=0, column=7, padx=4, pady=3)

        ttk.Label(top_frame, text="CSV存储频率(Hz):").grid(row=0, column=8, sticky=tk.W, padx=4, pady=3)
        self.var_ds = tk.StringVar(value="1000")
        ttk.Combobox(top_frame, textvariable=self.var_ds, values=["10000", "5000", "2000", "1000", "500", "100"], width=8).grid(
            row=0, column=9, padx=4, pady=3
        )

        # 第二行
        ttk.Label(top_frame, text="电流量程 / 电压量程:").grid(row=1, column=0, sticky=tk.W, padx=4, pady=3)
        range_sub = ttk.Frame(top_frame)
        range_sub.grid(row=1, column=1, sticky=tk.W, padx=4, pady=3)
        self.var_irange = tk.StringVar(value="auto")
        ttk.Combobox(range_sub, textvariable=self.var_irange, values=JS220Controller.SUPPORTED_CURRENT_RANGES, width=10).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        self.var_vrange = tk.StringVar(value="15 V")
        ttk.Combobox(range_sub, textvariable=self.var_vrange, values=JS220Controller.SUPPORTED_VOLTAGE_RANGES, width=8).pack(
            side=tk.LEFT
        )

        self.var_serial_en = tk.BooleanVar(value=True)
        ttk.Checkbutton(top_frame, text="启用 ESP32 串口联动", variable=self.var_serial_en).grid(
            row=1, column=2, columnspan=2, sticky=tk.W, padx=4
        )

        ttk.Label(top_frame, text="ESP32 串口:").grid(row=1, column=4, sticky=tk.W, padx=4)
        self.var_port = tk.StringVar(value="AUTO")
        self.cmb_port = ttk.Combobox(top_frame, textvariable=self.var_port, width=12)
        self.cmb_port.grid(row=1, column=5, padx=4)
        ttk.Button(top_frame, text="刷新串口", command=self.refresh_serial_ports).grid(row=1, column=6, padx=4)

        ttk.Label(top_frame, text="波特率:").grid(row=1, column=7, sticky=tk.W, padx=4)
        self.var_baud = tk.StringVar(value="115200")
        ttk.Combobox(top_frame, textvariable=self.var_baud, values=["115200", "460800", "921600", "74880", "9600"], width=10).grid(
            row=1, column=8, padx=4
        )
        self.var_reset = tk.BooleanVar(value=False)
        ttk.Checkbutton(top_frame, text="每轮前复位ESP32", variable=self.var_reset).grid(row=1, column=9, padx=4)

        # 第三行：Joulescope (.jls) 波形录制开关旋钮（默认开启，可点击随时关闭/开启）
        ttk.Label(top_frame, text="Joulescope 波形回放:").grid(row=2, column=0, sticky=tk.W, padx=4, pady=(5, 2))
        jls_bar = ttk.Frame(top_frame)
        jls_bar.grid(row=2, column=1, columnspan=9, sticky=tk.W, padx=4, pady=(5, 2))

        self.var_save_jls = tk.BooleanVar(value=True)
        self.btn_jls_toggle = tk.Button(
            jls_bar,
            text="● 已开启 (ON) | 同步录制 .jls 波形",
            bg="#16A34A",
            fg="white",
            activebackground="#15803D",
            activeforeground="white",
            relief=tk.FLAT,
            cursor="hand2",
            font=("Microsoft YaHei", 9, "bold"),
            padx=12,
            pady=2,
            command=self._toggle_save_jls,
        )
        self.btn_jls_toggle.pack(side=tk.LEFT, padx=(0, 8))

        self.lbl_jls_hint = ttk.Label(
            jls_bar,
            text="默认开启：同步生成全流程与分阶段 .jls 原始波形文件，测完可直接导入官方 Joulescope 软件查看电流细节（点击开关可关闭）",
        )
        self.lbl_jls_hint.pack(side=tk.LEFT)

        # 2. 中间左右分栏
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        left_frame = ttk.LabelFrame(paned, text="测试任务参数与分阶段流程编排 (提示：双击表格任意单元格可直接修改)", padding=6)
        right_frame = ttk.Frame(paned)
        paned.add(left_frame, weight=48)
        paned.add(right_frame, weight=52)

        self._build_left_panel(left_frame)
        self._build_right_panel(right_frame)

        # 3. 底部控制栏
        bot_frame = ttk.Frame(self.root, padding=6)
        bot_frame.pack(fill=tk.X, padx=8, pady=4)

        self.btn_start = tk.Button(
            bot_frame,
            text="▶ 开始自动化测试",
            bg="#16A34A",
            fg="white",
            font=("Microsoft YaHei", 10, "bold"),
            width=18,
            command=self.start_automation_test,
        )
        self.btn_start.pack(side=tk.LEFT, padx=4)

        self.btn_stop = tk.Button(
            bot_frame,
            text="■ 停止测试",
            bg="#DC2626",
            fg="white",
            font=("Microsoft YaHei", 10, "bold"),
            width=12,
            state=tk.DISABLED,
            command=self.stop_automation_test,
        )
        self.btn_stop.pack(side=tk.LEFT, padx=4)

        self.progress = ttk.Progressbar(bot_frame, orient=tk.HORIZONTAL, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=10)

        ttk.Button(bot_frame, text="用 Joulescope 打开最新 JLS", command=self.open_latest_jls).pack(side=tk.LEFT, padx=4)
        ttk.Button(bot_frame, text="打开最新 Excel 报告", command=self.open_latest_excel).pack(side=tk.LEFT, padx=4)
        ttk.Button(bot_frame, text="打开结果文件夹", command=self.open_results_directory).pack(side=tk.LEFT, padx=4)

        self.var_status = tk.StringVar(value="正在检测连接的 Joulescope 设备...")
        lbl_status = ttk.Label(self.root, textvariable=self.var_status, relief=tk.SUNKEN, anchor=tk.W, padding=4)
        lbl_status.pack(fill=tk.X, side=tk.BOTTOM)

    def _build_left_panel(self, parent: ttk.Frame) -> None:
        meta = ttk.Frame(parent)
        meta.pack(fill=tk.X, pady=3)

        ttk.Label(meta, text="任务名称:").grid(row=0, column=0, sticky=tk.W, padx=3, pady=2)
        self.var_session_name = tk.StringVar(value="ESP32_ModemSleep_PowerTest")
        ttk.Entry(meta, textvariable=self.var_session_name, width=22).grid(row=0, column=1, padx=3, pady=2)

        ttk.Label(meta, text="固件版本号:").grid(row=0, column=2, sticky=tk.W, padx=3, pady=2)
        self.var_fw = tk.StringVar(value="v1.0.0_baseline")
        ttk.Entry(meta, textvariable=self.var_fw, width=18).grid(row=0, column=3, padx=3, pady=2)

        ttk.Label(meta, text="测试轮数(Rounds):").grid(row=1, column=0, sticky=tk.W, padx=3, pady=2)
        self.var_rounds = tk.IntVar(value=2)
        ttk.Spinbox(meta, from_=1, to=500, textvariable=self.var_rounds, width=8).grid(row=1, column=1, sticky=tk.W, padx=3, pady=2)

        ttk.Label(meta, text="轮间间隔(s):").grid(row=1, column=2, sticky=tk.W, padx=3, pady=2)
        self.var_rdelay = tk.DoubleVar(value=1.0)
        ttk.Spinbox(meta, from_=0.0, to=300.0, increment=0.5, textvariable=self.var_rdelay, width=8).grid(
            row=1, column=3, sticky=tk.W, padx=3, pady=2
        )

        # 工程切换栏：动态扫描 configs/ 下所有 YAML 工程（内置预设 + 用户新建/保存的工程）
        proj_bar = ttk.Frame(parent)
        proj_bar.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(proj_bar, text="测试工程:").pack(side=tk.LEFT, padx=(2, 4))
        self.var_project = tk.StringVar()
        self.cmb_project = ttk.Combobox(
            proj_bar,
            textvariable=self.var_project,
            state="readonly",
            width=42,
        )
        self.cmb_project.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
        self.cmb_project.bind("<<ComboboxSelected>>", self._on_project_selected)
        ttk.Button(proj_bar, text="刷新列表", width=8, command=self.refresh_project_list).pack(side=tk.LEFT, padx=(4, 2))

        # 工程操作栏：支持手动新建空工程、导入外部配置、保存当前工程、另存为 YAML
        tpl_bar = ttk.Frame(parent)
        tpl_bar.pack(fill=tk.X, pady=(2, 4))
        tk.Button(
            tpl_bar,
            text="+ 新建空工程",
            bg="#2563EB",
            fg="white",
            activebackground="#1D4ED8",
            activeforeground="white",
            relief=tk.FLAT,
            cursor="hand2",
            font=("Microsoft YaHei", 9, "bold"),
            padx=10,
            pady=2,
            command=self.new_empty_project_dialog,
        ).pack(side=tk.LEFT, padx=2)
        ttk.Button(tpl_bar, text="导入 YAML/TXT...", command=self.on_import_yaml).pack(side=tk.LEFT, padx=2)
        ttk.Button(tpl_bar, text="保存工程", command=self.on_save_project).pack(side=tk.LEFT, padx=2)
        ttk.Button(tpl_bar, text="另存为 YAML...", command=self.on_export_yaml).pack(side=tk.LEFT, padx=2)

        tree_frame = ttk.Frame(parent)
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=4)
        self.tree_stages = ttk.Treeview(tree_frame, columns=self.STAGE_COLS, show="headings", height=16)
        headers = [
            ("name", "阶段名称", 125),
            ("description", "说明", 140),
            ("uart_cmd", "串口指令", 135),
            ("start_trigger", "开始触发", 70),
            ("start_uart_regex", "开始正则", 75),
            ("settle_time_s", "稳定(s)", 55),
            ("duration_s", "采样(s)", 55),
            ("stop_trigger", "停止触发", 70),
            ("stop_uart_regex", "停止正则", 75),
            ("expected_avg_mA", "预期(mA)", 68),
        ]
        for col_id, text, w in headers:
            self.tree_stages.heading(col_id, text=text)
            self.tree_stages.column(col_id, width=w, anchor=tk.W)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree_stages.yview)
        hsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree_stages.xview)
        self.tree_stages.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree_stages.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        # 绑定双击单元格直接编辑
        self.tree_stages.bind("<Double-1>", self._on_tree_double_click)

        btn_bar = ttk.Frame(parent)
        btn_bar.pack(fill=tk.X, pady=2)
        ttk.Button(btn_bar, text="+ 添加阶段...", command=self.add_stage_dialog).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="✎ 编辑选中阶段...", command=self.edit_selected_stage_dialog).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="复制阶段", command=self.duplicate_selected_stage).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="- 删除选中阶段", command=self.delete_selected_stage).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="清空阶段", command=self.clear_all_stages).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="↑ 上移", width=6, command=lambda: self.move_selected_stage(-1)).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_bar, text="↓ 下移", width=6, command=lambda: self.move_selected_stage(1)).pack(side=tk.LEFT, padx=2)

    def _on_tree_double_click(self, event: tk.Event) -> None:
        """双击阶段表格任意单元格时，在该单元格位置直接弹出输入框或下拉框进行原地编辑。"""
        if self._inline_editor is not None:
            try:
                self._inline_editor.destroy()
            except Exception:
                pass
            self._inline_editor = None

        region = self.tree_stages.identify("region", event.x, event.y)
        if region != "cell":
            return

        row_id = self.tree_stages.identify_row(event.y)
        col_id = self.tree_stages.identify_column(event.x)
        if not row_id or not col_id:
            return

        col_idx = int(col_id.replace("#", "")) - 1
        if col_idx < 0 or col_idx >= len(self.STAGE_COLS):
            return

        bbox = self.tree_stages.bbox(row_id, col_id)
        if not bbox:
            return
        x, y, width, height = bbox
        current_values = list(self.tree_stages.item(row_id, "values"))
        cur_val = str(current_values[col_idx]) if col_idx < len(current_values) else ""

        col_name = self.STAGE_COLS[col_idx]
        var_edit = tk.StringVar(value=cur_val)

        if col_name == "start_trigger":
            editor: tk.Widget = ttk.Combobox(
                self.tree_stages,
                textvariable=var_edit,
                values=["immediate", "uart_regex", "gpi_high", "gpi_low"],
                state="readonly",
            )
        elif col_name == "stop_trigger":
            editor = ttk.Combobox(
                self.tree_stages,
                textvariable=var_edit,
                values=["duration", "uart_regex", "gpi_high", "gpi_low"],
                state="readonly",
            )
        elif col_name == "uart_cmd":
            editor = ttk.Combobox(
                self.tree_stages,
                textvariable=var_edit,
                values=[""] + list(DEMO_CMD_REFERENCE_MA.keys()),
            )
        else:
            editor = ttk.Entry(self.tree_stages, textvariable=var_edit)

        editor.place(x=x, y=y, width=max(80, width), height=max(22, height))
        editor.focus_set()
        if isinstance(editor, ttk.Entry):
            editor.select_range(0, tk.END)

        self._inline_editor = editor
        committed = False

        def _commit(_evt=None) -> None:
            nonlocal committed
            if committed:
                return
            committed = True
            new_val = var_edit.get().strip()
            vals = list(self.tree_stages.item(row_id, "values"))
            if col_idx < len(vals):
                vals[col_idx] = new_val
                # 若修改的是串口指令且命中示例预设，且参考电流尚未填写时自动填充
                if col_name == "uart_cmd" and new_val in DEMO_CMD_REFERENCE_MA and not str(vals[9]).strip():
                    vals[9] = str(DEMO_CMD_REFERENCE_MA[new_val])
                self.tree_stages.item(row_id, values=tuple(vals))
            try:
                editor.destroy()
            except Exception:
                pass
            self._inline_editor = None

        def _cancel(_evt=None) -> None:
            nonlocal committed
            committed = True
            try:
                editor.destroy()
            except Exception:
                pass
            self._inline_editor = None

        editor.bind("<Return>", _commit)
        editor.bind("<FocusOut>", _commit)
        editor.bind("<<ComboboxSelected>>", _commit)
        editor.bind("<Escape>", _cancel)

    def _build_right_panel(self, parent: ttk.Frame) -> None:
        wave_box = ttk.LabelFrame(parent, text="实时电流曲线监控 (mA)", padding=6)
        wave_box.pack(fill=tk.BOTH, expand=True, pady=(0, 4))

        kpi_bar = ttk.Frame(wave_box)
        kpi_bar.pack(fill=tk.X, pady=(0, 4))
        self.var_kpi_stage = tk.StringVar(value="当前阶段: 等待开始")
        self.var_kpi_avg = tk.StringVar(value="平均电流: 0.000 mA")
        self.var_kpi_max = tk.StringVar(value="最大电流: 0.000 mA")
        self.var_kpi_min = tk.StringVar(value="最小电流: 0.000 mA")
        self.var_kpi_energy = tk.StringVar(value="阶段能耗: 0.00000 mWh")

        for v in (self.var_kpi_stage, self.var_kpi_avg, self.var_kpi_max, self.var_kpi_min, self.var_kpi_energy):
            lbl = ttk.Label(kpi_bar, textvariable=v, font=("Microsoft YaHei", 9, "bold"), padding=(6, 2))
            lbl.pack(side=tk.LEFT, padx=6)

        self.canvas_wave = tk.Canvas(wave_box, bg="#111827", height=230, highlightthickness=0)
        self.canvas_wave.pack(fill=tk.BOTH, expand=True)

        notebook = ttk.Notebook(parent)
        notebook.pack(fill=tk.BOTH, expand=True)

        # Tab 1: 分阶段实测结果
        tab_res = ttk.Frame(notebook, padding=4)
        notebook.add(tab_res, text="1. 分阶段实测结果表 (双击行用 Joulescope 看波形)")
        m_cols = ("round", "fw", "idx", "name", "avg_i", "max_i", "min_i", "volt", "pwr", "mah", "mwh", "exp", "dev", "status")
        self.tree_metrics = ttk.Treeview(tab_res, columns=m_cols, show="headings", height=10)
        self.tree_metrics.bind("<Double-1>", self._on_metrics_double_click)
        m_headers = [
            ("round", "轮次", 45),
            ("fw", "固件版本", 105),
            ("idx", "序号", 45),
            ("name", "阶段名称", 140),
            ("avg_i", "平均(mA)", 78),
            ("max_i", "最大(mA)", 78),
            ("min_i", "最小(mA)", 78),
            ("volt", "电压(V)", 65),
            ("pwr", "功率(mW)", 78),
            ("mah", "电荷(mAh)", 85),
            ("mwh", "能耗(mWh)", 85),
            ("exp", "预期(mA)", 75),
            ("dev", "偏差(%)", 68),
            ("status", "状态", 55),
        ]
        for cid, txt, w in m_headers:
            self.tree_metrics.heading(cid, text=txt)
            self.tree_metrics.column(cid, width=w, anchor=tk.CENTER)
        self.tree_metrics.pack(fill=tk.BOTH, expand=True)

        # Tab 2: 串口日志
        tab_uart = ttk.Frame(notebook, padding=4)
        notebook.add(tab_uart, text="2. ESP32 串口日志终端")
        self.txt_log = tk.Text(tab_uart, height=10, bg="#0F172A", fg="#E2E8F0", font=("Consolas", 9))
        self.txt_log.pack(fill=tk.BOTH, expand=True)

        # Tab 3: 多固件对比
        tab_cmp = ttk.Frame(notebook, padding=4)
        notebook.add(tab_cmp, text="3. 多轮汇总与多固件版本对比")
        cmp_bar = ttk.Frame(tab_cmp)
        cmp_bar.pack(fill=tk.X, pady=3)
        ttk.Button(cmp_bar, text="扫描 results 历史会话", command=self.scan_results_for_comparison).pack(side=tk.LEFT, padx=3)
        ttk.Button(cmp_bar, text="导出多固件对比 Excel 报告", command=self.on_export_comparison_excel).pack(side=tk.LEFT, padx=3)

        c_cols = ("stage", "base_fw", "base_ma", "compare_detail")
        self.tree_cmp = ttk.Treeview(tab_cmp, columns=c_cols, show="headings", height=9)
        self.tree_cmp.heading("stage", text="阶段名称")
        self.tree_cmp.heading("base_fw", text="基准固件")
        self.tree_cmp.heading("base_ma", text="基准平均电流(mA)")
        self.tree_cmp.heading("compare_detail", text="对比固件版本电流与变化率")
        self.tree_cmp.column("stage", width=160)
        self.tree_cmp.column("base_fw", width=120)
        self.tree_cmp.column("base_ma", width=120)
        self.tree_cmp.column("compare_detail", width=360)
        self.tree_cmp.pack(fill=tk.BOTH, expand=True)

    def scan_hardware(self) -> None:
        devs = JS220Controller.scan_devices(include_mock=self.var_mock.get())
        self._detected_devices = devs
        if not devs:
            self.cmb_device["values"] = ["未检测到实体 JS220 (请勾选模拟设备模式)"]
            self.cmb_device.current(0)
            self.var_status.set("未检测到实体 Joulescope JS220 设备，请检查 USB 连接或勾选“模拟设备模式 (Mock)”。")
        else:
            self.cmb_device["values"] = [f"{d.model} | SN: {d.serial_number}" for d in devs]
            self.cmb_device.current(0)
            first = devs[0]
            self.var_status.set(f"已自动识别 Joulescope 设备: {first.display_name} (驱动版本: {first.driver_version})")

    def refresh_serial_ports(self) -> None:
        ports = [p["port"] for p in Esp32SerialController.list_ports(include_mock=True)]
        self.cmb_port["values"] = ["AUTO"] + ports

    def refresh_project_list(self, select_path: Optional[Path] = None, unsaved_label: Optional[str] = None) -> None:
        """重新扫描 configs 目录下的所有 YAML 工程并同步下拉选择框。"""
        configs_dir = self.base_dir / "configs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        self._project_entries = TestSessionConfig.list_config_projects(configs_dir)
        labels = [label for label, _ in self._project_entries]
        self.cmb_project["values"] = labels

        target_path = select_path if select_path is not None else self._current_config_path
        if unsaved_label is not None:
            self.var_project.set(unsaved_label)
            return

        if target_path is not None:
            try:
                resolved_target = target_path.resolve()
            except Exception:
                resolved_target = target_path
            for idx, (label, path) in enumerate(self._project_entries):
                try:
                    same = path.resolve() == resolved_target
                except Exception:
                    same = path == target_path
                if same:
                    self.cmb_project.current(idx)
                    self.var_project.set(label)
                    return
            self.var_project.set(f"[外部配置] {target_path.name}")
        elif labels and not self.var_project.get():
            self.cmb_project.current(0)

    def _on_project_selected(self, _event=None) -> None:
        idx = self.cmb_project.current()
        if 0 <= idx < len(self._project_entries):
            _, path = self._project_entries[idx]
            self.load_config_from_file(path)

    def apply_config_to_ui(self, cfg: TestSessionConfig) -> None:
        self.var_session_name.set(cfg.session_name)
        self.var_fw.set(cfg.firmware_version)
        self.var_rounds.set(cfg.rounds)
        self.var_rdelay.set(cfg.inter_round_delay_s)
        self.var_mock.set(cfg.use_mock_device)
        self.var_mode.set(cfg.sampling.mode)
        self.var_sr.set(str(cfg.sampling.sample_rate))
        self.var_ds.set(str(cfg.sampling.downsample_hz))
        self.var_irange.set(cfg.sampling.current_range)
        self.var_vrange.set(cfg.sampling.voltage_range)
        self.var_save_jls.set(bool(cfg.sampling.save_jls))
        self._refresh_jls_toggle_ui()
        self.var_serial_en.set(cfg.serial.enabled)
        self.var_port.set(cfg.serial.port)
        self.var_baud.set(str(cfg.serial.baudrate))
        self.var_reset.set(cfg.serial.reset_before_round)

        for item in self.tree_stages.get_children():
            self.tree_stages.delete(item)
        for st in cfg.stages:
            self._insert_stage_row(st)

    def load_config_from_file(self, path: Path) -> None:
        try:
            cfg = TestSessionConfig.load_yaml(path)
        except Exception as exc:
            messagebox.showerror("加载配置失败", f"无法解析配置文件 {path}:\n{exc}")
            return

        self.apply_config_to_ui(cfg)
        self._current_config_path = path if path.suffix.lower() in (".yaml", ".yml") else None
        self.refresh_project_list(
            select_path=path if self._current_config_path is not None else None,
            unsaved_label=None if self._current_config_path is not None else f"[已导入 TXT] {path.name}",
        )
        self.scan_hardware()
        self.var_status.set(f"已加载工程配置: {path.name} (共 {len(cfg.stages)} 个测试阶段)")

    def new_empty_project_dialog(self) -> None:
        """手动新建一个空白测试工程（清空阶段列表，保留当前硬件与采样连接参数）。"""
        configs_dir = self.base_dir / "configs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        dlg = NewProjectDialog(
            self.root,
            configs_dir=configs_dir,
            default_serial_enabled=bool(self.var_serial_en.get()),
        )
        self.root.wait_window(dlg)
        if dlg.result_payload is None:
            return

        payload = dlg.result_payload
        cur = self.collect_config()
        cur.serial.enabled = bool(payload["serial_enabled"])
        empty_cfg = TestSessionConfig.create_empty(
            session_name=payload["session_name"],
            firmware_version=payload["firmware_version"],
            rounds=payload["rounds"],
            inter_round_delay_s=payload["inter_round_delay_s"],
            sampling=cur.sampling,
            serial=cur.serial,
            use_mock_device=cur.use_mock_device,
            device_serial_filter=cur.device_serial_filter,
        )
        self.apply_config_to_ui(empty_cfg)

        save_path: Optional[Path] = payload.get("save_path")
        if payload.get("save_to_configs") and save_path is not None:
            empty_cfg.save_yaml(save_path)
            self._current_config_path = save_path
            self.refresh_project_list(select_path=save_path)
            self.var_status.set(
                f"已创建并保存空工程: {empty_cfg.session_name} -> configs/{save_path.name}（请点击「+ 添加阶段...」手动添加测试阶段）"
            )
        else:
            self._current_config_path = None
            self.refresh_project_list(unsaved_label=f"[未保存空工程] {empty_cfg.session_name}")
            self.var_status.set(
                f"已创建空工程: {empty_cfg.session_name}（共 0 个阶段，可点击「+ 添加阶段...」添加阶段后点击「保存工程」）"
            )

    def _insert_stage_row(self, st: TestStage, select_and_scroll: bool = False) -> str:
        item_id = self.tree_stages.insert(
            "",
            tk.END,
            values=(
                st.name,
                st.description,
                st.uart_cmd,
                st.start_trigger,
                st.start_uart_regex,
                st.settle_time_s,
                st.duration_s,
                st.stop_trigger,
                st.stop_uart_regex,
                "" if st.expected_avg_mA is None else st.expected_avg_mA,
            ),
        )
        if select_and_scroll:
            self.tree_stages.selection_set(item_id)
            self.tree_stages.focus(item_id)
            self.tree_stages.see(item_id)
        return item_id

    def _row_to_stage(self, row_id: str) -> TestStage:
        vals = self.tree_stages.item(row_id, "values")
        exp_str = str(vals[9]).strip() if len(vals) > 9 else ""
        return TestStage(
            name=str(vals[0]),
            description=str(vals[1]),
            uart_cmd=str(vals[2]),
            start_trigger=str(vals[3]) or "immediate",
            start_uart_regex=str(vals[4]),
            settle_time_s=float(vals[5] or 0.5),
            duration_s=float(vals[6] or 3.0),
            stop_trigger=str(vals[7]) or "duration",
            stop_uart_regex=str(vals[8]),
            expected_avg_mA=float(exp_str) if exp_str else None,
        )

    def collect_config(self) -> TestSessionConfig:
        stages: List[TestStage] = [
            self._row_to_stage(row_id) for row_id in self.tree_stages.get_children()
        ]
        sn_filter = ""
        sel_idx = self.cmb_device.current()
        if 0 <= sel_idx < len(self._detected_devices):
            sn_filter = self._detected_devices[sel_idx].serial_number

        return TestSessionConfig(
            session_name=self.var_session_name.get().strip() or "ESP32_Power_Test",
            firmware_version=self.var_fw.get().strip() or "v1.0.0",
            rounds=int(self.var_rounds.get()),
            inter_round_delay_s=float(self.var_rdelay.get()),
            output_dir="results",
            use_mock_device=bool(self.var_mock.get()),
            device_serial_filter=sn_filter,
            sampling=SamplingConfig(
                mode=self.var_mode.get(),
                sample_rate=int(self.var_sr.get() or 100000),
                downsample_hz=int(self.var_ds.get() or 1000),
                current_range=self.var_irange.get(),
                voltage_range=self.var_vrange.get(),
                save_jls=bool(self.var_save_jls.get()),
            ),
            serial=SerialConfig(
                enabled=bool(self.var_serial_en.get()),
                port=self.var_port.get().strip() or "AUTO",
                baudrate=int(self.var_baud.get() or 115200),
                reset_before_round=bool(self.var_reset.get()),
            ),
            stages=stages,
        )

    def add_stage_dialog(self) -> None:
        """弹出阶段参数配置对话框，填写后添加到阶段列表并自动滚动选中。"""
        idx = len(self.tree_stages.get_children()) + 1
        default_st = TestStage(
            name=f"Stage_{idx}",
            description="",
            uart_cmd="",
            start_trigger="immediate",
            start_uart_regex="",
            settle_time_s=0.5,
            duration_s=3.0,
            stop_trigger="duration",
            stop_uart_regex="",
            expected_avg_mA=None,
        )
        dlg = StageEditDialog(self.root, title=f"添加测试阶段 (Stage_{idx})", initial_stage=default_st)
        self.root.wait_window(dlg)
        if dlg.result_stage is not None:
            self._insert_stage_row(dlg.result_stage, select_and_scroll=True)
            self.var_status.set(f"已添加阶段: {dlg.result_stage.name}")

    def edit_selected_stage_dialog(self) -> None:
        """弹出对话框编辑当前选中的测试阶段。"""
        sel = self.tree_stages.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中点击选中一个测试阶段（或直接双击任意单元格原地修改）。")
            return
        row_id = sel[0]
        cur_st = self._row_to_stage(row_id)
        dlg = StageEditDialog(self.root, title=f"编辑测试阶段: {cur_st.name}", initial_stage=cur_st)
        self.root.wait_window(dlg)
        if dlg.result_stage is not None:
            st = dlg.result_stage
            self.tree_stages.item(
                row_id,
                values=(
                    st.name,
                    st.description,
                    st.uart_cmd,
                    st.start_trigger,
                    st.start_uart_regex,
                    st.settle_time_s,
                    st.duration_s,
                    st.stop_trigger,
                    st.stop_uart_regex,
                    "" if st.expected_avg_mA is None else st.expected_avg_mA,
                ),
            )
            self.var_status.set(f"已更新阶段: {st.name}")

    def duplicate_selected_stage(self) -> None:
        sel = self.tree_stages.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中要复制的测试阶段。")
            return
        st = self._row_to_stage(sel[0])
        st.name = f"{st.name}_copy"
        self._insert_stage_row(st, select_and_scroll=True)

    def delete_selected_stage(self) -> None:
        for sel in self.tree_stages.selection():
            self.tree_stages.delete(sel)

    def clear_all_stages(self) -> None:
        children = self.tree_stages.get_children()
        if not children:
            return
        if not messagebox.askyesno("确认清空", f"确定要清空当前工程中的全部 {len(children)} 个测试阶段吗？"):
            return
        for item in children:
            self.tree_stages.delete(item)
        self.var_status.set("已清空当前工程的全部测试阶段。")

    def move_selected_stage(self, direction: int) -> None:
        sel = self.tree_stages.selection()
        if not sel:
            return
        row_id = sel[0]
        children = list(self.tree_stages.get_children())
        idx = children.index(row_id)
        target_idx = idx + direction
        if 0 <= target_idx < len(children):
            self.tree_stages.move(row_id, "", target_idx)
            self.tree_stages.see(row_id)

    def on_import_yaml(self) -> None:
        p = filedialog.askopenfilename(
            initialdir=str(self.base_dir / "configs"),
            filetypes=[
                ("测试配置 / 文本记录 (*.yaml;*.yml;*.txt)", "*.yaml *.yml *.txt"),
                ("YAML 配置", "*.yaml *.yml"),
                ("TXT 测试列表 (*.txt)", "*.txt"),
            ],
        )
        if p:
            self.load_config_from_file(Path(p))

    def on_save_project(self) -> None:
        """直接保存当前工程到其关联的 YAML 文件；若尚未保存过则弹出另存为对话框。"""
        if self._current_config_path is not None and self._current_config_path.suffix.lower() in (".yaml", ".yml"):
            cfg = self.collect_config()
            cfg.save_yaml(self._current_config_path)
            self.refresh_project_list(select_path=self._current_config_path)
            self.var_status.set(f"已保存工程配置至: {self._current_config_path} (共 {len(cfg.stages)} 个阶段)")
        else:
            self.on_export_yaml()

    def on_export_yaml(self) -> None:
        default_fname = f"{TestSessionConfig.safe_config_stem(self.var_session_name.get())}.yaml"
        p = filedialog.asksaveasfilename(
            initialdir=str(self.base_dir / "configs"),
            initialfile=default_fname,
            defaultextension=".yaml",
            filetypes=[("YAML", "*.yaml *.yml")],
        )
        if p:
            target = Path(p)
            cfg = self.collect_config()
            cfg.save_yaml(target)
            self._current_config_path = target
            self.refresh_project_list(select_path=target)
            self.var_status.set(f"已保存 YAML 工程配置至: {target} (共 {len(cfg.stages)} 个阶段)")

    def start_automation_test(self) -> None:
        cfg = self.collect_config()
        if not cfg.stages:
            messagebox.showwarning("提示", "请至少保留 1 个测试阶段。")
            return
        if not cfg.use_mock_device and not any(not d.is_mock for d in self._detected_devices):
            if messagebox.askyesno("未检测到实体 JS220", "当前未连接实体 JS220，是否立即启用“模拟设备模式 (Mock)”运行测试？"):
                self.var_mock.set(True)
                cfg.use_mock_device = True
            else:
                return

        for item in self.tree_metrics.get_children():
            self.tree_metrics.delete(item)
        self._stage_metrics_map.clear()
        self._wave_pts.clear()
        self._wave_t0 = None
        self.progress["maximum"] = max(1, cfg.rounds * len(cfg.stages))
        self.progress["value"] = 0
        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)

        self._orchestrator = TestOrchestrator()
        self._orchestrator.on_status = lambda msg: self.root.after(0, self._ui_status, msg)
        self._orchestrator.on_stage_start = lambda r, s, st: self.root.after(0, self._ui_stage_start, r, s, st)
        self._orchestrator.on_sample_chunk = lambda r, s, name, chk: self.root.after(0, self._ui_chunk, chk)
        self._orchestrator.on_stage_complete = lambda m: self.root.after(0, self._ui_stage_done, m)
        self._orchestrator.on_serial_log = lambda line: self.root.after(0, self._ui_log, line)
        self._orchestrator.on_progress = lambda cur, tot: self.root.after(0, self._ui_prog, cur, tot)

        def _bg() -> None:
            try:
                res = self._orchestrator.run_session(cfg, base_dir=self.base_dir)
                self.root.after(0, self._ui_finished, res)
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("运行异常", str(exc)))
                self.root.after(0, lambda: self.btn_start.config(state=tk.NORMAL))
                self.root.after(0, lambda: self.btn_stop.config(state=tk.DISABLED))

        self._worker_thread = threading.Thread(target=_bg, daemon=True)
        self._worker_thread.start()

    def stop_automation_test(self) -> None:
        if self._orchestrator:
            self._orchestrator.stop()

    def _ui_status(self, msg: str) -> None:
        self.var_status.set(msg)
        self._ui_log(f"[ENGINE] {msg}")

    def _ui_log(self, line: str) -> None:
        self.txt_log.insert(tk.END, line + "\n")
        self.txt_log.see(tk.END)

    def _ui_stage_start(self, r: int, s: int, st: TestStage) -> None:
        self._stage_samples.clear()
        self.var_kpi_stage.set(f"当前阶段: R{r}-S{s} {st.name}")

    def _ui_chunk(self, chunk: SampleChunk) -> None:
        ts = list(chunk.timestamps_s)
        cur = list(chunk.current_mA)
        if not ts:
            return
        if self._wave_t0 is None:
            self._wave_t0 = ts[0]
        for t, c in zip(ts, cur):
            self._wave_pts.append((t - self._wave_t0, c))
        if len(self._wave_pts) > 600:
            self._wave_pts = self._wave_pts[-600:]
        self._stage_samples.extend(cur)

        avg_i = sum(self._stage_samples) / len(self._stage_samples)
        self.var_kpi_avg.set(f"平均电流: {avg_i:.3f} mA")
        self.var_kpi_max.set(f"最大电流: {max(self._stage_samples):.3f} mA")
        self.var_kpi_min.set(f"最小电流: {min(self._stage_samples):.3f} mA")
        self._redraw_canvas()

    def _redraw_canvas(self) -> None:
        c = self.canvas_wave
        c.delete("all")
        w = max(100, c.winfo_width())
        h = max(80, c.winfo_height())
        if len(self._wave_pts) < 2:
            return
        xs = [p[0] for p in self._wave_pts]
        ys = [p[1] for p in self._wave_pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        span_x = max(1e-3, max_x - min_x)
        span_y = max(1.0, (max_y - min_y) * 1.2)
        base_y = min_y - span_y * 0.1

        coords: List[float] = []
        for xv, yv in self._wave_pts:
            px = 20 + ((xv - min_x) / span_x) * (w - 40)
            py = (h - 20) - ((yv - base_y) / span_y) * (h - 40)
            coords.extend([px, py])
        if len(coords) >= 4:
            c.create_line(*coords, fill="#38BDF8", width=2)

    def _ui_stage_done(self, m: StageMetrics) -> None:
        self.var_kpi_energy.set(f"阶段能耗: {m.energy_mWh:.5f} mWh")
        row_id = self.tree_metrics.insert(
            "",
            tk.END,
            values=(
                m.round_idx,
                m.firmware_version,
                m.stage_idx,
                m.stage_name,
                f"{m.avg_current_mA:.4f}",
                f"{m.max_current_mA:.4f}",
                f"{m.min_current_mA:.4f}",
                f"{m.avg_voltage_V:.3f}",
                f"{m.avg_power_mW:.3f}",
                f"{m.charge_mAh:.6f}",
                f"{m.energy_mWh:.6f}",
                "—" if m.expected_avg_mA is None else f"{m.expected_avg_mA:.3f}",
                "—" if m.deviation_pct is None else f"{m.deviation_pct:+.2f}%",
                m.pass_status,
            ),
        )
        self._stage_metrics_map[row_id] = m

    def _ui_prog(self, cur: int, tot: int) -> None:
        self.progress["maximum"] = max(1, tot)
        self.progress["value"] = cur

    def _ui_finished(self, res: TestSessionResult) -> None:
        self.btn_start.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)
        self._latest_result = res
        self.scan_results_for_comparison()
        jls_msg = (
            f"\n\n• 全流程 JLS 波形 (可直接用 Joulescope 打开):\n{res.full_jls_path}\n"
            f"• 分阶段 JLS 目录:\n{Path(res.session_dir) / 'jls'}"
            if res.full_jls_path
            else "\n\n• JLS 波形录制: 已关闭"
        )
        messagebox.showinfo(
            "测试完成",
            f"测试已完成！\n\n• Excel 汇总报告:\n{res.excel_report_path}{jls_msg}",
        )

    def scan_results_for_comparison(self) -> None:
        res_dir = self.base_dir / "results"
        if not res_dir.exists():
            return
        self._comparison_sessions = [
            TestSessionResult.load_json(p) for p in sorted(res_dir.glob("*/session_summary.json"))
        ]
        for item in self.tree_cmp.get_children():
            self.tree_cmp.delete(item)
        if not self._comparison_sessions:
            return
        rows = PowerAnalyzer.compare_firmwares(self._comparison_sessions, baseline_index=0)
        for r in rows:
            details = [
                f"{fw['firmware_version']}: {fw['avg_current_mA']:.3f}mA ({fw['delta_pct']:+.2f}%)"
                for fw in r["firmwares"][1:]
                if fw["avg_current_mA"] is not None
            ]
            self.tree_cmp.insert(
                "",
                tk.END,
                values=(
                    r["stage_name"],
                    r["baseline_firmware"],
                    f"{r['baseline_avg_mA']:.4f}" if r["baseline_avg_mA"] is not None else "—",
                    " | ".join(details) if details else "仅单个基准版本",
                ),
            )

    def on_export_comparison_excel(self) -> None:
        if not self._comparison_sessions:
            messagebox.showinfo("提示", "暂无可对比的历史会话。")
            return
        p = filedialog.asksaveasfilename(
            initialdir=str(self.base_dir / "results"),
            initialfile="ESP32_多固件版本对比汇总报告.xlsx",
            defaultextension=".xlsx",
            filetypes=[("Excel", "*.xlsx")],
        )
        if p:
            out = TestReporter.generate_excel_report(
                session_dir=Path(p).parent,
                primary_session=self._comparison_sessions[0],
                comparison_sessions=self._comparison_sessions,
                report_filename=Path(p).name,
            )
            messagebox.showinfo("导出成功", f"已导出对比报告:\n{out}")

    def _toggle_save_jls(self) -> None:
        new_state = not self.var_save_jls.get()
        self.var_save_jls.set(new_state)
        self._refresh_jls_toggle_ui()
        if new_state:
            self.var_status.set("已开启 JLS 波形同步录制：测试时将自动生成可导入官方 Joulescope 的 .jls 文件。")
        else:
            self.var_status.set("已关闭 JLS 波形同步录制：本次测试仅生成 CSV / PNG / Excel 报告。")

    def _refresh_jls_toggle_ui(self) -> None:
        if self.var_save_jls.get():
            self.btn_jls_toggle.config(
                text="● 已开启 (ON) | 同步录制 .jls 波形",
                bg="#16A34A",
                activebackground="#15803D",
            )
        else:
            self.btn_jls_toggle.config(
                text="○ 已关闭 (OFF) | 不录制 .jls 波形",
                bg="#64748B",
                activebackground="#475569",
            )

    def _on_metrics_double_click(self, event: tk.Event) -> None:
        row_id = self.tree_metrics.identify_row(event.y)
        if not row_id or row_id not in self._stage_metrics_map:
            return
        m = self._stage_metrics_map[row_id]
        if not m.jls_file:
            messagebox.showinfo(
                "提示",
                f"阶段 [{m.stage_name}] 未生成对应的 .jls 波形文件（请确认顶部“同步录制 .jls 波形”开关处于开启状态）。",
            )
            return

        candidate: Optional[Path] = None
        if self._latest_result and self._latest_result.session_dir:
            p = Path(self._latest_result.session_dir) / m.jls_file
            if p.exists():
                candidate = p
        if candidate is None:
            res_dir = self.base_dir / "results"
            matches = sorted(res_dir.glob(f"*/{Path(m.jls_file).as_posix()}"), reverse=True)
            if matches:
                candidate = matches[0]

        if candidate is None or not candidate.exists():
            messagebox.showwarning("提示", f"未找到阶段 .jls 文件: {m.jls_file}")
            return

        ok, msg = open_jls_in_viewer(candidate)
        self.var_status.set(msg.replace("\n", " "))
        if not ok:
            messagebox.showinfo("打开 JLS 波形", msg)

    def open_latest_jls(self) -> None:
        target: Optional[Path] = None
        if self._latest_result and self._latest_result.full_jls_path:
            p = Path(self._latest_result.full_jls_path)
            if p.exists():
                target = p

        if target is None:
            for sess in reversed(self._comparison_sessions):
                if sess.full_jls_path and Path(sess.full_jls_path).exists():
                    target = Path(sess.full_jls_path)
                    break

        if target is None:
            res_dir = self.base_dir / "results"
            if res_dir.exists():
                jls_files = sorted(res_dir.glob("*/*.jls"), reverse=True)
                if jls_files:
                    target = jls_files[0]

        if target is None:
            messagebox.showinfo(
                "提示",
                "尚未找到已生成的 .jls 波形文件。\n请保持顶部“同步录制 .jls 波形”处于开启状态并执行一次测试。",
            )
            return

        ok, msg = open_jls_in_viewer(target)
        self.var_status.set(msg.replace("\n", " "))
        if not ok:
            messagebox.showinfo("打开 JLS 波形", msg)

    def open_latest_excel(self) -> None:
        if self._latest_result and Path(self._latest_result.excel_report_path).exists():
            os.startfile(self._latest_result.excel_report_path)
            return
        for sess in reversed(self._comparison_sessions):
            if sess.excel_report_path and Path(sess.excel_report_path).exists():
                os.startfile(sess.excel_report_path)
                return
        messagebox.showinfo("提示", "尚未找到 Excel 报告，请先执行一次自动化测试。")

    def open_results_directory(self) -> None:
        d = self.base_dir / "results"
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(str(d))

    def run(self) -> int:
        self.root.mainloop()
        return 0
