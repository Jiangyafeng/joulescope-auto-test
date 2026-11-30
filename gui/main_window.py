"""
Joulescope JS220 ESP32 自动化功耗测试平台 - 桌面可视化主界面 (PySide6 + PyQtGraph)。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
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
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

try:
    import pyqtgraph as pg

    HAS_PYQTGRAPH = True
except ImportError:
    pg = None
    HAS_PYQTGRAPH = False

from core.analyzer import PowerAnalyzer
from core.dut_serial import Esp32SerialController
from core.jls_recorder import open_jls_in_viewer
from core.js220_driver import JS220Controller, SampleChunk
from core.models import (
    DeviceInfo,
    SamplingConfig,
    SerialConfig,
    StageMetrics,
    TestSessionConfig,
    TestSessionResult,
    TestStage,
)
from core.reporter import TestReporter
from gui.workers import TestRunnerWorker


class NewProjectDialog(QDialog):
    """新建空白测试工程对话框（不依赖内置预设，可手动添加阶段并可选保存至 configs 目录）。"""

    def __init__(
        self,
        configs_dir: Path,
        default_serial_enabled: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建空工程")
        self.setMinimumWidth(460)
        self.configs_dir = configs_dir
        self.result_payload: Optional[Dict[str, object]] = None

        layout = QVBoxLayout(self)
        form = QFormLayout()

        default_name = TestSessionConfig.suggest_unique_project_name(configs_dir, "Custom_Power_Test")
        self.edt_name = QLineEdit(default_name)
        self.edt_name.selectAll()
        self.edt_fw = QLineEdit("v1.0.0")

        self.spn_rounds = QSpinBox()
        self.spn_rounds.setRange(1, 500)
        self.spn_rounds.setValue(1)

        self.spn_delay = QDoubleSpinBox()
        self.spn_delay.setRange(0.0, 300.0)
        self.spn_delay.setSingleStep(0.5)
        self.spn_delay.setValue(1.0)

        form.addRow("工程 / 任务名称 *:", self.edt_name)
        form.addRow("固件版本号:", self.edt_fw)
        form.addRow("测试轮数 (Rounds):", self.spn_rounds)
        form.addRow("轮间间隔 (s):", self.spn_delay)
        layout.addLayout(form)

        self.chk_serial_en = QCheckBox("启用 ESP32 串口联动")
        self.chk_serial_en.setChecked(default_serial_enabled)
        layout.addWidget(self.chk_serial_en)

        self.chk_save_now = QCheckBox("立即保存为空工程 YAML 文件到 configs/ 目录（方便后续直接切换）")
        self.chk_save_now.setChecked(True)
        layout.addWidget(self.chk_save_now)

        self.lbl_preview = QLabel("")
        self.lbl_preview.setStyleSheet("color: #475569;")
        layout.addWidget(self.lbl_preview)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("创建空工程")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.edt_name.textChanged.connect(self._update_preview)
        self.chk_save_now.toggled.connect(self._update_preview)
        self._update_preview()

    def _target_path(self) -> Path:
        stem = TestSessionConfig.safe_config_stem(self.edt_name.text())
        return self.configs_dir / f"{stem}.yaml"

    def _update_preview(self) -> None:
        if self.chk_save_now.isChecked():
            target = self._target_path()
            exists_hint = "（已存在，创建时将询问是否覆盖）" if target.exists() else ""
            self.lbl_preview.setText(f"将保存至: configs/{target.name} {exists_hint}")
        else:
            self.lbl_preview.setText("仅创建临时空工程（稍后可点击「保存工程」或「另存为 YAML...」保存）")

    def _on_accept(self) -> None:
        name = self.edt_name.text().strip()
        if not name:
            QMessageBox.warning(self, "提示", "工程 / 任务名称不能为空！")
            return

        save_now = self.chk_save_now.isChecked()
        save_path: Optional[Path] = None
        if save_now:
            target = self._target_path()
            if target.exists():
                ans = QMessageBox.question(
                    self,
                    "确认覆盖",
                    f"配置文件 configs/{target.name} 已存在，是否覆盖为空工程？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if ans != QMessageBox.Yes:
                    return
            save_path = target

        self.result_payload = {
            "session_name": name,
            "firmware_version": self.edt_fw.text().strip() or "v1.0.0",
            "rounds": self.spn_rounds.value(),
            "inter_round_delay_s": self.spn_delay.value(),
            "serial_enabled": self.chk_serial_en.isChecked(),
            "save_to_configs": save_now,
            "save_path": save_path,
        }
        self.accept()


class MainWindow(QMainWindow):
    """Joulescope JS220 ESP32 自动化功耗测试平台主窗口。"""

    STAGE_COLUMNS = [
        "阶段名称",
        "阶段说明",
        "串口指令 (uart_cmd)",
        "开始触发",
        "开始触发正则",
        "稳定等待(s)",
        "采样时长(s)",
        "停止触发",
        "停止触发正则",
        "参考电流(mA)",
    ]

    METRICS_COLUMNS = [
        "轮次",
        "固件版本",
        "阶段序号",
        "阶段名称",
        "平均电流(mA)",
        "最大电流(mA)",
        "最小电流(mA)",
        "标准差(mA)",
        "平均电压(V)",
        "平均功率(mW)",
        "电荷(mAh)",
        "能耗(mJ)",
        "能耗(mWh)",
        "参考值(mA)",
        "偏差(%)",
        "状态",
    ]

    def __init__(self, base_dir: Path) -> None:
        super().__init__()
        self.base_dir = base_dir
        self.setWindowTitle("Joulescope JS220 - ESP32 自动化功耗测试平台 (Windows)")
        self.resize(1460, 900)

        self._worker: Optional[TestRunnerWorker] = None
        self._detected_devices: List[DeviceInfo] = []
        self._latest_result: Optional[TestSessionResult] = None
        self._comparison_sessions: List[TestSessionResult] = []

        # 实时波形缓存
        self._wave_t: List[float] = []
        self._wave_i: List[float] = []
        self._wave_t0: Optional[float] = None
        self._current_stage_samples: List[float] = []
        self._stage_metrics_rows: List[StageMetrics] = []
        self._stage_regions = []
        self._current_config_path: Optional[Path] = None
        self._project_entries: List[Tuple[str, Path]] = []

        self._init_ui()
        self._apply_stylesheet()
        self.refresh_project_list()
        self.scan_hardware()
        self.refresh_serial_ports()

        default_yaml = self.base_dir / "configs" / "default_esp32_test.yaml"
        if default_yaml.exists():
            self.load_config_from_file(default_yaml)
        elif self._project_entries:
            self.load_config_from_file(self._project_entries[0][1])
        self.scan_results_for_comparison()

    def _init_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(10, 8, 10, 8)
        root_layout.setSpacing(8)

        # 1. 顶部硬件与采样参数配置栏
        root_layout.addWidget(self._build_top_hardware_bar())

        # 2. 中间主工作区 (左右分割：左侧阶段与任务编排，右侧实时波形与多页签分析)
        main_splitter = QSplitter(Qt.Horizontal)
        main_splitter.addWidget(self._build_left_stage_panel())
        main_splitter.addWidget(self._build_right_monitor_panel())
        main_splitter.setStretchFactor(0, 46)
        main_splitter.setStretchFactor(1, 54)
        root_layout.addWidget(main_splitter, stretch=1)

        # 3. 底部控制栏与状态栏
        root_layout.addWidget(self._build_bottom_action_bar())
        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪：请连接 Joulescope JS220 或勾选“模拟设备模式”开始测试。")

    def _build_top_hardware_bar(self) -> QWidget:
        box = QGroupBox("硬件连接与采样模式配置 (Joulescope JS220 & ESP32 UART)")
        grid = QGridLayout(box)
        grid.setContentsMargins(10, 10, 10, 8)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        # 第一行：JS220 设备识别、采样模式、采样率、量程
        grid.addWidget(QLabel("Joulescope 设备:"), 0, 0)
        self.cmb_device = QComboBox()
        self.cmb_device.setMinimumWidth(220)
        grid.addWidget(self.cmb_device, 0, 1)

        self.btn_scan_js = QPushButton("扫描 JS220")
        self.btn_scan_js.clicked.connect(self.scan_hardware)
        grid.addWidget(self.btn_scan_js, 0, 2)

        self.chk_mock = QCheckBox("模拟设备模式 (无硬件可跑)")
        self.chk_mock.toggled.connect(self._on_mock_toggled)
        grid.addWidget(self.chk_mock, 0, 3)

        grid.addWidget(QLabel("采样模式:"), 0, 4)
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItems(["stream (高速连续流)", "statistics (片上统计)"])
        grid.addWidget(self.cmb_mode, 0, 5)

        grid.addWidget(QLabel("硬件采样率:"), 0, 6)
        self.cmb_sample_rate = QComboBox()
        for rate in JS220Controller.SUPPORTED_STREAM_RATES:
            self.cmb_sample_rate.addItem(f"{rate:,} Hz", rate)
        self.cmb_sample_rate.setCurrentIndex(3)  # 默认 100,000 Hz
        grid.addWidget(self.cmb_sample_rate, 0, 7)

        grid.addWidget(QLabel("CSV存储频率:"), 0, 8)
        self.cmb_downsample = QComboBox()
        for ds in [10000, 5000, 2000, 1000, 500, 200, 100, 50]:
            self.cmb_downsample.addItem(f"{ds} Hz", ds)
        self.cmb_downsample.setCurrentIndex(3)  # 默认 1000 Hz
        grid.addWidget(self.cmb_downsample, 0, 9)

        # 第二行：量程、ESP32 串口、波特率、复位控制
        grid.addWidget(QLabel("电流量程 / 电压量程:"), 1, 0)
        range_layout = QHBoxLayout()
        self.cmb_i_range = QComboBox()
        self.cmb_i_range.addItems(JS220Controller.SUPPORTED_CURRENT_RANGES)
        self.cmb_v_range = QComboBox()
        self.cmb_v_range.addItems(JS220Controller.SUPPORTED_VOLTAGE_RANGES)
        range_layout.addWidget(self.cmb_i_range)
        range_layout.addWidget(self.cmb_v_range)
        grid.addLayout(range_layout, 1, 1)

        self.chk_serial_en = QCheckBox("启用 ESP32 串口联动")
        self.chk_serial_en.setChecked(True)
        grid.addWidget(self.chk_serial_en, 1, 2)

        grid.addWidget(QLabel("ESP32 串口:"), 1, 3)
        self.cmb_serial_port = QComboBox()
        self.cmb_serial_port.setEditable(True)
        self.cmb_serial_port.setMinimumWidth(150)
        grid.addWidget(self.cmb_serial_port, 1, 4, 1, 2)

        self.btn_scan_serial = QPushButton("刷新串口")
        self.btn_scan_serial.clicked.connect(self.refresh_serial_ports)
        grid.addWidget(self.btn_scan_serial, 1, 6)

        grid.addWidget(QLabel("波特率:"), 1, 7)
        self.cmb_baud = QComboBox()
        self.cmb_baud.addItems(["115200", "460800", "921600", "74880", "9600"])
        grid.addWidget(self.cmb_baud, 1, 8)

        self.chk_reset_round = QCheckBox("每轮前DTR复位ESP32")
        grid.addWidget(self.chk_reset_round, 1, 9)

        # 第三行：Joulescope (.jls) 波形回放录制开关旋钮（默认开启，可点击切换关闭）
        grid.addWidget(QLabel("Joulescope 波形回放:"), 2, 0)
        jls_row = QHBoxLayout()
        self.btn_jls_toggle = QPushButton("● 已开启 (ON) | 同步录制 .jls 波形")
        self.btn_jls_toggle.setCheckable(True)
        self.btn_jls_toggle.setChecked(True)
        self.btn_jls_toggle.setCursor(Qt.PointingHandCursor)
        self.btn_jls_toggle.toggled.connect(self._on_jls_toggle_changed)
        self._refresh_jls_toggle_style(True)
        jls_row.addWidget(self.btn_jls_toggle)

        lbl_jls_tip = QLabel(
            "默认开启：同步生成全流程与分阶段 .jls 原始电流波形，测完可直接导入官方 Joulescope 软件查看细节（点击开关可关闭）"
        )
        lbl_jls_tip.setStyleSheet("color: #475569; font-weight: normal;")
        jls_row.addWidget(lbl_jls_tip, stretch=1)
        grid.addLayout(jls_row, 2, 1, 1, 9)

        return box

    def _build_left_stage_panel(self) -> QWidget:
        panel = QGroupBox("测试任务参数与分阶段流程编排")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 10, 8, 8)
        layout.setSpacing(6)

        # 任务与固件版本配置行
        meta_grid = QGridLayout()
        meta_grid.addWidget(QLabel("任务名称:"), 0, 0)
        self.edt_session_name = QLineEdit("ESP32_ModemSleep_PowerTest")
        meta_grid.addWidget(self.edt_session_name, 0, 1)

        meta_grid.addWidget(QLabel("固件版本号:"), 0, 2)
        self.edt_firmware = QLineEdit("v1.0.0_baseline")
        self.edt_firmware.setPlaceholderText("例如 v1.0.0 或 v2.1.0_opt")
        meta_grid.addWidget(self.edt_firmware, 0, 3)

        meta_grid.addWidget(QLabel("测试轮数 (Rounds):"), 1, 0)
        self.spn_rounds = QSpinBox()
        self.spn_rounds.setRange(1, 500)
        self.spn_rounds.setValue(2)
        meta_grid.addWidget(self.spn_rounds, 1, 1)

        meta_grid.addWidget(QLabel("轮间间隔 (s):"), 1, 2)
        self.spn_round_delay = QDoubleSpinBox()
        self.spn_round_delay.setRange(0.0, 300.0)
        self.spn_round_delay.setValue(1.0)
        self.spn_round_delay.setSingleStep(0.5)
        meta_grid.addWidget(self.spn_round_delay, 1, 3)
        layout.addLayout(meta_grid)

        # 工程切换栏：动态扫描 configs/ 下所有 YAML 工程（内置预设 + 用户新建/保存的工程）
        proj_bar = QHBoxLayout()
        proj_bar.addWidget(QLabel("测试工程:"))
        self.cmb_project = QComboBox()
        self.cmb_project.currentIndexChanged.connect(self._on_project_selected)
        proj_bar.addWidget(self.cmb_project, stretch=1)

        btn_refresh_proj = QPushButton("刷新列表")
        btn_refresh_proj.clicked.connect(lambda: self.refresh_project_list())
        proj_bar.addWidget(btn_refresh_proj)
        layout.addLayout(proj_bar)

        # 工程操作工具栏：支持手动新建空工程、导入外部配置、保存当前工程、另存为 YAML
        cfg_bar = QHBoxLayout()
        btn_new_empty = QPushButton("+ 新建空工程")
        btn_new_empty.setStyleSheet(
            "QPushButton { background-color: #2563EB; color: white; font-weight: bold; padding: 4px 10px; border-radius: 4px; }"
            "QPushButton:hover { background-color: #1D4ED8; }"
        )
        btn_new_empty.clicked.connect(self.new_empty_project_dialog)
        btn_import_yaml = QPushButton("导入 YAML/TXT...")
        btn_import_yaml.clicked.connect(self.on_import_yaml)
        btn_save_proj = QPushButton("保存工程")
        btn_save_proj.clicked.connect(self.on_save_project)
        btn_export_yaml = QPushButton("另存为 YAML...")
        btn_export_yaml.clicked.connect(self.on_export_yaml)

        cfg_bar.addWidget(btn_new_empty)
        cfg_bar.addWidget(btn_import_yaml)
        cfg_bar.addWidget(btn_save_proj)
        cfg_bar.addWidget(btn_export_yaml)
        cfg_bar.addStretch()
        layout.addLayout(cfg_bar)

        # 阶段表格
        self.tbl_stages = QTableWidget(0, len(self.STAGE_COLUMNS))
        self.tbl_stages.setHorizontalHeaderLabels(self.STAGE_COLUMNS)
        self.tbl_stages.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_stages.setAlternatingRowColors(True)
        self.tbl_stages.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.tbl_stages.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.tbl_stages, stretch=1)

        # 阶段增删移动按钮栏
        stage_btn_bar = QHBoxLayout()
        btn_add_stage = QPushButton("+ 添加阶段")
        btn_add_stage.clicked.connect(self.add_stage_row)
        btn_del_stage = QPushButton("- 删除选中阶段")
        btn_del_stage.clicked.connect(self.remove_selected_stage)
        btn_clear_stages = QPushButton("清空阶段")
        btn_clear_stages.clicked.connect(self.clear_all_stages)
        btn_up = QPushButton("↑ 上移")
        btn_up.clicked.connect(lambda: self.move_selected_stage(-1))
        btn_down = QPushButton("↓ 下移")
        btn_down.clicked.connect(lambda: self.move_selected_stage(1))
        btn_batch_dur = QPushButton("批量设采样时长(3s)")
        btn_batch_dur.clicked.connect(lambda: self.batch_set_stage_duration(3.0))

        stage_btn_bar.addWidget(btn_add_stage)
        stage_btn_bar.addWidget(btn_del_stage)
        stage_btn_bar.addWidget(btn_clear_stages)
        stage_btn_bar.addWidget(btn_up)
        stage_btn_bar.addWidget(btn_down)
        stage_btn_bar.addWidget(btn_batch_dur)
        layout.addLayout(stage_btn_bar)

        return panel

    def _build_right_monitor_panel(self) -> QWidget:
        right_splitter = QSplitter(Qt.Vertical)

        # 上半部分：实时指标卡片 + 实时电流波形图
        wave_group = QGroupBox("实时电流曲线监控 (按测试阶段自动着色标定)")
        wave_layout = QVBoxLayout(wave_group)
        wave_layout.setContentsMargins(8, 10, 8, 8)
        wave_layout.setSpacing(6)

        # KPI 卡片栏
        kpi_layout = QHBoxLayout()
        self.lbl_kpi_stage = self._create_kpi_card("当前阶段", "等待开始")
        self.lbl_kpi_avg = self._create_kpi_card("阶段平均电流", "0.000 mA")
        self.lbl_kpi_max = self._create_kpi_card("阶段最大电流", "0.000 mA")
        self.lbl_kpi_min = self._create_kpi_card("阶段最小电流", "0.000 mA")
        self.lbl_kpi_volt = self._create_kpi_card("供电电压", "3.300 V")
        self.lbl_kpi_energy = self._create_kpi_card("阶段累计能耗", "0.00000 mWh")

        for card_widget in (
            self.lbl_kpi_stage[0],
            self.lbl_kpi_avg[0],
            self.lbl_kpi_max[0],
            self.lbl_kpi_min[0],
            self.lbl_kpi_volt[0],
            self.lbl_kpi_energy[0],
        ):
            kpi_layout.addWidget(card_widget)
        wave_layout.addLayout(kpi_layout)

        # 波形绘图组件
        if HAS_PYQTGRAPH:
            pg.setConfigOptions(antialias=True, background="#111827", foreground="#E5E7EB")
            self.plot_widget = pg.PlotWidget()
            self.plot_widget.setLabel("left", "电流 Current", units="mA")
            self.plot_widget.setLabel("bottom", "测试经过时间 Elapsed Time", units="s")
            self.plot_widget.showGrid(x=True, y=True, alpha=0.25)
            self.curve_current = self.plot_widget.plot(pen=pg.mkPen(color="#38BDF8", width=1.6), name="电流 (mA)")
            wave_layout.addWidget(self.plot_widget, stretch=1)
        else:
            self.plot_widget = None
            lbl_fallback = QLabel("未安装 pyqtgraph，实时高速波形已降级为阶段完成时自动绘制 PNG。")
            lbl_fallback.setAlignment(Qt.AlignCenter)
            wave_layout.addWidget(lbl_fallback, stretch=1)

        right_splitter.addWidget(wave_group)

        # 下半部分：多页签面板（1. 分阶段统计结果  2. ESP32 串口监控终端  3. 多轮汇总与多固件对比）
        self.tabs_bottom = QTabWidget()
        self.tabs_bottom.addTab(self._build_tab_stage_metrics(), "1. 分阶段实测结果表 (双击行用 Joulescope 看波形)")
        self.tabs_bottom.addTab(self._build_tab_serial_terminal(), "2. ESP32 串口日志与指令终端")
        self.tabs_bottom.addTab(self._build_tab_firmware_compare(), "3. 多轮汇总与不同固件版本对比")

        right_splitter.addWidget(self.tabs_bottom)
        right_splitter.setStretchFactor(0, 52)
        right_splitter.setStretchFactor(1, 48)
        return right_splitter

    def _build_tab_stage_metrics(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)

        self.tbl_metrics = QTableWidget(0, len(self.METRICS_COLUMNS))
        self.tbl_metrics.setHorizontalHeaderLabels(self.METRICS_COLUMNS)
        self.tbl_metrics.setAlternatingRowColors(True)
        self.tbl_metrics.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_metrics.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_metrics.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_metrics.cellDoubleClicked.connect(self._on_metrics_row_double_clicked)
        v.addWidget(self.tbl_metrics)
        return w

    def _build_tab_serial_terminal(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)

        self.txt_serial_log = QPlainTextEdit()
        self.txt_serial_log.setReadOnly(True)
        self.txt_serial_log.setMaximumBlockCount(3000)
        self.txt_serial_log.setFont(QFont("Consolas", 9))
        v.addWidget(self.txt_serial_log, stretch=1)

        cmd_bar = QHBoxLayout()
        cmd_bar.addWidget(QLabel("手动发送串口指令:"))
        self.edt_manual_cmd = QLineEdit("")
        self.edt_manual_cmd.setPlaceholderText("输入要发送的串口指令，如 power_mode idle")
        self.edt_manual_cmd.returnPressed.connect(self.on_send_manual_serial)
        cmd_bar.addWidget(self.edt_manual_cmd, stretch=1)

        btn_send = QPushButton("发送指令")
        btn_send.clicked.connect(self.on_send_manual_serial)
        btn_clear = QPushButton("清空日志")
        btn_clear.clicked.connect(self.txt_serial_log.clear)
        cmd_bar.addWidget(btn_send)
        cmd_bar.addWidget(btn_clear)
        v.addLayout(cmd_bar)
        return w

    def _build_tab_firmware_compare(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(6)

        top_bar = QHBoxLayout()
        btn_scan_res = QPushButton("自动扫描 results 历史会话")
        btn_scan_res.clicked.connect(self.scan_results_for_comparison)
        btn_add_json = QPushButton("导入固件测试结果 (session_summary.json)...")
        btn_add_json.clicked.connect(self.on_import_session_json)
        btn_clear_cmp = QPushButton("清空对比列表")
        btn_clear_cmp.clicked.connect(self.on_clear_comparison_sessions)

        top_bar.addWidget(btn_scan_res)
        top_bar.addWidget(btn_add_json)
        top_bar.addWidget(btn_clear_cmp)
        top_bar.addStretch()

        top_bar.addWidget(QLabel("选择基准固件 (Baseline):"))
        self.cmb_baseline_fw = QComboBox()
        self.cmb_baseline_fw.setMinimumWidth(200)
        self.cmb_baseline_fw.currentIndexChanged.connect(self.refresh_comparison_table)
        top_bar.addWidget(self.cmb_baseline_fw)

        btn_export_cmp = QPushButton("导出多固件对比 Excel 报告")
        btn_export_cmp.setStyleSheet("background-color: #2B6CB0; color: white; font-weight: bold; padding: 5px 12px;")
        btn_export_cmp.clicked.connect(self.on_export_comparison_excel)
        top_bar.addWidget(btn_export_cmp)
        v.addLayout(top_bar)

        self.tbl_compare = QTableWidget(0, 0)
        self.tbl_compare.setAlternatingRowColors(True)
        self.tbl_compare.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_compare.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        v.addWidget(self.tbl_compare, stretch=1)
        return w

    def _build_bottom_action_bar(self) -> QWidget:
        frame = QFrame()
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(10)

        self.btn_start = QPushButton("▶ 开始自动化测试")
        self.btn_start.setMinimumHeight(38)
        self.btn_start.setMinimumWidth(170)
        self.btn_start.setStyleSheet(
            "QPushButton { background-color: #16A34A; color: white; font-size: 14px; font-weight: bold; border-radius: 5px; }"
            "QPushButton:disabled { background-color: #9CA3AF; }"
        )
        self.btn_start.clicked.connect(self.start_automation_test)

        self.btn_stop = QPushButton("■ 停止测试")
        self.btn_stop.setMinimumHeight(38)
        self.btn_stop.setMinimumWidth(120)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setStyleSheet(
            "QPushButton { background-color: #DC2626; color: white; font-size: 13px; font-weight: bold; border-radius: 5px; }"
            "QPushButton:disabled { background-color: #9CA3AF; }"
        )
        self.btn_stop.clicked.connect(self.stop_automation_test)

        self.progress_bar = QProgressBar()
        self.progress_bar.setMinimumHeight(26)
        self.progress_bar.setValue(0)

        self.btn_open_jls = QPushButton("用 Joulescope 打开最新 JLS")
        self.btn_open_jls.setMinimumHeight(34)
        self.btn_open_jls.clicked.connect(self.open_latest_jls)

        self.btn_open_excel = QPushButton("打开最新 Excel 报告")
        self.btn_open_excel.setMinimumHeight(34)
        self.btn_open_excel.clicked.connect(self.open_latest_excel)

        self.btn_open_dir = QPushButton("打开结果文件夹")
        self.btn_open_dir.setMinimumHeight(34)
        self.btn_open_dir.clicked.connect(self.open_results_directory)

        layout.addWidget(self.btn_start)
        layout.addWidget(self.btn_stop)
        layout.addWidget(self.progress_bar, stretch=1)
        layout.addWidget(self.btn_open_jls)
        layout.addWidget(self.btn_open_excel)
        layout.addWidget(self.btn_open_dir)
        return frame

    @staticmethod
    def _create_kpi_card(title: str, init_value: str):
        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        frame.setStyleSheet(
            "QFrame { background-color: #1E293B; border: 1px solid #334155; border-radius: 6px; padding: 4px; }"
        )
        v = QVBoxLayout(frame)
        v.setContentsMargins(8, 4, 8, 4)
        v.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #94A3B8; font-size: 11px; border: none;")
        lbl_v = QLabel(init_value)
        lbl_v.setStyleSheet("color: #F8FAFC; font-size: 14px; font-weight: bold; border: none;")
        v.addWidget(lbl_t)
        v.addWidget(lbl_v)
        return frame, lbl_v

    def _apply_stylesheet(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow { background-color: #F8FAFC; }
            QGroupBox {
                font-weight: bold;
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                margin-top: 8px;
                background-color: #FFFFFF;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                color: #1E3A8A;
            }
            QTableWidget {
                gridline-color: #E2E8F0;
                selection-background-color: #BFDBFE;
                selection-color: #1E293B;
            }
            QHeaderView::section {
                background-color: #EFF6FF;
                color: #1E3A8A;
                font-weight: bold;
                padding: 4px;
                border: 1px solid #CBD5E1;
            }
            """
        )

    # ==================== 硬件与串口扫描 ====================

    def scan_hardware(self) -> None:
        include_mock = self.chk_mock.isChecked()
        devices = JS220Controller.scan_devices(include_mock=include_mock)
        self._detected_devices = devices
        self.cmb_device.clear()

        if not devices:
            self.cmb_device.addItem("未检测到实体 JS220 (勾选右侧模拟模式可直接运行)", "")
            self.status_bar.showMessage("未检测到物理 Joulescope JS220，您可以连接 USB 或勾选“模拟设备模式”。")
            return

        for d in devices:
            self.cmb_device.addItem(f"{d.model} | SN: {d.serial_number}", d.serial_number)
        first = devices[0]
        self.status_bar.showMessage(f"已识别设备: {first.display_name}")

    def _on_mock_toggled(self, checked: bool) -> None:
        self.scan_hardware()
        if checked and self.cmb_serial_port.currentText().strip().upper() == "AUTO":
            self.cmb_serial_port.setCurrentText("MOCK")

    def refresh_serial_ports(self) -> None:
        ports = Esp32SerialController.list_ports(include_mock=True)
        current_text = self.cmb_serial_port.currentText()
        self.cmb_serial_port.clear()
        self.cmb_serial_port.addItem("AUTO")
        for p in ports:
            self.cmb_serial_port.addItem(p["port"])
        if current_text:
            self.cmb_serial_port.setCurrentText(current_text)

    # ==================== 配置与阶段表格读写 ====================

    def refresh_project_list(
        self, select_path: Optional[Path] = None, unsaved_label: Optional[str] = None
    ) -> None:
        """重新扫描 configs 目录下的所有 YAML 工程并同步下拉选择框。"""
        configs_dir = self.base_dir / "configs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        self._project_entries = TestSessionConfig.list_config_projects(configs_dir)

        self.cmb_project.blockSignals(True)
        self.cmb_project.clear()
        if unsaved_label is not None:
            self.cmb_project.addItem(unsaved_label, None)
        for label, path in self._project_entries:
            self.cmb_project.addItem(label, str(path))

        target_path = select_path if select_path is not None else self._current_config_path
        if unsaved_label is not None:
            self.cmb_project.setCurrentIndex(0)
        elif target_path is not None:
            try:
                resolved_target = target_path.resolve()
            except Exception:
                resolved_target = target_path
            matched_idx = -1
            for i in range(self.cmb_project.count()):
                raw_data = self.cmb_project.itemData(i)
                if not raw_data:
                    continue
                p = Path(str(raw_data))
                try:
                    same = p.resolve() == resolved_target
                except Exception:
                    same = p == target_path
                if same:
                    matched_idx = i
                    break
            if matched_idx >= 0:
                self.cmb_project.setCurrentIndex(matched_idx)
            else:
                self.cmb_project.insertItem(0, f"[外部配置] {target_path.name}", str(target_path))
                self.cmb_project.setCurrentIndex(0)
        self.cmb_project.blockSignals(False)

    def _on_project_selected(self, index: int) -> None:
        if index < 0:
            return
        raw_data = self.cmb_project.itemData(index)
        if raw_data:
            self.load_config_from_file(Path(str(raw_data)))

    def load_config_from_file(self, path: Path) -> None:
        try:
            cfg = TestSessionConfig.load_yaml(path)
            self.apply_config_to_ui(cfg)
            self._current_config_path = path if path.suffix.lower() in (".yaml", ".yml") else None
            self.refresh_project_list(
                select_path=path if self._current_config_path is not None else None,
                unsaved_label=None if self._current_config_path is not None else f"[已导入 TXT] {path.name}",
            )
            self.scan_hardware()
            self.status_bar.showMessage(f"已加载工程配置: {path.name} (共 {len(cfg.stages)} 个阶段)")
        except Exception as exc:
            QMessageBox.warning(self, "加载配置失败", f"无法解析配置文件 {path}:\n{exc}")

    def new_empty_project_dialog(self) -> None:
        """手动新建一个空白测试工程（清空阶段列表，保留当前硬件与采样连接参数）。"""
        configs_dir = self.base_dir / "configs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        dlg = NewProjectDialog(
            configs_dir=configs_dir,
            default_serial_enabled=self.chk_serial_en.isChecked(),
            parent=self,
        )
        if dlg.exec() != QDialog.Accepted or dlg.result_payload is None:
            return

        payload = dlg.result_payload
        cur = self.collect_config_from_ui()
        cur.serial.enabled = bool(payload["serial_enabled"])
        empty_cfg = TestSessionConfig.create_empty(
            session_name=str(payload["session_name"]),
            firmware_version=str(payload["firmware_version"]),
            rounds=int(payload["rounds"]),
            inter_round_delay_s=float(payload["inter_round_delay_s"]),
            sampling=cur.sampling,
            serial=cur.serial,
            use_mock_device=cur.use_mock_device,
            device_serial_filter=cur.device_serial_filter,
        )
        self.apply_config_to_ui(empty_cfg)

        save_path = payload.get("save_path")
        if payload.get("save_to_configs") and isinstance(save_path, Path):
            empty_cfg.save_yaml(save_path)
            self._current_config_path = save_path
            self.refresh_project_list(select_path=save_path)
            self.status_bar.showMessage(
                f"已创建并保存空工程: {empty_cfg.session_name} -> configs/{save_path.name}（可点击「+ 添加阶段」手动添加测试阶段）"
            )
        else:
            self._current_config_path = None
            self.refresh_project_list(unsaved_label=f"[未保存空工程] {empty_cfg.session_name}")
            self.status_bar.showMessage(
                f"已创建空工程: {empty_cfg.session_name}（共 0 个阶段，可点击「+ 添加阶段」后点击「保存工程」）"
            )

    def apply_config_to_ui(self, cfg: TestSessionConfig) -> None:
        self.edt_session_name.setText(cfg.session_name)
        self.edt_firmware.setText(cfg.firmware_version)
        self.spn_rounds.setValue(cfg.rounds)
        self.spn_round_delay.setValue(cfg.inter_round_delay_s)
        self.chk_mock.setChecked(cfg.use_mock_device)

        # 采样参数
        self.cmb_mode.setCurrentIndex(1 if cfg.sampling.mode == "statistics" else 0)
        idx_sr = self.cmb_sample_rate.findData(int(cfg.sampling.sample_rate))
        if idx_sr >= 0:
            self.cmb_sample_rate.setCurrentIndex(idx_sr)
        idx_ds = self.cmb_downsample.findData(int(cfg.sampling.downsample_hz))
        if idx_ds >= 0:
            self.cmb_downsample.setCurrentIndex(idx_ds)
        self.cmb_i_range.setCurrentText(cfg.sampling.current_range)
        self.cmb_v_range.setCurrentText(cfg.sampling.voltage_range)
        self.btn_jls_toggle.blockSignals(True)
        self.btn_jls_toggle.setChecked(bool(cfg.sampling.save_jls))
        self.btn_jls_toggle.blockSignals(False)
        self._refresh_jls_toggle_style(bool(cfg.sampling.save_jls))

        # 串口参数
        self.chk_serial_en.setChecked(cfg.serial.enabled)
        self.cmb_serial_port.setCurrentText(cfg.serial.port)
        self.cmb_baud.setCurrentText(str(cfg.serial.baudrate))
        self.chk_reset_round.setChecked(cfg.serial.reset_before_round)

        # 阶段列表
        self.tbl_stages.setRowCount(0)
        for st in cfg.stages:
            self._append_stage_to_table(st)

    def _append_stage_to_table(self, st: TestStage) -> None:
        r = self.tbl_stages.rowCount()
        self.tbl_stages.insertRow(r)
        vals = [
            st.name,
            st.description,
            st.uart_cmd,
            st.start_trigger,
            st.start_uart_regex,
            str(st.settle_time_s),
            str(st.duration_s),
            st.stop_trigger,
            st.stop_uart_regex,
            "" if st.expected_avg_mA is None else str(st.expected_avg_mA),
        ]
        for c, val in enumerate(vals):
            self.tbl_stages.setItem(r, c, QTableWidgetItem(val))

    def collect_config_from_ui(self) -> TestSessionConfig:
        mode_str = "statistics" if "statistics" in self.cmb_mode.currentText() else "stream"
        sr_val = int(self.cmb_sample_rate.currentData() or 100000)
        ds_val = int(self.cmb_downsample.currentData() or 1000)

        sampling = SamplingConfig(
            mode=mode_str,
            sample_rate=sr_val,
            downsample_hz=ds_val,
            stats_rate_hz=10.0,
            current_range=self.cmb_i_range.currentText(),
            voltage_range=self.cmb_v_range.currentText(),
            save_jls=self.btn_jls_toggle.isChecked(),
        )
        serial_cfg = SerialConfig(
            enabled=self.chk_serial_en.isChecked(),
            port=self.cmb_serial_port.currentText().strip() or "AUTO",
            baudrate=int(self.cmb_baud.currentText() or 115200),
            reset_before_round=self.chk_reset_round.isChecked(),
        )

        stages: List[TestStage] = []
        for r in range(self.tbl_stages.rowCount()):
            def _cell_text(col: int) -> str:
                it = self.tbl_stages.item(r, col)
                return it.text().strip() if it else ""

            exp_txt = _cell_text(9)
            exp_val = float(exp_txt) if exp_txt else None
            stages.append(
                TestStage(
                    name=_cell_text(0) or f"Stage_{r + 1}",
                    description=_cell_text(1),
                    uart_cmd=_cell_text(2),
                    start_trigger=_cell_text(3) or "immediate",
                    start_uart_regex=_cell_text(4),
                    settle_time_s=float(_cell_text(5) or 0.5),
                    duration_s=float(_cell_text(6) or 3.0),
                    stop_trigger=_cell_text(7) or "duration",
                    stop_uart_regex=_cell_text(8),
                    expected_avg_mA=exp_val,
                )
            )

        sn_filter = str(self.cmb_device.currentData() or "")
        return TestSessionConfig(
            session_name=self.edt_session_name.text().strip() or "ESP32_Power_Test",
            firmware_version=self.edt_firmware.text().strip() or "v1.0.0",
            rounds=self.spn_rounds.value(),
            inter_round_delay_s=self.spn_round_delay.value(),
            output_dir="results",
            use_mock_device=self.chk_mock.isChecked(),
            device_serial_filter=sn_filter,
            sampling=sampling,
            serial=serial_cfg,
            stages=stages,
        )

    def add_stage_row(self) -> None:
        idx = self.tbl_stages.rowCount() + 1
        self._append_stage_to_table(
            TestStage(
                name=f"Stage_{idx}",
                description="",
                uart_cmd="",
                start_trigger="immediate",
                settle_time_s=0.5,
                duration_s=3.0,
            )
        )
        new_row = self.tbl_stages.rowCount() - 1
        self.tbl_stages.selectRow(new_row)
        self.tbl_stages.scrollToBottom()

    def remove_selected_stage(self) -> None:
        rows = sorted({idx.row() for idx in self.tbl_stages.selectedIndexes()}, reverse=True)
        for r in rows:
            self.tbl_stages.removeRow(r)

    def clear_all_stages(self) -> None:
        cnt = self.tbl_stages.rowCount()
        if cnt == 0:
            return
        ans = QMessageBox.question(
            self,
            "确认清空",
            f"确定要清空当前工程中的全部 {cnt} 个测试阶段吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans == QMessageBox.Yes:
            self.tbl_stages.setRowCount(0)
            self.status_bar.showMessage("已清空当前工程的全部测试阶段。")

    def move_selected_stage(self, direction: int) -> None:
        row = self.tbl_stages.currentRow()
        if row < 0:
            return
        target = row + direction
        if target < 0 or target >= self.tbl_stages.rowCount():
            return
        for c in range(self.tbl_stages.columnCount()):
            src_item = self.tbl_stages.takeItem(row, c)
            dst_item = self.tbl_stages.takeItem(target, c)
            self.tbl_stages.setItem(row, c, dst_item)
            self.tbl_stages.setItem(target, c, src_item)
        self.tbl_stages.selectRow(target)

    def batch_set_stage_duration(self, duration_s: float) -> None:
        for r in range(self.tbl_stages.rowCount()):
            self.tbl_stages.setItem(r, 6, QTableWidgetItem(f"{duration_s:.1f}"))

    def on_import_yaml(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入测试阶段配置 (YAML / TXT)",
            str(self.base_dir / "configs"),
            "Test Configs (*.yaml *.yml *.txt);;YAML Files (*.yaml *.yml);;TXT Files (*.txt)",
        )
        if path:
            self.load_config_from_file(Path(path))

    def on_save_project(self) -> None:
        """直接保存当前工程到其关联的 YAML 文件；若尚未保存过则弹出另存为对话框。"""
        if self._current_config_path is not None and self._current_config_path.suffix.lower() in (".yaml", ".yml"):
            cfg = self.collect_config_from_ui()
            cfg.save_yaml(self._current_config_path)
            self.refresh_project_list(select_path=self._current_config_path)
            self.status_bar.showMessage(f"工程已保存至: {self._current_config_path} (共 {len(cfg.stages)} 个阶段)")
        else:
            self.on_export_yaml()

    def on_export_yaml(self) -> None:
        default_fname = f"{TestSessionConfig.safe_config_stem(self.edt_session_name.text())}.yaml"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "另存为测试工程 YAML 配置",
            str(self.base_dir / "configs" / default_fname),
            "YAML Files (*.yaml *.yml)",
        )
        if path:
            target = Path(path)
            cfg = self.collect_config_from_ui()
            cfg.save_yaml(target)
            self._current_config_path = target
            self.refresh_project_list(select_path=target)
            self.status_bar.showMessage(f"工程已保存至: {target} (共 {len(cfg.stages)} 个阶段)")

    # ==================== 启动与停止自动化测试 ====================

    def start_automation_test(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        try:
            cfg = self.collect_config_from_ui()
        except Exception as exc:
            QMessageBox.critical(self, "参数错误", f"请检查阶段参数格式:\n{exc}")
            return

        if not cfg.stages:
            QMessageBox.warning(self, "提示", "请至少添加 1 个测试阶段。")
            return

        # 若未检测到实体 JS220 且未勾选模拟模式，友好提示是否使用模拟模式运行
        if not cfg.use_mock_device and not any(not d.is_mock for d in self._detected_devices):
            ans = QMessageBox.question(
                self,
                "未检测到实体 JS220",
                "当前未检测到 USB 连接的实体 Joulescope JS220 设备。\n是否立即启用“模拟设备模式 (Mock)”执行完整自动化测试与报告生成？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans == QMessageBox.Yes:
                self.chk_mock.setChecked(True)
                cfg.use_mock_device = True
            else:
                return

        # 清空上一次的实时图表与表格
        self._wave_t.clear()
        self._wave_i.clear()
        self._wave_t0 = None
        self._current_stage_samples.clear()
        self._stage_metrics_rows.clear()
        self.tbl_metrics.setRowCount(0)
        if HAS_PYQTGRAPH and self.plot_widget is not None:
            self.curve_current.setData([], [])
            for reg in self._stage_regions:
                self.plot_widget.removeItem(reg)
            self._stage_regions.clear()

        self.progress_bar.setMaximum(max(1, cfg.rounds * len(cfg.stages)))
        self.progress_bar.setValue(0)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)

        self._worker = TestRunnerWorker(config=cfg, base_dir=self.base_dir, parent=self)
        self._worker.sig_status.connect(self._on_worker_status)
        self._worker.sig_stage_start.connect(self._on_worker_stage_start)
        self._worker.sig_sample_chunk.connect(self._on_worker_sample_chunk)
        self._worker.sig_stage_complete.connect(self._on_worker_stage_complete)
        self._worker.sig_serial_log.connect(self._on_worker_serial_log)
        self._worker.sig_progress.connect(self._on_worker_progress)
        self._worker.sig_finished.connect(self._on_worker_finished)
        self._worker.sig_error.connect(self._on_worker_error)
        self._worker.start()

    def stop_automation_test(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.request_stop()
            self.btn_stop.setEnabled(False)

    def _on_worker_status(self, msg: str) -> None:
        self.status_bar.showMessage(msg)
        self.txt_serial_log.appendPlainText(f"[ENGINE] {msg}")

    def _on_worker_stage_start(self, round_idx: int, stage_idx: int, stage: TestStage) -> None:
        self._current_stage_samples.clear()
        self.lbl_kpi_stage[1].setText(f"R{round_idx}-S{stage_idx}: {stage.name}")

    def _on_worker_sample_chunk(self, round_idx: int, stage_idx: int, stage_name: str, chunk: SampleChunk) -> None:
        ts = chunk.timestamps_s
        cur = chunk.current_mA
        volt = chunk.voltage_V
        if len(ts) == 0:
            return

        if self._wave_t0 is None:
            self._wave_t0 = float(ts[0])

        rel_ts = ts - self._wave_t0
        self._wave_t.extend(rel_ts.tolist())
        self._wave_i.extend(cur.tolist())
        self._current_stage_samples.extend(cur.tolist())

        # 控制 UI 实时显示点数上限以保证高帧率流畅
        if len(self._wave_t) > 25000:
            self._wave_t = self._wave_t[-25000:]
            self._wave_i = self._wave_i[-25000:]

        if HAS_PYQTGRAPH and self.plot_widget is not None:
            self.curve_current.setData(self._wave_t, self._wave_i)

        arr = np.asarray(self._current_stage_samples, dtype=np.float64)
        avg_i = float(np.mean(arr))
        max_i = float(np.max(arr))
        min_i = float(np.min(arr))
        avg_v = float(np.mean(volt))
        self.lbl_kpi_avg[1].setText(f"{avg_i:.3f} mA")
        self.lbl_kpi_max[1].setText(f"{max_i:.3f} mA")
        self.lbl_kpi_min[1].setText(f"{min_i:.3f} mA")
        self.lbl_kpi_volt[1].setText(f"{avg_v:.3f} V")

    def _on_worker_stage_complete(self, m: StageMetrics) -> None:
        self.lbl_kpi_energy[1].setText(f"{m.energy_mWh:.5f} mWh")

        # 在实时图上标注刚完成的阶段区间色块
        if HAS_PYQTGRAPH and self.plot_widget is not None and len(self._wave_t) >= 2:
            t_end = self._wave_t[-1]
            t_start = max(0.0, t_end - m.duration_s)
            colors = [(59, 130, 246, 35), (16, 185, 129, 35), (245, 158, 11, 35), (139, 92, 246, 35)]
            region = pg.LinearRegionItem(
                values=(t_start, t_end),
                movable=False,
                brush=pg.mkBrush(*colors[(m.stage_idx - 1) % len(colors)]),
            )
            self.plot_widget.addItem(region)
            self._stage_regions.append(region)

        # 追加到分阶段结果表格
        r = self.tbl_metrics.rowCount()
        self.tbl_metrics.insertRow(r)
        self._stage_metrics_rows.append(m)
        vals = [
            str(m.round_idx),
            m.firmware_version,
            str(m.stage_idx),
            m.stage_name,
            f"{m.avg_current_mA:.4f}",
            f"{m.max_current_mA:.4f}",
            f"{m.min_current_mA:.4f}",
            f"{m.std_current_mA:.4f}",
            f"{m.avg_voltage_V:.4f}",
            f"{m.avg_power_mW:.4f}",
            f"{m.charge_mAh:.6f}",
            f"{m.energy_mJ:.4f}",
            f"{m.energy_mWh:.6f}",
            "—" if m.expected_avg_mA is None else f"{m.expected_avg_mA:.4f}",
            "—" if m.deviation_pct is None else f"{m.deviation_pct:+.2f}%",
            m.pass_status,
        ]
        for c, text in enumerate(vals):
            item = QTableWidgetItem(text)
            if c == 15:
                if text == "PASS":
                    item.setBackground(QColor("#DCFCE7"))
                elif text == "WARN":
                    item.setBackground(QColor("#FEF9C3"))
            self.tbl_metrics.setItem(r, c, item)
        self.tbl_metrics.scrollToBottom()

    def _on_worker_serial_log(self, line: str) -> None:
        self.txt_serial_log.appendPlainText(line)

    def _on_worker_progress(self, step: int, total: int) -> None:
        self.progress_bar.setMaximum(max(1, total))
        self.progress_bar.setValue(step)

    def _on_worker_finished(self, result: TestSessionResult) -> None:
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self._latest_result = result
        self.scan_results_for_comparison()
        jls_line = (
            f"• 全流程 JLS 波形: {result.full_jls_path}\n"
            f"• 分阶段 JLS 目录: {Path(result.session_dir) / 'jls'}\n"
            if result.full_jls_path
            else "• JLS 波形录制: 已关闭\n"
        )
        QMessageBox.information(
            self,
            "自动化测试完成",
            f"测试任务已完成！\n\n"
            f"• 固件版本: {result.firmware_version}\n"
            f"• 识别设备: {result.device_info.display_name}\n"
            f"• 阶段记录数: {len(result.stage_metrics)}\n"
            f"• 原始 CSV 目录: {Path(result.session_dir) / 'raw_csv'}\n"
            f"{jls_line}"
            f"• Excel 汇总报告: {result.excel_report_path}",
        )

    def _on_worker_error(self, err_msg: str) -> None:
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        QMessageBox.critical(self, "测试运行异常", f"执行过程中发生错误:\n{err_msg}")

    # ==================== 串口手动发送与多固件对比 ====================

    def on_send_manual_serial(self) -> None:
        cmd = self.edt_manual_cmd.text().strip()
        if not cmd:
            return
        if self._worker and self._worker.isRunning():
            try:
                self._worker.orchestrator.serial.send_command(cmd)
            except Exception as exc:
                self.txt_serial_log.appendPlainText(f"[ERR] 发送失败: {exc}")
        else:
            self.txt_serial_log.appendPlainText(f"[提示] 当前未处于测试运行状态，待测试启动后自动或手动发送: {cmd}")

    def scan_results_for_comparison(self) -> None:
        res_dir = self.base_dir / "results"
        if not res_dir.exists():
            return
        json_files = sorted(res_dir.glob("*/session_summary.json"))
        loaded: List[TestSessionResult] = []
        for jf in json_files:
            try:
                loaded.append(TestSessionResult.load_json(jf))
            except Exception:
                pass
        self._comparison_sessions = loaded
        self._rebuild_baseline_combo()
        self.refresh_comparison_table()

    def on_import_session_json(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要加入对比的固件测试会话 (session_summary.json)",
            str(self.base_dir / "results"),
            "JSON Files (session_summary.json *.json)",
        )
        for p in paths:
            try:
                sess = TestSessionResult.load_json(p)
                if not any(x.session_id == sess.session_id for x in self._comparison_sessions):
                    self._comparison_sessions.append(sess)
            except Exception as exc:
                QMessageBox.warning(self, "导入失败", f"无法读取 {p}:\n{exc}")
        self._rebuild_baseline_combo()
        self.refresh_comparison_table()

    def on_clear_comparison_sessions(self) -> None:
        self._comparison_sessions.clear()
        self._rebuild_baseline_combo()
        self.refresh_comparison_table()

    def _rebuild_baseline_combo(self) -> None:
        self.cmb_baseline_fw.blockSignals(True)
        self.cmb_baseline_fw.clear()
        for sess in self._comparison_sessions:
            self.cmb_baseline_fw.addItem(f"{sess.firmware_version} ({sess.session_id})", sess.session_id)
        self.cmb_baseline_fw.blockSignals(False)

    def refresh_comparison_table(self) -> None:
        sessions = self._comparison_sessions
        if not sessions:
            self.tbl_compare.setRowCount(0)
            self.tbl_compare.setColumnCount(0)
            return

        base_idx = max(0, self.cmb_baseline_fw.currentIndex())
        ordered = [sessions[base_idx]] + [s for i, s in enumerate(sessions) if i != base_idx]
        comp_rows = PowerAnalyzer.compare_firmwares(ordered, baseline_index=0)

        headers = ["阶段名称", "阶段说明", f"基准: {ordered[0].firmware_version} 平均电流(mA)"]
        for s in ordered[1:]:
            headers.extend(
                [
                    f"{s.firmware_version} 平均电流(mA)",
                    f"{s.firmware_version} 差值 ΔI(mA)",
                    f"{s.firmware_version} 变化率 ΔI(%)",
                    f"{s.firmware_version} 能耗(mWh)",
                    f"{s.firmware_version} 趋势结论",
                ]
            )

        self.tbl_compare.setColumnCount(len(headers))
        self.tbl_compare.setHorizontalHeaderLabels(headers)
        self.tbl_compare.setRowCount(len(comp_rows))

        for r_idx, row in enumerate(comp_rows):
            vals = [
                row["stage_name"],
                row["description"],
                "—" if row["baseline_avg_mA"] is None else f"{row['baseline_avg_mA']:.4f}",
            ]
            for fw_entry in row["firmwares"][1:]:
                vals.extend(
                    [
                        "—" if fw_entry["avg_current_mA"] is None else f"{fw_entry['avg_current_mA']:.4f}",
                        "—" if fw_entry["delta_mA"] is None else f"{fw_entry['delta_mA']:+.4f}",
                        "—" if fw_entry["delta_pct"] is None else f"{fw_entry['delta_pct']:+.2f}%",
                        "—" if fw_entry["energy_mWh"] is None else f"{fw_entry['energy_mWh']:.6f}",
                        fw_entry["trend"],
                    ]
                )
            for c_idx, text in enumerate(vals):
                item = QTableWidgetItem(str(text))
                if isinstance(text, str) and text.startswith("降低"):
                    item.setBackground(QColor("#DCFCE7"))
                elif isinstance(text, str) and text.startswith("升高"):
                    item.setBackground(QColor("#FEE2E2"))
                self.tbl_compare.setItem(r_idx, c_idx, item)

    def on_export_comparison_excel(self) -> None:
        if not self._comparison_sessions:
            QMessageBox.information(self, "提示", "当前没有可对比的测试会话，请先运行测试或导入历史结果。")
            return
        base_idx = max(0, self.cmb_baseline_fw.currentIndex())
        ordered = [self._comparison_sessions[base_idx]] + [
            s for i, s in enumerate(self._comparison_sessions) if i != base_idx
        ]
        save_path, _ = QFileDialog.getSaveFileName(
            self,
            "导出多固件对比 Excel 报告",
            str(self.base_dir / "results" / "ESP32_多固件版本功耗对比报告.xlsx"),
            "Excel Files (*.xlsx)",
        )
        if not save_path:
            return
        target = Path(save_path)
        out_excel = TestReporter.generate_excel_report(
            session_dir=target.parent,
            primary_session=ordered[0],
            comparison_sessions=ordered,
            report_filename=target.name,
        )
        self._latest_result = ordered[0]
        self._latest_result.excel_report_path = str(out_excel)
        QMessageBox.information(self, "导出成功", f"多固件对比 Excel 报告已生成:\n{out_excel}")

    def _on_jls_toggle_changed(self, checked: bool) -> None:
        self._refresh_jls_toggle_style(checked)
        if checked:
            self.status_bar.showMessage("已开启 JLS 波形同步录制：测试时将生成官方 Joulescope 可直接打开的 .jls 文件。")
        else:
            self.status_bar.showMessage("已关闭 JLS 波形同步录制：本次测试仅保存 CSV / PNG / Excel 报告。")

    def _refresh_jls_toggle_style(self, checked: bool) -> None:
        if checked:
            self.btn_jls_toggle.setText("● 已开启 (ON) | 同步录制 .jls 波形")
            self.btn_jls_toggle.setStyleSheet(
                "QPushButton { background-color: #16A34A; color: white; font-weight: bold; "
                "padding: 4px 12px; border-radius: 12px; border: none; }"
                "QPushButton:hover { background-color: #15803D; }"
            )
        else:
            self.btn_jls_toggle.setText("○ 已关闭 (OFF) | 不录制 .jls 波形")
            self.btn_jls_toggle.setStyleSheet(
                "QPushButton { background-color: #64748B; color: white; font-weight: bold; "
                "padding: 4px 12px; border-radius: 12px; border: none; }"
                "QPushButton:hover { background-color: #475569; }"
            )

    def _on_metrics_row_double_clicked(self, row: int, _col: int) -> None:
        if row < 0 or row >= len(self._stage_metrics_rows):
            return
        m = self._stage_metrics_rows[row]
        if not m.jls_file:
            QMessageBox.information(
                self,
                "提示",
                f"阶段 [{m.stage_name}] 未录制对应的 .jls 文件（请确认顶部“同步录制 .jls 波形”开关已开启）。",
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
            QMessageBox.warning(self, "提示", f"未找到阶段 .jls 文件: {m.jls_file}")
            return

        ok, msg = open_jls_in_viewer(candidate)
        self.status_bar.showMessage(msg.replace("\n", " "))
        if not ok:
            QMessageBox.information(self, "打开 JLS 波形", msg)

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
            QMessageBox.information(
                self,
                "提示",
                "尚未找到已生成的 .jls 波形文件。\n请保持顶部“同步录制 .jls 波形”开启并运行一次测试。",
            )
            return

        ok, msg = open_jls_in_viewer(target)
        self.status_bar.showMessage(msg.replace("\n", " "))
        if not ok:
            QMessageBox.information(self, "打开 JLS 波形", msg)

    def open_latest_excel(self) -> None:
        path = self._latest_result.excel_report_path if self._latest_result else ""
        if not path or not Path(path).exists():
            for sess in reversed(self._comparison_sessions):
                if sess.excel_report_path and Path(sess.excel_report_path).exists():
                    path = sess.excel_report_path
                    break
        if not path or not Path(path).exists():
            QMessageBox.information(self, "提示", "尚未生成 Excel 报告，请先执行一次测试或导出对比报告。")
            return
        self._open_path_in_os(Path(path))

    def open_results_directory(self) -> None:
        res_dir = self.base_dir / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        self._open_path_in_os(res_dir)

    @staticmethod
    def _open_path_in_os(path: Path) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception:
            pass
