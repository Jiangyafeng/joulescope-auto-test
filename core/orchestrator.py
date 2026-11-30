"""
多轮、多阶段 ESP32 自动化功耗测试编排引擎 (TestOrchestrator)。
将 Joulescope JS220 采样控制、ESP32 串口指令与日志/GPI触发、实时数据回调及报表导出串联为完整闭环。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .analyzer import PowerAnalyzer
from .dut_serial import Esp32SerialController
from .jls_recorder import JlsStreamRecorder, has_jls_support, safe_jls_stem
from .js220_driver import JS220Controller, SampleChunk
from .models import (
    DeviceInfo,
    StageMetrics,
    TestSessionConfig,
    TestSessionResult,
    TestStage,
)
from .reporter import TestReporter

logger = logging.getLogger(__name__)


class TestOrchestrator:
    """自动化测试执行引擎，支持 CLI 与 GUI 两种宿主调用。"""

    def __init__(
        self,
        js_controller: Optional[JS220Controller] = None,
        serial_controller: Optional[Esp32SerialController] = None,
    ) -> None:
        self.js = js_controller or JS220Controller()
        self.serial = serial_controller or Esp32SerialController()
        self.abort_event = threading.Event()

        # 回调钩子
        self.on_status: Optional[Callable[[str], None]] = None
        self.on_stage_start: Optional[Callable[[int, int, TestStage], None]] = None
        self.on_sample_chunk: Optional[Callable[[int, int, str, SampleChunk], None]] = None
        self.on_stage_complete: Optional[Callable[[StageMetrics], None]] = None
        self.on_serial_log: Optional[Callable[[str], None]] = None
        self.on_progress: Optional[Callable[[int, int], None]] = None

    def stop(self) -> None:
        """请求中止正在运行的自动化测试。"""
        self.abort_event.set()
        self._emit_status("收到停止指令，正在安全中止当前采样阶段...")

    def _emit_status(self, message: str) -> None:
        logger.info(message)
        if self.on_status:
            try:
                self.on_status(message)
            except Exception:
                pass

    def _wait_interruptible(self, seconds: float) -> bool:
        """可被 abort_event 中断的等待，返回 True 表示正常结束，False 表示被中止。"""
        if seconds <= 0:
            return not self.abort_event.is_set()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.abort_event.is_set():
                return False
            time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))
        return not self.abort_event.is_set()

    def _wait_stage_start_trigger(self, stage: TestStage) -> None:
        """根据阶段配置等待开始触发信号（串口日志正则或 GPI 电平）。"""
        trig = (stage.start_trigger or "immediate").lower()
        if trig == "immediate":
            return

        timeout_s = max(0.5, float(stage.start_timeout_s))
        if trig == "uart_regex" and stage.start_uart_regex:
            self._emit_status(
                f"阶段 [{stage.name}] 等待串口触发正则: '{stage.start_uart_regex}' (超时 {timeout_s:.1f}s)..."
            )
            first_wait = min(1.2, timeout_s)
            matched = self.serial.wait_for_regex(
                stage.start_uart_regex,
                timeout_s=first_wait,
                abort_event=self.abort_event,
            )
            # 若上一阶段处于双核死循环 (如 CoreMark) 导致未响应串口命令，自动复位芯片并重发本阶段指令
            if matched is None and not self.abort_event.is_set() and stage.uart_cmd and self.serial.is_open:
                self._emit_status(
                    f"阶段 [{stage.name}] 芯片正处于上一阶段负载循环中，自动 DTR/RTS 复位并重发指令: {stage.uart_cmd}"
                )
                self.serial.reset_dut(boot_wait_s=1.2)
                self.serial.clear_trigger_window()
                self.serial.send_command(stage.uart_cmd)
                remain_wait = max(1.0, timeout_s - first_wait)
                matched = self.serial.wait_for_regex(
                    stage.start_uart_regex,
                    timeout_s=remain_wait,
                    abort_event=self.abort_event,
                )

            if matched is not None:
                self._emit_status(f"阶段 [{stage.name}] 串口触发成功: {matched}")
            else:
                self._emit_status(f"阶段 [{stage.name}] 等待串口触发超时，直接开始采集。")

        elif trig in ("gpi_high", "gpi_low"):
            target_level = 1 if trig == "gpi_high" else 0
            self._emit_status(
                f"阶段 [{stage.name}] 等待 JS220 GPI0={target_level} 触发信号 (超时 {timeout_s:.1f}s)..."
            )
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline and not self.abort_event.is_set():
                if self.js.get_gpi0_level() == target_level:
                    self._emit_status(f"阶段 [{stage.name}] 检测到 GPI0={target_level}，触发成功。")
                    return
                time.sleep(0.02)
            self._emit_status(f"阶段 [{stage.name}] 等待 GPI0 触发超时，直接开始采集。")

    def _build_stop_condition(self, stage: TestStage) -> Optional[Callable[[], bool]]:
        """构建阶段提前结束条件检测函数。"""
        stop_trig = (stage.stop_trigger or "duration").lower()
        if stop_trig == "uart_regex" and stage.stop_uart_regex:
            pattern = stage.stop_uart_regex
            return lambda: self.serial.check_regex_matched(pattern)
        if stop_trig == "gpi_high":
            return lambda: self.js.get_gpi0_level() == 1
        if stop_trig == "gpi_low":
            return lambda: self.js.get_gpi0_level() == 0
        return None

    def run_session(
        self,
        config: TestSessionConfig,
        base_dir: Optional[str | Path] = None,
    ) -> TestSessionResult:
        """
        执行完整的多轮、多阶段自动化测试会话，并自动生成：
        - 分阶段及全量 CSV 原始数据
        - 分阶段及全流程电流曲线 PNG 图
        - Excel 汇总报告与 session_summary.json
        """
        self.abort_event.clear()
        if not config.stages:
            raise ValueError("测试阶段列表为空，请至少配置一个测试阶段。")

        root_dir = Path(base_dir) if base_dir else Path.cwd()
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_fw = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in config.firmware_version)
        session_id = f"{timestamp_str}_{safe_fw}"

        out_root = Path(config.output_dir)
        if not out_root.is_absolute():
            out_root = root_dir / out_root
        session_dir = out_root / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        # 绑定串口日志回调
        if self.on_serial_log:
            self.serial.register_log_callback(self.on_serial_log)

        self.js._use_mock = config.use_mock_device
        self.serial._use_mock = config.use_mock_device

        created_at = datetime.now().isoformat(timespec="seconds")
        all_stage_metrics: List[StageMetrics] = []
        full_chunks_records: List[Tuple[int, int, str, SampleChunk]] = []
        session_jls_recorder: Optional[JlsStreamRecorder] = None
        full_jls_file: Optional[Path] = None

        try:
            # 1. 打开并识别 Joulescope JS220
            self._emit_status("正在扫描并连接 Joulescope JS220 设备...")
            dev_info: DeviceInfo = self.js.open(
                serial_filter=config.device_serial_filter,
                allow_mock_fallback=config.use_mock_device,
            )
            self._emit_status(f"已就绪设备: {dev_info.display_name} (FW: {dev_info.firmware_version})")

            # 2. 配置采样率、采样模式与量程
            self.js.configure(config.sampling)

            # 2.5 根据配置开启或关闭官方 Joulescope (.jls) 原始波形同步录制
            enable_jls = bool(config.sampling.save_jls)
            jls_fs = self.js.get_jls_sample_rate()
            jls_dir = session_dir / "jls"
            if enable_jls and not has_jls_support():
                self._emit_status("提示: 当前环境未安装 pyjls，已自动跳过 .jls 波形录制（CSV/PNG/Excel 正常生成）。")
                enable_jls = False

            if enable_jls:
                jls_dir.mkdir(parents=True, exist_ok=True)
                full_jls_file = session_dir / "full_session_waveform.jls"
                session_notes = (
                    f"Session: {config.session_name}\n"
                    f"Firmware: {config.firmware_version}\n"
                    f"Device: {dev_info.display_name}\n"
                    f"Sampling Mode: {config.sampling.mode} | JLS Sample Rate: {jls_fs} Hz\n"
                    f"Created At: {created_at}\n"
                )
                session_jls_recorder = JlsStreamRecorder(
                    filepath=full_jls_file,
                    device_info=dev_info,
                    sample_rate=jls_fs,
                    notes=session_notes,
                )
                self._emit_status(
                    f"已开启 Joulescope (.jls) 波形同步录制 (采样率: {jls_fs:,} Hz) -> {full_jls_file.name}"
                )
            else:
                self._emit_status("Joulescope (.jls) 波形录制开关已关闭 (本次仅导出 CSV / PNG / Excel)")

            # 3. 打开 ESP32 串口
            if config.serial.enabled:
                port_used = self.serial.open(config.serial, allow_mock_fallback=config.use_mock_device)
                self._emit_status(f"ESP32 串口已就绪: {port_used} @ {config.serial.baudrate} bps")

            total_rounds = max(1, int(config.rounds))
            total_stages = len(config.stages)
            total_steps = total_rounds * total_stages
            step_counter = 0

            for round_idx in range(1, total_rounds + 1):
                if self.abort_event.is_set():
                    break

                self._emit_status(
                    f"========== 开始第 {round_idx}/{total_rounds} 轮测试 (固件版本: {config.firmware_version}) =========="
                )

                if config.serial.enabled and config.serial.reset_before_round:
                    self._emit_status(f"正在复位 ESP32 并等待 {config.serial.boot_wait_s:.1f}s 启动...")
                    self.serial.reset_dut(boot_wait_s=config.serial.boot_wait_s)

                for stage_idx, stage in enumerate(config.stages, start=1):
                    if self.abort_event.is_set():
                        break

                    if self.on_stage_start:
                        try:
                            self.on_stage_start(round_idx, stage_idx, stage)
                        except Exception:
                            pass

                    self._emit_status(
                        f"[第 {round_idx} 轮 - 阶段 {stage_idx}/{total_stages}] {stage.name} | "
                        f"指令: {stage.uart_cmd or '无'} | 采样时长: {stage.duration_s}s"
                    )

                    # 设置模拟模式下的阶段电流提示
                    self.js.set_mock_hint(
                        expected_mA=stage.expected_avg_mA,
                        uart_cmd=stage.uart_cmd,
                        firmware_version=config.firmware_version,
                    )

                    # 清空串口触发窗口并发送阶段串口指令
                    if config.serial.enabled and stage.uart_cmd:
                        self.serial.clear_trigger_window()
                        self.serial.send_command(stage.uart_cmd)
                    else:
                        self.serial.clear_trigger_window()

                    # 等待开始触发信号
                    self._wait_stage_start_trigger(stage)
                    if self.abort_event.is_set():
                        break

                    # 等待阶段电流稳定时间 (settle_time_s)
                    if stage.settle_time_s > 0:
                        self._emit_status(f"阶段 [{stage.name}] 等待电流稳定 ({stage.settle_time_s:.2f}s)...")
                        if not self._wait_interruptible(stage.settle_time_s):
                            break

                    # 清空停止触发窗口并启动正式采样
                    self.serial.clear_trigger_window()
                    stop_cond = self._build_stop_condition(stage)
                    stage_start_iso = datetime.now().isoformat(timespec="seconds")

                    self._emit_status(f"阶段 [{stage.name}] 正在采样 ({stage.duration_s:.2f}s)...")

                    def _on_chunk(chk: SampleChunk, r_i=round_idx, s_i=stage_idx, s_name=stage.name) -> None:
                        if self.on_sample_chunk:
                            self.on_sample_chunk(r_i, s_i, s_name, chk)

                    stage_jls_recorder: Optional[JlsStreamRecorder] = None
                    stage_jls_path: Optional[Path] = None
                    stage_start_wall = time.time()

                    if enable_jls:
                        stage_jls_fname = f"round{round_idx:02d}_stage{stage_idx:02d}_{safe_jls_stem(stage.name)}.jls"
                        stage_jls_path = jls_dir / stage_jls_fname
                        stage_notes = (
                            f"Session: {config.session_name}\n"
                            f"Firmware: {config.firmware_version}\n"
                            f"Round: {round_idx} | Stage #{stage_idx}: {stage.name}\n"
                            f"Description: {stage.description}\n"
                            f"UART Cmd: {stage.uart_cmd}\n"
                            f"Sample Rate: {jls_fs} Hz\n"
                            f"Start Time: {stage_start_iso}\n"
                        )
                        stage_jls_recorder = JlsStreamRecorder(
                            filepath=stage_jls_path,
                            device_info=dev_info,
                            sample_rate=jls_fs,
                            notes=stage_notes,
                        )
                        stage_label = f"R{round_idx}-S{stage_idx:02d}: {stage.name}"
                        stage_jls_recorder.add_stage_annotation(stage_label, unix_ts=stage_start_wall)
                        if session_jls_recorder is not None:
                            session_jls_recorder.add_stage_annotation(stage_label, unix_ts=stage_start_wall)

                    def _on_raw_si(cur_A, volt_V, pwr_W, _s_rec=stage_jls_recorder, _ts0=stage_start_wall) -> None:
                        if _s_rec is not None:
                            _s_rec.append_si_block(cur_A, volt_V, pwr_W, unix_ts=_ts0)
                        if session_jls_recorder is not None:
                            session_jls_recorder.append_si_block(cur_A, volt_V, pwr_W, unix_ts=_ts0)

                    try:
                        stage_chunk = self.js.capture_stage(
                            duration_s=stage.duration_s,
                            stop_condition=stop_cond,
                            chunk_callback=_on_chunk,
                            abort_event=self.abort_event,
                            raw_si_callback=_on_raw_si if enable_jls else None,
                        )
                    finally:
                        if stage_jls_recorder is not None:
                            stage_jls_recorder.close()

                    # 计算阶段统计指标
                    metrics = PowerAnalyzer.compute_stage_metrics(
                        chunk=stage_chunk,
                        stage=stage,
                        firmware_version=config.firmware_version,
                        round_idx=round_idx,
                        stage_idx=stage_idx,
                        start_time_iso=stage_start_iso,
                    )

                    # 保存单阶段 CSV 与单阶段电流曲线图
                    csv_path = TestReporter.save_stage_csv(
                        session_dir=session_dir,
                        round_idx=round_idx,
                        stage_idx=stage_idx,
                        stage_name=stage.name,
                        firmware_version=config.firmware_version,
                        chunk=stage_chunk,
                    )
                    plot_path = TestReporter.save_stage_plot(
                        session_dir=session_dir,
                        metrics=metrics,
                        chunk=stage_chunk,
                    )
                    metrics.csv_file = str(csv_path.relative_to(session_dir))
                    metrics.plot_file = str(plot_path.relative_to(session_dir))
                    if stage_jls_path is not None and stage_jls_path.exists():
                        metrics.jls_file = str(stage_jls_path.relative_to(session_dir))

                    all_stage_metrics.append(metrics)
                    full_chunks_records.append((round_idx, stage_idx, stage.name, stage_chunk))

                    self._emit_status(
                        f"阶段 [{stage.name}] 完成 -> 平均: {metrics.avg_current_mA:.4f} mA | "
                        f"最大: {metrics.max_current_mA:.4f} mA | 最小: {metrics.min_current_mA:.4f} mA | "
                        f"能耗: {metrics.energy_mWh:.6f} mWh ({metrics.energy_mJ:.2f} mJ)"
                    )

                    if self.on_stage_complete:
                        try:
                            self.on_stage_complete(metrics)
                        except Exception:
                            pass

                    step_counter += 1
                    if self.on_progress:
                        try:
                            self.on_progress(step_counter, total_steps)
                        except Exception:
                            pass

                if round_idx < total_rounds and not self.abort_event.is_set():
                    if config.inter_round_delay_s > 0:
                        self._emit_status(f"轮次间隔等待 {config.inter_round_delay_s:.1f}s...")
                        self._wait_interruptible(config.inter_round_delay_s)

            # 先落盘关闭全流程 JLS 文件，确保报告与摘要能正确记录 JLS 路径
            if session_jls_recorder is not None:
                session_jls_recorder.close()
                session_jls_recorder = None

            # 4. 汇总多轮指标并导出全量 CSV、总览图、Excel 报告与 JSON 会话存档
            aggregated = PowerAnalyzer.aggregate_multi_round(all_stage_metrics)
            result = TestSessionResult(
                session_id=session_id,
                session_name=config.session_name,
                firmware_version=config.firmware_version,
                created_at=created_at,
                device_info=dev_info,
                config=config,
                stage_metrics=all_stage_metrics,
                aggregated_stages=aggregated,
                session_dir=str(session_dir),
            )

            if full_jls_file is not None and full_jls_file.exists():
                result.full_jls_path = str(full_jls_file)

            if full_chunks_records:
                full_csv = TestReporter.save_full_session_csv(
                    session_dir=session_dir,
                    firmware_version=config.firmware_version,
                    records=full_chunks_records,
                )
                result.full_csv_path = str(full_csv)

                overview_plot = TestReporter.save_session_overview_plot(
                    session_dir=session_dir,
                    result=result,
                    records=full_chunks_records,
                )
                result.overview_plot_path = str(overview_plot)

            excel_path = TestReporter.generate_excel_report(
                session_dir=session_dir,
                primary_session=result,
                comparison_sessions=[result],
            )
            result.excel_report_path = str(excel_path)

            summary_json = session_dir / "session_summary.json"
            result.summary_json_path = str(summary_json)
            result.save_json(summary_json)

            self._emit_status(f"测试完成！结果目录: {session_dir}")
            if result.full_jls_path:
                self._emit_status(f"Joulescope 波形文件 (.jls): {result.full_jls_path}")
            self._emit_status(f"Excel 汇总报告: {excel_path}")
            return result

        finally:
            if session_jls_recorder is not None:
                session_jls_recorder.close()
            if self.on_serial_log:
                self.serial.unregister_log_callback(self.on_serial_log)
            self.serial.close()
            self.js.close()
