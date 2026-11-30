"""
Qt 后台工作线程封装 (QThread)，用于在后台运行多轮多阶段功耗测试并实时向 GUI 推送波形与状态。
"""

from __future__ import annotations

import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QThread, Signal

from core.models import TestSessionConfig
from core.orchestrator import TestOrchestrator


class TestRunnerWorker(QThread):
    """自动化测试后台执行线程。"""

    sig_status = Signal(str)
    sig_stage_start = Signal(int, int, object)           # (round_idx, stage_idx, TestStage)
    sig_sample_chunk = Signal(int, int, str, object)     # (round_idx, stage_idx, stage_name, SampleChunk)
    sig_stage_complete = Signal(object)                  # (StageMetrics)
    sig_serial_log = Signal(str)
    sig_progress = Signal(int, int)                      # (current_step, total_steps)
    sig_finished = Signal(object)                        # (TestSessionResult)
    sig_error = Signal(str)

    def __init__(
        self,
        config: TestSessionConfig,
        base_dir: Optional[Path] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.base_dir = base_dir
        self.orchestrator = TestOrchestrator()

        # 绑定回调到 Qt Signal
        self.orchestrator.on_status = self.sig_status.emit
        self.orchestrator.on_stage_start = self.sig_stage_start.emit
        self.orchestrator.on_sample_chunk = self.sig_sample_chunk.emit
        self.orchestrator.on_stage_complete = self.sig_stage_complete.emit
        self.orchestrator.on_serial_log = self.sig_serial_log.emit
        self.orchestrator.on_progress = self.sig_progress.emit

    def request_stop(self) -> None:
        self.orchestrator.stop()

    def run(self) -> None:
        try:
            result = self.orchestrator.run_session(self.config, base_dir=self.base_dir)
            self.sig_finished.emit(result)
        except Exception as exc:
            detail = f"{exc}\n{traceback.format_exc()}"
            self.sig_error.emit(detail)
