"""
Joulescope 官方 JLS v2 波形录制与回放辅助模块。
支持：
1. 将采集到的电流 (A)、电压 (V)、功率 (W) 实时写入官方 Joulescope UI 可直接打开的 .jls (v2) 文件。
2. 支持单阶段独立 .jls 文件录制（jls/roundXX_stageXX_*.jls）与全流程拼接 .jls 文件录制（full_session_waveform.jls）。
3. 在全流程 .jls 波形中自动打上各测试阶段名称标记 (AnnotationType.TEXT)，方便在 Joulescope 软件中定位缩放。
4. 支持一键唤起系统中已安装的官方 Joulescope 软件直接打开对应 .jls 文件。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Sequence

from .models import DeviceInfo

logger = logging.getLogger(__name__)

try:
    import numpy as np
    import pyjls
    from pyjls import AnnotationType, DataType, SignalType, Writer

    HAS_PYJLS = True
except ImportError:
    np = None  # type: ignore[assignment]
    pyjls = None  # type: ignore[assignment]
    AnnotationType = None  # type: ignore[assignment]
    DataType = None  # type: ignore[assignment]
    SignalType = None  # type: ignore[assignment]
    Writer = None  # type: ignore[assignment]
    HAS_PYJLS = False


def has_jls_support() -> bool:
    """检查当前 Python 环境是否具备录制 JLS v2 文件所需的 pyjls 与 numpy 依赖。"""
    return HAS_PYJLS


def safe_jls_stem(text: str) -> str:
    """将阶段名或版本号转换为安全的文件名片段。"""
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (text or "").strip())
    return cleaned[:60] or "stage"


def open_jls_in_viewer(jls_path: str | Path) -> tuple[bool, str]:
    """
    调用系统已关联的官方 Joulescope 客户端打开指定的 .jls 波形文件。
    返回 (是否成功直接打开应用, 提示消息)。
    """
    target = Path(jls_path).resolve()
    if not target.exists():
        return False, f"找不到 JLS 波形文件:\n{target}"

    if sys.platform == "win32":
        # 1. 优先尝试 Windows 系统文件关联 (.jls -> Joulescope)
        try:
            os.startfile(str(target))
            return True, f"已调用 Joulescope 打开波形:\n{target}"
        except OSError:
            pass

        # 2. 尝试常见 Joulescope UI 安装路径
        candidate_exes = [
            Path(r"C:\Program Files\Joulescope\joulescope.exe"),
            Path(r"C:\Program Files (x86)\Joulescope\joulescope.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Joulescope\joulescope.exe")),
            Path(r"D:\Joulescope\joulescope.exe"),
            Path(r"E:\Joulescope\joulescope.exe"),
        ]
        for exe in candidate_exes:
            if exe.exists():
                try:
                    subprocess.Popen([str(exe), str(target)])
                    return True, f"已通过 {exe} 打开波形:\n{target}"
                except Exception:
                    continue

        # 3. 若未关联打开方式，自动在资源管理器中选中该 .jls 文件提示手动 File -> Open
        try:
            subprocess.Popen(["explorer", f"/select,{target}"])
        except Exception:
            pass
        return (
            False,
            f"系统尚未关联 .jls 默认打开程序，已在资源管理器中为您定位文件:\n{target}\n\n"
            f"请打开官方 Joulescope 软件，点击菜单 File -> Open 选择该文件即可查看。",
        )

    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True, f"已打开波形文件:\n{target}"
    except Exception as exc:
        return False, f"无法自动打开 {target}: {exc}"


class JlsStreamRecorder:
    """
    JLS v2 连续采样流录制器。
    信号定义严格遵循官方 Joulescope UI 规范：
      - source_id = 1 : Jetperch JS220 / JS110
      - signal_id = 1 : current (A), float32 FSR
      - signal_id = 2 : voltage (V), float32 FSR
      - signal_id = 3 : power   (W), float32 FSR
    """

    SIGNAL_CURRENT_ID = 1
    SIGNAL_VOLTAGE_ID = 2
    SIGNAL_POWER_ID = 3

    def __init__(
        self,
        filepath: str | Path,
        device_info: DeviceInfo,
        sample_rate: int,
        notes: str = "",
    ) -> None:
        if not HAS_PYJLS:
            raise RuntimeError("当前环境未安装 pyjls 或 numpy，无法录制 .jls 文件。")

        self.filepath = Path(filepath)
        self.device_info = device_info
        self.sample_rate = max(1, int(sample_rate))
        self.notes = notes

        self._wr: Optional[Writer] = None
        self._sample_id: int = 0
        self._utc_anchored: bool = False
        self._closed: bool = False

        self._open_writer()

    @property
    def sample_count(self) -> int:
        return self._sample_id

    def _open_writer(self) -> None:
        self.filepath.parent.mkdir(parents=True, exist_ok=True)
        if self.filepath.exists():
            try:
                self.filepath.unlink()
            except OSError:
                pass

        model = (self.device_info.model or "JS220").strip() or "JS220"
        serial_num = (self.device_info.serial_number or "000000").strip() or "000000"
        hw_ver = (self.device_info.hardware_version or "1.0").strip() or "1.0"
        src_name = f"{model}-{serial_num}"

        wr = Writer(str(self.filepath))
        try:
            if self.notes:
                wr.user_data(0, self.notes)

            wr.source_def(
                source_id=1,
                name=src_name,
                vendor="Jetperch",
                model=model,
                version=hw_ver,
                serial_number=serial_num,
            )

            signals_meta = [
                (self.SIGNAL_CURRENT_ID, "current", "A"),
                (self.SIGNAL_VOLTAGE_ID, "voltage", "V"),
                (self.SIGNAL_POWER_ID, "power", "W"),
            ]
            for sig_id, sig_name, sig_units in signals_meta:
                wr.signal_def(
                    signal_id=sig_id,
                    source_id=1,
                    signal_type=SignalType.FSR,
                    data_type=DataType.F32,
                    sample_rate=self.sample_rate,
                    name=sig_name,
                    units=sig_units,
                )
        except Exception:
            try:
                wr.close()
            except Exception:
                pass
            raise

        self._wr = wr

    def _ensure_utc_anchor(self, unix_ts: Optional[float] = None) -> None:
        if self._utc_anchored or self._wr is None:
            return
        ts = float(unix_ts) if unix_ts is not None else time.time()
        utc_i64 = pyjls.utc_to_jls(ts)
        for sig_id in (self.SIGNAL_CURRENT_ID, self.SIGNAL_VOLTAGE_ID, self.SIGNAL_POWER_ID):
            self._wr.utc(sig_id, self._sample_id, utc_i64)
        self._utc_anchored = True

    def add_stage_annotation(self, label: str, unix_ts: Optional[float] = None) -> None:
        """在当前采样位置写入阶段名称标记 (TEXT Annotation)，便于在 Joulescope UI 中直观查看各阶段分界。"""
        if self._wr is None or self._closed or not label:
            return
        try:
            self._ensure_utc_anchor(unix_ts)
            self._wr.annotation(
                self.SIGNAL_CURRENT_ID,
                self._sample_id,
                float("nan"),
                AnnotationType.TEXT,
                0,
                str(label),
            )
        except Exception as exc:
            logger.debug("写入 JLS 阶段标记失败 (%s): %s", label, exc)

    def append_si_block(
        self,
        current_A: Sequence[float],
        voltage_V: Sequence[float],
        power_W: Optional[Sequence[float]] = None,
        unix_ts: Optional[float] = None,
    ) -> int:
        """
        追加一段国际标准单位采样块：
          - current_A : 电流数组 (单位: A)
          - voltage_V : 电压数组 (单位: V)
          - power_W   : 功率数组 (单位: W，若为 None 则自动按 current_A * voltage_V 计算)
        """
        if self._wr is None or self._closed:
            return 0

        cur_arr = np.ascontiguousarray(current_A, dtype=np.float32).reshape(-1)
        volt_arr = np.ascontiguousarray(voltage_V, dtype=np.float32).reshape(-1)
        n = min(len(cur_arr), len(volt_arr))
        if n <= 0:
            return 0

        if len(cur_arr) != n:
            cur_arr = np.ascontiguousarray(cur_arr[:n], dtype=np.float32)
        if len(volt_arr) != n:
            volt_arr = np.ascontiguousarray(volt_arr[:n], dtype=np.float32)

        if power_W is not None:
            pwr_arr = np.ascontiguousarray(power_W, dtype=np.float32).reshape(-1)
            if len(pwr_arr) >= n:
                pwr_arr = np.ascontiguousarray(pwr_arr[:n], dtype=np.float32)
            else:
                pwr_arr = np.ascontiguousarray(cur_arr * volt_arr, dtype=np.float32)
        else:
            pwr_arr = np.ascontiguousarray(cur_arr * volt_arr, dtype=np.float32)

        self._ensure_utc_anchor(unix_ts)

        self._wr.fsr_f32(self.SIGNAL_CURRENT_ID, self._sample_id, cur_arr)
        self._wr.fsr_f32(self.SIGNAL_VOLTAGE_ID, self._sample_id, volt_arr)
        self._wr.fsr_f32(self.SIGNAL_POWER_ID, self._sample_id, pwr_arr)
        self._sample_id += n
        return n

    def close(self) -> None:
        """安全关闭并落盘 .jls 文件；若未写入任何采样点则自动清理空文件。"""
        if self._closed:
            return
        self._closed = True
        wr, self._wr = self._wr, None
        if wr is not None:
            try:
                wr.close()
            except Exception as exc:
                logger.warning("关闭 JLS 文件异常 (%s): %s", self.filepath, exc)

        if self._sample_id <= 0 and self.filepath.exists():
            try:
                self.filepath.unlink()
            except OSError:
                pass

    def __enter__(self) -> "JlsStreamRecorder":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
