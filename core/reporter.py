"""
测试数据导出与报告生成模块 (TestReporter)。
负责：
1. 保存单阶段与全流程 CSV 原始时序数据（含累计电荷 mAh 与累计能耗 mWh）。
2. 绘制单阶段电流曲线图、全流程分阶段着色曲线图、多固件对比柱状图（优先使用 Matplotlib，未安装时使用 pypng 纯 Python 引擎生成高清 PNG 图）。
3. 生成专业格式化的 Excel (.xlsx) 多工作表汇总与多固件对比报告 (OpenPyXL 原生图表 + 样式)。
"""

from __future__ import annotations

import csv
import logging
import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .analyzer import PowerAnalyzer
from .js220_driver import SampleChunk
from .models import StageMetrics, TestSessionResult

logger = logging.getLogger(__name__)

try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = [
        "Microsoft YaHei",
        "SimHei",
        "Segoe UI",
        "Arial Unicode MS",
        "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False
    HAS_MATPLOTLIB = True
except ImportError:
    plt = None
    HAS_MATPLOTLIB = False

try:
    import png as pypng

    HAS_PYPNG = True
except ImportError:
    pypng = None
    HAS_PYPNG = False


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (text or "").strip())
    return cleaned[:60] or "stage"


def _render_waveform_png_pypng(
    plot_path: Path,
    series_list: List[Tuple[Sequence[float], Sequence[float], Tuple[int, int, int]]],
    avg_line: Optional[float] = None,
    ref_line: Optional[float] = None,
    width: int = 860,
    height: int = 360,
) -> Path:
    """当环境未安装 matplotlib 时，使用已安装的 pypng 渲染高清晰度电流时序曲线 PNG。"""
    if not HAS_PYPNG:
        return plot_path

    # 白色画布 (RGB)
    canvas = [bytearray([255, 255, 255] * width) for _ in range(height)]

    def _set_px(x: int, y: int, rgb: Tuple[int, int, int]) -> None:
        if 0 <= x < width and 0 <= y < height:
            row = canvas[y]
            idx = x * 3
            row[idx] = rgb[0]
            row[idx + 1] = rgb[1]
            row[idx + 2] = rgb[2]

    def _draw_line(x0: int, y0: int, x1: int, y1: int, rgb: Tuple[int, int, int], thickness: int = 1) -> None:
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            for ox in range(-thickness + 1, thickness):
                for oy in range(-thickness + 1, thickness):
                    _set_px(x0 + ox, y0 + oy, rgb)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    margin_l, margin_r, margin_t, margin_b = 55, 25, 25, 35
    pw = max(10, width - margin_l - margin_r)
    ph = max(10, height - margin_t - margin_b)

    # 绘制网格与边框
    grid_rgb = (226, 232, 240)
    border_rgb = (100, 116, 139)
    for gx in range(5):
        x = margin_l + int(pw * gx / 4)
        _draw_line(x, margin_t, x, margin_t + ph, grid_rgb, 1)
    for gy in range(5):
        y = margin_t + int(ph * gy / 4)
        _draw_line(margin_l, y, margin_l + pw, y, grid_rgb, 1)

    _draw_line(margin_l, margin_t, margin_l + pw, margin_t, border_rgb, 1)
    _draw_line(margin_l, margin_t + ph, margin_l + pw, margin_t + ph, border_rgb, 1)
    _draw_line(margin_l, margin_t, margin_l, margin_t + ph, border_rgb, 1)
    _draw_line(margin_l + pw, margin_t, margin_l + pw, margin_t + ph, border_rgb, 1)

    all_x: List[float] = []
    all_y: List[float] = []
    for xs, ys, _ in series_list:
        all_x.extend(xs)
        all_y.extend(ys)
    if avg_line is not None:
        all_y.append(avg_line)
    if ref_line is not None:
        all_y.append(ref_line)

    if not all_x or not all_y:
        with open(plot_path, "wb") as f:
            writer = pypng.Writer(width=width, height=height, greyscale=False)
            writer.write(f, canvas)
        return plot_path

    min_x, max_x = min(all_x), max(all_x)
    min_y, max_y = min(all_y), max(all_y)
    span_x = max(1e-6, max_x - min_x)
    pad_y = max(0.5, (max_y - min_y) * 0.15)
    min_y -= pad_y
    max_y += pad_y
    span_y = max(1e-6, max_y - min_y)

    def _to_px(xv: float, yv: float) -> Tuple[int, int]:
        px = margin_l + int(((xv - min_x) / span_x) * pw)
        py = margin_t + ph - int(((yv - min_y) / span_y) * ph)
        return px, py

    if ref_line is not None:
        _, ry = _to_px(min_x, ref_line)
        for x in range(margin_l, margin_l + pw, 8):
            _draw_line(x, ry, min(margin_l + pw, x + 4), ry, (44, 160, 44), 1)

    if avg_line is not None:
        _, ay = _to_px(min_x, avg_line)
        for x in range(margin_l, margin_l + pw, 10):
            _draw_line(x, ay, min(margin_l + pw, x + 6), ay, (214, 39, 40), 2)

    for xs, ys, color in series_list:
        if not xs:
            continue
        step = max(1, len(xs) // 1200)
        pts = [_to_px(xs[i], ys[i]) for i in range(0, len(xs), step)]
        for i in range(len(pts) - 1):
            _draw_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], color, 2)

    with open(plot_path, "wb") as f:
        writer = pypng.Writer(width=width, height=height, greyscale=False)
        writer.write(f, canvas)
    return plot_path


class TestReporter:
    """CSV 数据导出、电流曲线绘图与 Excel 汇总报告生成器。"""

    @staticmethod
    def save_stage_csv(
        session_dir: Path,
        round_idx: int,
        stage_idx: int,
        stage_name: str,
        firmware_version: str,
        chunk: SampleChunk,
    ) -> Path:
        """保存单个阶段的高精度时序 CSV 原始数据。"""
        csv_dir = session_dir / "raw_csv"
        csv_dir.mkdir(parents=True, exist_ok=True)
        fname = f"round{round_idx:02d}_stage{stage_idx:02d}_{_safe_filename(stage_name)}.csv"
        csv_path = csv_dir / fname

        headers = [
            "timestamp_s",
            "relative_time_s",
            "firmware_version",
            "round_idx",
            "stage_idx",
            "stage_name",
            "current_mA",
            "voltage_V",
            "power_mW",
            "cumulative_charge_mAh",
            "cumulative_energy_mWh",
        ]

        ts = [float(x) for x in chunk.timestamps_s]
        cur = [float(x) for x in chunk.current_mA]
        volt = [float(x) for x in chunk.voltage_V]
        pwr = [float(x) for x in chunk.power_mW]
        n = len(ts)

        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            if n == 0:
                return csv_path

            t0 = ts[0]
            default_dt = (ts[1] - ts[0]) if n >= 2 and (ts[1] > ts[0]) else 0.001
            cum_q_mah = 0.0
            cum_e_mwh = 0.0

            for i in range(n):
                dt = (ts[i] - ts[i - 1]) if i > 0 and (ts[i] >= ts[i - 1]) else default_dt
                cum_q_mah += (cur[i] * dt) / 3600.0
                cum_e_mwh += (pwr[i] * dt) / 3600.0
                writer.writerow(
                    [
                        f"{ts[i]:.6f}",
                        f"{ts[i] - t0:.6f}",
                        firmware_version,
                        round_idx,
                        stage_idx,
                        stage_name,
                        f"{cur[i]:.5f}",
                        f"{volt[i]:.5f}",
                        f"{pwr[i]:.5f}",
                        f"{cum_q_mah:.8f}",
                        f"{cum_e_mwh:.8f}",
                    ]
                )

        return csv_path

    @staticmethod
    def save_full_session_csv(
        session_dir: Path,
        firmware_version: str,
        records: List[Tuple[int, int, str, SampleChunk]],
    ) -> Path:
        """保存整个测试会话（所有轮次与所有阶段拼接）的完整原始 CSV 文件。"""
        full_csv_path = session_dir / "full_raw_samples.csv"
        headers = [
            "timestamp_s",
            "session_elapsed_s",
            "firmware_version",
            "round_idx",
            "stage_idx",
            "stage_name",
            "current_mA",
            "voltage_V",
            "power_mW",
        ]

        global_t0: Optional[float] = None
        with open(full_csv_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for round_idx, stage_idx, stage_name, chunk in records:
                ts = [float(x) for x in chunk.timestamps_s]
                if not ts:
                    continue
                if global_t0 is None:
                    global_t0 = ts[0]
                cur = [float(x) for x in chunk.current_mA]
                volt = [float(x) for x in chunk.voltage_V]
                pwr = [float(x) for x in chunk.power_mW]
                for t_val, c_val, v_val, p_val in zip(ts, cur, volt, pwr):
                    writer.writerow(
                        [
                            f"{t_val:.6f}",
                            f"{t_val - global_t0:.6f}",
                            firmware_version,
                            round_idx,
                            stage_idx,
                            stage_name,
                            f"{c_val:.5f}",
                            f"{v_val:.5f}",
                            f"{p_val:.5f}",
                        ]
                    )
        return full_csv_path

    @staticmethod
    def save_stage_plot(
        session_dir: Path,
        metrics: StageMetrics,
        chunk: SampleChunk,
    ) -> Path:
        """绘制单个阶段的电流时序曲线图。"""
        plots_dir = session_dir / "plots"
        plots_dir.mkdir(parents=True, exist_ok=True)
        fname = f"round{metrics.round_idx:02d}_stage{metrics.stage_idx:02d}_{_safe_filename(metrics.stage_name)}.png"
        plot_path = plots_dir / fname

        ts = [float(x) for x in chunk.timestamps_s]
        cur = [float(x) for x in chunk.current_mA]
        rel_t = [t - ts[0] for t in ts] if ts else [0.0]
        if not cur:
            cur = [0.0]

        if HAS_MATPLOTLIB:
            fig, ax = plt.subplots(figsize=(9, 4.2), dpi=130)
            ax.plot(rel_t, cur, color="#1f77b4", linewidth=1.1, label="实时电流 (mA)")
            ax.axhline(
                metrics.avg_current_mA,
                color="#d62728",
                linestyle="--",
                linewidth=1.4,
                label=f"平均电流: {metrics.avg_current_mA:.4f} mA",
            )
            if metrics.expected_avg_mA is not None:
                ax.axhline(
                    metrics.expected_avg_mA,
                    color="#2ca02c",
                    linestyle=":",
                    linewidth=1.3,
                    label=f"参考基准: {metrics.expected_avg_mA:.4f} mA",
                )

            ax.set_title(
                f"[{metrics.firmware_version}] 第 {metrics.round_idx} 轮 - 阶段 {metrics.stage_idx}: {metrics.stage_name}\n"
                f"平均: {metrics.avg_current_mA:.3f} mA | 最大: {metrics.max_current_mA:.3f} mA | "
                f"最小: {metrics.min_current_mA:.3f} mA | 能耗: {metrics.energy_mWh:.5f} mWh ({metrics.energy_mJ:.2f} mJ)",
                fontsize=10,
            )
            ax.set_xlabel("阶段相对时间 (s)")
            ax.set_ylabel("电流 (mA)")
            ax.grid(True, linestyle="--", alpha=0.35)
            ax.legend(loc="upper right", fontsize=8.5)
            fig.tight_layout()
            fig.savefig(plot_path)
            plt.close(fig)
            return plot_path

        return _render_waveform_png_pypng(
            plot_path=plot_path,
            series_list=[(rel_t, cur, (31, 119, 180))],
            avg_line=metrics.avg_current_mA,
            ref_line=metrics.expected_avg_mA,
        )

    @staticmethod
    def save_session_overview_plot(
        session_dir: Path,
        result: TestSessionResult,
        records: List[Tuple[int, int, str, SampleChunk]],
    ) -> Path:
        """绘制第 1 轮全阶段连续电流曲线着色图 + 各阶段平均电流对比图。"""
        plot_path = session_dir / "session_overview.png"
        round1_records = [r for r in records if r[0] == 1] or records

        if HAS_MATPLOTLIB:
            fig, (ax_wave, ax_bar) = plt.subplots(2, 1, figsize=(11, 7.5), dpi=130)
            palette = [
                "#1f77b4",
                "#ff7f0e",
                "#2ca02c",
                "#d62728",
                "#9467bd",
                "#8c564b",
                "#e377c2",
                "#17becf",
            ]
            cursor_t = 0.0
            for idx, (_, stage_idx, stage_name, chunk) in enumerate(round1_records):
                ts = [float(x) for x in chunk.timestamps_s]
                cur = [float(x) for x in chunk.current_mA]
                if not ts:
                    continue
                rel_t = [(t - ts[0]) + cursor_t for t in ts]
                color = palette[idx % len(palette)]
                ax_wave.plot(rel_t, cur, color=color, linewidth=1.0, label=f"S{stage_idx}:{stage_name}")
                ax_wave.axvspan(rel_t[0], rel_t[-1], color=color, alpha=0.08)
                cursor_t = float(rel_t[-1]) + 0.05

            ax_wave.set_title(
                f"ESP32 分阶段电流曲线总览 (固件: {result.firmware_version} | 设备: {result.device_info.display_name})",
                fontsize=11,
                fontweight="bold",
            )
            ax_wave.set_xlabel("测试阶段累计采样时间 (s)")
            ax_wave.set_ylabel("电流 (mA)")
            ax_wave.grid(True, linestyle="--", alpha=0.35)
            if len(round1_records) <= 12:
                ax_wave.legend(loc="upper right", fontsize=8, ncol=3)

            agg = result.aggregated_stages
            if agg:
                names = [f"S{r['stage_idx']}:{r['stage_name']}" for r in agg]
                avgs = [r["avg_current_mA"] for r in agg]
                x = list(range(len(names)))
                bars = ax_bar.bar(x, avgs, width=0.55, color="#2b6cb0", alpha=0.88, label="平均电流 (mA)")
                if any(r.get("expected_avg_mA") is not None for r in agg):
                    exps = [r["expected_avg_mA"] if r.get("expected_avg_mA") is not None else float("nan") for r in agg]
                    ax_bar.plot(x, exps, "o--", color="#e53e3e", linewidth=1.5, label="预期基准电流 (mA)")
                for bar, val in zip(bars, avgs):
                    ax_bar.text(
                        bar.get_x() + bar.get_width() / 2.0,
                        bar.get_height(),
                        f"{val:.2f}",
                        ha="center",
                        va="bottom",
                        fontsize=7.5,
                    )
                ax_bar.set_xticks(x)
                ax_bar.set_xticklabels(names, rotation=25, ha="right", fontsize=8.5)
                ax_bar.set_ylabel("平均电流 (mA)")
                ax_bar.set_title("各测试阶段平均电流汇总对比", fontsize=10.5, fontweight="bold")
                ax_bar.grid(True, axis="y", linestyle="--", alpha=0.35)
                ax_bar.legend(loc="upper left", fontsize=8.5)

            fig.tight_layout()
            fig.savefig(plot_path)
            plt.close(fig)
            return plot_path

        # pypng 兜底绘制多阶段分色波形图
        rgb_palette = [
            (31, 119, 180),
            (255, 127, 14),
            (44, 160, 44),
            (214, 39, 40),
            (148, 103, 189),
            (140, 86, 75),
            (227, 119, 194),
            (23, 190, 207),
        ]
        series_list = []
        cursor_t = 0.0
        for idx, (_, _, _, chunk) in enumerate(round1_records):
            ts = [float(x) for x in chunk.timestamps_s]
            cur = [float(x) for x in chunk.current_mA]
            if not ts:
                continue
            rel_t = [(t - ts[0]) + cursor_t for t in ts]
            series_list.append((rel_t, cur, rgb_palette[idx % len(rgb_palette)]))
            cursor_t = float(rel_t[-1]) + 0.05

        return _render_waveform_png_pypng(
            plot_path=plot_path,
            series_list=series_list,
            width=960,
            height=400,
        )

    @staticmethod
    def save_firmware_comparison_plot(
        output_dir: Path,
        sessions: List[TestSessionResult],
    ) -> Optional[Path]:
        """当安装有 Matplotlib 时额外导出独立的多固件对比 PNG 图；Excel 内已自带原生可交互对比图。"""
        if not sessions or not HAS_MATPLOTLIB:
            return None
        output_dir.mkdir(parents=True, exist_ok=True)
        plot_path = output_dir / "firmware_comparison_chart.png"

        comp_rows = PowerAnalyzer.compare_firmwares(sessions, baseline_index=0)
        if not comp_rows:
            return None

        stage_names = [r["stage_name"] for r in comp_rows]
        n_stages = len(stage_names)
        n_fws = len(sessions)
        x = list(range(n_stages))
        total_width = 0.76
        bar_w = total_width / max(1, n_fws)

        colors = ["#2b6cb0", "#38a169", "#dd6b20", "#e53e3e", "#805ad5", "#319795"]
        fig, ax = plt.subplots(figsize=(max(9.5, n_stages * 0.9), 5.0), dpi=130)

        for fw_idx, sess in enumerate(sessions):
            vals = []
            for r in comp_rows:
                fw_entry = r["firmwares"][fw_idx]
                vals.append(fw_entry["avg_current_mA"] if fw_entry["avg_current_mA"] is not None else 0.0)
            offset = (fw_idx - (n_fws - 1) / 2.0) * bar_w
            xs_shifted = [xi + offset for xi in x]
            bars = ax.bar(
                xs_shifted,
                vals,
                width=bar_w * 0.92,
                color=colors[fw_idx % len(colors)],
                label=f"{sess.firmware_version} ({sess.session_id[-15:]})",
            )
            if n_stages <= 12:
                for b, v in zip(bars, vals):
                    if v > 0:
                        ax.text(
                            b.get_x() + b.get_width() / 2.0,
                            b.get_height(),
                            f"{v:.2f}",
                            ha="center",
                            va="bottom",
                            fontsize=7,
                        )

        ax.set_title("不同固件版本各阶段平均电流对比 (mA)", fontsize=11.5, fontweight="bold")
        ax.set_xticks(x)
        ax.set_xticklabels(stage_names, rotation=25, ha="right", fontsize=8.5)
        ax.set_ylabel("平均电流 (mA)")
        ax.grid(True, axis="y", linestyle="--", alpha=0.35)
        ax.legend(loc="best", fontsize=8.5)
        fig.tight_layout()
        fig.savefig(plot_path)
        plt.close(fig)
        return plot_path

    @classmethod
    def generate_excel_report(
        cls,
        session_dir: Path,
        primary_session: TestSessionResult,
        comparison_sessions: Optional[List[TestSessionResult]] = None,
        report_filename: Optional[str] = None,
    ) -> Path:
        """
        生成包含 4 个专业工作表的 Excel 汇总及多固件对比报告：
        - Sheet 1: 测试概览与设备配置
        - Sheet 2: 分阶段汇总统计 (带 OpenPyXL 原生柱状图)
        - Sheet 3: 多轮测试明细
        - Sheet 4: 多固件版本对比 (带 OpenPyXL 原生多固件对比图)
        """
        session_dir.mkdir(parents=True, exist_ok=True)
        sessions = comparison_sessions or [primary_session]
        fname = report_filename or f"ESP32_功耗测试报告_{_safe_filename(primary_session.firmware_version)}.xlsx"
        excel_path = session_dir / fname

        wb = Workbook()
        title_font = Font(name="Microsoft YaHei", size=13, bold=True, color="FFFFFF")
        header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
        section_font = Font(name="Microsoft YaHei", size=10.5, bold=True, color="1A365D")
        body_font = Font(name="Microsoft YaHei", size=9.5)
        bold_body_font = Font(name="Microsoft YaHei", size=9.5, bold=True)

        title_fill = PatternFill("solid", fgColor="1A365D")
        header_fill = PatternFill("solid", fgColor="2B6CB0")
        section_fill = PatternFill("solid", fgColor="EBF8FF")
        zebra_fill = PatternFill("solid", fgColor="F7FAFC")
        pass_fill = PatternFill("solid", fgColor="C6F6D5")
        warn_fill = PatternFill("solid", fgColor="FEFCBF")
        high_fill = PatternFill("solid", fgColor="FED7D7")

        thin_side = Side(style="thin", color="CBD5E0")
        border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
        center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
        right_align = Alignment(horizontal="right", vertical="center")

        # ==================== Sheet 1: 测试概览与设备配置 ====================
        ws_info = wb.active
        ws_info.title = "1_测试概览与设备配置"
        ws_info.merge_cells("A1:D1")
        ws_info["A1"] = "Joulescope JS220 ESP32 自动化功耗测试报告"
        ws_info["A1"].font = title_font
        ws_info["A1"].fill = title_fill
        ws_info["A1"].alignment = center_align
        ws_info.row_dimensions[1].height = 30

        dev = primary_session.device_info
        cfg = primary_session.config
        info_rows = [
            ("测试配置与设备识别信息", "", "", ""),
            ("测试任务名称", primary_session.session_name, "测试执行时间", primary_session.created_at),
            ("当前固件版本", primary_session.firmware_version, "测试轮数 (Rounds)", str(cfg.rounds)),
            ("Joulescope 型号", dev.model, "设备序列号 (SN)", dev.serial_number),
            ("设备硬件版本", dev.hardware_version, "设备固件/驱动版本", f"{dev.firmware_version} / {dev.driver_version}"),
            ("设备工作模式", "模拟设备 (Mock)" if dev.is_mock else "实体硬件 (JS220)", "设备路径", dev.device_path),
            ("采样模式", cfg.sampling.mode, "硬件采样率 (Hz)", f"{cfg.sampling.sample_rate:,}"),
            ("CSV降采样存储频率 (Hz)", f"{cfg.sampling.downsample_hz:,}", "电流量程 / 电压量程", f"{cfg.sampling.current_range} / {cfg.sampling.voltage_range}"),
            (
                "Joulescope (.jls) 录制",
                "开启 (支持导入 Joulescope 查看)" if cfg.sampling.save_jls else "关闭",
                "全流程 JLS 波形文件",
                Path(primary_session.full_jls_path).name if primary_session.full_jls_path else "未生成",
            ),
            ("ESP32 串口状态", "启用" if cfg.serial.enabled else "禁用", "串口号 @ 波特率", f"{cfg.serial.port} @ {cfg.serial.baudrate}"),
            ("参与对比固件数量", str(len(sessions)), "对比固件版本清单", ", ".join(s.firmware_version for s in sessions)),
        ]

        for r_idx, row_vals in enumerate(info_rows, start=3):
            if r_idx == 3:
                ws_info.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=4)
                cell = ws_info.cell(row=r_idx, column=1, value=row_vals[0])
                cell.font = section_font
                cell.fill = section_fill
                cell.alignment = left_align
                ws_info.row_dimensions[r_idx].height = 24
                continue

            ws_info.row_dimensions[r_idx].height = 21
            for c_idx, val in enumerate(row_vals, start=1):
                c = ws_info.cell(row=r_idx, column=c_idx, value=val)
                c.border = border
                if c_idx in (1, 3):
                    c.font = bold_body_font
                    c.fill = zebra_fill
                    c.alignment = left_align
                else:
                    c.font = body_font
                    c.alignment = left_align

        cls._auto_fit_columns(ws_info, min_width=16, max_width=45)

        # ==================== Sheet 2: 分阶段汇总统计 ====================
        ws_sum = wb.create_sheet(title="2_分阶段汇总统计")
        sum_headers = [
            "固件版本",
            "阶段序号",
            "阶段名称",
            "阶段说明",
            "串口控制指令",
            "测试轮数",
            "平均采样时长 (s)",
            "平均电流 (mA)",
            "轮间标准差 (mA)",
            "最大电流 (mA)",
            "最小电流 (mA)",
            "P95 电流 (mA)",
            "平均电压 (V)",
            "平均功率 (mW)",
            "平均电荷 (mAh)",
            "平均能耗 (mJ)",
            "平均能耗 (mWh)",
            "预期电流 (mA)",
            "偏差 (%)",
        ]
        cls._write_table_header(ws_sum, 1, sum_headers, header_font, header_fill, center_align, border)

        row_cursor = 2
        for sess in sessions:
            agg_list = sess.aggregated_stages or PowerAnalyzer.aggregate_multi_round(sess.stage_metrics)
            for item in agg_list:
                vals = [
                    item["firmware_version"],
                    item["stage_idx"],
                    item["stage_name"],
                    item["description"],
                    item["uart_cmd"],
                    item["rounds_count"],
                    item["avg_duration_s"],
                    item["avg_current_mA"],
                    item["round_std_mA"],
                    item["max_current_mA"],
                    item["min_current_mA"],
                    item["p95_current_mA"],
                    item["avg_voltage_V"],
                    item["avg_power_mW"],
                    item["charge_mAh"],
                    item["energy_mJ"],
                    item["energy_mWh"],
                    item["expected_avg_mA"] if item["expected_avg_mA"] is not None else "—",
                    f"{item['deviation_pct']:+.2f}%" if item["deviation_pct"] is not None else "—",
                ]
                ws_sum.row_dimensions[row_cursor].height = 20
                for col_i, v in enumerate(vals, start=1):
                    cell = ws_sum.cell(row=row_cursor, column=col_i, value=v)
                    cell.font = body_font
                    cell.border = border
                    if row_cursor % 2 == 1:
                        cell.fill = zebra_fill
                    if isinstance(v, (int, float)) and col_i > 2:
                        cell.alignment = right_align
                    elif col_i in (1, 2, 6, 19):
                        cell.alignment = center_align
                    else:
                        cell.alignment = left_align
                row_cursor += 1

        cls._auto_fit_columns(ws_sum, min_width=12, max_width=32)

        # 添加 Excel 原生分阶段平均电流柱状图（无需第三方图片库即可在 Excel 中直接交互查看）
        if row_cursor > 2:
            bar_chart = BarChart()
            bar_chart.type = "col"
            bar_chart.style = 10
            bar_chart.title = "各测试阶段平均电流 (mA) 与最大电流 (mA)"
            bar_chart.y_axis.title = "电流 (mA)"
            bar_chart.x_axis.title = "测试阶段"
            data_ref = Reference(ws_sum, min_col=8, max_col=8, min_row=1, max_row=row_cursor - 1)
            cats_ref = Reference(ws_sum, min_col=3, min_row=2, max_row=row_cursor - 1)
            bar_chart.add_data(data_ref, titles_from_data=True)
            bar_chart.set_categories(cats_ref)
            bar_chart.width = 22
            bar_chart.height = 11
            ws_sum.add_chart(bar_chart, f"A{row_cursor + 2}")

        # ==================== Sheet 3: 多轮测试明细 ====================
        ws_detail = wb.create_sheet(title="3_多轮测试明细")
        detail_headers = [
            "固件版本",
            "轮次 (Round)",
            "阶段序号",
            "阶段名称",
            "阶段说明",
            "串口控制指令",
            "开始时间",
            "采样时长 (s)",
            "采样点数",
            "平均电流 (mA)",
            "最大电流 (mA)",
            "最小电流 (mA)",
            "标准差 (mA)",
            "P95 电流 (mA)",
            "P99 电流 (mA)",
            "平均电压 (V)",
            "平均功率 (mW)",
            "峰值功率 (mW)",
            "电荷量 (mC)",
            "电荷量 (mAh)",
            "能耗 (mJ)",
            "能耗 (mWh)",
            "参考基准 (mA)",
            "偏差 (%)",
            "判定状态",
            "原始CSV文件",
            "JLS波形文件",
        ]
        cls._write_table_header(ws_detail, 1, detail_headers, header_font, header_fill, center_align, border)

        d_row = 2
        for sess in sessions:
            for m in sess.stage_metrics:
                vals = [
                    m.firmware_version,
                    m.round_idx,
                    m.stage_idx,
                    m.stage_name,
                    m.description,
                    m.uart_cmd,
                    m.start_time_iso,
                    m.duration_s,
                    m.sample_count,
                    m.avg_current_mA,
                    m.max_current_mA,
                    m.min_current_mA,
                    m.std_current_mA,
                    m.p95_current_mA,
                    m.p99_current_mA,
                    m.avg_voltage_V,
                    m.avg_power_mW,
                    m.max_power_mW,
                    m.charge_mC,
                    m.charge_mAh,
                    m.energy_mJ,
                    m.energy_mWh,
                    m.expected_avg_mA if m.expected_avg_mA is not None else "—",
                    f"{m.deviation_pct:+.2f}%" if m.deviation_pct is not None else "—",
                    m.pass_status,
                    m.csv_file,
                    m.jls_file or "—",
                ]
                ws_detail.row_dimensions[d_row].height = 19
                for col_i, v in enumerate(vals, start=1):
                    cell = ws_detail.cell(row=d_row, column=col_i, value=v)
                    cell.font = body_font
                    cell.border = border
                    if d_row % 2 == 1:
                        cell.fill = zebra_fill
                    if col_i == 25:
                        cell.alignment = center_align
                        if v == "PASS":
                            cell.fill = pass_fill
                        elif v == "WARN":
                            cell.fill = warn_fill
                    elif isinstance(v, (int, float)) and col_i > 3:
                        cell.alignment = right_align
                    elif col_i in (1, 2, 3, 7, 24):
                        cell.alignment = center_align
                    else:
                        cell.alignment = left_align
                d_row += 1

        cls._auto_fit_columns(ws_detail, min_width=11, max_width=30)

        # ==================== Sheet 4: 多固件版本对比 ====================
        ws_cmp = wb.create_sheet(title="4_多固件版本对比")
        comp_rows = PowerAnalyzer.compare_firmwares(sessions, baseline_index=0)

        cmp_headers = ["阶段名称", "阶段说明", "串口指令", f"基准固件 ({sessions[0].firmware_version}) 平均电流 (mA)"]
        for idx, sess in enumerate(sessions):
            tag = f"{sess.firmware_version}"
            if idx == 0:
                cmp_headers.extend([f"{tag} 最大电流 (mA)", f"{tag} 能耗 (mWh)"])
            else:
                cmp_headers.extend(
                    [
                        f"{tag} 平均电流 (mA)",
                        f"{tag} 电流差值 ΔI (mA)",
                        f"{tag} 电流变化率 ΔI (%)",
                        f"{tag} 能耗 (mWh)",
                        f"{tag} 能耗变化率 ΔE (%)",
                        f"{tag} 功耗趋势",
                    ]
                )

        cls._write_table_header(ws_cmp, 1, cmp_headers, header_font, header_fill, center_align, border)

        c_row = 2
        for entry in comp_rows:
            row_vals = [
                entry["stage_name"],
                entry["description"],
                entry["uart_cmd"],
                entry["baseline_avg_mA"] if entry["baseline_avg_mA"] is not None else 0.0,
            ]
            fws = entry["firmwares"]
            for idx, fw_item in enumerate(fws):
                if idx == 0:
                    row_vals.extend(
                        [
                            fw_item["max_current_mA"] if fw_item["max_current_mA"] is not None else 0.0,
                            fw_item["energy_mWh"] if fw_item["energy_mWh"] is not None else 0.0,
                        ]
                    )
                else:
                    row_vals.extend(
                        [
                            fw_item["avg_current_mA"] if fw_item["avg_current_mA"] is not None else 0.0,
                            fw_item["delta_mA"] if fw_item["delta_mA"] is not None else 0.0,
                            f"{fw_item['delta_pct']:+.2f}%" if fw_item["delta_pct"] is not None else "—",
                            fw_item["energy_mWh"] if fw_item["energy_mWh"] is not None else 0.0,
                            f"{fw_item['energy_delta_pct']:+.2f}%" if fw_item["energy_delta_pct"] is not None else "—",
                            fw_item["trend"],
                        ]
                    )

            ws_cmp.row_dimensions[c_row].height = 20
            for col_i, v in enumerate(row_vals, start=1):
                cell = ws_cmp.cell(row=c_row, column=col_i, value=v)
                cell.font = body_font
                cell.border = border
                if c_row % 2 == 1:
                    cell.fill = zebra_fill
                if isinstance(v, str) and v.startswith("降低"):
                    cell.fill = pass_fill
                    cell.alignment = center_align
                elif isinstance(v, str) and v.startswith("升高"):
                    cell.fill = high_fill
                    cell.alignment = center_align
                elif isinstance(v, (int, float)):
                    cell.alignment = right_align
                else:
                    cell.alignment = left_align
            c_row += 1

        cls._auto_fit_columns(ws_cmp, min_width=13, max_width=32)

        # 生成独立多固件对比 PNG 图（若安装了 Matplotlib）
        cls.save_firmware_comparison_plot(session_dir, sessions)

        # 在 Sheet 4 下方写入紧凑型多固件平均电流矩阵并插入 Excel 原生分组对比柱状图
        if comp_rows:
            matrix_start_row = c_row + 3
            ws_cmp.cell(row=matrix_start_row, column=1, value="阶段名称").font = bold_body_font
            for fw_i, sess in enumerate(sessions, start=2):
                c = ws_cmp.cell(row=matrix_start_row, column=fw_i, value=f"{sess.firmware_version} 平均电流(mA)")
                c.font = bold_body_font

            for s_idx, entry in enumerate(comp_rows, start=1):
                r_num = matrix_start_row + s_idx
                ws_cmp.cell(row=r_num, column=1, value=entry["stage_name"]).font = body_font
                for fw_i, fw_item in enumerate(entry["firmwares"], start=2):
                    ws_cmp.cell(
                        row=r_num,
                        column=fw_i,
                        value=fw_item["avg_current_mA"] if fw_item["avg_current_mA"] is not None else 0.0,
                    ).font = body_font

            cmp_chart = BarChart()
            cmp_chart.type = "col"
            cmp_chart.grouping = "clustered"
            cmp_chart.style = 11
            cmp_chart.title = "多固件版本分阶段平均电流对比 (mA)"
            cmp_chart.y_axis.title = "平均电流 (mA)"
            cmp_chart.x_axis.title = "测试阶段"

            data_ref = Reference(
                ws_cmp,
                min_col=2,
                max_col=1 + len(sessions),
                min_row=matrix_start_row,
                max_row=matrix_start_row + len(comp_rows),
            )
            cats_ref = Reference(
                ws_cmp,
                min_col=1,
                min_row=matrix_start_row + 1,
                max_row=matrix_start_row + len(comp_rows),
            )
            cmp_chart.add_data(data_ref, titles_from_data=True)
            cmp_chart.set_categories(cats_ref)
            cmp_chart.width = 24
            cmp_chart.height = 12
            ws_cmp.add_chart(cmp_chart, f"A{matrix_start_row + len(comp_rows) + 2}")

        wb.save(excel_path)
        return excel_path

    @staticmethod
    def _write_table_header(ws, row_idx: int, headers: List[str], font, fill, align, border) -> None:
        ws.row_dimensions[row_idx].height = 26
        for col_idx, text in enumerate(headers, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=text)
            c.font = font
            c.fill = fill
            c.alignment = align
            c.border = border

    @staticmethod
    def _auto_fit_columns(ws, min_width: int = 12, max_width: int = 36) -> None:
        for col in ws.columns:
            col_letter = get_column_letter(col[0].column)
            max_len = 0
            for cell in col:
                if cell.row == 1 and ws.title == "1_测试概览与设备配置":
                    continue
                val_str = str(cell.value or "")
                cn_count = sum(1 for ch in val_str if "\u4e00" <= ch <= "\u9fff")
                est_len = len(val_str) + int(cn_count * 0.75)
                if est_len > max_len:
                    max_len = est_len
            ws.column_dimensions[col_letter].width = max(min_width, min(max_width, max_len + 4))
